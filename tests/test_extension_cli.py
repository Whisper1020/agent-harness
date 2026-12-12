from pathlib import Path

import pytest

from agent_harness.cli import main as cli
from agent_harness.extensions import ExtensionManager
from agent_harness.tools import ToolExecutor, tool
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from examples.extension_demo.demo_extension import setup as demo
from tests.test_agent_runtime import Scripted, batch, reply, setup
from tests.test_cli import controller
from tests.test_cli_home import home as cli_home  # noqa: F401
from tests.test_extensions import words
from tests.test_model_config import TOML

DEMO = Path(__file__).parents[1] / "examples" / "extension_demo" / "demo_extension.py"


@pytest.fixture
def workspace(cli_home, monkeypatch):  # noqa: F811
    home = cli_home
    (home / "config.toml").write_text(TOML)
    monkeypatch.setenv("HARNESS_TEST_KEY", "offline-secret")
    client = Scripted([reply()])
    monkeypatch.setattr(cli, "ModelClient", lambda *a, **k: client)
    return home, client


@pytest.mark.asyncio
async def test_project_needs_explicit_trust(workspace):
    home, client = workspace
    project = Path.cwd() / ".agent-harness" / "extensions"
    project.mkdir(parents=True)
    global_dir = home / "extensions"
    global_dir.mkdir()
    for directory, name in ((global_dir, "global"), (project, "project")):
        (directory / "a.py").write_text(
            f"from pathlib import Path\nPath('{name}').touch()\ndef setup(api): pass\n"
        )
    args = ["run", "--no-session", "ok"]
    assert await cli.launch(cli.parse_args(args)) == 0
    assert not Path("global").exists() and not Path("project").exists()
    (home / "config.toml").write_text(TOML + "\n[extensions]\nglobal_directory=true\n")
    client.steps = [reply()]
    assert await cli.launch(cli.parse_args(args)) == 0
    assert Path("global").exists() and not Path("project").exists()
    client.steps = [reply()]
    assert await cli.launch(cli.parse_args([*args, "--trust-project-extensions"])) == 0
    assert Path("project").exists()
    assert not (home / "sessions").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,visible,allowed",
    [("read-only", False, False), ("ask", True, False), ("auto-approve", True, True)],
)
@pytest.mark.parametrize("configured", [True, False])
async def test_cli_tool_policy(workspace, mode, visible, allowed, configured):
    home, client = workspace
    client.steps = [batch(words()), reply()]
    args = ["run", "--permission-mode", mode, "hello"]
    if configured:
        (home / "demo.py").write_bytes(DEMO.read_bytes())
        (home / "config.toml").write_text(
            TOML + '\n[extensions]\nfiles=["demo.py"]\nenable_tools=["word_count"]\n'
        )
    else:
        args += ["--extension", str(DEMO), "--enable-extension-tool", "word_count"]
    assert await cli.launch(cli.parse_args(args)) == 0
    assert ("word_count" in [d.name for d in client.contexts[0].tools]) == visible
    result = client.contexts[1].messages[-1]
    assert result.is_error != allowed
    if allowed:
        assert result.content[0].text == "2"
    assert list(home.rglob("*.jsonl"))


@pytest.mark.asyncio
async def test_cli_refuses_failed_load(workspace, capsys):
    home, client = workspace
    path = Path("extension.py")
    path.write_text("def setup(api): raise ValueError('secret')")
    assert (
        await cli.launch(cli.parse_args(["run", "--extension", str(path), "hello"]))
        == 2
    )
    error = capsys.readouterr().err
    assert "Setup failed" in error and "secret" not in error
    assert not client.contexts and not list(home.rglob("*.jsonl"))


@pytest.mark.asyncio
async def test_approval_and_mode_switch(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = ApprovalBroker()
    suite = Builtins(tmp_path, broker=broker)
    suite.extension_tools = frozenset(["word_count"])
    agent, client = setup(
        [batch(words(), words("two")), reply()], tools=(), executor=ToolExecutor(suite)
    )
    manager = ExtensionManager()
    manager.load_factory(demo)
    manager.bind(agent, enable=["word_count"])
    app, lines = controller(agent)
    app.extensions = manager
    app.suite = suite
    app.submit("/permission read-only")
    assert agent._tools.list_names() == ["read"]
    app.submit("/permission ask")
    assert "word_count" in agent._tools.list_names()
    requests = []

    def decide(event, ctx):
        requests.append(event.request)
        app.submit(("/approve " if len(requests) == 1 else "/deny ") + event.request.id)

    from agent_harness.agent.progress import PermissionRequested

    agent.subscribe(
        lambda e: decide(e, None) if isinstance(e, PermissionRequested) else None
    )
    result = await agent.run("use")
    assert result.completed and len(requests) == 2
    one, two = client.contexts[-1].messages[-2:]
    assert not one.is_error and two.is_error
    await app.close()
    manager.dispose()


@pytest.mark.asyncio
async def test_extension_exception():
    @tool(name="word_count")
    def broken(text: str):
        raise ValueError("private")

    a, _ = setup([batch(words()), reply()])
    m = ExtensionManager()
    m.load_factory(lambda api: api.register_tool(broken))
    m.bind(a, enable=["word_count"])
    result = await a.run("count")
    assert (
        result.completed
        and result.new_messages[-2].details["error_code"] == "execution_error"
    )
    m.dispose()


def test_trust_requires_full_flag():
    with pytest.raises(SystemExit):
        cli.parse_args(["--trust"])


def test_redaction_does_not_append_tool_names(tmp_path):
    suite = Builtins(tmp_path)
    suite.extension_tools = frozenset(["word_count"])
    suite.secrets.add("private")
    assert suite.redact("a private value") == "a [REDACTED] value"


@pytest.mark.asyncio
async def test_chat_startup_and_exit(workspace, monkeypatch):
    home, client = workspace
    (home / "config.toml").write_text(
        TOML + '\n[extensions]\nenable_tools=["word_count"]\n'
    )
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    observed = []

    async def chat(app):
        try:
            observed.append(app.extensions)
            assert "word_count" in app.extensions.execute("ext-status")
            assert app.agent._tools.contains("word_count")
            app.submit("/new")
            app.submit("/model second")
            assert app.extensions.execute("ext-status").startswith("another-model")
        finally:
            await app.close()
        return 0

    monkeypatch.setattr(cli, "chat", chat)
    assert await cli.launch(cli.parse_args(["--extension", str(DEMO)])) == 0
    assert not observed[0].commands and not client.contexts


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["--no-tools", "--demo-tools"])
async def test_opt_out_suppresses_configured_activation(workspace, flag):
    home, client = workspace
    (home / "config.toml").write_text(
        TOML + '\n[extensions]\nenable_tools=["word_count"]\n'
    )
    args = ["run", "--no-session", flag, "--extension", str(DEMO), "hello"]
    assert await cli.launch(cli.parse_args(args)) == 0
    assert not any(t.name == "word_count" for t in client.contexts[0].tools)
