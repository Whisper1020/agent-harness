import asyncio
import codecs
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.progress import (
    PermissionRequested,
    PermissionResolved,
    ToolCallEnd,
    ToolExecutionUpdate,
)
from agent_harness.cli.app import Controller
from agent_harness.cli.renderer import Renderer
from agent_harness.core.messages import ToolCallBlock
from agent_harness.llm.types import ModelConfig
from agent_harness.tools import ToolContext, ToolExecutor
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from agent_harness.tools.builtins.files import MAX_BYTES
from agent_harness.tools.builtins.shell import SHELL
from agent_harness.tools.errors import ToolTimeoutError
from tests.test_agent_runtime import Scripted, batch, reply

pytestmark = pytest.mark.asyncio


def invoke(suite, name, *, ctx=None, **args):
    call = ToolCallBlock(id="call", name=name, arguments=args)
    return ToolExecutor(suite).execute(
        call, suite.active(), ctx or ToolContext(suite.workspace.root)
    )


async def test_file_lifecycle(tmp_path):
    s = Builtins(tmp_path, mode="auto-approve")
    assert not (await invoke(s, "write", path="a", content="one\ntwo\n")).is_error
    target = tmp_path / "a"
    target.write_bytes(codecs.BOM_UTF8 + "甲\r\n乙\r\n".encode())
    part = await invoke(s, "read", path=str(target), offset=1, limit=1)
    assert part.content[0].text == "1: 甲\n[Continue at line 2]"
    change = await invoke(s, "edit", path="a", old_text="甲\n乙", new_text="丙\n丁")
    assert not change.is_error and "-甲" in change.details["diff"]
    assert target.read_bytes() == codecs.BOM_UTF8 + "丙\r\n丁\r\n".encode()
    assert not (await invoke(s, "write", path="a", content="updated\n")).is_error
    assert target.read_bytes() == codecs.BOM_UTF8 + b"updated\r\n"


@pytest.mark.parametrize("old", ["aa", "absent", ""])
async def test_edit_refuses_nonunique(tmp_path, old):
    (tmp_path / "f").write_text("aaa")
    s = Builtins(tmp_path, mode="auto-approve")
    assert (await invoke(s, "edit", path="f", old_text=old, new_text="x")).is_error
    assert (tmp_path / "f").read_text() == "aaa"


@pytest.mark.parametrize(
    "path",
    [
        "../sibling",
        ".env",
        ".env.local",
        ".ssh/id_rsa",
        "a.pem",
        ".git/config",
        "missing/new",
    ],
)
async def test_protected_paths(tmp_path, path):
    s = Builtins(tmp_path, mode="auto-approve")
    assert (await invoke(s, "write", path=path, content="x")).is_error


async def test_protected_config_home_and_external(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / ".agent-harness").mkdir()
    config = tmp_path / "active.toml"
    config.write_text("fake-secret")
    s = Builtins(tmp_path, protected=(config,), mode="auto-approve")
    for p in (
        config,
        tmp_path / ".agent-harness" / "x",
        tmp_path.with_name(tmp_path.name + "-other") / "x",
    ):
        assert (await invoke(s, "write", path=str(p), content="x")).is_error
    assert (await invoke(s, "read", path=str(config))).is_error
    assert config.read_text() == "fake-secret"


async def test_link_escape(tmp_path):
    outside = tmp_path / "outside"
    root = tmp_path / "root"
    outside.mkdir()
    root.mkdir()
    link = root / "link"
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/d", "/c", "mklink", "/J", str(link), str(outside)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(outside, target_is_directory=True)
    s = Builtins(root, mode="auto-approve")
    assert (await invoke(s, "write", path="link/x", content="x")).is_error
    assert not (outside / "x").exists()


