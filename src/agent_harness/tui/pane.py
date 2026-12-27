"""One inline list for completions and searchable temporary views."""

import asyncio
import os
import re
from dataclasses import dataclass

from rich.text import Text
from textual.widgets import Input
from textual.widgets.option_list import Option

PAGE = 40
TITLES = {
    "memory_menu": "长期记忆",
    "memory_form": "编辑记忆",
    "mcp_menu": "MCP",
    "mcp_form": "JSON",
    "/model": "选择模型",
    "/resume": "恢复会话",
    "/tree": "切换当前分支",
    "/fork": "从节点创建独立会话",
    "/skills": "选择技能",
    "/permission": "切换权限",
    "history": "搜索输入历史",
}


@dataclass(frozen=True)
class Item:
    value: str
    label: str
    disabled: bool = False


class Search(Input):
    def on_key(self, event):
        key = event.key
        if key in ("up", "down", "tab", "shift+tab"):
            direction = "down" if key in ("tab", "down") else "up"
            getattr(self.app.menu, "action_cursor_" + direction)()
        elif key == "enter":
            self.app.submit()
        elif key == "escape":
            self.app.action_cancel()
        elif key in ("pageup", "pagedown"):
            self.app.pane.page_by(-1 if key == "pageup" else 1)
        else:
            return
        event.stop()
        event.prevent_default()


def paths(workspace, value):
    """One directory only, never open file contents or resolve external paths."""
    value = value.replace("\\", "/")
    if (
        value.startswith("/")
        or ":" in value
        or any(part.startswith(".") and part != "." for part in value.split("/"))
    ):
        return []
    parent, _, prefix = value.rpartition("/")
    matches = []
    try:
        directory = workspace.path(parent or ".", directory=True)
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= 4096:
                    break
                name = entry.name
                if (
                    prefix.casefold() not in name.casefold()
                    or name.startswith(".")
                    or name.casefold()
                    in {"secrets.json", "config.toml", "venv", "__pycache__"}
                    or any(ord(ch) < 32 for ch in name)
                ):
                    continue
                relative = (parent + "/" if parent else "") + name
                try:
                    folder = entry.is_dir(follow_symlinks=False)
                    workspace.path(relative, directory=folder)
                except (ValueError, OSError):
                    continue
                path = relative + ("/" if folder else "")
                matches.append(Item(path, path))
                if len(matches) >= PAGE:
                    break
    except (ValueError, OSError):
        return []
    return sorted(
        matches, key=lambda x: (not x.value.endswith("/"), x.value.casefold())
    )


def tree_items(manager):
    active = {None}
    head = manager.head
    while head:
        active.add(head)
        head = manager.entry_index(head).parent_id
    yield Item(
        "root",
        "root · 会话起点（空历史）" + ("  · 当前" if manager.head is None else ""),
    )
    children = {}
    for node in manager.iter_index():
        children.setdefault(node.parent_id, []).append(node)
    stack = [(node, 0) for node in reversed(children.get(None, ()))]
    while stack:
        node, depth = stack.pop()
        stack.extend(
            (child, depth + 1) for child in reversed(children.get(node.id, ()))
        )
        parent = node.parent_id
        user = node.type == "message" and node.label == "user"
        allowed = (
            (parent is None or manager.entry_index(parent).safe) if user else node.safe
        )
        marker = (
            "当前"
            if node.id == manager.head
            else ("路径" if node.id in active else "分支")
        )
        hint = "  回到输入前" if user else ""
        if not allowed:
            hint = "  不可选 · 回复或工具批次未完成"
        label = (
            f"{marker}  {node.label}  {node.id[:8]} ← {(parent or 'root')[:8]}{hint}"
        )
        yield Item(node.id, "  " * min(4, depth) + "└ " + label, not allowed)


def skills(agent):
    for name, desc, source, listed, active in agent.skill_options():
        state = ("当前已激活" if active else "可用") + (
            " · 目录内" if listed else " · 未列入目录"
        )
        yield Item("/skill:" + name, f"{name}  [{source} · {state}]  {desc}")


