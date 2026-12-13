"""Offline tests. Run separately with the preview virtual environment."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from textual.events import Paste
from textual.widgets import Markdown

from .app import Preview, ToolRow


class PilotTests(IsolatedAsyncioTestCase):
    async def start(self, delay=0):
        self.app = Preview(delay)
        self.pilot = await self.enterAsyncContext(self.app.run_test(size=(80, 24)))
        await self.pilot.pause()
        return self.app, self.pilot

    async def finish(self):
        await asyncio.wait_for(self.app.workers.wait_for_complete(), 10)
        await self.pilot.pause()

    async def send(self, text):
        self.app.editor.load_text(text)
        await self.pilot.pause()
        await self.pilot.press("enter")
        await self.finish()

    async def test_start_and_composer_height(self):
        a, p = await self.start()
        self.assertEqual(a.query_one("#header").region.y, 1)
        self.assertTrue(a.query("#tip"))
        self.assertEqual(a.editor.region.height, 1)
        await p.press("x", "f2", "y")
        await p.pause(0.15)
        self.assertEqual(a.editor.region.height, 2)
        a.editor.load_text("x" * 800)
        await p.pause(0.15)
        self.assertEqual(a.editor.region.height, 6)
        await self.send("review")
        self.assertEqual(a.editor.region.height, 1)
        self.assertFalse(a.query("#tip"))
        self.assertEqual(a.query_one("#header").region.height, 1)

    async def test_flow_and_reset(self):
        a, p = await self.start()
        await p.resize_terminal(120, 36)
        await p.pause(0.15)
        bar = a.query_one("#status")
        start = bar.region.bottom
        self.assertLess(start, 15)
        await self.send("review")
        self.assertGreater(bar.region.bottom, start)
        self.assertLess(bar.region.bottom, 36)
        await self.send("review")
        self.assertEqual(bar.region.bottom, 36)
        await p.press("slash")
        self.assertEqual(bar.region.bottom, 36)
        self.assertGreater(a.feed.max_scroll_y, 0)
        await self.send("/new")
        await p.pause(0.15)
        self.assertEqual(bar.region.bottom, start)
        self.assertEqual(a.feed.scroll_y, 0)

    async def test_layout_and_markdown(self):
        a, p = await self.start()
        await p.press("h", "i", "enter")
        await self.finish()
        self.assertEqual(a.editor.text, "")
        self.assertEqual(a.records[0], ("user", "hi"))
        self.assertTrue(a.query("MarkdownTable"))
        self.assertTrue(a.query("MarkdownFence"))
        self.assertEqual(a.state, "Ready")
        for w, h in ((120, 36), (160, 48), (80, 24)):
            await p.resize_terminal(w, h)
            await p.pause()
            self.assertEqual(a.feed.region.y, 0)
            self.assertEqual(a.feed.region.bottom, a.query_one("#composer").region.y)
            self.assertEqual(
                a.query_one("#status").region.bottom,
                min(h, a.transcript.size.height + 4),
            )
            self.assertEqual(a.editor.region.height, 1)
            self.assertEqual(str(a.query_one("#hint").content), "/ 命令")
            self.assertGreater(a.query_one("#state").region.width, 32)

    async def test_paste_edit_and_history(self):
        a, p = await self.start()
        await p.press("a", "f2", "b", "shift+left", "backspace")
        self.assertEqual(a.editor.text, "a\n")
        text = "进度 test\n" * 150
        a.post_message(Paste(text))
        await p.pause()
        self.assertFalse(a.busy or a.records)
        self.assertEqual(a.editor.text, "a\n" + text)
        await p.press("enter")
        await self.finish()
        await p.press("z", "f3")
        self.assertTrue(a.editor.text.startswith("a\n进度"))
        await p.press("f4")
        self.assertEqual(a.editor.text, "z")

    async def test_menu_and_commands(self):
        a, p = await self.start()
        await p.press("slash", "c")
        self.assertEqual(a.menu.option_count, 2)
        await p.press("down", "up", "down", "enter")
        await self.finish()
        self.assertEqual(a.usage, 9)
        await p.press("slash", "m", "escape")
        self.assertFalse(a.menu.display)
        self.assertEqual(a.editor.text, "/m")
        await self.send("/model")
        self.assertEqual(a.model, "local-mock")
        for cmd in ("/context", "/tree", "/skills", "/extensions", "/help"):
            await self.send(cmd)
        records = a.records.copy()
        await self.send("/new")
        self.assertFalse(a.records)
        await self.send("/resume")
        self.assertEqual(a.records, records)

    async def test_review_frames_never_reverse(self):
        a, p = await self.start(0.012)
        await p.resize_terminal(120, 30)
        await p.pause(0.15)
        # Sample Textual composition, not just the final frame after each action.
        screen = a.screen
        refresh = screen._compositor_refresh
        frames = []

        def sample():
            refresh()
            frames.append((a.editor.region.y, a.feed.scroll_y))

        with patch.object(screen, "_compositor_refresh", sample):
            await self.send("review")
            await self.send("review")
        self.assertGreater(len(set(frames)), 5)
        for axis in zip(*frames):
            self.assertEqual(list(axis), sorted(axis))
        self.assertEqual(frames[-1][0], 27)
        self.assertGreater(frames[-1][1], 0)

    async def test_tools(self):
        a, p = await self.start()
        await self.send("review")
        rows = list(a.query(ToolRow))
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r.output is None and r.region.height == 1 for r in rows))
        self.assertEqual(rows[1].count, 3)
        self.assertEqual(len([v for k, v in a.records if k == "tool"]), 5)
        await p.click(rows[1].query_one("CollapsibleTitle"))
        await p.pause()
        self.assertIsNotNone(rows[1].output)
        for path in ("src/stats.py", "tests/test_stats.py", "pyproject.toml"):
            self.assertIn(path, "\n".join(rows[1].lines))
        rows[1].collapsed = True
        await p.pause()
        await p.click(rows[-1].query_one("CollapsibleTitle"))
        await p.pause()
        self.assertFalse(rows[-1].collapsed)
        self.assertGreater(len(rows[-1].output.lines), 10)
        self.assertLessEqual(rows[-1].output.size.height, 5)
        await p.press("f5")
        self.assertIs(a.focused, a.editor)
        for cmd, state in (("fail", "error"), ("hook", "blocked")):
            await self.send(cmd)
            self.assertEqual(a.records[-1][1][1], state)

    async def ask(self, text):
        a, p = self.app, self.pilot
        screen = a.screen
        a.editor.load_text(text)
        await p.pause()
        await p.press("enter")
        await p.pause()
        self.assertIs(a.screen, screen)
        self.assertEqual(a.state, "Waiting approval")
        self.assertTrue(a.approval.display)
        self.assertFalse(a.query_one("#composer").display)
        self.assertIs(a.focused, a.approval.deny)
        self.assertEqual(a.records[-1], ("user", text))
        self.assertEqual(a.feed.region.bottom, a.approval.region.y)

    async def test_approval(self):
        a, p = await self.start()
        for target, state in (
            ("#allow", "done"),
            ("#deny", "denied"),
            (None, "denied"),
        ):
            with patch.object(a, "tool", wraps=a.tool) as run:
                await self.ask("修改文件")
                for w, h in ((120, 36), (160, 48), (80, 24)):
                    await p.resize_terminal(w, h)
                    await p.pause()
                    self.assertLessEqual(a.query_one("#status").region.bottom, h)
                    self.assertEqual(a.approval.region.height, 3)
                    self.assertGreaterEqual(a.query_one("#proposal").region.y, 0)
                run.assert_not_called()
                if target:
                    self.assertTrue(await p.click(target, offset=(4, 0)))
                else:
                    await p.press("left", "escape")
                await self.finish()
                self.assertEqual(run.await_count, int(state == "done"))
            self.assertEqual(a.records[-2][1][1], state)
            self.assertIs(a.focused, a.editor)
            self.assertFalse(a.approval.display)
            self.assertFalse(a.query("#proposal"))
            row = list(a.query(ToolRow))[-1]
            self.assertTrue(row.collapsed)
            self.assertIn("if not values", "\n".join(row.lines))

    async def test_approval_keyboard_and_history(self):
        a, p = await self.start()
        await self.send("review")
        await self.ask("写入")
        self.assertIn("+Review complete.", str(a.query_one("#proposal").content))
        await p.press("pageup")
        self.assertLess(a.feed.scroll_y, a.feed.max_scroll_y)
        await p.press("pagedown", "tab", "right", "up")
        self.assertIs(a.focused, a.approval.allow)
        await p.press("enter")
        await self.finish()
        self.assertEqual(a.records[-2][1][1], "done")
        await self.ask("edit")
        await p.press("left", "f5", "enter")
        await self.finish()
        self.assertEqual(a.records[-2][1][1], "denied")
        await self.ask("write")
        await p.press("enter")
        await self.finish()
        self.assertEqual(a.records[-2][1][1], "denied")
        records = a.records.copy()
        await self.send("/new")
        await self.send("/resume")
        self.assertEqual(a.records, records)
        self.assertEqual(len(a.query(ToolRow)), 6)
        self.assertFalse(a.approval.display)

    async def test_approval_frames(self):
        a, p = await self.start(0.005)
        await self.send("review")
        bar = a.query_one("#status")
        screen = a.screen
        refresh = screen._compositor_refresh
        frames = []

        def position():
            return bar.region.bottom, a.feed.region.bottom, a.transcript.region.y

        def sample():
            refresh()
            current = position()
            if current != frames[-1]:
                frames.append(current)

        with patch.object(screen, "_compositor_refresh", sample):
            for text, keys in (("edit", ("left", "enter")), ("write", ("escape",))):
                frames.append(position())
                await self.ask(text)
                self.assertEqual(len(frames), 2, frames)
                self.assertLess(frames[-1][-1], frames[0][-1])
                self.assertEqual(a.feed.scroll_y, a.feed.max_scroll_y)
                self.assertEqual({f[:2] for f in frames}, {(24, 20)})
                frames[:] = frames[-1:]
                await p.press(*keys)
                await self.finish()
                self.assertEqual(len(frames), 2, frames)
                self.assertEqual({f[:2] for f in frames}, {(24, 20)})
                self.assertEqual(a.feed.scroll_y, a.feed.max_scroll_y)
                self.assertGreater(frames[-1][-1], frames[0][-1])
                frames.clear()

    async def test_multiline_approval_does_not_overscroll(self):
        a, p = await self.start()
        await self.send("review")
        bar = a.query_one("#status")
        refresh = a.screen._compositor_refresh
        frames = []

        def sample():
            refresh()
            frames.append((bar.region.bottom, a.transcript.region.y))

        with patch.object(a.screen, "_compositor_refresh", sample):
            a.editor.load_text("修改文件\n检查输入\n处理空列表")
            await p.pause(0.15)
            self.assertEqual(a.editor.region.height, 3)
            await p.press("enter")
            await p.pause(0.15)
        self.assertEqual(a.state, "Waiting approval")
        self.assertEqual({y for y, _ in frames}, {24})
        positions = [top for _, top in frames]
        self.assertLess(positions[-1], positions[0])
        self.assertEqual(positions, sorted(positions, reverse=True))
        self.assertEqual(a.transcript.region.bottom, a.feed.region.bottom)
        await p.press("escape")
        await self.finish()
        self.assertEqual(a.editor.region.height, 1)

    async def test_long_history_and_scroll(self):
        a, p = await self.start(0.04)
        await self.send("history")
        self.assertGreater(a.feed.max_scroll_y, 100)
        await p.press("l", "o", "n", "g", "enter")
        await p.pause(0.15)
        self.assertTrue(a.busy)
        await p.press("pageup", "pageup", "x")
        await p.pause(0.12)
        top = a.feed.scroll_y
        self.assertLess(top, a.feed.max_scroll_y)
        await p.pause(0.25)
        self.assertEqual(top, a.feed.scroll_y)
        await p.press("escape")
        await self.finish()
        self.assertEqual(a.state, "Cancelled")
        self.assertEqual(a.editor.text, "x")
        await p.press("enter")
        await self.finish()
        self.assertEqual(a.state, "Ready")
        self.assertTrue(a.query(Markdown))
