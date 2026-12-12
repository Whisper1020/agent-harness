import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from prompt_toolkit import PromptSession
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from agent_harness.agent.progress import RunEnd
from agent_harness.cli.app import ACK, Controller
from agent_harness.cli.main import launch, parse_args, run_once
from agent_harness.cli.renderer import Renderer, safe
from agent_harness.cli.terminal import chat
from agent_harness.core.messages import TextBlock, Usage, UserMessage
from agent_harness.llm.errors import ModelRequestError
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent, TextDeltaEvent
from agent_harness.llm.types import ModelConfig
from agent_harness.tools import tool
from tests.test_agent_lifecycle import make_agent
from tests.test_agent_runtime import batch, call, reply, setup
from tests.test_model_stream import Body, chunk


def controller(agent):
    lines = []
    models = {name: ModelConfig(id=name, provider="local") for name in ("a", "b")}
    app = Controller(
        agent, Renderer(lines.append, interactive=True), "a", models, models.__getitem__
    )
    return app, lines


def test_parser(monkeypatch):
    monkeypatch.setenv("HARNESS_MODEL", "default")
    assert parse_args([]).mode == "chat"
    assert parse_args(["chat"]).model == "default"
    options = parse_args(
        [
            "run",
            "--model",
            "alias",
            "--config",
            "local.toml",
            "--max-turns",
            "3",
            "--demo-tools",
            "--stream",
            "你好",
        ]
    )
    assert options.model == "alias" and options.config == Path("local.toml")
    assert options.max_turns == 3 and options.stream and options.demo_tools


@pytest.mark.parametrize("argv", [["run", " "], ["run"], ["chat", "--max-turns", "0"]])
def test_invalid_arguments(argv):
    with pytest.raises(SystemExit) as exc:
        parse_args(argv)
    assert exc.value.code == 2


