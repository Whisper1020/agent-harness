"""Run with python -m examples.tui_preview.app from the repository root."""

import asyncio
from time import monotonic

from rich.text import Text
from textual import work
from textual.widgets import Markdown, Static

from src.agent_harness.tui.view import TerminalView
from src.agent_harness.tui.view import ToolRow as ToolRow

from . import mock_runtime as mock

WORKSPACE = "~/agent-harness"


class Preview(TerminalView):
    commands = mock.COMMANDS
    compact_title = f"[bold #edaa80]›_[/]  [bold]Agent Harness[/]   [#969794]{WORKSPACE}  ·  本地模拟[/]"

    def __init__(self, delay=0.045):
        super().__init__()
        self.delay = delay
        self.model = "gpt-6.2-sol"
        self.usage = 18
        self.records = []
        self.previous = None

    async def welcome(self):
        await self.transcript.mount(
            Static(
                "[#edaa80]▐▌  ▐▌[/]   [bold #f2eee9]Agent Harness[/]  [#939493]v0.1.0[/]\n"
                f"[#edaa80]▐████▌[/]   [#bbbcb9]{self.model}  ·  {'OpenAI' if self.model != 'local-mock' else 'Local'}  ·  离线预览[/]\n"
                f"[#edaa80]▐▌  ▐▌[/]   [#939493]{WORKSPACE}[/]",
                id="header",
            ),
            Static(
                "[#a1a29f]输入[/] [#edaa80]/help[/] [#a1a29f]查看命令和示例任务[/]",
                id="tip",
            ),
        )

    def status(self, state=None):
        if state:
            self.state = state
        label = {
            "Running": "[#81bbdf]● 运行中[/]  ·  ",
            "Waiting approval": "[#e4bc72]● 等待审批[/]  ·  ",
            "Cancelled": "[#e4bc72]已取消[/]  ·  ",
        }.get(self.state, "")
        hint = "/ 命令"
        if self.state == "Waiting approval":
            hint = "↑↓ 选择  Enter 确认  Esc 拒绝"
        elif self.menu.display:
            hint = "↑↓ 选择  Enter 确认  Esc 关闭"
        elif self.busy:
            hint = "Esc 取消"
        for name, value in (
            (
                "state",
                f"{label}{self.model}"
                if self.approval.display
                else f"{label}{self.model}  ·  询问",
            ),
            ("hint", hint),
            ("usage", f"上下文 {self.usage}%"),
        ):
            widget = self.query_one("#" + name, Static)
            if widget.content != value:
                widget.update(value)

    async def add(self, kind, value):
        with self.batch_update():
            await self.append_record(kind, value)

    async def append_record(self, kind, value):
        if kind == "user":
            await self.show_user(value)
        elif kind == "tool":
            tool, state, elapsed, summary, detail = value
            row = await self.tool_row(tool)
            row.write(detail)
            row.show_status(state, elapsed, summary)
        else:
            await self.transcript.mount(Markdown(value, open_links=False))
        self.records.append((kind, value))

    async def stream(self, body):
        md = Markdown(open_links=False)
        await self.transcript.mount(md)
        stream = Markdown.get_stream(md)
        size = 4 if self.delay else 128
        sent = 0
        try:
            for i in range(0, len(body), size):
                if self.stopping:
                    break
                await stream.write(body[i : i + size])
                sent = i + size
                await asyncio.sleep(self.delay * 0.65)
        finally:
            await stream.stop()
        self.records.append(("markdown", body[:sent]))

    async def request_change(self, text, tool):
        diff = (
            tool.detail
            if tool.name == "edit"
            else f"@@ {tool.target} @@\n+{tool.detail}"
        )
        request = Text(f"是否允许修改 {tool.target}？", style="bold #edaa80")
        request.append(
            "\n"
            + ("增加空输入检查" if tool.name == "edit" else "写入审查记录")
            + "  ·  仅模拟",
            style="not bold #bcbdbb",
        )
        for line in diff.splitlines():
            request.append(
                "\n" + line,
                style="not bold #89d6a7"
                if line.startswith("+")
                else "not bold #a9b6c8",
            )
        proposal = Static(request, id="proposal")
        with self.batch_update():
            await self.append_record("user", text)
            await self.transcript.mount(proposal)
            if self.stopping:
                await proposal.remove()
                return
            decision = asyncio.get_running_loop().create_future()
            self.show_choices(
                lambda allow: not decision.done() and decision.set_result(allow)
            )
        allowed = None
        try:
            allowed = await decision
        finally:
            with self.batch_update():
                self.hide_choices()
                await proposal.remove()
                if allowed is not None:
                    await self.finish_change(tool, diff, allowed)

    async def finish_change(self, tool, diff, allowed):
        if allowed:
            await self.tool(tool)
        else:
            await self.append_record(
                "tool", (tool, "denied", 0, "权限拒绝", f"未执行，原提案\n{diff}")
            )
        await self.append_record(
            "markdown", "模拟修改已完成。" if allowed else "没有执行修改。"
        )

    async def tool(self, tool):
        row = await self.tool_row(tool)
        started = monotonic()
        state, summary, detail = tool.state, tool.summary, tool.detail
        output = []
        if state not in ("denied", "blocked"):
            chunks = detail.splitlines() if tool.name == "shell" else [detail]
            for line in chunks:
                if tool.name not in ("edit", "write"):
                    await asyncio.sleep(self.delay * (2 if len(chunks) > 1 else 8))
                if self.stopping:
                    state, summary = "cancelled", "已取消"
                    break
                output.append(line)
                row.write(line)
        else:
            row.write(detail)
            output.append(detail)
        elapsed = monotonic() - started
        row.show_status(state, elapsed, summary)
        self.records.append(
            ("tool", (tool, state, elapsed, summary, "\n".join(output)))
        )
        self.usage = min(99, self.usage + 1)
        self.status()

    async def command(self, text):
        if text == "/new":
            self.previous = self.records, self.usage
            self.records = []
            self.usage = 0
            await self.transcript.remove_children()
            await self.welcome()
            return
        if text == "/resume" and self.previous is not None:
            old, self.previous = self.previous, (self.records, self.usage)
            self.records = []
            items, self.usage = old
            await self.transcript.remove_children()
            await self.welcome()
            for kind, value in items:
                await self.add(kind, value)
            return
        if text == "/model":
            self.model = "local-mock" if self.model == "gpt-6.2-sol" else "gpt-6.2-sol"
        if text == "/compact":
            self.usage //= 2
        responses = {
            "/context": f"上下文占用 **{self.usage}%** · 模拟窗口 128k",
            "/model": f"模拟模型已切换为 **{self.model}**",
            "/compact": f"已模拟压缩，上下文占用 **{self.usage}%**。原始记录保留。",
            "/resume": "暂无可恢复的会话。先试试 `/new`。",
            "/tree": "当前路径　root → "
            + " → ".join("you" if k == "user" else k for k, _ in self.records[-10:]),
            "/extensions": "已启用模拟扩展　**review-notes**",
            "/skills": "可用技能　**project-review** · **text-report**",
            "/help": mock.HELP,
        }
        await self.add(
            "markdown", responses.get(text, "未知命令。输入 `/help` 查看帮助。")
        )

    @work
    async def run_task(self, text):
        try:
            if text.startswith("/") and "\n" not in text:
                await self.command(text)
                return
            scene = mock.scenario(text)
            if scene != "edit":
                await self.add("user", text)
            if scene == "edit":
                tool = (
                    mock.WRITE
                    if "写入" in text or "write" in text.lower()
                    else mock.EDIT
                )
                await self.request_change(text, tool)
            elif scene == "review":
                for tool in mock.REVIEW:
                    await self.tool(tool)
                    if self.stopping:
                        return
                await self.stream(mock.REPORT)
            elif scene in ("fail", "block"):
                await self.tool(mock.FAIL if scene == "fail" else mock.BLOCK)
            elif scene == "history":
                for n in range(1, 26):
                    if self.stopping:
                        return
                    await self.add("user", f"第 {n} 轮 · 检查 sample_{n:02d}")
                    await self.add(
                        "markdown", f"样本 **{n}** 的输入与预期一致，未发现异常。"
                    )
                code = "\n".join(f"sample_{i:02d} = {i} * 2" for i in range(60))
                await self.add("markdown", f"```python\n{code}\n```")
                await self.tool(mock.SHELL)
            else:
                body = (
                    mock.ANSWER
                    if scene == "chat"
                    else "\n\n".join(
                        f"**步骤 {i}**　正在检查输入边界与历史一致性。"
                        for i in range(1, 101)
                    )
                )
                await self.stream(body)
            self.usage = min(99, self.usage + 3)
        finally:
            self.busy = False
            self.status("Cancelled" if self.stopping else "Ready")


if __name__ == "__main__":
    Preview().run()