async def test_read_limits_binary_and_safe_replace(tmp_path, monkeypatch):
    s = Builtins(tmp_path, mode="auto-approve")
    f = tmp_path / "f"
    f.write_bytes(b"x" * (MAX_BYTES + 100) + b"\nnext")
    r = await invoke(s, "read", path="f")
    assert "exceeds" in r.content[0].text and "Continue" not in r.content[0].text
    assert (await invoke(s, "read", path="f", offset=2)).content[0].text == "2: next"
    f.write_bytes(b"\xff\x00")
    for name, kwargs in [("read", {}), ("write", {"content": "x"})]:
        assert (await invoke(s, name, path="f", **kwargs)).is_error
    f.write_text("original")

    def fail(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(os, "replace", fail)
    assert (await invoke(s, "write", path="f", content="new")).is_error
    assert f.read_text() == "original" and list(tmp_path.iterdir()) == [f]


@pytest.mark.parametrize("decision", ["allow", "deny", "stale", "cancel", "timeout"])
async def test_approval_bound_to_operation(tmp_path, decision):
    broker = ApprovalBroker(timeout=0.05 if decision == "timeout" else 5)
    s = Builtins(tmp_path, broker=broker)
    f = tmp_path / "f"
    f.write_text("before")
    pending = asyncio.Event()
    seen = []

    def notify(request, status):
        seen.append((request, status))
        pending.set()

    task = asyncio.create_task(
        invoke(
            s,
            "edit",
            ctx=ToolContext(tmp_path, on_approval=notify),
            path="f",
            old_text="before",
            new_text="after",
        )
    )
    await asyncio.wait_for(pending.wait(), 2)
    req = seen[0][0]
    assert (
        req.call_id == "call"
        and str(Path(req.cwd) / "f") == str(f)
        and "before" in req.preview
    )
    assert f.read_text() == "before" and not broker.resolve("wrong", True)
    if decision == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        if decision == "stale":
            f.write_text("external")
        if decision != "timeout":
            assert broker.resolve(req.id, decision != "deny")
            assert not broker.resolve(req.id, True)
        r = await task
        assert r.is_error == (decision != "allow")
    assert f.read_text() == {"allow": "after", "stale": "external"}.get(
        decision, "before"
    )
    assert not broker.pending and not broker.resolve(req.id, True)


async def test_noninteractive_and_readonly(tmp_path):
    for mode in ("ask", "read-only"):
        s = Builtins(tmp_path, mode=mode)
        assert (await invoke(s, "write", path="f", content="x")).is_error
        assert not (tmp_path / "f").exists()
        if mode == "read-only":
            assert s.active().list_names() == ["read"]
            call = ToolCallBlock(id="x", name=SHELL, arguments={"command": "echo x"})
            assert not (await s.check(call, None, ToolContext(tmp_path))).allowed


def python_command(script):
    prefix = "& " if os.name == "nt" else ""
    return f'{prefix}"{sys.executable}" {script}'


async def test_shell_stream_limits_exit_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("API_UNIT_SECRET", "not-for-child")
    script = tmp_path / "probe.py"
    script.write_text(
        "import os,sys\nprint('x'*80000)\nprint(os.getcwd())\nprint('secret='+str(os.getenv('API_UNIT_SECRET')))\nprint('err-end',file=sys.stderr)\nprint('stdin='+str(sys.stdin.read()))\nsys.exit(7)"
    )
    suite = Builtins(tmp_path, mode="auto-approve", excluded_env=["API_UNIT_SECRET"])
    chunks = []
    r = await invoke(
        suite,
        SHELL,
        ctx=ToolContext(tmp_path, on_output=chunks.append),
        command=python_command("probe.py"),
    )
    assert r.is_error and r.details["exit_code"] == 7 and r.details["truncated"]
    text = r.content[0].text
    assert (
        len(text.encode()) <= MAX_BYTES and "err-end" in text and str(tmp_path) in text
    )
    assert "secret=None" in text and chunks and max(map(len, chunks)) <= 2052


@pytest.mark.parametrize("cancel", [True, False])
async def test_shell_tree_cleanup(tmp_path, cancel):
    s = Builtins(tmp_path, mode="auto-approve")
    script = tmp_path / "tree.py"
    script.write_text(
        "import subprocess,sys,time\nchild=subprocess.Popen([sys.executable,'-c',\"import time; time.sleep(3); open('escaped','w').close()\"])\nprint('ready',flush=True)\ntime.sleep(30)"
    )
    ready = asyncio.Event()

    def update(text):
        if "ready" in text:
            ready.set()

    task = asyncio.create_task(
        invoke(
            s,
            SHELL,
            ctx=ToolContext(tmp_path, on_output=update),
            command=python_command("tree.py"),
            timeout=2 if not cancel else 30,
        )
    )
    if cancel:
        await asyncio.wait_for(ready.wait(), 8)
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else ToolTimeoutError):
        await asyncio.wait_for(task, 10)
    await asyncio.sleep(3.1)
    assert not (tmp_path / "escaped").exists()


