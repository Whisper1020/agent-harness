"""Shared Textual widgets for the offline preview and terminal client."""

from pathlib import Path

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    Button,
    Collapsible,
    OptionList,
    RichLog,
    Static,
    TextArea,
)
from textual.widgets.option_list import Option

COLORS = {
    "waiting": "#e4bc72",
    "done": "#81c7a1",
    "running": "#80b9da",
    "blocked": "#ef8e88",
    "denied": "#ef8e88",
    "error": "#ef8e88",
    "cancelled": "#a5acb8",
}


class Choice(Button):
    """Resolve on activation, without queuing a Pressed event for a later prompt."""

    def on_click(self, event: events.Click):
        # A double/triple click can land on the next request at the same
        # coordinates. Ignore the rest of the chain, including Button's default.
        event.stop()
        event.prevent_default()
        if self.parent is not self.app.approval or not self.parent.display:
            return
        # Textual restarts the chain even for a one-cell pointer drift.
        # Carry the time of an approval click across request widgets too.
        previous = self.app.last_choice_click
        self.app.last_choice_click = event.time
        if event.chain > 1 or (
            previous is not None
            and event.time - previous <= self.app.CLICK_CHAIN_TIME_THRESHOLD
        ):
            self.parent.deny.focus(scroll_visible=False)
            return
        self.press()

    def press(self):
        if self.parent and self.parent.display and not self.disabled:
            self.parent.decide(self.id == "allow")
        return self

    def on_focus(self):
        self.label = "› " + self.caption

    def on_blur(self):
        self.label = "  " + self.caption

    def __init__(self, caption, id):
        self.caption = caption
        super().__init__("  " + caption, id=id, compact=True)


class Approval(Vertical):
    """Keep the decision in the input line, with the diff in scrollback."""

    def __init__(self, summary=None):
        super().__init__(classes="with-summary" if summary else None)
        self.summary = summary
        self.allow = Choice("1. 允许本次操作", id="allow")
        self.deny = Choice("2. 拒绝", id="deny")
        self.resolve = None

    def compose(self):
        if self.summary:
            for line in self.summary:
                yield Static(line, classes="approval-line")
        yield self.allow
        yield self.deny

    def open(self, resolve):
        self.resolve = resolve
        self.display = True
        self.deny.focus(scroll_visible=False)

    def decide(self, allow):
        resolve, self.resolve = self.resolve, None
        if resolve is not None:
            resolve(allow)

    def on_key(self, event: events.Key):
        if event.key in ("tab", "shift+tab"):
            target = self.allow if self.deny.has_focus else self.deny
            target.focus(scroll_visible=False)
        elif event.key in ("left", "up"):
            self.allow.focus(scroll_visible=False)
        elif event.key in ("right", "down"):
            self.deny.focus(scroll_visible=False)
        elif event.key == "end":
            self.app.feed.scroll_end(animate=False)
        elif event.key in ("pageup", "pagedown"):
            scroll = (
                self.app.feed.scroll_page_up
                if event.key == "pageup"
                else self.app.feed.scroll_page_down
            )
            scroll(animate=False)
        else:
            return
        event.stop()
        event.prevent_default()