@pytest.mark.asyncio
async def test_configuration_failures(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.toml"
    options = parse_args(["run", "--config", str(path), "--model", "official", "hello"])
    assert await launch(options) == 2
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    path.write_bytes(Path("config.example.toml").read_bytes())
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert await launch(options) == 2
    assert "OPENAI_API_KEY" in capsys.readouterr().err
    options.model = "missing"
    assert await launch(options) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_run_separates_final_output_and_diagnostics(stream, capsys):
    msg = reply(TextBlock(text="中文完成"))
    agent, _ = setup(
        [
            [
                StreamStartEvent(message_id=msg.id),
                TextDeltaEvent(content_index=0, delta="中文"),
                TextDeltaEvent(content_index=0, delta="完成"),
                StreamDoneEvent(message=msg),
            ]
        ]
    )
    assert await run_once(agent, "test", stream=stream) == 0
    output = capsys.readouterr()
    assert output.out == "中文完成\n" and "[completed]" in output.err


@pytest.mark.asyncio
async def test_failed_run_hides_internal_exception(capsys):
    agent, _ = setup([ModelRequestError("private diagnostic")])
    assert await run_once(agent, "test") == 1
    output = capsys.readouterr()
    assert not output.out and "model_error" in output.err
    assert "private diagnostic" not in output.err


def test_safe_external_text():
    payload = "你好\n\t" + chr(27) + "]52;c;x" + chr(7) + chr(155) + "2J\r"
    assert safe(payload) == "你好\n\t�]52;c;x��2J�"


@pytest.mark.asyncio
async def test_cli_launch_with_mock_provider(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.toml"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    path.write_bytes(Path("config.example.toml").read_bytes())
    monkeypatch.setenv("OPENAI_API_KEY", "offline-key")
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=Body([chunk({"content": "答案"}, "stop")]),
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        httpx.AsyncClient, "_transport_for_url", lambda self, url: transport
    )
    options = parse_args(
        ["run", "--config", str(path), "--model", "official", "--demo-tools", "计算"]
    )
    assert await launch(options) == 0
    (request,) = requests
    assert request["model"] == "gpt-4o-mini"
    assert request["messages"][-1]["content"] == "计算"
    assert request["tools"][0]["function"]["name"] == "multiply"
    assert capsys.readouterr().out == "答案\n"


@pytest.mark.asyncio
async def test_single_run_cancel_exit_code(capsys):
    started = asyncio.Event()

    async def stream(*args):
        yield StreamStartEvent(message_id="stream")
        started.set()
        await asyncio.Future()

    agent = make_agent(stream)
    run = asyncio.create_task(run_once(agent, "start"))
    await asyncio.wait_for(started.wait(), 2)
    assert agent.cancel()
    assert await run == 130
    output = capsys.readouterr()
    assert not output.out and "[cancelled]" in output.err


@pytest.mark.asyncio
async def test_startup_exit_waits_and_unsubscribes():
    agent, model = setup([reply()])
    app, lines = controller(agent)
    app.submit("first")
    app.submit("second")
    app.submit("/exit")
    await app.close()
    assert not model.contexts and app.task is None
    assert any("not submitted" in s for s in lines)
    count = len(lines)
    await agent.run("independent")
    assert len(lines) == count


@pytest.mark.asyncio
async def test_commands_and_pending_inputs_during_cleanup():
    entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stream(*args):
        try:
            yield StreamStartEvent(message_id="draft")
            entered.set()
            await asyncio.Future()
        finally:
            closing.set()
            await release.wait()

    agent = make_agent(stream)
    app, lines = controller(agent)
    app.submit("/unknown")
    app.submit("/follow idle")
    app.submit("/model b")
    assert app.alias == "b" and agent.state.messages == []
    app.submit("start")
    await asyncio.wait_for(entered.wait(), 2)
    app.submit("steer")
    app.submit("/follow later")
    app.submit("/reset")
    app.submit("/model a")
    app.submit("/cancel")
    await asyncio.wait_for(closing.wait(), 2)
    app.submit("too late")
    app.submit("/status")
    assert "steering=1 follow_up=1 recovery=False" in lines[-1]
    app.submit("/exit")
    release.set()
    await app.close()
    assert app.alias == "b" and app.task is None
    assert any("Unknown command" in s for s in lines)
    assert sum("not submitted" in s for s in lines) == 2
    result = agent.state.last_result
    for kind, messages in [
        ("Steering", result.pending_steering),
        ("Follow-up", result.pending_follow_up),
    ]:
        (mid,) = [msg.id for msg in messages]
        assert any(f"[{kind} queued] {mid}" in s for s in lines)
        assert any(f"[{kind} unprocessed] {mid}" in s for s in lines)


@pytest.mark.asyncio
async def test_interactive_commands_recover_unknown_tool(monkeypatch):
    entered = asyncio.Event()

    @tool
    async def wait() -> int:
        """Wait until interrupted."""
        entered.set()
        await asyncio.Future()

    agent, _ = setup([batch(call(name="wait", args={}))], tools=(wait,))
    app, lines = controller(agent)
    app.submit("start")
    task = app.task
    await asyncio.wait_for(entered.wait(), 2)
    app.submit("/cancel")
    await task
    assert agent.state.requires_recovery
    with monkeypatch.context() as guard:
        guard.setattr(
            type(agent), "state", property(lambda _: pytest.fail("full snapshot"))
        )
        assert app.submit("new task") is False
        app.submit("/status")
        assert "recovery=True" in lines[-1]
        app.submit("/reset")
        app.submit("/recover")
        assert agent.requires_recovery and any("External work" in s for s in lines)
        app.submit(f"/recover {ACK}")
    assert not agent.state.requires_recovery
    app.submit("/reset")
    assert agent.state.messages == []
    await app.close()


@pytest.mark.asyncio
async def test_input_during_run_end_never_restarts():
    agent, client = setup([reply()])
    app, lines = controller(agent)
    agent.subscribe(lambda e: app.submit("late") if isinstance(e, RunEnd) else None)
    app.submit("start")
    await app.task
    assert len(client.contexts) == 1
    assert any("not submitted" in s for s in lines)
    await app.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "draft,final,expected",
    [
        ("hel", "hello", "hello\n"),
        ("wrong", "right", "wrong\nright\n"),
        ("", "hello", "hello\n"),
        ("hello", "hello", "hello\n"),
    ],
)
async def test_stream_reconciles_commit(draft, final, expected, capsys):
    msg = reply(TextBlock(text=final))
    agent, _ = setup(
        [
            [
                StreamStartEvent(message_id=msg.id),
                TextDeltaEvent(content_index=0, delta=draft),
                StreamDoneEvent(message=msg),
            ]
        ]
    )
    assert await run_once(agent, "hello", stream=True) == 0
    captured = capsys.readouterr()
    assert captured.out == expected
    assert ("Draft revised" in captured.err) == (draft == "wrong")


