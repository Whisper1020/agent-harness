"""Export offline previews from the running Textual app."""

import asyncio
import re
from pathlib import Path

from .app import Preview, ToolRow


async def main():
    output = Path(__file__).parent / "screenshots"
    output.mkdir(exist_ok=True)
    app = Preview(delay=0.01)
    async with app.run_test(size=(120, 36)) as pilot:

        async def capture(name):
            await pilot.pause(0.15)
            svg = app.export_screenshot(title="Agent Harness   /   Offline preview")
            # Keep the original rendered cells but omit Rich's remote web fonts.
            svg = re.sub(r"@font-face\s*\{[^}]+\}", "", svg)
            (output / f"{name}.svg").write_text(svg, encoding="utf8")

        async def send(text):
            app.editor.load_text(text)
            await pilot.pause()
            await pilot.press("enter")
            await app.workers.wait_for_complete()

        await capture("start")
        await send("如何验证一次工具调用？")
        await capture("chat")
        await send("/new")
        await send("请审查项目，检查平均值计算的边界条件。")
        await pilot.pause()
        await capture("conversation")
        list(app.query(ToolRow))[-1].collapsed = False
        await capture("review")
        await pilot.press("slash")
        await capture("commands")
        await pilot.press("escape")
        app.editor.load_text("修改文件，处理空列表。")
        await pilot.press("enter")
        await capture("approval")
        await pilot.resize_terminal(80, 24)
        await capture("approval-compact")
        await pilot.press("escape")
        await app.workers.wait_for_complete()
        await capture("compact")


if __name__ == "__main__":
    asyncio.run(main())
