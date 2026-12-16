import json
from pathlib import Path

import httpx
import pytest

from agent_harness.cli.dispatch import Dispatch
from agent_harness.cli.main import launch, parse_args
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from tests.test_agent_runtime import batch, reply
from tests.test_cli import Body, chunk
from tests.test_memory import manager
from tests.test_memory_runtime import TOKEN, build, saved, write


@pytest.mark.parametrize("flag", ["--no-session", "--demo-tools", "--no-tools", ""])
@pytest.mark.asyncio
async def test_cli_runtime(tmp_path, flag, monkeypatch):
    path = tmp_path / "config.toml"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    path.write_text(
        Path("config.example.toml").read_text(encoding="utf8")
        + f'\n[memory]\nenabled=true\nstorage_path="{tmp_path.as_posix()}/memory.db"\n',
        encoding="utf8",
    )
    saved(manager(tmp_path), pin=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-key")
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=Body([chunk({"content": "done"}, "stop")]),
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        httpx.AsyncClient, "_transport_for_url", lambda self, url: transport
    )
    args = [
        "run",
        "--config",
        str(path),
        "--model",
        "official",
        *([flag] if flag else []),
        "task",
    ]
    assert await launch(parse_args(args)) == 0
    (req,) = requests
    assert (TOKEN in str(req["messages"])) == (flag in ("--no-tools", ""))
    assert ("search_memory" in str(req.get("tools"))) == (not flag)
    assert ("write_memory" in str(req.get("tools"))) == (not flag)


def test_management(tmp_path):
    m = manager(tmp_path, use_memory=False)
    a, _, _ = build(tmp_path, m, [])
    d = Dispatch(a, "unit", {}, None)

    def cmd(arg):
        return d.execute("/memory", arg)

    assert d.unavailable("/memory", busy=True)
    preview = cmd("add project release | my-code")
    assert not m.list_memories()
    assert "added" in cmd(preview.split("/memory ")[-1])
    (r,) = m.list_memories()
    assert str(r.id) in cmd("list project") and "my-code" in cmd("show " + str(r.id))
    assert "release" in cmd("search my-code")
    preview = cmd(f"edit {r.id} 1 release | second")
    m.pin(r.id, expected_revision=1)
    with pytest.raises(ValueError, match="版本"):
        cmd(preview.split("/memory ")[-1])
    assert m.get(r.id).content == "my-code"
    preview = cmd(f"delete {r.id} 2")
    assert "Session" in preview
    assert "forgotten" in cmd(preview.split("/memory ")[-1])
    assert not m.list_memories() and not a.state.messages


@pytest.mark.asyncio
async def test_pilot_menu(tmp_path):
    pytest.importorskip("textual")
    from tests.test_tui import app_for, visible

    m = manager(tmp_path)
    a, _, _ = build(tmp_path, m, [])
    app = app_for(a)
    async with app.run_test(size=(105, 32)) as p:
        app.fill("keep draft")
        app.route("/memory")
        await p.pause()
        assert app.pane.kind == "memory_menu"
        await p.press("down", "down", "enter")
        assert app.pane.kind == "memory_form"
        app.pane.search.value = "example | something"
        await p.pause()
        await p.press("enter")
        assert not m.list_memories()
        await p.press("down", "enter")
        (r,) = m.list_memories()
        assert r.scope == "project" and r.content == "something"
        await p.press("enter", "down", "enter")
        assert "something" in app.pane.search.value
        app.pane.search.value = "example | updated"
        await p.pause()
        await p.press("enter", "down", "enter")
        assert m.get(r.id).content == "updated"
        await p.press("enter", "down", "down", "enter", "down", "enter")
        assert m.get(r.id).pinned
        await p.press("enter", "down", "down", "down", "enter")
        await p.pause()
        assert "Session" in visible(app)
        await p.press("down", "enter", "escape")
        assert not m.list_memories() and not a.state.messages
        assert app.editor.text == "keep draft" and app.focused is app.editor


@pytest.mark.asyncio
async def test_pilot_confirmation(tmp_path):
    pytest.importorskip("textual")
    from tests.test_tui import app_for, send, until, visible

    m = manager(tmp_path)
    suite = Builtins(tmp_path, mode="auto-approve", broker=ApprovalBroker(timeout=10))
    a, _, _ = build(tmp_path, m, [batch(write(scope="user")), reply()], policy=suite)
    app = app_for(a, suite=suite)
    async with app.run_test(size=(120, 36)) as p:
        await send(app, p, wait=False)
        await until(lambda: app.pending)
        await p.pause()
        assert TOKEN in visible(app) and "shared across projects" in visible(app)
        assert not m.list_memories()
        await p.press("up", "enter")
        await until(lambda: not app.busy)
        assert m.list_memories()[0].scope == "user"
