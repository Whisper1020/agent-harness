from pathlib import Path

import pytest

from agent_harness.agent.management import estimate_message
from agent_harness.agent.progress import MessageCommitted, PermissionRequested
from agent_harness.extensions import ExtensionError, ExtensionManager
from agent_harness.hooks import (
    BeforeRunResult,
    BeforeToolCallResult,
    RunDecision,
    ToolCallDecision,
    TransformContextResult,
)
from agent_harness.llm.errors import ContextOverflow
from agent_harness.skills import Skill, SkillError, SkillRegistry
from agent_harness.tools import ActiveToolSet, ToolExecutor
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from examples.skill_demo.run_demo import demo
from tests.test_agent_runtime import batch, call, reply, setup
from tests.test_cli import controller
from tests.test_context_management import fixture_agent, seed
from tests.test_session import attach


def make(root, name="review", description="Review code", body="UNIQUE_BODY", extra=""):
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        f"---\r\nname: {name}\r\ndescription: {description}\r\n{extra}---\r\n{body}".encode()
    )
    return path


def load(name="review", cid="load"):
    return call(cid, "load_skill", {"name": name})


@pytest.fixture
def registry(tmp_path):
    r = SkillRegistry()
    r.register(make(tmp_path))
    return r


@pytest.mark.parametrize(
    "field",
    [
        "name: bad--name",
        "name: A",
        "name: -abc",
        "name: abc-",
        "name: a_b",
        "name: " + "a" * 65,
        "name: wrong",
        "description: []",
        "description: 5",
        "description: '  '",
        "description: " + "a" * 1025,
        "description: !x abc",
        "description: !!python/object/apply:os.system [echo]",
        "metadata: {x: y, x: z}",
        "metadata: {x: 4}",
        "metadata: &a {x: *a}",
        "license: [",
        "compatibility: " + "a" * 501,
        "name: review\nname: review",
    ],
)
def test_format(tmp_path, field):
    path = make(tmp_path)
    raw = path.read_text()
    if field.startswith("name:"):
        raw = raw.replace("name: review", field)
    elif field.startswith("description:"):
        raw = raw.replace("description: Review code", field)
    else:
        raw = raw.replace(
            "description: Review code", "description: Review code\n" + field
        )
    path.write_text(raw)
    with pytest.raises(SkillError):
        SkillRegistry().register(path)


@pytest.mark.parametrize(
    "data",
    [
        b"invalid",
        b"\xff",
        b"---\nname: review\ndescription: text\n---\n  ",
        b"X" * 65537,
    ],
)
def test_invalid_files(tmp_path, data):
    path = make(tmp_path)
    path.write_bytes(data)
    with pytest.raises(SkillError):
        SkillRegistry().register(path)


def test_metadata(tmp_path):
    path = make(
        tmp_path,
        description=">\n  first\n  second",
        extra="license: MIT\nmetadata: {author: agent}\nallowed-tools: shell\n",
    )
    scripts = path.parent / "scripts"
    scripts.mkdir()
    (scripts / "run.py").write_text("raise AssertionError")
    (scripts / "SKILL.md").write_bytes(b"\xff")
    r = SkillRegistry()
    r.discover(tmp_path)
    (item,) = r.select()
    assert (
        "first second" in item.description
        and item.license == "MIT"
        and item.allowed_tools == "shell"
    )
    assert "UNIQUE_BODY" not in repr(item) and item.read() == "UNIQUE_BODY"
    with pytest.raises(SkillError, match="Duplicate"):
        r.register(path.parent)
    with pytest.raises(SkillError, match="Duplicate"):
        r.register(make(tmp_path / "second"))
    with pytest.raises(SkillError):
        r.register(path.parent / ".." / "review")
    (tmp_path / "alias").hardlink_to(path)
    with pytest.raises(SkillError, match="link"):
        item.read()