def options(app, kind):
    dispatch = app.adapter.dispatch
    if kind == "/model":
        for alias, m in dispatch.models.items():
            tools = {True: "支持", False: "不支持", None: "未知"}[m.supports_tools]
            current = "当前 · " if alias == dispatch.alias else ""
            yield Item(
                alias,
                f"{current}{alias}  {m.id}  ·  {m.provider}  ·  工具 {tools}  工作窗口 {m.context_window or '未知'}",
            )
    elif kind == "/permission":
        for value, label in (
            ("read-only", "只读"),
            ("ask", "询问"),
            ("auto-approve", "自动允许 · 仅可信目录，Shell 具有当前用户权限"),
        ):
            yield Item(
                value,
                ("当前 · " if value == dispatch.suite.mode else "")
                + value
                + "  "
                + label,
            )
    elif kind == "/skills":
        yield from skills(app.adapter.agent)
    elif kind == "history":
        for value in reversed(app.history):
            yield Item(value, value.replace("\n", " ↵ "))
    elif kind in ("/tree", "/fork"):
        yield from tree_items(dispatch.session.manager)


class BottomPane:
    def __init__(self, app):
        self.app = app
        self.search = Search(id="search", select_on_focus=False)
        self.kind = None
        self.items = []
        self.page = 0
        self.pages = 1
        self.version = 0
        self.shown = {}
        self.prefix = None
        self.completed_path = ""
        self.tree_target = None
        self.input_value = ""
        self.snapshot = None

    @property
    def selecting(self):
        return self.kind in TITLES

    def close(self, *, restore=True):
        self.version += 1
        self.kind = None
        self.app.menu.display = False
        self.items = []
        self.shown = {}
        self.page = 0
        self.pages = 1
        if self.snapshot is not None:
            self.search.display = False
            self.app.query_one("#composer").display = True
            if restore:
                self.app.editor.selection = self.snapshot
            self.snapshot = None
            self.app.editor.focus(scroll_visible=False)
        self.app.editor.fit()
        self.app.status()

    def preferred(self, value):
        dispatch = self.app.dispatch
        if self.kind in ("/tree", "/fork"):
            return value == self.tree_target
        if self.kind == "/model":
            return value == dispatch.alias
        if self.kind == "/permission":
            return value == dispatch.suite.mode
        if self.kind == "/resume":
            return value == dispatch.session.manager.id
        return False

    def show(self, items, empty="没有匹配项"):
        self.version += 1
        self.shown = {}
        self.input_value = self.search.value if self.selecting else self.app.editor.text
        rows = []
        selected = None
        for index, item in enumerate(items):
            key = f"v{self.version}-{index}"
            self.shown[key] = item
            label = self.app.clean(item.label).replace("\n", " ")[:300]
            rows.append(
                Option(
                    Text(label, no_wrap=True, overflow="ellipsis"),
                    id=key,
                    disabled=item.disabled,
                )
            )
            if not item.disabled and (selected is None or self.preferred(item.value)):
                selected = index
        menu = self.app.menu
        menu.set_options(rows or [Option(empty, disabled=True)])
        menu.highlighted = selected
        menu.display = True
        self.app.limit_feed((2 if self.selecting else 4) + min(7, max(1, len(rows))))
        self.app.status()

    def refresh(self):
        app = self.app
        if self.kind in ("mcp_menu", "mcp_form") and app.editor.text != app.mcp.draft:
            self.close()
        if app.approval.display or self.selecting:
            return
        value = app.editor.text
        if not value.startswith(self.completed_path):
            self.completed_path = ""
        if "\n" in value:
            if self.kind:
                self.close()
            return
        if value.startswith("/") and not any(c.isspace() for c in value):
            self.kind = "commands"
            if value.startswith("/skill:") and not app.dispatch.unavailable(
                value, busy=app.busy
            ):
                self.show(
                    [s for s in skills(app.adapter.agent) if s.value.startswith(value)],
                    "没有可用的匹配技能",
                )
                return
            rows = []
            for cmd in app.available():
                if cmd.name.startswith(value.lower()):
                    source = "  · 扩展" if cmd.source == "extension" else ""
                    rows.append(
                        Item(
                            cmd.name,
                            f"{cmd.name:<14}{cmd.description}  {cmd.arguments}{source}",
                        )
                    )
            self.show(rows, "命令不可用或不存在")
            return
        match = re.search(r'(?:^|\s)@"?([^@"\n]*)$', value)
        if (
            match
            and match.start(1) >= len(self.completed_path)
            and not value.startswith("/")
            and app.editor.cursor_location == app.editor.document.end
        ):
            self.kind = "path"
            self.prefix = value[: match.start(1)].removesuffix('"')
            self.show([], "查找路径…")
            app.run_worker(
                self.lookup(self.version, match[1]), group="paths", exclusive=True
            )
        elif self.kind:
            self.close()

    async def lookup(self, version, query):
        await asyncio.sleep(0.06)
        rows = await asyncio.to_thread(paths, self.app.adapter.workspace, query)
        if (
            self.version == version
            and self.kind == "path"
            and self.input_value == self.app.editor.text
        ):
            self.show(rows, "无匹配路径 · Esc 收起")

    def open(self, kind, *, items=None, title=None):
        self.close()
        self.kind = kind
        self.snapshot = self.app.editor.selection
        self.app.query_one("#composer").display = False
        self.search.placeholder = TITLES[kind] + " · 输入筛选"
        self.search.value = ""
        self.search.display = True
        self.search.focus(scroll_visible=False)
        if items is not None:
            self.items = items
            self.search.placeholder = title
            self.filter()
        elif kind == "/resume":
            m = self.app.adapter.session.manager
            self.search.placeholder += f"  {self.app.clean(m.cwd)}"
            self.show([], "读取会话名称…")
            self.app.run_worker(self.sessions(m), group="sessions", exclusive=True)
        else:
            self.items = list(options(self.app, kind))
            if kind in ("/tree", "/fork"):
                manager = self.app.adapter.session.manager
                head = manager.head
                # A partial node may only be inspected. Prefer the closest
                # navigable ancestor, never an unrelated node on page one.
                while head is not None:
                    node = manager.entry_index(head)
                    if node.safe:
                        break
                    head = node.parent_id
                self.tree_target = head or "root"
            self.filter()

    async def sessions(self, manager):
        try:
            items = await asyncio.to_thread(lambda: list(manager.listing()))
        except OSError:
            items = []
        if self.kind != "/resume" or manager is not self.app.adapter.session.manager:
            return
        self.items = [
            Item(
                sid,
                f"{'当前 · ' if sid == manager.id else ''}{name or '未命名'}  {when}  {sid}",
                not ok,
            )
            for sid, name, when, ok in items
        ]
        self.filter()

    def filter(self):
        self.page = 0
        if not self.search.value:
            for index, item in enumerate(self.items):
                if self.preferred(item.value):
                    self.page = index // PAGE
                    break
        self.page_by(0)

    def page_by(self, delta):
        query = (
            ""
            if self.kind in ("mcp_form", "memory_form")
            else self.search.value.casefold()
        )
        matches = [
            i
            for i in self.items
            if query in i.label.casefold() or query in i.value.casefold()
        ]
        last = max(0, (len(matches) - 1) // PAGE)
        self.page = max(0, min(last, self.page + delta))
        self.pages = last + 1
        self.show(
            matches[self.page * PAGE : (self.page + 1) * PAGE],
            "没有匹配项"
            if self.items
            else {"/skills": "暂无可用技能", "history": "暂无输入历史"}.get(
                self.kind, "没有可选项"
            ),
        )

    def choose(self, key=None, *, complete=False):
        app = self.app
        # TextChanged and OptionSelected are separate queued messages. A paste
        # or a newer filter must invalidate even a still-visible option.
        if self.input_value != (
            self.search.value if self.selecting else app.editor.text
        ):
            return
        if key is None and app.menu.highlighted is not None:
            key = app.menu.get_option_at_index(app.menu.highlighted).id
        item = self.shown.get(key)
        if not item or item.disabled:
            return
        kind = self.kind
        value = item.value
        self.close(restore=False)
        if kind in ("memory_menu", "memory_form"):
            app.memory.choose(value, self.search.value)
        elif kind in ("mcp_menu", "mcp_form"):
            app.mcp.choose(value, self.search.value)
        elif kind == "path":
            if app.editor.cursor_location != app.editor.document.end:
                return
            quoted = any(ch.isspace() for ch in value)
            value = self.prefix + ('"' if quoted else "") + value
            if not value.endswith("/"):
                value += '" ' if quoted else " "
                self.completed_path = value
            app.fill(value)
        elif kind == "history":
            if app.position == len(app.history):
                app.draft = app.editor.text
            app.position = len(app.history) - 1 - app.history[::-1].index(value)
            app.fill(value)
        elif kind == "/skills" or value.startswith("/skill:"):
            app.fill(value + (" " if value != "/skill:" else ""))
        elif kind == "commands":
            cmd = app.adapter.dispatch.commands.get(value)
            if not cmd:
                return
            if (
                complete
                or value in {"/name", "/follow"}
                or (cmd.source == "extension" and app.editor.text != value)
            ):
                app.fill(value + (" " if cmd.arguments else ""))
            else:
                app.route(value)
        else:
            app.route(kind + " " + value)