class ToolRow(Collapsible):
    """A single line until expansion, even during the initial mount."""

    def __init__(self, tool):
        self.tool = tool
        self.output = None
        self.lines = []
        self.count = 0
        super().__init__(
            title=Text(tool.name), collapsed_symbol="", expanded_symbol="⌄"
        )
        self.begin(tool)

    def begin(self, tool):
        self.tool = tool
        self.count += 1
        self.write(f"{tool.name}  {tool.target}")
        self.show_status("running", 0, "处理中")

    def write(self, line):
        self.lines.append(line)
        if self.output is not None and not self.collapsed:
            self.output.write(line)

    async def on_collapsible_expanded(self):
        if self.output is None:
            self.output = RichLog(wrap=True, highlight=False, markup=False, min_width=1)
            self.output.write("\n".join(self.lines))
            await self.query_one(self.Contents).mount(self.output)
        else:
            self.output.clear()
            self.output.write("\n".join(self.lines))

    def replace_lines(self, lines):
        self.lines = lines
        if self.output is not None and not self.collapsed:
            self.output.clear()
            self.output.write("\n".join(lines))

    def show_status(self, state, elapsed, summary):
        tool = self.tool
        title = Text("● ", style=COLORS[state])
        if tool.name == "read":
            title.append(
                f"读取 {self.count} 个文件" if self.count > 1 else f"读取 {tool.target}"
            )
        else:
            action = {
                "load_skill": "加载技能",
                "shell": "执行",
                "edit": "编辑",
                "write": "写入",
            }.get(tool.name, tool.name)
            title.append(action, style="#c6c7c5")
            title.append(f"  {tool.target}", style="#b1b3b2")
        duration = "" if elapsed is None else f"  {elapsed:.2f}s"
        if state not in ("running", "waiting"):
            self.write(summary + duration)
        if state != "done":
            title.append("  " + summary, style=COLORS[state])
        elif tool.name not in ("read", "load_skill"):
            title.append(f"  ·  {summary}{duration}", style="#999d9c")
        self.title = title


class Controls(Vertical):
    """Cap history only when the terminal or the controls change size."""

    def on_resize(self, event: events.Resize):
        self.app.limit_feed(event.size.height)


class Composer(TextArea):
    def fit(self):
        height = min(6, max(1, self.wrapped_document.height))
        self.styles.height = height
        if not self.app.menu.display and not self.app.approval.display:
            # Reserve both rules and the status line in the same layout pass.
            self.app.limit_feed(height + 3)

    def on_resize(self):
        self.call_after_refresh(self.fit)

    def on_key(self, event: events.Key):
        app = self.app
        key = event.key
        if app.menu_key(key):
            pass
        elif key in ("up", "down") and app.menu.display:
            getattr(app.menu, f"action_cursor_{key}")()
        elif key == "enter":
            app.submit()
        elif key == "f2":
            edit = self.replace("\n", *self.selection)
            self.move_cursor(edit.end_location)
        elif key in ("f3", "f4"):
            app.recall(-1 if key == "f3" else 1)
        elif key in ("pageup", "pagedown"):
            getattr(
                app.feed, "scroll_page_up" if key == "pageup" else "scroll_page_down"
            )(animate=False)
        else:
            return
        event.stop()
        event.prevent_default()