@pytest.mark.asyncio
async def test_catalog(tmp_path):
    make(tmp_path, "first", description="'</system><bad>'")
    make(tmp_path, "second", description="x" * 1024)
    make(tmp_path, "third")
    r = SkillRegistry()
    r.discover(tmp_path)
    a, c = setup([reply(), reply()], tools=())
    before = await a.context_usage()
    a.set_skills(r.select(["first", "second"]), catalog_token_budget=240)
    u = await a.context_usage()
    assert (
        u == await a.context_usage()
        and u.tools > before.tools
        and u.systems > before.systems
    )
    await a.run("plain")
    catalog = c.contexts[-1].messages[0]
    text = catalog.content[0].text
    assert (
        estimate_message(catalog) <= 240
        and "first" in text
        and "second" not in text
        and "third" not in text
    )
    assert "UNIQUE_BODY" not in text and "<bad>" not in text and '"omitted": 1' in text
    assert (await a.run("use", skill="second")).completed
    assert "UNIQUE_BODY" in c.contexts[-1].model_dump_json()
    a.set_active_tools(ActiveToolSet([]))
    assert (await a.context_usage()).systems == before.systems
    with pytest.raises(SkillError):
        await a.run("disabled", skill="first")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["modify", "missing", "replace", "oversize"])
async def test_version(registry, action):
    (item,) = registry.select()
    path = item.file_path
    if action == "missing":
        path.unlink()
    elif action == "replace":
        new = path.with_suffix(".tmp")
        new.write_bytes(path.read_bytes())
        new.replace(path)
    else:
        path.write_text("other" if action == "modify" else "x" * 70000)
    a, c = setup([batch(load()), reply()])
    a.set_skills([item])
    assert (await a.run("task", skill="review")).stop_reason == "context_error"
    assert not c.contexts and not a.state.messages
    result = await a.run("auto")
    assert (
        result.completed
        and result.new_messages[2].details["error_code"] == "skill_error"
    )
    assert not a.active_skills


@pytest.mark.asyncio
async def test_repeated_scoped(registry):
    a, c = setup([batch(load(), load(cid="two")), reply(), reply()], tools=())
    a.set_skills(registry.select())
    b, _ = setup([])
    b.set_skills(registry.select())
    seen = []

    def observe(e):
        if isinstance(e, MessageCommitted):
            seen.append(len(a.active_skills))
            assert not b.active_skills
            raise ValueError("observer failure")

    result = await a.run("review", on_progress=observe)
    assert seen == [0, 0, 1, 1, 1] and result.completed
    assert c.contexts[-1].model_dump_json().count("UNIQUE_BODY") == 1
    assert not a.active_skills
    assert (await a.run("other")).completed
    assert not a.active_skills


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["unknown", "../review", "review/SKILL.md", "C:/review", ""]
)
async def test_unknown(registry, name):
    a, c = setup([batch(load(name)), reply()])
    a.set_skills(registry.select())
    with pytest.raises(SkillError):
        await a.run("task", skill=name)
    assert not a.state.messages
    result = await a.run("auto")
    assert (
        result.new_messages[2].message.is_error
        and "UNIQUE_BODY" not in c.contexts[-1].model_dump_json()
    )


@pytest.mark.asyncio
async def test_before_hooks(registry, monkeypatch):
    a, c = setup([batch(load()), reply()])
    a.set_skills(registry.select())
    monkeypatch.setattr(
        Skill, "read", lambda self: pytest.fail("unexpected skill read")
    )
    remove = a.register_hook(
        "before_run", lambda e, c: BeforeRunResult(RunDecision.BLOCK)
    )
    assert (await a.run("review", skill="review")).stop_reason == "hook_blocked"
    assert not a.state.messages and not a.active_skills
    remove()
    a.register_hook(
        "before_tool_call", lambda e, c: BeforeToolCallResult(ToolCallDecision.BLOCK)
    )
    result = await a.run("auto")
    assert result.new_messages[2].details["error_code"] == "hook_blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False, None])
async def test_approval(tmp_path, registry, approved, monkeypatch):
    monkeypatch.chdir(tmp_path)
    s = Builtins(
        tmp_path,
        mode="read-only",
        broker=ApprovalBroker() if approved is not None else None,
    )
    a, c = setup([batch(load()), reply()], tools=[], executor=ToolExecutor(s))
    a.set_skills(registry.select())
    s.registry.register(a._skills.loader)
    a.register_hook(
        "before_tool_call",
        lambda e, c: BeforeToolCallResult(ToolCallDecision.REQUIRE_APPROVAL, "review"),
    )
    requests = []

    def approve(event):
        if isinstance(event, PermissionRequested):
            requests.append(event.request)
            s.broker.resolve(event.request.id, approved)

    result = await a.run("task", on_progress=approve)
    assert len(requests) == int(approved is not None)
    assert result.new_messages[2].message.is_error == (not approved)
    assert ("UNIQUE_BODY" in c.contexts[-1].model_dump_json()) == bool(approved)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("redact", [True, False])
