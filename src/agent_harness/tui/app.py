"""Textual front end for one CLI-assembled Agent."""

import asyncio
import re
from pathlib import Path
from time import monotonic

from rich.text import Text
from textual import work
from textual.binding import Binding
from textual.widgets import Input, Markdown, Static

from agent_harness.agent import AgentToolResultMessage
from agent_harness.agent import progress as ev
from agent_harness.agent.errors import AgentError
from agent_harness.cli import mcp
from agent_harness.cli.renderer import usage
from agent_harness.commands import parse_command
from agent_harness.core.messages import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
)
from agent_harness.extensions import ExtensionError
from agent_harness.llm.errors import ModelCompatibilityError
from agent_harness.skills import SkillError
from agent_harness.skills.runtime import task_preview

from .adapter import AgentUIAdapter, Deltas, Output
from .mcp import MCPMenu
from .pane import TITLES, BottomPane
from .tools import Call, proposal
from .view import Approval, TerminalView

MODES = {
    "ask": "询问",
    "read-only": "只读",
    "auto-approve": "自动允许",
    None: "无内置工具",
}


class HarnessApp(TerminalView):
    BINDINGS = [
        Binding("ctrl+g", "manage_mcp", "MCP", priority=True),
        Binding("ctrl+r", "find_history", "History", priority=True),
    ]

    def __init__(self, adapter: AgentUIAdapter):
        super().__init__()
        self.adapter = adapter
        self.clean = adapter.clean
        self.model = self.clean(adapter.model)
        self.mode = MODES[adapter.mode]
        self.pane = BottomPane(self)
        from .memory import MemoryMenu

        self.memory = MemoryMenu(self)
        self.mcp = MCPMenu(self)
        self._stale = set()
        self.queued = {}
        self.dispatch = adapter.dispatch
        self.workspace = self.clean(str(Path.cwd()))
        self.compact_title = Text("›_  Agent Harness   ", style="bold #edaa80")
        self.compact_title.append(self.workspace, style="not bold #969794")
        self.usage = "未知"
        self.calls = {}
        self.group = None
        self.pending = None
        self.stream = None
        self.draft_widget = None
        self.fragments = []
        self.seen = set()
        self.turn = 0
        self.exiting = False
        self.outcome = "Ready"

    def header_text(self):
        header = Text("▐▌  ▐▌   Agent Harness\n▐████▌   ", style="bold #edaa80")
        header.append(self.model, style="not bold #bbbcb9")
        header.append("\n▐▌  ▐▌   ")
        header.append(self.workspace, style="not bold #939493")
        return header

    async def welcome(self):
        await self.transcript.mount(
            Static(self.header_text(), id="header"),
            Static("输入 /help 查看命令和快捷键", id="tip", markup=False),
        )
        if not self.pane.search.is_mounted:
            self.set_interval(1, self.tick)
            await self.query_one("#controls").mount(
                self.pane.search, before="#composer"
            )
        history, limited = self.adapter.recent()
        with self.batch_update():
            if limited:
                await self.note("仅展示当前分支最近 60 条消息。")
            for msg in history:
                await self.committed(msg, None)
            if self.adapter.session and self.adapter.session.manager.history_length:
                await self.note("已恢复当前分支。修改文件前请重新读取工作区。")
            await self.interrupted()
        await self.refresh_context()

    def tick(self):
        if self.pending is None:
            if not self.busy and self.mcp.manager:
                stale = self.mcp.manager.stale_servers()
                for server in sorted(stale - self._stale):
                    self.call_later(
                        self.note,
                        f"MCP · {server} 目录已过期，可用 /mcp refresh {server} 刷新。",
                    )
                self._stale = stale
            for call in self.calls.values():
                if call.row and call.started is not None:
                    call.row.show_status(
                        "running", None, f"处理中  {monotonic() - call.started:.0f}s"
                    )

    async def note(self, text, *, error=False):
        await self.transcript.mount(
            Static(
                Text(self.clean(text), style="#ef8e88" if error else "#a7afaf"),
                classes="note",
            )
        )

    def controls_changed(self):
        if self.exiting or not self.is_mounted or self.adapter.closed:
            return
        if self.pane.kind == "commands":
            self.pane.refresh()
        self.status()

    def running_hint(self):
        parts = []
        if self.adapter.can_accept_input:
            counts = self.adapter.agent.status
            if counts.steering_count or counts.follow_up_count:
                parts.append(
                    f"追加 {counts.steering_count} · 后续 {counts.follow_up_count}"
                )
            else:
                parts.append("F6 追加  F7 后续")
        if self.adapter.can_cancel:
            parts.append("Esc 取消")
        return "  ".join(parts)

    def status(self, state=None):
        if state:
            self.state = state
        if not self.query("#status"):
            return
        label = {
            "Running": f"运行中 · 第 {self.turn} 轮" if self.turn else "运行中",
            "Waiting approval": "等待审批",
            "Cancelled": "已取消",
            "Failed": "运行失败",
            "Compacting": "压缩中",
            "Stopping": "正在取消",
        }.get(self.state)
        if self.state == "Running" and not self.adapter.task:
            label = "处理中"
        elif (
            self.state == "Running"
            and self.adapter.run_id
            and not self.adapter.agent.is_running
        ):
            label = "收尾中"
        left = Text()
        if label:
            color = {"Failed": "#ef8e88", "Running": "#81bbdf"}.get(
                self.state, "#e4bc72"
            )
            left.append(f"● {label}  ·  ", style=color)
        left.append(self.model)
        if not label or self.size.width >= 100:
            left.append("  ·  " + self.mode)
        hint = "/ 命令"
        if self.pending:
            hint = (
                "↑↓ 选择  Enter 确认  End 详情  Esc 取消"
                if self.approval.resolve and self.adapter.pending(self.pending)
                else "等待处理"
            )
        elif self.pane.selecting:
            page = (
                f"PgUp/PgDn {self.pane.page + 1}/{self.pane.pages}"
                if self.pane.pages > 1
                else "↑↓ 选择"
            )
            hint = page + "  Enter 确认  Esc 返回"
        elif self.pane.kind == "path":
            hint = "Tab 插入路径  Esc 关闭"
        elif self.menu.display:
            hint = (
                f"{len(self.pane.shown)} 项  ↑↓ 选择  Tab 补全  Enter 确认"
                if self.size.width >= 96
                else f"{len(self.pane.shown)} 项  ↑↓ 选择  Enter 确认  Esc 关闭"
            )
        elif self.busy:
            hint = self.running_hint()
        for name, value in (
            ("state", left),
            ("hint", hint),
            (
                "usage",
                f"上下文 {self.usage}"
                if self.size.width >= 90
                else self.usage.split(" · ")[0],
            ),
        ):
            widget = self.query_one("#" + name, Static)
            if widget.content != value:
                widget.update(value)

    def action_cancel(self):
        if self.menu.display and not self.pending:
            self.pane.close()
        elif self.busy:
            self.stopping = True
            if self.adapter.cancel():
                self.approval.resolve = None
                self.status("Stopping")
        else:
            self.editor.focus()

    async def action_quit(self):
        self.exiting = True
        await self.adapter.close()
        await self.finish_stream()
        self.exit()

    async def on_unmount(self):
        await self.adapter.close()
        await self.finish_stream()

    def available(self, *, busy=None):
        if busy is None:
            busy = self.busy
        for cmd in self.dispatch.commands.values():
            if cmd.name in ("/approve", "/deny"):
                continue
            if cmd.name == "/follow" and not self.adapter.can_accept_input:
                continue
            if cmd.name == "/cancel" and not self.adapter.can_cancel:
                continue
            if cmd.name == "/model" and not self.dispatch.models:
                continue
            if cmd.name == "/skill:" and not self.adapter.agent.skill_options():
                continue
            if not self.dispatch.unavailable(cmd.name, busy=busy):
                yield cmd

    def action_manage_mcp(self):
        if not self.busy and not self.pending and not self.exiting:
            self.mcp.servers()

    def action_find_history(self):
        if not self.pending and not self.pane.selecting:
            self.pane.open("history")

    def action_compose_message(self):
        if self.pane.selecting:
            self.pane.close()
        else:
            super().action_compose_message()

    def fill(self, value):
        self.editor.load_text(value)
        self.editor.move_cursor(self.editor.document.end)
        self.editor.focus(scroll_visible=False)

    def refresh_menu(self):
        self.pane.refresh()

    def on_input_changed(self, event: Input.Changed):
        if self.pane.selecting and event.input is self.pane.search:
            self.pane.filter()

    def menu_key(self, key):
        if key == "tab" and self.menu.display:
            self.pane.choose(complete=True)
        elif key == "shift+tab" and self.menu.display:
            self.menu.action_cursor_up()
        elif key in ("f6", "f7") and self.busy:
            self.enqueue(self.editor.text.strip(), key == "f7")
        else:
            return False
        return True

    def remember(self, text):
        if text.startswith("/") and not text.startswith("/skill:"):
            return False
        return self.clean(text) == text and not re.search(
            r"(?i)password|passwd|secret|api[_-]?key|authorization|bearer\s|token\s*[:=]|private key|密码|密钥",
            text,
        )

    def enqueue(self, text, follow):
        if not text or text.startswith("/") or self.pending or self.adapter.maintenance:
            self.query_one("#hint").update("仅可追加普通文本，草稿已保留")
            return
        if not self.adapter.can_accept_input:
            self.query_one("#hint").update("当前不接收输入，草稿已保留")
            return
        try:
            mid = self.dispatch.enqueue(text, follow=follow)
        except (RuntimeError, ValueError):
            self.query_one("#hint").update("已停止接收，草稿已保留")
            return
        label = "Follow-up" if follow else "Steering"
        self.queued[mid] = label
        if self.remember(text):
            self.history.append(text)
            del self.history[:-100]
        self.position = len(self.history)
        self.draft = ""
        self.editor.clear()
        self.pane.close()
        self.status()

    def submit(self, command=None):
        if self.exiting or self.pending:
            return
        if command is not None or self.pane.selecting or self.pane.kind == "path":
            self.pane.choose(command)
            return
        text = self.editor.text.strip()
        if self.menu.display and self.menu.highlighted is not None:
            self.pane.choose()
            return
        self.route(text)

    def route(self, text):
        if not text or self.pending or self.exiting:
            return
        if text.startswith("/"):
            name, arg, _ = parse_command(text)
            error = self.dispatch.unavailable(name, busy=self.busy)
            if name in ("/approve", "/deny"):
                error = "请使用当前审批区。"
            if error:
                self.pane.close()
                self.call_later(self.note, error, error=True)
                return
            if name == "/memory" and not arg:
                self.pane.close()
                if self.editor.text.strip() == "/memory":
                    self.editor.clear()
                self.memory.open()
                return
            if not arg and name in TITLES:
                self.pane.open(name)
                return
            if name in ("/resume", "/tree"):
                manager = self.adapter.session.manager
                current = manager.id if name == "/resume" else manager.head or "root"
                if arg == current and (
                    name == "/resume"
                    or not manager.head
                    or manager.entry_index(manager.head).safe
                ):
                    # A no-op must not append a Head record or discard scrollback.
                    self.editor.clear()
                    self.pane.close()
                    return
            if name == "/follow":
                self.enqueue(arg, True)
                return
            if self.busy:
                if name == "/cancel" and not arg:
                    self.editor.clear()
                    self.pane.close()
                    self.action_cancel()
                elif name == "/exit" and not arg:
                    self.call_later(self.action_quit)
                elif (name == "/mcp" and " " not in arg) or (
                    name in ("/status", "/help", "/extensions") and not arg
                ):
                    self.editor.clear()
                    self.pane.close()
                    self.call_later(self.command, text)
                else:
                    self.query_one("#hint").update("运行中，草稿已保留")
                return
        if self.busy:
            self.query_one("#hint").update("草稿已保留  " + self.running_hint())
            return
        self.pane.close()
        super().submit(text)

    async def reload_history(self):
        self.mcp.clear()
        self.history.clear()
        self.position = 0
        self.draft = ""
        self.queued.clear()
        self.group = None
        self.calls.clear()
        self.usage = "未知"
        with self.batch_update():
            await self.transcript.remove_children()
            await self.welcome()
            self.feed.anchor()

    async def command(self, text):
        name, arg, _ = parse_command(text)
        if name == "/exit" and not arg:
            await self.action_quit()
            return
        if name == "/help" and not arg:
            await self.note(
                "Ctrl+G MCP · Enter 发送 · Tab 补全 · F2 换行 · F3/F4 历史 · Ctrl+R 搜索 · F5 返回\nF6 追加指导 · F7 后续任务 · Esc 取消 · Ctrl+Q 退出\n"
                + "\n".join(
                    f"{c.name} {c.arguments}  {c.description}"
                    for c in self.available(busy=self.adapter.task is not None)
                )
            )
            return
        if name == "/mcp" or name in mcp.LISTS:
            await self.mcp.command(name, arg)
            return
        if name in ("/compact", "/context"):
            if self.stopping:
                self.outcome = "Cancelled"
                return
            if name == "/compact":
                self.status("Compacting")
                data = await self.adapter.maintain(
                    name, arg, controls_changed=self.controls_changed
                )
                await self.note(f"压缩完成  {data.before} → {data.after}（估算）")
                await self.refresh_context(reset=True)
                return
            u = await self.adapter.maintain(
                name, arg, controls_changed=self.controls_changed
            )
            self.update_usage(u)
            agent = self.adapter.agent
            auto = "开启" if agent.auto_compaction else "关闭"
            info = [
                ("工作窗口", u.window),
                ("可用输入", u.hard),
                ("输入估算", u.total),
                ("预留", u.reserve),
                ("剩余", u.remaining),
                ("自动压缩阈值", u.threshold),
                ("模型输入上限", u.input_limit),
                ("模型输出上限", u.output_limit),
            ]
            last = agent.last_compaction
            await self.note(
                f"上下文 · Token 估算 · {u.model_id or self.model} · {u.protocol or '未知协议'}\n"
                + "\n".join(
                    "  ·  ".join(
                        f"{k} {v if v is not None else '未知'}" for k, v in row
                    )
                    for row in (info[:3], info[3:6], info[6:])
                )
                + f"\n系统 {u.systems - u.skills}  ·  技能 {u.skills}  ·  历史 {u.messages - u.tool_results - u.memory}  ·  记忆 {u.memory}"
                + f"\n工具定义 {u.tools}  ·  工具结果 {u.tool_results}  ·  推理回放 {u.reasoning}  ·  包装 {u.overhead + 3}"
                + f"\n未计入的加密或签名项 {u.opaque_items}  ·  自动压缩{auto}  ·  最近压缩 {last.reason if last else '无'}"
                + f"\n上次 Run 实际用量合计（输入/输出） {usage(agent.status.last_usage)}"
            )
            return
        if name == "/cancel":
            await self.note("当前没有运行中的任务。")
            return
        preview = None
        if name in ("/tree", "/fork") and arg and arg != "root":
            manager = self.adapter.session.manager
            node = manager.entry_index(arg)
            if node.type == "message" and node.label == "user":
                preview = task_preview(manager.get_entry(arg).message)
        result = self.dispatch.execute(name, arg, busy=bool(self.adapter.task))
        self.mode = MODES[self.adapter.mode]
        self.model = self.clean(self.adapter.model)
        if name == "/model" and self.query("#tip"):
            self.query_one("#header", Static).update(self.header_text())
        if name in ("/model", "/permission", "/recover"):
            await self.refresh_context(reset=True)
        if name in ("/tree", "/fork", "/new", "/resume", "/reset"):
            await self.reload_history()
            if preview and not self.editor.text:
                self.fill(self.clean(preview))
            await self.note(f"{name} 已完成 · 请重新检查工作区文件。")
        elif result:
            await self.note(result)

    async def refresh_context(self, *, reset=False):
        if reset:
            self.usage = "未知"
        try:
            current = await self.adapter.agent.preview_context_usage()
        except Exception:
            # A passive estimate must not fail a completed task or expose history.
            self.usage = "未知"
            return
        if current is not None:
            self.update_usage(current)

    def update_usage(self, u):
        def short(n):
            return str(n) if n < 1000 else f"{n / 1000:.1f}".removesuffix(".0") + "K"

        self.usage = f"约 {short(u.total)} / " + (
            short(u.hard) if u.hard is not None else "未知"
        )
        if u.hard:
            ratio = u.total / u.hard
            self.usage += " · " + ("<0.1%" if 0 < ratio < 0.001 else f"{ratio:.1%}")
        self.status()

    @work
    async def run_task(self, text):
        self.outcome = "Ready"
        self.turn = 0
        try:
            if text.startswith("/") and not text.startswith("/skill:"):
                await self.command(text)
            elif self.adapter.agent.requires_recovery:
                await self.note("请先 /recover。按 F3 取回本次输入。", error=True)
            elif self.stopping:
                self.outcome = "Cancelled"
            else:
                self.seen.clear()
                options = {}
                if text.startswith("/skill:"):
                    name, text, prefix = parse_command(text)
                    if not text or not name[7:]:
                        await self.note("请使用 /skill:名称 任务", error=True)
                        return
                    options = dict(skill=name[7:], skill_prefix=prefix)
                if await self.adapter.submit(
                    text,
                    self.handle_event,
                    controls_changed=self.controls_changed,
                    **options,
                ):
                    await self.note(
                        "部分界面更新失败。请核对已提交的会话记录。", error=True
                    )
                await self.refresh_context()
        except asyncio.CancelledError:
            self.outcome = "Cancelled"
            if not self.exiting:
                await self.note("操作已取消。")
        except Exception as exc:
            if not self.exiting:
                self.outcome = "Failed"
                await self.note(
                    ("压缩失败" if self.state == "Compacting" else "操作失败")
                    + (
                        " · " + str(exc)
                        if isinstance(
                            exc,
                            (
                                ValueError,
                                mcp.MCPError,
                                AgentError,
                                ExtensionError,
                                SkillError,
                                ModelCompatibilityError,
                            ),
                        )
                        else "。请检查配置、会话和 /recover。"
                    ),
                    error=True,
                )
        finally:
            await self.finish_stream()
            if not self.exiting and self.is_mounted:
                await self.dismiss_request()
                self.busy = False
                if self.pane.kind == "commands":
                    self.pane.refresh()
                self.status(self.outcome)

    async def delta(self, text):
        if not self.stream:
            self.draft_widget = Markdown(open_links=False)
            await self.transcript.mount(self.draft_widget)
            self.stream = Markdown.get_stream(self.draft_widget)
            self.filter = self.adapter.stream_filter()
        if part := self.filter.feed(text):
            self.fragments.append(part)
            await self.stream.write(part)

    async def finish_stream(self, committed=None):
        if not self.stream:
            if committed:
                await self.transcript.mount(Markdown(committed, open_links=False))
            return
        stream, self.stream = self.stream, None
        widget, self.draft_widget = self.draft_widget, None
        parts, self.fragments = self.fragments, []
        self.filter = None
        await stream.stop()
        if not self.exiting and widget.is_mounted:
            if not committed:
                await widget.remove()
            elif committed != "".join(parts):
                await widget.update(committed)

    async def committed(self, msg, when):
        if when is not None:
            mid = (msg.message if isinstance(msg, AgentToolResultMessage) else msg).id
            if mid in self.seen:
                return
        if isinstance(msg, UserMessage):
            self.group = None
            label = self.queued.pop(msg.id, None)
            if label:
                self.status()
            prefix = f"{label} 已提交 · {msg.id[:8]}  " if label else ""
            await self.show_user(prefix + self.clean(task_preview(msg)))
        elif isinstance(msg, AssistantMessage):
            self.group = None
            body = "".join(b.text for b in msg.content if isinstance(b, TextBlock))
            await self.finish_stream(self.clean(body))
            for block in msg.content:
                if isinstance(block, ToolCallBlock):
                    self.calls[block.id] = Call.from_block(block, msg.id, self.clean)
        elif isinstance(msg, (AgentToolResultMessage, ToolResultMessage)):
            result = msg.message if isinstance(msg, AgentToolResultMessage) else msg
            details = getattr(msg, "details", None) or {}
            call = self.calls.pop(result.tool_call_id, None)
            if not call:
                call = Call(self.clean(result.tool_name), "", "", None)
            with self.batch_update():
                if call.row is None:
                    call.row = await self.tool_row(call, group=False)
                elapsed = (
                    when - call.started
                    if when is not None and call.started is not None
                    else None
                )
                call.finish(result, details, elapsed, self.clean)
                # Only contiguous successes from one assistant batch may coalesce.
                if call.name == "read" and call.group and not result.is_error:
                    previous = self.group
                    if (
                        previous
                        and previous.tool.group == call.group
                        and call.row.collapsed
                    ):
                        previous.count += 1
                        previous.replace_lines(previous.lines + call.row.lines)
                        previous.show_status("done", None, "读取完成")
                        await call.row.remove()
                    else:
                        self.group = call.row
                else:
                    self.group = None

        if when is not None:
            self.seen.add(mid)

    async def interrupted(self):
        batch = self.adapter.agent.interrupted_batch
        for cid, call in self.calls.items():
            unknown = bool(batch and batch.uncertain_call_id == cid)
            if call.row is None:
                call.row = await self.tool_row(call, group=False)
            call.row.show_status(
                "error" if unknown else "cancelled",
                None,
                "执行状态未知" if unknown else "未执行",
            )
        self.calls.clear()
        if batch:
            await self.note("工具批次中断，请检查 /recover。不会自动重试。", error=True)

    async def ask(self, request):
        if self.exiting or not self.adapter.pending(request):
            return
        summary, detail = proposal(request, self.clean)
        with self.batch_update():
            # Never re-bind a previous button to a new approval. Late events
            # can only reach the detached controls with their cleared callback.
            await self.approval.remove()
            self.approval = Approval(summary)
            await self.query_one("#controls").mount(self.approval, before="#menu")
            await self.transcript.mount(Static(detail, id="proposal"))
            if self.exiting or self.stopping or not self.adapter.pending(request):
                await self.query("#proposal").remove()
                return
            self.pane.close()
            self.pending = request
            self.show_choices(lambda allow: self.adapter.decide(request, allow))

    async def dismiss_request(self):
        if self.pending:
            self.pending = None
            with self.batch_update():
                self.hide_choices()
                await self.query("#proposal").remove()
                self.status("Running")

    async def handle_event(self, event, when):
        if self.exiting:
            return
        if isinstance(event, ev.TurnStart):
            self.turn = event.turn_index
            self.status("Running")
        elif isinstance(event, ev.SubagentEvent) and event.kind != "progress":
            await self.note(event.describe())
        elif isinstance(event, Deltas):
            await self.delta("".join(event.parts))
        elif isinstance(event, ev.MessageCommitted):
            await self.committed(event.message, when)
        elif isinstance(event, ev.ToolCallStart):
            call = self.calls[event.tool_call_id]
            call.started = when
            call.filter = self.adapter.stream_filter()
            call.row = await self.tool_row(call, group=False)
            call.row.replace_lines([call.describe()])
            call.row.show_status("running", None, "处理中")
        elif isinstance(event, Output):
            if call := self.calls.get(event.call_id):
                call.update(event.tail)
        elif isinstance(event, ev.ToolCallEnd):
            if event.message is not None and event.tool_call_id in self.calls:
                await self.committed(event.message, when)
            elif event.message is None and (
                call := self.calls.pop(event.tool_call_id, None)
            ):
                unknown = event.status == "execution_unknown"
                call.row.show_status(
                    "error" if unknown else "cancelled",
                    None,
                    "执行状态未知" if unknown else "未执行",
                )
        elif isinstance(event, ev.PermissionRequested):
            call = self.calls[event.request.call_id]
            call.row.show_status("waiting", None, "等待审批")
            await self.ask(event.request)
        elif isinstance(event, ev.PermissionResolved):
            if call := self.calls.get(event.request.call_id):
                # Measure actual processing time separately from the human wait.
                call.started = when
                if event.status == "approved":
                    call.row.show_status("running", None, "已允许，处理中")
            if self.pending == event.request:
                await self.dismiss_request()
            if event.status == "expired":
                await self.note("审批已超时，未授权。")
        elif isinstance(event, ev.ContextUsageUpdated):
            self.update_usage(event.usage)
        elif isinstance(event, ev.CompactionStart):
            await self.finish_stream()
            self.status("Compacting")
        elif isinstance(event, ev.CompactionEnd):
            await self.note(
                event.diagnostic
                or f"已压缩上下文  {event.before} → {event.after}（估算）"
            )
            self.status("Running")
        elif isinstance(event, ev.TurnEnd):
            await self.finish_stream()
        elif isinstance(event, ev.RunEnd):
            for msg in event.result.new_messages:
                await self.committed(msg, when)
            self.seen.clear()
            await self.finish_stream()
            await self.interrupted()
            result = event.result
            if result.tree:
                await self.note(result.tree.describe())
            for item in (*result.pending_steering, *result.pending_follow_up):
                label = self.queued.pop(item.id, "输入")
                await self.note(f"{label} 未处理 · {item.id[:8]}  {task_preview(item)}")
            self.queued.clear()
            if result.stop_reason != "completed":
                cancelled = result.stop_reason == "cancelled"
                self.outcome = "Cancelled" if cancelled else "Failed"
                message = "已取消" if cancelled else f"运行结束 · {result.stop_reason}"
                if result.error_message:
                    message += "  " + result.error_message
                await self.note(message, error=not cancelled)
