"""Transient BottomPane views. Only a confirmed insertion changes the editor."""

from functools import partial

from agent_harness.cli import mcp

from .pane import Item


class MCPMenu:
    def __init__(self, app):
        self.app = app
        self.clear()

    @property
    def manager(self):
        return getattr(self.app.dispatch.suite, "mcp", None)

    def clear(self):
        self.actions = {}
        self.next = None
        self.draft = ""

    def show(self, title, options, *, form=False):
        self.draft = self.app.editor.text
        self.actions = {str(i): fn for i, (_, fn) in enumerate(options)}
        items = [
            Item(str(i), label, fn is None) for i, (label, fn) in enumerate(options)
        ]
        self.app.pane.open(
            "mcp_form" if form else "mcp_menu", items=items, title=self.app.clean(title)
        )

    def choose(self, index, raw):
        callback = self.actions.get(index)
        self.actions = {}
        if callback and not self.app.busy and not self.app.pending:
            callback(raw)

    def servers(self, kind=None):
        if not self.manager:
            self.app.call_later(self.app.note, "No MCP servers.")
            return
        options = []
        for name, s in self.manager.status().items():
            count = sum(t["enabled"] for t in s["tools"])
            label = f"{name}  ·  {s['transport']}  {s['state']}  {s['protocol'] or '-'}  {count}/{len(s['tools'])} tools"
            if kind:
                state = s["catalogs"][kind]["state"]
                label += "  ·  " + state
                action = (
                    None
                    if state in ("unavailable", "disabled")
                    or self.app.adapter.mode == "read-only"
                    else self.start(kind, name)
                )
            else:
                action = partial(self.detail, name)
            options.append((label, action))
        self.show(f"MCP · {kind or '服务器'}  /  输入筛选", options)

    def detail(self, name, _=""):
        s = self.manager.status()[name]
        options = []
        if s["state"] == "Ready":
            options.append(("工具开关  ·  Tools", partial(self.tools, name)))
            for kind, title in (
                ("resources", "浏览资源"),
                ("templates", "资源模板"),
                ("prompts", "选择 Prompt"),
            ):
                info = s["catalogs"][kind]
                active = (
                    info["allowed"]
                    and info["declared"]
                    and self.app.adapter.mode != "read-only"
                )
                options.append(
                    (
                        f"{title}  ·  {info['state']}  {info['count']}",
                        self.start(kind, name) if active else None,
                    )
                )
            options.append(("刷新目录  ·  Refresh", self.start("refresh", name)))
            options.append(("重新连接  ·  Reconnect", self.start("reconnect", name)))
            if not s["required"]:
                options.append(
                    ("断开连接  ·  Disconnect", self.start("disconnect", name))
                )
        elif s["configured"]:
            options.append(("连接  ·  Connect", self.start("connect", name)))
        if s["error"]:
            options.append((s["error"], None))
        options.append(("返回服务器列表", lambda _: self.servers()))
        self.show(
            f"{name}  ·  {s['state']}  {s['protocol'] or '-'}  ·  tools {s['catalogs']['tools']['state']}  ·  watch {s['watch']}",
            options,
        )

    def tools(self, name, _=""):
        s = self.manager.status()[name]
        options = []
        for t in s["tools"]:
            active = (
                t["eligible"]
                and s["catalogs"]["tools"]["state"] == "loaded"
                and self.app.adapter.mode != "read-only"
            )
            state = "开启" if t["enabled"] else "关闭" if active else "受限"
            options.append(
                (
                    f"{state}  ·  {t['original']}   {t['description']}",
                    self.start(
                        "disable" if t["enabled"] else "enable", name, t["original"]
                    )
                    if active
                    else None,
                )
            )
        options.append(("返回详情", partial(self.detail, name)))
        self.show(name + "  ·  Enter 切换工具  /  输入筛选", options)

    def start(self, action, server, key="", *, form=False):
        revision = self.manager.status()[server]["revision"]

        def launch(raw):
            self.next = mcp.Request(action, server, key, raw if form else "", revision)
            app = self.app
            app.busy = True
            app.stopping = False
            app.status("Running")
            app.run_task("/mcp")

        return launch

    def browse(self, request, rows):
        s = request.server
        options = []
        for row in rows:
            fn = self.start(request.action, s, row.key, form=bool(row.arguments))
            if row.arguments:
                fn = partial(self.form, row, fn)
            options.append((mcp.label(row), None if row.unsupported else fn))
        options.append(("返回详情", partial(self.detail, s)))
        self.show(f"{s}  ·  {request.action}  /  {len(rows)}  ·  输入筛选", options)

    def form(self, row, fn, _):
        self.show(
            "输入 JSON 对象  ·  * 必填  ·  Enter 请求预览",
            [(mcp.label(row), fn)],
            form=True,
        )

    def preview(self, request, result):
        def insert(_):
            draft = self.app.editor.text
            self.app.fill(draft + ("\n\n" if draft else "") + self.app.clean(result))

        self.show(
            "外部内容预览  ·  尚未发送",
            [
                ("插入草稿  ·  编辑后按 Enter 发送", insert),
                ("返回选择器", self.start(request.action, request.server)),
                ("取消", lambda _: None),
            ],
        )

    def notify(self, request, status):
        if status == "requested":
            self.app.call_later(self.app.ask, request)

    async def command(self, name, arg):
        app = self.app
        request, self.next = self.next, None
        request = request or mcp.parse(name, arg)
        if not request:
            await app.note(app.dispatch.execute(name, arg))
            if (
                self.manager
                and not app.adapter.task
                and not app.adapter.agent.is_running
            ):
                if arg:
                    self.detail(arg)
                else:
                    self.servers()
            return
        if not request.server:
            self.servers(request.action)
            return
        if app.stopping:
            return
        try:
            result = await app.adapter.maintain(
                name,
                arg,
                callback=lambda: mcp.execute(app.dispatch, request, self.notify),
                controls_changed=app.controls_changed,
            )
        finally:
            await app.dismiss_request()
        if app.exiting or app.stopping:
            return
        if isinstance(result, tuple):
            self.browse(request, result)
        elif request.action in mcp.LISTS.values():
            await app.note(result)
            self.preview(request, result)
        else:
            await app.note(
                f"MCP · {request.action} 已完成\n" + "\n".join(result.splitlines()[:3])
            )
            app.usage = "未知"
            if request.action in ("tools", "enable", "disable"):
                self.tools(request.server)
            else:
                self.detail(request.server)