async def test_filter(registry, explicit, redact):
    a, c = setup([reply()] if explicit else [batch(load()), reply()])
    a.set_skills(registry.select())

    def change(event, ctx):
        for m in event.messages:
            if m.role == "agent_tool_result":
                m = m.message
            if m.role in ("user", "tool") and len(m.content) > 1:
                m.content[-1].text = "redacted" if redact else ""
        return TransformContextResult(event.messages)

    a.register_hook("transform_context", change)
    result = await a.run("task", skill="review" if explicit else None)
    assert result.completed == redact and not a.active_skills
    if not redact:
        assert result.stop_reason == "context_error"
    assert all("UNIQUE_BODY" not in ctx.model_dump_json() for ctx in c.contexts)
    assert any("UNIQUE_BODY" in m.model_dump_json() for m in a.state.messages)


@pytest.mark.asyncio
async def test_repeated_overflow_batch(registry, monkeypatch):
    a, c, sums = fixture_agent(
        [
            batch(load(), call("other")),
            ContextOverflow("one"),
            batch(call("large")),
            ContextOverflow("two"),
            reply(),
        ]
    )
    seed(a)
    a.set_skills(registry.select())
    monkeypatch.setattr(a, "active_history", lambda: pytest.fail("full history"))
    result = await a.run("request")
    assert result.completed and result.compaction_successes == 2
    assert len(sums) == 2
    for ctx in c.contexts[1:]:
        assert ctx.model_dump_json().count("UNIQUE_BODY") == 1
        assert [m.tool_call_id for m in ctx.messages if m.role == "tool"][:2] == [
            "load",
            "other",
        ]
    assert "large" not in c.contexts[-1].model_dump_json()
    assert all("UNIQUE_BODY" not in ctx.model_dump_json() for ctx in sums)


@pytest.mark.asyncio
async def test_auto_explicit(registry):
    a, c, sums = fixture_agent([reply()], window=2200, margin=1600)
    seed(a)
    a.set_skills(registry.select())
    result = await a.run("review", skill="review")
    assert (
        result.completed and result.compaction_successes and result.tool_call_count == 0
    )
    assert "UNIQUE_BODY" in c.contexts[-1].model_dump_json()
    assert "UNIQUE_BODY" not in sums[-1].model_dump_json()
    await a.compact()
    assert "UNIQUE_BODY" in sums[-1].model_dump_json()
    assert "UNIQUE_BODY" not in str(a.state.messages)
    assert "UNIQUE_BODY" in str(a.active_history())


@pytest.mark.asyncio
async def test_branch_replay(tmp_path, registry):
    s, c = attach(tmp_path, [batch(load()), reply(), reply()])
    try:
        s.agent.set_skills(registry.select())
        await s.agent.run("auto")
        sid = s.manager.id
        point = s.manager.head
        await s.agent.run("explicit", skill="review")
        leaf = s.manager.head
        original = s.agent.state.messages
        registry.select()[0].file_path.write_text("changed")
        s.command("/tree", point)
        assert s.agent.state.messages == original[:-2]
        s.command("/fork", leaf)
        assert s.agent.state.messages == original and not s.agent.active_skills
    finally:
        s.close()
    s, c = attach(tmp_path, [], sid=sid)
    try:
        assert s.agent.state.messages == original[:-2]
        s.command("/tree", leaf)
        assert s.agent.state.messages == original and not s.agent.active_skills
        assert not c.contexts and s.agent.describe_skills() == "No available skills."
    finally:
        s.close()


@pytest.mark.asyncio
async def test_cli(registry):
    a, c = setup([reply()])
    a.set_skills(registry.select())
    app, lines = controller(a)
    app.submit("/skills")
    assert "review" in lines[-1] and "active=False" in lines[-1]
    app.submit("/skill:unknown task")
    await app.task
    assert not c.contexts
    app.submit("/skill:review task with spaces")
    await app.task
    assert (
        a.state.messages[0].content[0].text == "task with spaces"
        and a.state.messages[0].role == "user"
    )
    with pytest.raises(ExtensionError):
        ExtensionManager().load_factory(
            lambda api: api.register_command("skills", print)
        )
    await app.close()


