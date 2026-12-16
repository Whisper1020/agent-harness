"""Small, transient memory views on the shared BottomPane."""

import json

from agent_harness.cli.memory import OFF, detail, label
from agent_harness.memory import MemoryErrorBase

from .pane import Item


class MemoryMenu:
    def __init__(self, app):
        self.app = app
        self.actions = {}

    def show(self, title, actions, *, form=False, value=""):
        self.actions = {str(i): callback for i, (_, callback) in enumerate(actions)}
        self.app.pane.open(
            "memory_form" if form else "memory_menu",
            items=[
                Item(str(i), self.app.clean(text))
                for i, (text, _) in enumerate(actions)
            ],
            title=title,
        )
        if value:
            self.app.pane.search.value = value
            self.app.pane.search.cursor_position = len(value)
            self.app.pane.filter()

    def choose(self, key, value):
        fn = self.actions.get(key)
        self.actions = {}
        if fn and not self.app.busy and not self.app.pending:
            try:
                fn(value)
            except (ValueError, MemoryErrorBase) as exc:
                self.app.call_later(self.app.note, str(exc), error=True)
                self.open()

    def open(self, query="", status="active"):
        dispatch = self.app.dispatch
        if dispatch.unavailable("/memory", busy=self.app.busy):
            return
        m = dispatch.agent.memory_manager
        dispatch.memory.pending = None
        if not m or not m.scopes:
            self.app.call_later(self.app.note, OFF)
            return
        try:
            rows = (
                m.search(query, limit=50)
                if query
                else m.list_memories(status=status, limit=50)
            )
        except MemoryErrorBase as exc:
            self.app.call_later(self.app.note, str(exc), error=True)
            return
        actions = [(label(r), lambda _, r=r: self.inspect(r)) for r in rows]
        actions.append(
            (
                "搜索正文和主题",
                lambda _: self.show(
                    "输入关键词", [("搜索", lambda q: self.open(q))], form=True
                ),
            )
        )
        actions.extend(
            (f"添加 · {scope.value}", lambda _, s=scope: self.edit(f"add {s.value}"))
            for scope in m.scopes
        )
        actions.append(
            ("查看归档", lambda _: self.open(status="archived"))
            if status == "active" and not query
            else ("返回有效记忆", lambda _: self.open())
        )
        self.show("长期记忆 · 最多 50 条 · 输入筛选", actions)

    def inspect(self, row):
        self.app.call_later(
            self.app.note, detail(row, self.app.dispatch.agent.memory_manager)
        )
        target = f"{row.id} {row.revision}"
        actions = [("返回列表", lambda _: self.open())]
        if row.status == "active":
            actions.extend(
                [
                    ("编辑", lambda _: self.edit("edit " + target, row)),
                    (
                        "取消常驻" if row.pinned else "设为常驻",
                        lambda _: self.review(
                            ("unpin " if row.pinned else "pin ") + target
                        ),
                    ),
                ]
            )
        actions.append(("删除", lambda _: self.review("delete " + target)))
        self.show("记忆详情 · " + self.app.clean(row.subject), actions)

    def edit(self, prefix, row=None):
        value = (
            (row.subject + " | " + json.dumps(row.content, ensure_ascii=False))
            if row
            else ""
        )
        self.show(
            "主题 | 正文（多行用 JSON 字符串）",
            [("预览变更", lambda s: self.review(prefix + " " + s))],
            form=True,
            value=value,
        )

    def review(self, arg):
        service = self.app.dispatch.memory
        preview = service.command(arg)
        code, _ = service.pending
        self.app.call_later(self.app.note, preview.rsplit("\n", 1)[0])

        def confirm(_):
            result = service.command("confirm " + code)
            self.app.call_later(self.app.note, result)
            self.open()

        self.show(
            "请核对上方内容",
            [
                ("取消", lambda _: self.open()),
                ("确认" + ("删除" if arg.startswith("delete") else "保存"), confirm),
            ],
        )
