"""Real Agent, Session, ApprovalBroker and loopback tools. No model API."""

import asyncio
import tempfile
from pathlib import Path

import pytest

pytest.importorskip("mcp")
from agent_harness.agent import AgentConfig
from agent_harness.agent.progress import PermissionRequested, ToolCallEnd
from agent_harness.cli import main
from agent_harness.cli.app import Controller
from agent_harness.cli.renderer import Renderer
from agent_harness.config import load_config
from agent_harness.core.messages import TextBlock
from agent_harness.extensions import ExtensionManager
from agent_harness.hooks import BeforeToolCallResult, ToolCallDecision
from agent_harness.llm.adapters.openai_completions import _request
from agent_harness.llm.adapters.openai_responses import request_for
from agent_harness.mcp import MCPError, MCPManager
from agent_harness.session import SessionError
from agent_harness.session.entries import MessageEntry
from agent_harness.tools import ActiveToolSet, ToolExecutor, tool
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from tests.test_agent_runtime import Scripted, batch, call, reply, setup
from tests.test_mcp_manager import HERE, STD
from tests.test_session import MODEL, attach

pytestmark = pytest.mark.asyncio
MARK = "mcp__local__mark"
MULT = "mcp__local__multiply"


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with tempfile.TemporaryDirectory(prefix="harness-demo-") as name:
        yield Path(name)


def demo(folder, timeout=3):
    local = STD | dict(
        required=True, env={"HARNESS_DEMO_DIR": str(folder)}, tool_timeout_sec=timeout
    )
    return MCPManager(dict(local=local), base_dir=HERE)


def done():
    return reply(TextBlock(text="done"))


async def test_policy_hook_arguments_and_source(tmp_path, folder):
    suite = Builtins(tmp_path, broker=ApprovalBroker())
    marker = folder / "calls.txt"
    async with demo(folder) as manager:
        suite.mcp = manager
        requests = []
        steps = []
        for index in range(8):
            steps.extend([batch(call(str(index), MARK, {"seconds": 0})), done()])
        steps[0] = batch(call("id", MARK, {"seconds": "bad"}))
        a, client = setup(
            steps, tools=manager.get_tools(), executor=ToolExecutor(suite)
        )
        allow = False

        def observe(event):
            if isinstance(event, PermissionRequested):
                requests.append(event.request)
                if allow is not None:
                    suite.broker.resolve(event.request.id, allow)

        a.subscribe(observe)

        async def run():
            result = await a.run("test")
            return result.new_messages[2].details.get("error_code")

        assert await run() == "invalid_arguments" and not requests
        assert await run() == "permission_denied" and len(requests) == 1
        assert "MCP local" in requests[0].operation and "mark" in requests[0].operation
        assert "seconds" in requests[0].preview
        suite.mode = "read-only"
        assert await run() == "permission_denied"
        assert not suite.active().contains(MARK)
        suite.mode = "auto-approve"
        remove = a.register_hook(
            "before_tool_call",
            lambda e, c: BeforeToolCallResult(ToolCallDecision.BLOCK, "blocked"),
        )
        assert await run() == "hook_blocked"
        remove()
        remove = a.register_hook(
            "before_tool_call",
            lambda e, c: BeforeToolCallResult(
                ToolCallDecision.REQUIRE_APPROVAL, "review marker"
            ),
        )
        assert await run() == "permission_denied"
        assert "review marker" in requests[-1].operation
        assert not marker.exists()
        allow = True
        assert await run() is None
        remove()
        assert await run() is None
        assert len(set(marker.read_text().splitlines())) == 1
        assert len(marker.read_text().splitlines()) == 2
        suite.mode = "ask"
        allow = None
        task = asyncio.create_task(a.run("cancel"))
        async with asyncio.timeout(4):
            while not suite.broker.pending:
                await asyncio.sleep(0.01)
        assert not suite.broker.resolve(requests[0].id, True)
        a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not suite.broker.pending and not suite.broker.resolve(
            requests[-1].id, True
        )
        assert a.interrupted_batch.unstarted_call_ids == ("7",)
        assert len(marker.read_text().splitlines()) == 2