@pytest.mark.asyncio
async def test_demo(tmp_path):
    await demo(tmp_path)


@pytest.mark.asyncio
async def test_unrelated_tool_named_load_skill_gets_no_privileges(
    tmp_path, monkeypatch
):
    from agent_harness.tools import tool

    monkeypatch.chdir(tmp_path)
    ran = []

    @tool
    def load_skill(name: str):
        ran.append(name)
        return "fake"

    suite = Builtins(tmp_path, mode="read-only")
    suite.extension_tools = frozenset(["load_skill"])
    a, _ = setup(
        [batch(load()), reply()], tools=[load_skill], executor=ToolExecutor(suite)
    )
    result = await a.run("task")
    assert not ran and result.new_messages[2].message.is_error


@pytest.mark.asyncio
async def test_explicit_check_receives_skill(registry):
    a, c = setup([reply()])
    a.set_skills(registry.select())
    seen = []

    def check(event, ctx):
        seen.append((event.skill, event.prompt))
        if event.skill == "review":
            return BeforeRunResult(RunDecision.BLOCK)

    a.register_hook("before_run", check)
    result = await a.run("task", skill="review")
    assert seen == [("review", "task")] and result.stop_reason == "hook_blocked"
    assert not c.contexts and not a.state.messages


@pytest.mark.asyncio
async def test_explicit_preview_keeps_command_without_body(tmp_path, registry):
    s, c = attach(tmp_path, [reply()])
    app, lines = controller(s.agent)
    try:
        s.agent.set_skills(registry.select())
        app.submit("/skill:review   check this")
        await app.task
        entry = next(n for n in s.manager.iter_index() if n.label == "user")
        preview = s.command("/tree", entry.id)
        assert "/skill:review   check this" in preview and "UNIQUE_BODY" not in preview
    finally:
        await app.close()
        s.close()


@pytest.mark.asyncio
async def test_skill_no_auto_guide_when_tool_choice_none(registry):
    from agent_harness.llm.types import RequestOptions

    a, c = setup([reply()], tools=[])
    a.set_skills(registry.select())
    a.set_config(
        a._config.model_copy(
            update={"request_options": RequestOptions(tool_choice="none")}
        )
    )
    await a.run("test")
    assert "Available skills" not in c.contexts[0].model_dump_json()
    assert "catalog=False" in a.describe_skills()


def test_discovery_failure_is_atomic(tmp_path):
    make(tmp_path, "a")
    make(tmp_path, "b", body=" ")
    r = SkillRegistry()
    with pytest.raises(SkillError):
        r.discover(tmp_path)
    assert not r.select()