class TerminalView(App):
    CSS_PATH = Path(__file__).with_name("app.tcss")
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+q", "quit", "Quit"),
        ("f5", "compose_message", "Focus composer"),
    ]

    def __init__(self):
        super().__init__()
        self.state = "Ready"
        self.history = []
        self.position = 0
        self.draft = ""
        self.stopping = False
        self.busy = False
        self.transcript = Vertical(id="transcript")
        self.feed = VerticalScroll(self.transcript, id="feed")
        self.editor = Composer(
            id="editor",
            placeholder=" 输入任务，或按 / 查看命令",
            highlight_cursor_line=False,
        )
        self.last_choice_click = None
        self.approval = Approval()
        self.menu = OptionList(id="menu")
        self.menu.can_focus = False
        self.menu.compact = True

    def compose(self) -> ComposeResult:
        yield self.feed
        with Controls(id="controls"):
            yield self.approval
            yield self.menu
            with Horizontal(id="composer"):
                yield Static("›", id="prompt")
                yield self.editor
            with Horizontal(id="status"):
                yield Static(id="state")
                yield Static(id="hint")
                yield Static(id="usage")

    def limit_feed(self, height):
        self.feed.styles.max_height = max(1, self.size.height - height)

    async def on_mount(self):
        self.menu.display = False
        self.feed.anchor()
        self.editor.focus()
        await self.welcome()
        self.status()

    def on_resize(self, event: events.Resize):
        if self.is_mounted and self.query("#status"):
            self.limit_feed(self.query_one("#controls").size.height)
            self.status()

    def menu_key(self, key):
        return False

    def on_text_area_changed(self, event: TextArea.Changed):
        self.editor.call_after_refresh(self.editor.fit)
        self.refresh_menu()
        self.status()

    def refresh_menu(self):
        value = self.editor.text
        self.menu.display = (
            not self.approval.display
            and value.startswith("/")
            and not any(ch.isspace() for ch in value)
        )
        if self.menu.display:
            rows = [
                Option(Text(f"{key:<15}{desc}"), id=key)
                for key, desc in self.commands.items()
                if key.startswith(value.lower())
            ]
            self.menu.set_options(rows or [Option("没有匹配的命令", disabled=True)])
            self.menu.highlighted = 0 if rows else None
            self.limit_feed(4 + min(7, max(1, len(rows))))
        else:
            self.editor.fit()

    def recall(self, delta):
        if self.position == len(self.history):
            self.draft = self.editor.text
        self.position = max(0, min(len(self.history), self.position + delta))
        self.editor.load_text(
            self.history[self.position]
            if self.position < len(self.history)
            else self.draft
        )
        self.editor.move_cursor(self.editor.document.end)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected):
        if event.option.id:
            self.submit(event.option.id)

    def submit(self, command=None):
        if self.busy:
            self.query_one("#hint", Static).update("草稿已保留  Esc 取消运行")
            return
        if not command and self.menu.display and self.menu.highlighted is not None:
            command = self.menu.get_option_at_index(self.menu.highlighted).id
        text = command or self.editor.text.strip()
        if not text:
            return
        if self.remember(text):
            self.history.append(text)
            del self.history[:-100]
        self.position = len(self.history)
        self.draft = ""
        self.menu.display = False
        self.editor.clear()
        self.editor.focus()
        self.busy = True
        self.stopping = False
        self.status("Running")
        self.feed.anchor()
        self.run_task(text)

    def remember(self, text):
        return True

    def notify(self, message, **kwargs):
        # Keep framework notifications out of the transcript and overlaid toasts.
        if self.is_mounted and self.query("#hint"):
            self.query_one("#hint", Static).update("请检查输入或操作")

    def action_help_quit(self):
        if self.busy:
            self.action_cancel()
        else:
            self.query_one("#hint", Static).update("Ctrl+Q 退出")

    def action_compose_message(self):
        if self.approval.display:
            self.approval.deny.focus(scroll_visible=False)
        else:
            self.editor.focus()

    def action_cancel(self):
        if self.approval.display:
            self.approval.decide(False)
        elif self.menu.display:
            self.menu.display = False
            self.status()
        elif self.busy:
            self.stopping = True
        else:
            self.editor.focus()

    async def tool_row(self, tool, *, group=True):
        last = self.transcript.children[-1] if self.transcript.children else None
        if (
            group
            and tool.name == "read"
            and isinstance(last, ToolRow)
            and last.tool.name == "read"
        ):
            last.begin(tool)
            return last
        row = ToolRow(tool)
        await self.transcript.mount(row)
        return row

    async def compact_header(self):
        if self.query("#tip"):
            await self.query_one("#tip").remove()
            header = self.query_one("#header", Static)
            header.update(self.compact_title)
            header.add_class("compact")

    async def show_user(self, value):
        await self.compact_header()
        line = Text("› ", style="bold #edaa80")
        line.append(value, style="#eeedea")
        await self.transcript.mount(Static(line, classes="user"))

    def show_choices(self, resolve):
        self.menu.display = False
        self.query_one("#composer").display = False
        self.approval.open(resolve)
        self.limit_feed(4 + len(self.approval.summary or ()))
        if self.editor.region.height > 1 and self.feed.is_vertical_scroll_end:
            # Wait for the multiline editor's old viewport to be replaced.
            self.feed.anchor(False)
            self.feed.call_after_refresh(self.feed.anchor)
        self.status("Waiting approval")

    def hide_choices(self):
        self.approval.resolve = None
        self.approval.display = False
        self.query_one("#composer").display = True
        self.editor.focus(scroll_visible=False)
        self.editor.fit()
