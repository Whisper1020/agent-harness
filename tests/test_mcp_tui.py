"""Exercise the production Textual app. Optional export uses the real rendered screen."""

import os
from pathlib import Path

import pytest

pytest.importorskip("mcp")
pytest.importorskip("textual")
from agent_harness.agent import Agent, AgentConfig
from agent_harness.mcp import MCPManager
from agent_harness.tools import ToolContext, ToolExecutor
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from examples.mcp_demo.http_server import listener
from tests.test_agent_runtime import Scripted, batch, call
from tests.test_mcp_manager import HERE, STD, WEB
from tests.test_session import MODEL
from tests.test_tui import app_for, rows, send, text, until, visible


def capture(app, name):
    if target := os.getenv("HARNESS_MCP_SCREENSHOTS"):
        directory = Path(target)
        directory.mkdir(exist_ok=True, parents=True)
        (directory / f"{name}.svg").write_text(
            app.export_screenshot(title="Agent Harness | MCP"), encoding="utf8"
        )


@pytest.mark.asyncio
async def test_mcp_status_and_approval(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    suite = Builtins(tmp_path, broker=ApprovalBroker())
    tool = "mcp__calculator__multiply"
    client = Scripted(
        [batch(call("calc", tool, {"a": 123, "b": 456})), text("123 × 456 = 56088")]
    )
    async with listener() as url:
        servers = dict(
            calculator=STD | dict(enabled_tools=["multiply", "add"]),
            web=WEB | dict(url=url, enabled_tools=["add"]),
        )
        async with MCPManager(servers, base_dir=HERE) as m:
            suite.mcp = m
            agent = Agent(
                AgentConfig(model=MODEL),
                client,
                ToolExecutor(suite),
                suite.active(),
                ToolContext(tmp_path),
            )
            app = app_for(agent, suite=suite)
            async with app.run_test(size=(104, 32)) as pilot:
                await send(app, pilot, "/mcp")
                assert "2026-07-28" in visible(app) and "2/5" in visible(app)
                capture(app, "01-status")
                await send(app, pilot, "请使用可用工具计算 123 × 456。", wait=False)
                await until(lambda: app.pending)
                await pilot.pause(0.2)
                assert (
                    "MCP calculator" in visible(app)
                    and app.focused is app.approval.deny
                )
                capture(app, "02-approval")
                await pilot.press("up", "enter")
                await until(lambda: not app.busy)
                rows(app)[0].collapsed = False
                await pilot.pause(0.3)
                assert "56088" in client.contexts[-1].messages[-1].content[0].text
                assert "56088" in visible(app)
                capture(app, "03-result")