@pytest.mark.asyncio
async def test_sdk_does_not_claim_a_cli_invocation(registry):
    a, c = setup([reply()])
    a.set_skills(registry.select())
    await a.run("task", skill="review")
    msg = a.state.messages[0]
    assert (
        "/skill:" not in msg.model_dump_json()
        and "already supplied" in msg.content[1].text
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_no_activation_on_commit_failure(
    tmp_path, registry, explicit, monkeypatch
):
    from agent_harness.session import SessionError

    s, c = attach(tmp_path, [batch(load())])
    a = s.agent
    a.set_skills(registry.select())
    original = s._writer.commit
    seen = []

    def fail(msg, *args):
        if msg.role == ("user" if explicit else "agent_tool_result"):
            assert not a.active_skills
            raise SessionError("disk error")
        original(msg, *args)

    monkeypatch.setattr(s._writer, "commit", fail)
    a.subscribe(lambda e: seen.extend(a.active_skills))
    try:
        with pytest.raises(SessionError):
            await a.run("task", skill="review" if explicit else None)
        assert not seen and not a.active_skills
        assert not any("UNIQUE_BODY" in m.model_dump_json() for m in a.state.messages)
        if not explicit:
            assert a.interrupted_batch.uncertain_call_id == "load"
    finally:
        s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_cancellation_during_load(tmp_path, registry, monkeypatch, explicit):
    import asyncio
    import threading

    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def wait(item):
        loop.call_soon_threadsafe(started.set)
        release.wait(timeout=5)
        return "UNIQUE_BODY"

    monkeypatch.setattr(Skill, "read", wait)
    s, c = attach(tmp_path, [batch(load())])
    a = s.agent
    a.set_skills(registry.select())
    task = asyncio.create_task(a.run("task", skill="review" if explicit else None))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert not a.active_skills
        a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not a.active_skills
        if explicit:
            assert not c.contexts and not a.state.messages
        else:
            assert a.requires_recovery
            a.recover_interrupted_run(acknowledge_uncertain_execution=True)
            assert a.state.messages[-1].message.is_error and not a.active_skills
    finally:
        release.set()
        s.close()


@pytest.mark.asyncio
async def test_adapter_requests(registry):
    from agent_harness.llm.adapters.openai_completions import _request
    from agent_harness.llm.adapters.openai_responses import request_for
    from agent_harness.llm.types import RequestOptions
    from tests.test_openai_responses import model, provider

    a, c = setup([batch(load()), reply()], tools=[])
    a.set_skills(registry.select())
    await a.run("use")
    for build, proto in [
        (_request, "openai-completions"),
        (request_for, "openai-responses"),
    ]:
        req = build(
            model,
            provider.model_copy(update={"api_protocol": proto}),
            c.contexts[-1],
            RequestOptions(),
        )
        assert "load_skill" in str(req) and "UNIQUE_BODY" in str(req)


@pytest.mark.asyncio
async def test_error_and_large_body(tmp_path):
    from agent_harness.llm.errors import ModelRequestError

    text = "body " * 12000 + "END"
    r = SkillRegistry()
    r.register(make(tmp_path, body=text))
    a, c = setup([batch(load()), ModelRequestError("offline")])
    a.set_skills(r.select())
    result = await a.run("test")
    assert result.stop_reason == "model_error" and not a.active_skills
    assert c.contexts[-1].messages[-1].content[-1].text == text


@pytest.mark.asyncio
async def test_session_overflow_and_reload(tmp_path, registry):
    from agent_harness.session import AgentSession, SessionManager
    from tests.test_session import MODEL

    a, c, sums = fixture_agent(
        [batch(load(), call("other")), ContextOverflow("capacity"), reply()]
    )
    seed(a)
    a.set_skills(registry.select())
    s = AgentSession(
        a, SessionManager(tmp_path / "home", tmp_path), lambda _: MODEL, "unit"
    )
    try:
        result = await a.run("task")
        assert result.completed and result.compaction_successes == 1
        sid = s.manager.id
        expected = a.state.messages
        s.command("/fork", "")
        assert a.state.messages == expected and not a.active_skills
    finally:
        s.close()
    registry.select()[0].file_path.unlink()
    s, c = attach(tmp_path, [], sid=sid)
    try:
        assert s.agent.state.messages == expected and not s.agent.active_skills
        assert not c.contexts
    finally:
        s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "off",
        "project",
        "global",
        "config",
        "explicit",
        "dir",
        "--no-tools",
        "--demo-tools",
    ],
)
async def test_trust_cli(mode, tmp_path, monkeypatch):
    from agent_harness.cli import main
    from tests.test_agent_runtime import Scripted
    from tests.test_model_config import TOML

    home = tmp_path / ".agent-harness"
    work = tmp_path / "work"
    directory = work / ".agent-harness" / "skills"
    file = make(directory)
    make(home / "skills", "global-skill", description="Global only")
    ext = work / ".agent-harness" / "extensions"
    ext.mkdir()
    (ext / "skip.py").write_text("raise AssertionError")
    monkeypatch.chdir(work)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("HARNESS_TEST_KEY", "offline-secret")
    for key in ("HARNESS_MODEL", "HARNESS_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    config = TOML
    args = ["run", "--no-session", "--permission-mode", "read-only", "test"]
    if mode == "project":
        args += ["--trust-project-skills"]
    if mode == "explicit":
        args += ["--skill", str(file)]
    if mode == "dir":
        args += ["--skill-dir", str(directory)]
    if mode == "config":
        config += '\n[skills]\ndirectories=["skills"]\n'
    if mode in ("global", "--no-tools", "--demo-tools"):
        config += "\n[skills]\nglobal_directory=true\n"
    if mode.startswith("--"):
        args.append(mode)
    (home / "config.toml").write_text(config)
    client = Scripted([reply()])
    monkeypatch.setattr(main, "ModelClient", lambda *args, **kw: client)
    assert await main.launch(main.parse_args(args)) == 0
    ctx = client.contexts[0]
    names = [t.name for t in ctx.tools]
    assert ("load_skill" in names) == (
        mode not in ("off", "--no-tools", "--demo-tools")
    )
    assert "write" not in names
    assert ("global-skill" in ctx.model_dump_json()) == (mode in ("global", "config"))
    assert ("Review code" in ctx.model_dump_json()) == (
        mode in ("project", "explicit", "dir")
    )
    assert not list(home.rglob("*.jsonl"))


@pytest.mark.asyncio
async def test_threshold_after_tool_load(registry):
    a, c, sums = fixture_agent(
        [batch(load(), call("other")), reply()], window=3000, margin=2000
    )
    seed(a)
    a.set_skills(registry.select())
    pre = (await a.context_usage()).total
    policy = a._config.context.model_copy(update={"safety_margin": 2900 - pre - 90})
    a.set_config(a._config.model_copy(update={"context": policy}))
    result = await a.run("task")
    assert result.completed and result.compaction_successes == 1
    assert a.last_compaction.reason == "threshold"
    assert "OLD KEY" in c.contexts[0].model_dump_json()
    assert "OLD KEY" not in c.contexts[1].model_dump_json()
    assert "UNIQUE_BODY" in c.contexts[1].model_dump_json()
    assert [m.tool_call_id for m in c.contexts[1].messages if m.role == "tool"] == [
        "load",
        "other",
    ]
    assert "UNIQUE_BODY" not in sums[0].model_dump_json()


@pytest.mark.asyncio
async def test_multi_skill_capacity(tmp_path):
    r = SkillRegistry()
    for name in ("alpha", "beta"):
        r.register(make(tmp_path, name, body="large " * 300))
    a, c, sums = fixture_agent(
        [batch(load("alpha", "a"), load("beta", "b")), reply()], window=1200
    )
    a.set_skills(r.select())
    seen = []
    a.subscribe(lambda event: seen.append(len(a.active_skills)))
    result = await a.run("task")
    assert result.stop_reason == "context_error" and max(seen) == 2
    assert len(c.contexts) == 1 and not sums and not a.active_skills
    assert all(
        m.message.content[-1].text == "large " * 300 for m in result.new_messages[-2:]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["auto", "none"])
async def test_explicit_projection_and_next_run(registry, choice):
    from agent_harness.llm.types import RequestOptions

    a, c = setup([reply(), reply()], tools=[])
    a.set_skills(registry.select())
    a.set_config(
        a._config.model_copy(
            update={
                "request_options": RequestOptions(tool_choice=choice),
                "application_prompt": "app",
            }
        )
    )
    seen = []
    stream = c.stream

    def capture(model, ctx, options):
        seen.append(options.tool_choice)
        return stream(model, ctx, options)

    c.stream = capture
    assert (await a.run("write", skill="review")).completed
    first = c.contexts[0]
    assert not first.tools and "load_skill" not in first.model_dump_json()
    assert (
        "Active skills" in first.model_dump_json()
        and "Review code" not in first.model_dump_json()
    )
    assert (await a.run("unrelated")).completed
    second = c.contexts[1]
    assert seen == [None, choice] and [t.name for t in second.tools] == ["load_skill"]
    assert "Historical skill" in second.model_dump_json()
    assert "Active skills" not in second.model_dump_json()
    assert "Do not reload" not in second.model_dump_json()
    assert "already supplied" in a.state.messages[0].content[1].text


@pytest.mark.asyncio
async def test_remaining_catalog_and_full_batch(tmp_path):
    r = SkillRegistry()
    r.register(make(tmp_path))
    r.register(make(tmp_path, "report", "Other description", "OTHER_BODY"))
    a, c = setup([batch(load("report")), reply()])
    a.set_skills(r.select())
    assert (await a.run("task", skill="review")).completed
    first, last = c.contexts
    assert (
        "Other description" in first.model_dump_json()
        and "Review code" not in first.model_dump_json()
    )
    assert [t.name for t in first.tools] == ["multiply", "load_skill"]
    assert [t.name for t in last.tools] == ["multiply"]
    assert last.model_dump_json().count("OTHER_BODY") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["task", "name", "digest", "auto_task", "no_skill"])