@pytest.mark.parametrize("action", ["timeout", "cancel", "commit", "start"])
async def test_effect_recovery(action, tmp_path, folder, monkeypatch):
    suite = Builtins(tmp_path, mode="auto-approve")
    seconds = 0.9 if action in {"timeout", "cancel"} else 0
    marker = folder / "calls.txt"
    events = []
    async with demo(folder, 0.4 if action == "timeout" else 4) as manager:
        calls = batch(
            call("first", MULT),
            call("effect", MARK, {"seconds": seconds}),
            call("last", MARK, {}),
        )
        s, client = attach(
            tmp_path, [calls], tools=manager.get_tools(), executor=ToolExecutor(suite)
        )
        sid = s.manager.id
        s.agent.subscribe(events.append)
        try:
            original = s.manager.log.append

            def fault(record):
                if (
                    action == "commit"
                    and isinstance(record, MessageEntry)
                    and getattr(
                        getattr(record.message, "message", None), "tool_call_id", None
                    )
                    == "effect"
                ):
                    raise OSError("simulated write failure")
                if (
                    action == "start"
                    and record.type == "tool_start"
                    and record.call_id == "effect"
                ):
                    raise OSError("simulated write failure")
                original(record)

            monkeypatch.setattr(s.manager.log, "append", fault)
            task = asyncio.create_task(s.agent.run("test"))
            if action == "cancel":
                async with asyncio.timeout(5):
                    while not marker.exists():
                        await asyncio.sleep(0.01)
                assert s.agent.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif action == "timeout":
                assert (await task).stop_reason == "tool_timeout"
            else:
                with pytest.raises(SessionError):
                    await task
            ends = [e for e in events if isinstance(e, ToolCallEnd)]
            assert [e.status for e in ends] == [
                "result",
                "not_executed" if action == "start" else "execution_unknown",
            ]
        finally:
            s.close()
        recovered, client = attach(
            tmp_path,
            [batch(call("next", MULT)), done()],
            sid=sid,
            tools=manager.get_tools(),
            executor=ToolExecutor(suite),
        )
        try:
            a = recovered.agent
            assert a.interrupted_batch.uncertain_call_id == (
                None if action == "start" else "effect"
            )
            a.recover_interrupted_run(acknowledge_uncertain_execution=True)
            assert a.state.messages[-1].details["error_code"] == "not_executed"
            if seconds:
                await asyncio.sleep(1)
            assert not client.contexts and (await a.run("next")).completed
            assert "marked" not in str(client.contexts)
            assert (
                not marker.exists()
                if action == "start"
                else len(marker.read_text().splitlines()) == 1
            )
        finally:
            recovered.close()


async def test_mix_commands_requests_and_budget(tmp_path, folder):
    suite = Builtins(tmp_path, mode="auto-approve")

    @tool
    def local_value() -> int:
        return 123

    extension = ExtensionManager()
    extension.load_factory(lambda api: api.register_tool(local_value))
    suite.extension_tools = {"local_value"}
    (tmp_path / "n.txt").write_text("456")
    async with demo(folder) as m:
        suite.mcp = m
        steps = [
            batch(
                call("a", "read", {"path": "n.txt"}),
                call("b", "local_value", {}),
                call("c", MULT, {"a": 123, "b": 456}),
            ),
            done(),
        ]
        a, client = setup(
            steps, tools=suite.registry.list_tools(), executor=ToolExecutor(suite)
        )
        extension.bind(a, enable=["local_value"])
        a.set_active_tools(extension.combine(suite.active()))
        lines = []
        cli = Controller(
            a,
            Renderer(lines.append),
            "unit",
            {},
            None,
            suite=suite,
            extensions=extension,
        )
        try:
            cli.command("/mcp", "local")
            assert "2026-07-28" in lines[0] and "multiply" in lines[0]
            cli.execute("/permission", "read-only")
            assert "0/5" in cli.execute("/mcp", "")
            cli.execute("/permission", "auto-approve")
            assert (await a.context_usage()).tools > 0
            result = await a.run("mixed")
            assert result.completed and all(
                not m.message.is_error for m in result.new_messages[2:5]
            )
            ctx = client.contexts[-1]
            cfg = load_config(HERE.parents[1] / "config.example.toml")
            for alias, build in [("official", _request), ("sol", request_for)]:
                model = cfg.select_model(alias)
                request = build(
                    model, cfg.providers[model.provider], ctx, cfg.request_options
                )
                assert str(request).count("56088") == 1
                definition = next(
                    t.get("function", t)
                    for t in request["tools"]
                    if t.get("function", t)["name"] == MULT
                )
                assert (
                    definition["parameters"]
                    == suite.active().get(MULT).definition.parameters
                )
            a.set_config(
                AgentConfig(model=MODEL.model_copy(update={"context_window": 50}))
            )
            assert (await a.run("budget")).stop_reason == "context_error"
            assert len(client.contexts) == 2
        finally:
            cli.unsubscribe()
            extension.dispose()
        with pytest.raises(MCPError):
            m.combine(ActiveToolSet(m.get_tools()))


@pytest.mark.parametrize("mode", ["--demo-tools", "--no-tools", "--permission-mode"])
async def test_bootstrap(tmp_path, monkeypatch, mode, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "fake-local-model-key")
    path = tmp_path / "cfg.toml"
    settings = (
        (HERE / "config.example.toml")
        .read_text(encoding="utf8")
        .replace("stdio_server.py", (HERE / "stdio_server.py").as_posix())
    )
    enabled = mode == "--permission-mode"
    if not enabled:
        settings = settings.replace(
            'command = "python"', 'command = "missing-mcp-command"'
        )
    path.write_text(settings, encoding="utf8")
    client = Scripted(
        [batch(call(name="mcp__calculator__multiply")), done()] if enabled else [done()]
    )
    monkeypatch.setattr(main, "ModelClient", lambda *a, **kw: client)
    args = [mode, "auto-approve"] if enabled else [mode]
    assert (
        await main.launch(
            main.parse_args(
                ["run", "--config", str(path), "--no-session", *args, "task"]
            )
        )
        == 0
    )
    assert "done" in capsys.readouterr().out
    assert any(t.name.startswith("mcp__") for t in client.contexts[0].tools) == enabled
    if enabled:
        assert "6" in client.contexts[-1].messages[-1].content[0].text