async def test_agent_permission_cancel_history(tmp_path):
    s = Builtins(tmp_path, broker=ApprovalBroker())
    request = ToolCallBlock(
        id="write-id", name="write", arguments={"path": "a", "content": "x"}
    )
    agent = Agent(
        AgentConfig(model=ModelConfig(id="unit", provider="local")),
        Scripted([batch(request), reply()]),
        ToolExecutor(s),
        s.active(),
        ToolContext(tmp_path),
    )
    events = []

    def listener(e):
        events.append(e)
        if isinstance(e, PermissionRequested):
            agent.cancel()

    with pytest.raises(asyncio.CancelledError):
        await agent.run("start", on_progress=listener)
    assert any(
        isinstance(e, PermissionResolved) and e.status == "cancelled" for e in events
    )
    assert agent.state.interrupted_batch.uncertain_call_id is None
    agent.recover_interrupted_run()
    assert not (tmp_path / "a").exists()


async def test_shell_agent_event_order(tmp_path):
    s = Builtins(tmp_path, mode="auto-approve")
    agent = Agent(
        AgentConfig(model=ModelConfig(id="unit", provider="local")),
        Scripted(
            [
                batch(
                    ToolCallBlock(
                        id="shell", name=SHELL, arguments={"command": "echo hello"}
                    )
                ),
                reply(),
            ]
        ),
        ToolExecutor(s),
        s.active(),
        ToolContext(tmp_path),
    )
    events = []
    r = await agent.run("test", on_progress=events.append)
    update = next(i for i, e in enumerate(events) if isinstance(e, ToolExecutionUpdate))
    assert events[update].tool_call_id == "shell" and events[update].run_id == r.run_id
    assert update < next(i for i, e in enumerate(events) if isinstance(e, ToolCallEnd))


@pytest.mark.parametrize("content", ["one\rtwo", "one\r\ntwo\n"])
async def test_reject_ambiguous_endings(tmp_path, content):
    suite = Builtins(tmp_path, mode="auto-approve")
    assert (await invoke(suite, "write", path="new", content=content)).is_error
    assert not (tmp_path / "new").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows path syntax")
@pytest.mark.parametrize("name", ["NUL.txt", "f:stream", "file.", "file "])
async def test_windows_special_names(tmp_path, name):
    suite = Builtins(tmp_path, mode="auto-approve")
    assert (await invoke(suite, "write", path=name, content="x")).is_error
    assert not list(tmp_path.iterdir())


async def test_shell_redacts_split_credential(tmp_path):
    suite = Builtins(tmp_path, mode="auto-approve")
    suite.secrets.add("dummy-credential")
    (tmp_path / "out.py").write_text(
        "import sys,time\nsys.stdout.write('dummy-');sys.stdout.flush()\n"
        "time.sleep(0.25)\nprint('credential')",
        encoding="utf-8",
    )
    chunks = []
    response = await invoke(
        suite,
        SHELL,
        ctx=ToolContext(tmp_path, on_output=chunks.append),
        command=python_command("out.py"),
    )
    for output in ("".join(chunks), response.content[0].text):
        assert "[REDACTED]" in output and "dummy-" not in output


async def test_read_line_ceiling_and_continuation(tmp_path):
    (tmp_path / "lines").write_text("x\n" * 2100)
    suite = Builtins(tmp_path)
    page = await invoke(suite, "read", path="lines", limit=2100)
    rows = page.content[0].text.splitlines()
    assert len(rows) == 2000 and rows[-1] == "[Continue at line 2000]"
    assert (
        (await invoke(suite, "read", path="lines", offset=2000))
        .content[0]
        .text.startswith("2000: x")
    )