async def test_projection_integrity_before_first_request(registry, change):
    a, c = setup([reply()])
    if change != "no_skill":
        a.set_skills(registry.select())

    def tamper(event, ctx):
        msg = event.messages[-1]
        if change == "name":
            msg.content[1].text = msg.content[1].text.replace('"review"', '"another"')
        elif change == "digest":
            msg.content[1].text = msg.content[1].text.replace(
                '"sha256": "', '"sha256": "bad'
            )
        else:
            msg.content[0].text = ""
        return TransformContextResult(event.messages)

    a.register_hook("transform_context", tamper)
    result = await a.run(
        "task", skill=None if change in ("auto_task", "no_skill") else "review"
    )
    assert result.stop_reason == "context_error" and not c.contexts


@pytest.mark.asyncio
async def test_hard_capacity_drops_recent_preference(tmp_path):
    r = SkillRegistry()
    r.register(make(tmp_path, body="workflow " * 250))
    a, c, sums = fixture_agent([reply()], window=1900)
    seed(a)
    a.set_skills(r.select())
    policy = a._config.context.model_copy(update={"keep_recent_tokens": 4096})
    a.set_config(a._config.model_copy(update={"context": policy}))
    result = await a.run("task", skill="review")
    assert result.completed and len(sums) == 1
    assert "workflow " in c.contexts[0].model_dump_json()
    assert "workflow " not in sums[0].model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [True, False])