@pytest.mark.asyncio
async def test_close_waits_even_if_cancel_output_fails():
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stream(*args):
        try:
            yield StreamStartEvent(message_id="draft")
            entered.set()
            await asyncio.Future()
        finally:
            cleaning.set()
            await release.wait()

    agent = make_agent(stream)
    app, lines = controller(agent)

    def write(text):
        if text == "Cancellation requested.":
            raise BrokenPipeError()
        lines.append(text)

    app.renderer.write = write
    app.submit("start")
    await asyncio.wait_for(entered.wait(), 2)
    closer = asyncio.create_task(app.close())
    try:
        await asyncio.wait_for(cleaning.wait(), 2)
        assert not closer.done() and agent.state.is_running
    finally:
        release.set()
    with pytest.raises(BrokenPipeError):
        await closer
    assert app.task is None and agent.state.last_result.stop_reason == "cancelled"
    assert any("[cancelled]" in line for line in lines)


@pytest.mark.asyncio
async def test_enter_at_run_end_restores_text_for_explicit_resubmit():
    agent, client = setup([reply(), reply()])
    app, _ = controller(agent)
    buffer = SimpleNamespace(text="", accept_handler=lambda b: True)
    ended = asyncio.Event()
    defaults = []

    def enter(text):
        buffer.text = text
        buffer.accept_handler(buffer)

    def on_end(event):
        if isinstance(event, RunEnd) and not ended.is_set():
            enter("late input")
            ended.set()

    agent.subscribe(on_end)

    async def prompt(message, *, default):
        defaults.append(default)
        match len(defaults):
            case 1:
                enter("start")
            case 2:
                await ended.wait()
            case 3:
                assert len(client.contexts) == 1 and app.task is None
                enter(default)
                await app.task
            case _:
                enter("/exit")

    session = SimpleNamespace(
        default_buffer=buffer,
        app=SimpleNamespace(invalidate=lambda: None),
        prompt_async=prompt,
    )
    with create_app_session(output=DummyOutput()):
        await asyncio.wait_for(chat(app, session=session), 3)
    assert defaults == ["", "", "late input", ""]
    assert [c.messages[-1].content[0].text for c in client.contexts] == [
        "start",
        "late input",
    ]


@pytest.mark.asyncio
async def test_narrow_prompt_preserves_visible_editor():
    class NarrowOutput(DummyOutput):
        def get_size(self):
            return Size(rows=5, columns=24)

    agent, _ = setup([])
    app, _ = controller(agent)
    app.renderer.write = print
    output = NarrowOutput()
    samples = []
    with create_pipe_input() as keys, create_app_session(input=keys, output=output):
        session = PromptSession(input=keys, output=output)
        stage = 0

        def after_render(application):
            nonlocal stage
            if stage == 0:
                stage = 1
                keys.send_text("正在编辑\x1b[D")
            elif stage in (1, 2, 3):
                buffer = session.default_buffer
                if buffer.text != "正在编辑" or buffer.cursor_position != 3:
                    return
                screen = application.renderer.last_rendered_screen
                cursor = screen.get_cursor_position(application.layout.current_window)
                row = "".join(screen.data_buffer[cursor.y][i].char for i in range(24))
                samples.append((cursor.x, cursor.y, row))
                stage += 1
                if stage == 2:
                    app.renderer.preview = ("长草稿\n" * 30) + "中文" * 100
                elif stage == 3:
                    app.renderer.line("[Tool result] 42")
                    app.renderer.preview = ""
                else:
                    application.exit(exception=EOFError())
                    return
                application.invalidate()

        session.app.after_render += after_render
        await asyncio.wait_for(chat(app, session=session), 5)
    assert len(samples) == 3
    assert [y for _, y, _ in samples] == [0, 1, 0]
    assert all(x == 12 and "You > 正在编辑" in row for x, _, row in samples)


@pytest.mark.asyncio
async def test_status_without_history_copy_and_isolated_snapshots(monkeypatch):
    agent, _ = setup(
        [reply(TextBlock(text="answer"), usage=Usage(input_tokens=7, output_tokens=3))]
    )
    await agent.run("original")
    app, lines = controller(agent)
    try:
        snapshot = agent.state
        snapshot.messages[0].content[0].text = "changed"
        assert agent.state.messages[0].content[0].text == "original"
        with monkeypatch.context() as guard:
            guard.setattr(
                UserMessage, "__deepcopy__", lambda *args: pytest.fail("history copied")
            )
            app.submit("/status")
            assert (
                "idle | turn=None history=2 steering=0 follow_up=0 recovery=False last=completed tokens(in/out)=7/3"
                in lines[-1]
            )
            summary = agent.status
            summary.last_usage.input_tokens = 0
            assert agent.status.last_usage.input_tokens == 7
            assert not agent.is_running and not agent.requires_recovery
    finally:
        await app.close()