async def test_missing_shell(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    suite = Builtins(tmp_path, mode="auto-approve")
    r = await invoke(suite, SHELL, command="echo harmless")
    assert r.is_error and "executable unavailable" in r.content[0].text


async def test_cli_permission_updates_advertised_tools(tmp_path):
    suite = Builtins(tmp_path, broker=ApprovalBroker())
    stub = Scripted(
        [
            batch(
                ToolCallBlock(
                    id="denied", name="write", arguments={"path": "f", "content": "x"}
                )
            ),
            reply(),
        ]
    )
    model = ModelConfig(id="unit", provider="local")
    agent = Agent(
        AgentConfig(model=model),
        stub,
        ToolExecutor(suite),
        suite.active(),
        ToolContext(tmp_path),
    )
    lines = []
    controller = Controller(
        agent, Renderer(lines.append), "unit", {}, lambda _: model, suite=suite
    )
    try:
        controller.submit("/permission read-only")
        assert lines[-1].endswith("tools: read")
        controller.submit("/approve missing")
        assert "Invalid or expired" in lines[-1]
        run = await agent.run("try a write")
        assert run.completed and not (tmp_path / "f").exists()
        assert any(
            getattr(m, "details", None) == {"error_code": "tool_not_available"}
            for m in run.new_messages
        )
        controller.submit("/permission ask")
        assert SHELL in lines[-1]
    finally:
        await controller.close()


@pytest.mark.parametrize("level", [0, 1, 2])
async def test_protected_directory_from_each_starting_point(tmp_path, level):
    nested = tmp_path / ".git" / "nested"
    nested.mkdir(parents=True)
    target = nested / "sample"
    target.write_text("before")
    root = (tmp_path, nested.parent, nested)[level]
    suite = Builtins(root, mode="auto-approve")
    for name, fields in (
        ("read", {}),
        ("edit", {"old_text": "before", "new_text": "after"}),
        ("write", {"content": "after"}),
    ):
        assert (
            await invoke(suite, name, path=str(target.relative_to(root)), **fields)
        ).is_error
    assert target.read_text() == "before"


@pytest.mark.parametrize("name", ["write", "edit"])
@pytest.mark.parametrize(
    "phase", ["preflight", "before_commit", "publishing", "cleanup"]
)
async def test_cancel_file_change_at_boundary(tmp_path, monkeypatch, name, phase):
    from threading import Event

    from agent_harness.agent.errors import AgentBusyError
    from agent_harness.tools import builtins

    entered = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()

    def pause():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)

    target = tmp_path / "file"
    fields = {"content": "after"}
    if name == "edit":
        target.write_text("before")
        fields = {"old_text": "before", "new_text": "after"}
    if phase == "preflight":
        prepare = builtins.prepare

        def prepare_at_boundary(*args):
            pause()
            return prepare(*args)

        monkeypatch.setattr(builtins, "prepare", prepare_at_boundary)
    elif phase == "before_commit":
        apply = builtins.apply_change

        def staged(workspace, plan, begin_commit):
            def decide():
                pause()
                return begin_commit()

            return apply(workspace, plan, decide)

        monkeypatch.setattr(builtins, "apply_change", staged)
    elif phase == "publishing":
        operation = "link" if name == "write" else "replace"
        publish = getattr(os, operation)

        def publishing(source, destination):
            pause()
            publish(source, destination)

        monkeypatch.setattr(os, operation, publishing)
    else:
        unlink = Path.unlink

        def cleanup(path, *args, **kwargs):
            if path.parent == tmp_path:
                pause()
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", cleanup)

    suite = Builtins(
        tmp_path,
        mode="ask" if phase == "preflight" else "auto-approve",
        broker=ApprovalBroker(),
    )
    call = ToolCallBlock(name=name, id="f", arguments={"path": "file", **fields})
    agent = Agent(
        AgentConfig(model=ModelConfig(id="unit", provider="local")),
        Scripted([batch(call)]),
        ToolExecutor(suite),
        suite.active(),
        ToolContext(tmp_path),
    )
    events = []
    task = asyncio.create_task(agent.run("change", on_progress=events.append))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert agent.cancel()
        if phase != "preflight":
            await asyncio.sleep(0)
            task.cancel()
            assert agent.state.is_running
            with pytest.raises(AgentBusyError):
                await agent.run("busy")
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert not agent.state.is_running
    if phase == "preflight":
        assert not any(isinstance(e, PermissionRequested) for e in events)
        end = next(e for e in events if isinstance(e, ToolCallEnd))
        assert end.status == "not_executed"
        agent.recover_interrupted_run()
    expected = "before" if name == "edit" else None
    if phase in ("publishing", "cleanup"):
        expected = "after"
    assert (target.read_text() if target.exists() else None) == expected
    assert list(tmp_path.iterdir()) == ([target] if expected else [])