async def test_shared_skill_credential_guard(tmp_path, explicit):
    token = "offline-credential"
    r = SkillRegistry()
    r.register(make(tmp_path, body="notes " + token))
    a, c = setup(
        [reply()] if explicit else [batch(load()), reply()], credentials={token}
    )
    a.set_skills(r.select())
    result = await a.run("task", skill="review" if explicit else None)
    assert token not in str(c.contexts) and token not in str(a.state.messages)
    if explicit:
        assert result.stop_reason == "context_error" and not c.contexts
    else:
        assert result.new_messages[2].message.is_error


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["description", "body", "path"])
async def test_cli_skill_secret_never_printed_or_submitted(
    tmp_path, monkeypatch, capsys, field
):
    from agent_harness.cli import main
    from tests.test_agent_runtime import Scripted
    from tests.test_model_config import TOML

    token = "synthetic-key-only"
    home = tmp_path / ".agent-harness"
    home.mkdir()
    (home / "config.toml").write_text(TOML)
    path = make(
        tmp_path / token if field == "path" else tmp_path,
        description=token if field == "description" else "Review",
        body=token if field == "body" else "hello",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("HARNESS_TEST_KEY", token)
    for key in ("HARNESS_MODEL", "HARNESS_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    client = Scripted([batch(load()), reply()])
    monkeypatch.setattr(main, "ModelClient", lambda *args, **kwargs: client)
    rc = await main.launch(
        main.parse_args(
            [
                "run",
                "--no-session",
                "--permission-mode",
                "read-only",
                "--skill",
                str(path),
                "test",
            ]
        )
    )
    out = capsys.readouterr()
    assert rc == 2 and not client.contexts
    assert token not in out.err + out.out and "configured credential" in out.err


@pytest.mark.asyncio
async def test_new_credential_blocks_existing_catalog(registry):
    credentials = set()
    a, c = setup([reply()], credentials=credentials)
    a.set_skills(registry.select())
    credentials.add("Review code")
    assert "Review code" not in a.describe_skills()
    assert (await a.run("task")).stop_reason == "context_error"
    assert not c.contexts


@pytest.mark.asyncio
async def test_history_selection_cannot_drop_task():
    a, c = setup([batch(call()), reply()])
    a._history_plan = lambda turn: ([], "summary") if turn == 2 else None
    result = await a.run("original")
    assert result.stop_reason == "context_error" and len(c.contexts) == 1
    assert a.state.messages[0].content[0].text == "original"


@pytest.mark.asyncio
async def test_historical_auto_result_not_active_after_disable(registry):
    a, c = setup([batch(load()), reply(), reply()])
    a.set_skills(registry.select())
    assert (await a.run("review")).completed
    a.set_skills([])
    assert (await a.run("new task")).completed
    last = c.contexts[-1].model_dump_json()
    assert "Historical skill snapshot" in last and "Active skills" not in last
    assert "Loaded skill instructions" in str(a.state.messages)
