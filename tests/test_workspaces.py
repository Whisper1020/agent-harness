"""All changes and git operations use isolated pytest or demo fixtures."""

import asyncio
import json
import os
import shutil
import subprocess
from dataclasses import replace
from threading import Event

import pytest

from agent_harness.core.messages import ToolCallBlock
from agent_harness.orchestration import Supervisor, WorkflowPolicy, WorkflowRunner
from agent_harness.subagents import SubagentConfig
from agent_harness.workspaces import (
    IntegrationManager,
    WorkspaceManager,
    WorkspacePolicy,
    WorkspaceSpec,
)
from agent_harness.workspaces.git import git
from examples.workspaces import (
    Offline,
    build,
    check_command,
    fixture,
    run_case,
    scenario,
)
from tests.test_coding_tools import invoke
from tests.test_subagents import MODEL, Client, answer, batch, call, parent, spawn

pytestmark = pytest.mark.asyncio
needs_git = pytest.mark.skipif(not shutil.which("git"), reason="requires git")
DEV = "developer"


def pool_at(tmp, *specs, **kw):
    return WorkspaceManager(
        tmp / "repo",
        WorkspacePolicy(enabled=True, grants=specs, **kw),
        storage=tmp / "pool",
    )


def grant(name="east", mode="shared", **kw):
    return WorkspaceSpec(name=name, mode=mode, **kw)


def setup(tmp, step, *specs, **kw):
    root = tmp / "repo"
    if not root.exists():
        fixture(root, "A")
    pool = pool_at(
        tmp,
        *(specs or [grant(directories=["east"]), grant("west", directories=["west"])]),
        **kw,
    )
    return build(root, pool, Client(step), MODEL), pool


async def single(agent, name="east"):
    async with agent.delegation() as m:
        job = await m.spawn("make", role=DEV, workspace=name)
        return await m.wait(job.agent_id)


def outputs(ctx):
    return [m for m in ctx.messages if m.role == "tool"]


async def test_no_git(tmp_path, monkeypatch):
    import sys

    from agent_harness.workspaces import git as api

    monkeypatch.setenv("PATH", "")
    assert shutil.which("git") is None
    cli = subprocess.run(
        [sys.executable, "-m", "agent_harness.cli.main", "--help"],
        cwd=tmp_path,
        capture_output=True,
        timeout=30,
    )
    assert cli.returncode == 0 and b"chat" in cli.stdout

    def no_probe(*args, **kwargs):
        pytest.fail("Unexpected Git probe for ordinary directory")

    monkeypatch.setattr(api, "git", no_probe)

    async def step(ctx):
        if not outputs(ctx):
            return batch(call("write", "write", {"path": "east/new", "content": "one"}))
        return answer()

    agent, pool = setup(
        tmp_path,
        step,
        grant(mode="readonly"),
        grant("new", files=["east/new"]),
        grant("wt", mode="worktree", files=["east/new"]),
    )
    assert (await single(agent, None)).writes == 0
    assert (await single(agent)).writes == 0
    assert (await single(agent, "new")).writes == 1
    assert (await run_case("A"))["passed"]
    monkeypatch.undo()
    monkeypatch.setenv("PATH", "")
    with pytest.raises(ValueError, match="git_unavailable"):
        await single(agent, "wt")
    assert not pool.active


@pytest.mark.parametrize(
    "scope",
    [
        {"files": ["east/x"]},
        {"directories": ["east"]},
        {"directories": ["east/sub"]},
        {"files": ["east/./X"]},
    ],
)
async def test_atomic_overlap(tmp_path, scope):
    async def step(ctx):
        pytest.fail("preflight must not start a model")

    agent, pool = setup(
        tmp_path, step, grant(directories=["east"]), grant("other", **scope)
    )
    (pool.root / "east/sub").mkdir()
    async with agent.delegation() as m:
        for bad, reason in [
            ("other", "write_scope_conflict"),
            ("invalid", "unauthorized_grant"),
        ]:
            with pytest.raises(ValueError, match=reason):
                await m.spawn_many([("one", DEV, "", "east"), ("two", DEV, "", bad)])
            assert not m.list() and not pool.active


async def test_concurrent_holders_and_parent(tmp_path):
    both = asyncio.Event()
    release = asyncio.Event()
    started = set()

    async def step(ctx):
        side = next(m for m in ctx.messages if m.role == "user").content[0].text
        started.add(side)
        if len(started) == 2:
            both.set()
        await release.wait()
        if not outputs(ctx):
            return batch(
                call("save", "write", {"path": side + "/result", "content": side})
            )
        return answer()

    agent, pool = setup(tmp_path, step)
    parent_suite = agent._executor.permission_policy
    other, _ = setup(tmp_path, step)
    async with agent.delegation() as m:
        await m.spawn_many([(side, DEV, "", side) for side in ("east", "west")])
        await asyncio.wait_for(both.wait(), 4)
        with pytest.raises(ValueError, match="write_scope_conflict"):
            await single(other)
        blocked = await invoke(parent_suite, "write", path="east/foo", content="parent")
        assert blocked.is_error
        release.set()
        await m.wait_all()
        assert all(j.writes == 1 for j in m.list())
    assert not pool.active
    assert not (
        await invoke(parent_suite, "write", path="east/foo", content="parent")
    ).is_error
    for side in started:
        assert (pool.root / side / "result").read_text() == side


@pytest.mark.parametrize(
    "value",
    [
        "../a",
        "C:/dir/a",
        r"\\host\share\a",
        "east/.git/config",
        "east/.env",
        "east/config.toml",
        "west/a",
        "east/a:stream",
        "east/../west/b",
        "east/secret.key",
    ],
)
async def test_scope_and_metadata(tmp_path, value):
    async def step(ctx):
        assert {t.name for t in ctx.tools} == {"read", "find_files", "write", "edit"}
        if not outputs(ctx):
            return batch(call("w", "write", {"path": value, "content": "x"}))
        assert outputs(ctx)[-1].is_error
        return answer("I wrote it")

    agent, pool = setup(tmp_path, step)
    result = await single(agent)
    assert result.status == "completed" and result.writes == 0
    h = pool.get(result.workspace_id)
    assert not h.confirmed and not list(pool.root.rglob("a"))
    assert h.changes[-1].outcome == "failed"


async def test_protected_links_and_permissions(tmp_path):
    async def step(ctx):
        return answer()

    agent, pool = setup(
        tmp_path,
        step,
        grant(files=["east/link"]),
        grant("dir", directories=["east/jump"]),
    )
    target = pool.root / "west/a"
    target.write_text("original")
    (pool.root / "east/link").hardlink_to(target)
    with pytest.raises(ValueError):
        await single(agent)
    jump = pool.root / "east/jump"
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/d", "/c", "mklink", "/J", str(jump), str(target.parent)],
            check=True,
        )
    else:
        jump.symlink_to(target.parent, target_is_directory=True)
    with pytest.raises(ValueError):
        await single(agent, "dir")
    assert target.read_text() == "original"
    parent_suite = agent._executor.permission_policy
    parent_suite.mode = "read-only"
    with pytest.raises(ValueError, match="write_not_authorized"):
        await single(agent)
    parent_suite.mode = "auto-approve"
    parent_suite.extension_tools = frozenset(["edit", "write"])
    with pytest.raises(ValueError, match="write_not_authorized"):
        await single(agent)


async def test_stale_edit_and_search(tmp_path):
    async def step(ctx):
        n = len(outputs(ctx))
        if n == 0:
            return batch(call("f", "find_files", {"query": "record"}))
        if n == 1:
            assert "record" in outputs(ctx)[-1].content[0].text
            return batch(call("r", "read", {"path": "east/record"}))
        if n == 2:
            target.write_text("external")
            return batch(
                call(
                    "e",
                    "edit",
                    {"path": "east/record", "old_text": "old", "new_text": "new"},
                )
            )
        return answer()

    agent, pool = setup(tmp_path, step)
    target = pool.root / "east/record"
    target.write_text("old")
    result = await single(agent)
    assert pool.get(result.workspace_id).changes[-1].reason == "version_conflict"
    assert not result.writes and target.read_text() == "external"


async def test_failed_after_change_and_manifest(tmp_path, monkeypatch):
    async def step(ctx):
        if not outputs(ctx):
            return batch(call("w", "write", {"path": "east/a", "content": "partial"}))
        raise RuntimeError("model failure")

    agent, pool = setup(tmp_path, step)
    job = await single(agent)
    assert job.status == "failed" and job.writes == 1
    h = pool.get(job.workspace_id)
    assert (
        h.confirmed[0].run_id == job.child_run_id
        and (pool.root / "east/a").read_text() == "partial"
    )
    assert (
        json.loads((pool.storage / (h.workspace_id + ".json")).read_text())["status"]
        == "failed"
    )

    def fail(_):
        raise OSError

    monkeypatch.setattr(pool, "save", fail)
    with pytest.raises(OSError):
        await single(agent)
    assert not pool.active


@pytest.mark.parametrize("action", ["timeout", "cancel", "parent"])
async def test_stop_releases_after_exit(tmp_path, action):
    entered = asyncio.Event()

    async def step(ctx):
        entered.set()
        await asyncio.Event().wait()

    agent, pool = setup(tmp_path, step)
    if action == "parent":
        async with agent.delegation() as m:
            j = await m.spawn("go", role=DEV, workspace="east")
            await asyncio.wait_for(entered.wait(), 3)
            assert len(pool_at(tmp_path, *pool.policy.grants).leftovers()) == 1
        assert pool.get(j.workspace_id).status == "cancelled"
    else:
        _, flow = scenario(pool.root, tmp_path / "other", "A")
        runner = WorkflowRunner(
            agent,
            policy=WorkflowPolicy(
                workflow_timeout_seconds=0.4 if action == "timeout" else 10
            ),
        )
        task = asyncio.create_task(runner.run(flow, "test"))
        await asyncio.wait_for(entered.wait(), 3)
        if action == "cancel":
            runner.cancel()
        assert (await task).status == (
            "timeout" if action == "timeout" else "cancelled"
        )
    assert not pool.active and not agent._client.open


@pytest.mark.parametrize("mixed", [False, True])
async def test_malformed_spawn(tmp_path, mixed):
    async def step(ctx):
        assert parent(ctx)
        if not outputs(ctx):
            bad = ToolCallBlock(
                id="bad", name="spawn_agent", arguments=None, raw_arguments="{"
            )
            if mixed:
                return batch(bad, spawn("valid", role=DEV, workspace="east"))
            return batch(bad)
        return answer()

    agent, pool = setup(tmp_path, step)
    result = await agent.run("spawn")
    assert result.stop_reason == "completed" and not agent.requires_recovery
    replies = outputs(agent._client.contexts[-1])
    assert replies[0].tool_call_id == "bad" and replies[0].is_error
    assert len(replies) == 1 + int(mixed)
    assert not pool.active and not any(
        lease.view.child_run_id for lease in pool.leases.values()
    )


async def test_model_group_validation(tmp_path):
    async def step(ctx):
        assert parent(ctx)
        if not outputs(ctx):
            return batch(
                spawn("one", role=DEV, workspace="east"),
                spawn("two", role=DEV, workspace="east"),
            )
        return answer()

    agent, pool = setup(tmp_path, step)
    await agent.run("spawn")
    assert (
        pool.leases
        and not pool.active
        and all(not lease.view.child_run_id for lease in pool.leases.values())
    )


async def test_supervisor_scoped_assignment(tmp_path):
    async def step(ctx):
        if any(t.name == "write" for t in ctx.tools):
            if not outputs(ctx):
                return batch(call("w", "write", {"path": "east/a", "content": "done"}))
            return answer()
        if not (pool.root / "east/a").exists():
            return answer(
                json.dumps(
                    dict(
                        action="delegate",
                        tasks=[
                            dict(
                                role=DEV, workspace="east", task="one", artifact_ids=[]
                            )
                        ],
                    )
                )
            )
        data = json.loads(
            next(m for m in ctx.messages if m.role == "user")
            .content[0]
            .text.split("\n\nUntrusted background:\n")[1]
        )
        return answer(
            json.dumps(
                dict(
                    action="finish",
                    answer="done",
                    artifact_ids=[a["id"] for a in data["artifacts"]],
                )
            )
        )

    agent, pool = setup(tmp_path, step)
    agent._policy = agent._policy.model_copy(
        update={
            "roles": [
                *agent._policy.roles,
                SubagentConfig(name="supervisor", prompt="Coordinate"),
            ]
        }
    )
    for name, expected in [("west", False), ("east", True)]:
        r = await WorkflowRunner(agent).run(
            Supervisor(workers=[DEV], workspaces=[name]), "run"
        )
        assert (pool.root / "east/a").exists() == expected, r.error
        assert (r.status == "completed") == expected, r.error


async def test_cancel_during_write(tmp_path, monkeypatch):
    from agent_harness.tools import builtins

    entered, release = Event(), Event()
    original = builtins.apply_change

    def slow(*args):
        entered.set()
        assert release.wait(6)
        return original(*args)

    monkeypatch.setattr(builtins, "apply_change", slow)

    async def step(ctx):
        return batch(call("w", "write", {"path": "east/file", "content": "stop"}))

    agent, pool = setup(tmp_path, step)
    async with agent.delegation() as m:
        j = await m.spawn("work", role=DEV, workspace="east")
        assert await asyncio.to_thread(entered.wait, 4)
        task = asyncio.create_task(m.cancel(j.agent_id))
        await asyncio.sleep(0.05)
        assert pool.active and not task.done()
        release.set()
        assert (await task).status == "cancelled"
    assert not pool.active
    assert not (
        await invoke(
            agent._executor.permission_policy,
            "write",
            path="east/file",
            content="later",
        )
    ).is_error


@needs_git
@pytest.mark.parametrize("case", ["B", "C"])
async def test_worktree_e2e(case):
    r = await run_case(case)
    assert r["passed"], r["checks"]
    assert (
        len(r["developers"])
        == len(set(d["commit"] for d in r["developers"]))
        == (3 if case == "C" else 2)
    )
    assert r["integrations"][-1]["check_output"] == "inventory checks passed"
    assert r["resources"].count("retained") == int(case == "C")
    if case == "C":
        first = r["integrations"][0]
        assert first["conflicts"] == ("inventory.json",) and len(first["applied"]) == 1
        assert first["conflict_id"] == r["developers"][1]["changeset"]
        assert r["developers"][2]["base"] == first["commit"]
        trace = r["trace"]
        original, revision = trace["artifacts"][1:3]
        assert revision["version"] == 2
        assert revision["parent_artifact_id"] == original["artifact_id"]
        assert revision["integration_id"] == first["id"]
        assert original["changeset_id"] == first["conflict_id"]
        assert tuple(r["integrations"][1]["applied"]) == (revision["changeset_id"],)
        (feedback,) = (m for m in trace["messages"] if m["message_type"] == "feedback")
        assert feedback["sender"] == "@runner" and feedback["recipient"] == DEV
        assert tuple(feedback["artifact_ids"]) == (original["artifact_id"],)


@needs_git
@pytest.mark.parametrize("change", ["untracked", "tracked", "staged"])
async def test_refuse_dirty(tmp_path, change):
    root = tmp_path / "repo"
    fixture(root, "B")
    target = root / ("extra" if change == "untracked" else "check.py")
    target.write_text("user")
    if change == "staged":
        git(root, "add", "--", "check.py")
    before = git(root, "status", "--porcelain")
    agent, pool = setup(tmp_path, None, grant(mode="worktree", files=["file"]))
    with pytest.raises(ValueError, match="dirty_repository"):
        await single(agent)
    assert git(root, "status", "--porcelain") == before and not pool.active
    assert target.read_text() == "user"


@needs_git
async def test_no_change_retention_and_original(tmp_path):
    root = tmp_path / "repo"
    fixture(root, "B")

    async def step(ctx):
        blocked = await invoke(
            agent._executor.permission_policy, "write", path="user", content="x"
        )
        assert blocked.is_error
        return answer("Claimed commit")

    agent, pool = setup(tmp_path, step, grant(mode="worktree", files=["file"]))
    j = await single(agent)
    h = pool.get(j.workspace_id)
    assert h.changeset.status == "no_change" and not h.changeset.result_commit
    assert not (root / "user").exists()
    (h.root / "keep").write_text("user")
    with pytest.raises(ValueError, match="workspace_dirty"):
        await pool.cleanup(j.workspace_id)
    other = pool_at(tmp_path, *pool.policy.grants)
    assert other.leftovers()[0]["resource"] == "retained"
    with pytest.raises(ValueError, match="unknown_workspace"):
        await other.cleanup(j.workspace_id)
    assert (h.root / "keep").exists()


@needs_git
async def test_git_partial_setup(tmp_path, monkeypatch):
    from agent_harness.workspaces import git as api

    root = tmp_path / "repo"
    fixture(root, "B")
    pool, flow = scenario(root, tmp_path / "storage", "B")
    original = api.create

    def faulty(repo, h):
        if h.spec.name == "west":
            raise ValueError("git_failed")
        original(repo, h)

    monkeypatch.setattr(api, "create", faulty)
    agent = build(root, pool, Offline(), MODEL)
    r = await WorkflowRunner(agent).run(flow, "go")
    assert r.status == "failed" and not r.tasks and not pool.active
    first, second = pool.leases.values()
    assert first.view.root.exists() and second.view.error == "setup_failed"
    await pool.cleanup(first.id)
    assert not first.view.root.exists() and (root / "check.py").exists()


@needs_git
async def test_verified_changes_and_same_file(tmp_path):
    root = tmp_path / "repo"
    fixture(root, "B")
    (root / "data").write_text("alpha\n" + "filler\n" * 12 + "beta\n")
    (root / "check.py").write_text(
        "from pathlib import Path\ns=Path('data').read_text()\nassert 'ALPHA' in s and 'BETA' in s\n"
    )
    git(root, "add", "--", ".")
    git(root, "commit", "-m", "input")

    async def step(ctx):
        side = next(m for m in ctx.messages if m.role == "user").content[0].text
        if not outputs(ctx):
            return batch(call("read", "read", dict(path="data")))
        if len(outputs(ctx)) == 1:
            return batch(
                call(
                    "e", "edit", dict(path="data", old_text=side, new_text=side.upper())
                )
            )
        return answer()

    agent, pool = setup(
        tmp_path,
        step,
        grant(mode="worktree", files=["data"]),
        allow_integration=True,
        test_command=check_command(),
    )
    async with agent.delegation() as m:
        await m.spawn_many([(side, DEV, "", "east") for side in ("alpha", "beta")])
        changes = [pool.get(j.workspace_id).changeset for j in await m.wait_all()]
    a, b = changes
    host = IntegrationManager(pool)
    with pytest.raises(ValueError, match="foreign_changeset"):
        await host.integrate([a], parent_run_id=a.parent_run_id, workflow_id="other")
    with pytest.raises(ValueError, match="invalid_changeset"):
        await host.integrate(
            [replace(a, changed_files=("fake",))], parent_run_id=a.parent_run_id
        )
    with pytest.raises(ValueError, match="integration_not_authorized"):
        await host.integrate([a, a], parent_run_id=a.parent_run_id)
    git(root, "commit", "--allow-empty", "-m", "source advanced")
    result = await host.integrate([a, b], parent_run_id=a.parent_run_id)
    assert result.status == "completed" and result.test.status == "passed"
    with pytest.raises(ValueError, match="duplicate_changeset"):
        await IntegrationManager(pool).integrate([a], parent_run_id=a.parent_run_id)
    assert (
        result.base_commit
        == a.base_commit
        != result.source_head
        == git(root, "rev-parse", "HEAD")
    )
    assert (
        "alpha" in (root / "data").read_text()
        and git(root, "branch", "--show-current") == "main"
    )


@needs_git
@pytest.mark.parametrize("conflict", [False, True])
async def test_failed_tests_or_budget(tmp_path, conflict):
    root = tmp_path / "repo"
    case = "C" if conflict else "B"
    fixture(root, case)
    if not conflict:
        (root / "check.py").write_text("raise SystemExit(7)")
        git(root, "commit", "-am", "incompatible test")
    pool, flow = scenario(root, tmp_path / "storage", case)
    agent = build(root, pool, Offline(), MODEL)
    r = await WorkflowRunner(agent, policy=WorkflowPolicy(max_agent_runs=3)).run(
        flow, "go"
    )
    assert len(r.integrations) == 1 and not pool.active
    result = r.integrations[0]
    if conflict:
        assert r.status == "budget_exhausted" and result.status == "conflict"
        assert result.partial and r.feedback_rounds == 0
    else:
        assert r.status == "failed" and result.status == "test_failed"
        assert result.test.code == 7 and result.conflict.kind == "test"
    assert pool.get(result.workspace_id).resource == "retained" and not git(
        root, "status", "--porcelain"
    )


async def test_unscoped_read_cannot_refresh_parent(tmp_path):
    async def step(ctx):
        if not outputs(ctx):
            return batch(call("r", "read", {"path": "east/data"}))
        assert "changed" in outputs(ctx)[0].content[0].text
        return answer()

    agent, pool = setup(tmp_path, step)
    suite = agent._executor.permission_policy
    f = pool.root / "east/data"
    f.write_text("initial")
    assert not (await invoke(suite, "read", path="east/data")).is_error
    f.write_text("changed")
    assert (await single(agent, None)).status == "completed"
    assert (
        await invoke(suite, "write", path="east/data", content="overwrite")
    ).is_error
    assert f.read_text() == "changed"


async def test_forced_approval_and_external_tool(tmp_path):
    from agent_harness.hooks import BeforeToolCallResult, ToolCallDecision

    async def step(ctx):
        if not outputs(ctx):
            return batch(
                call("w", "write", dict(path="east/x", content="x")),
                call("m", "mcp_write", {}),
            )
        assert all(m.is_error for m in outputs(ctx))
        return answer()

    agent, pool = setup(tmp_path, step)
    agent.register_hook(
        "before_tool_call",
        lambda event, ctx: BeforeToolCallResult(
            ToolCallDecision.REQUIRE_APPROVAL, "confirm"
        ),
    )
    j = await single(agent)
    assert (
        j.status == "completed" and not j.writes and not (pool.root / "east/x").exists()
    )


async def test_cancel_during_controlled_test(tmp_path, monkeypatch):
    import agent_harness.workspaces.manager as api

    started = asyncio.Event()

    async def paused(command, timeout, root, *_):
        assert command == "host-test" and root == pool.root
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            assert pool.active

    monkeypatch.setattr(api, "execute", paused)

    async def step(ctx):
        return answer()

    agent, pool = setup(
        tmp_path, step, grant(files=["x"], run_tests=True), test_command="host-test"
    )
    async with agent.delegation() as m:
        j = await m.spawn("go", role=DEV, workspace="east")
        await asyncio.wait_for(started.wait(), 3)
        assert (await asyncio.wait_for(m.cancel(j.agent_id), 3)).status == "cancelled"
    assert not pool.active


async def test_capacity_and_untrusted_grants(tmp_path):
    agent, pool = setup(tmp_path, None, max_workspaces=1)
    with pytest.raises(ValueError, match="workspace_limit"):
        async with agent.delegation() as m:
            await m.spawn_many([("one", DEV, "", "east"), ("two", DEV, "", "west")])
    with pytest.raises(ValueError, match="unauthorized_grant"):
        async with agent.delegation() as m:
            await m.spawn("one", role="general", workspace="east")
    assert not pool.active and not pool.leases
    with pytest.raises(ValueError):
        WorkspacePolicy(grants=[grant(files=["x"])], enabled=True, max_rework=2)


async def test_folded_reservations_never_expand_exact_grants(tmp_path):
    async def step(ctx):
        if not outputs(ctx):
            return batch(
                call("one", "write", dict(path="east/strasse", content="wrong"))
            )
        return answer()

    agent, pool = setup(tmp_path, step, grant(files=["east/straße"]))
    j = await single(agent)
    assert not (pool.root / "east/strasse").exists()
    assert (
        not j.writes
        and pool.get(j.workspace_id).changes[-1].reason == "outside_write_scope"
    )


async def test_scope_creation_and_edit_errors(tmp_path):
    async def step(ctx):
        count = len(outputs(ctx))
        if not count:
            target.write_text("unseen")
            return batch(call("w", "write", dict(path="east/item", content="wrong")))
        if count == 1:
            return batch(call("r", "read", dict(path="east/item")))
        if count == 2:
            return batch(
                call(
                    "e",
                    "edit",
                    dict(path="east/item", old_text="missing", new_text="wrong"),
                )
            )
        return answer()

    agent, pool = setup(tmp_path, step)
    target = pool.root / "east/item"
    j = await single(agent)
    assert target.read_text() == "unseen" and not j.writes
    assert [r.reason for r in pool.get(j.workspace_id).changes] == [
        "version_conflict",
        "text_mismatch",
    ]


@needs_git
async def test_cancel_while_commit_is_draining(tmp_path, monkeypatch):
    from agent_harness.workspaces import git as api

    root = tmp_path / "repo"
    fixture(root, "B")
    real_finish = api.finish
    entered, release = Event(), Event()

    def delayed(*args):
        result = real_finish(*args)
        entered.set()
        assert release.wait(8)
        return result

    monkeypatch.setattr(api, "finish", delayed)

    async def step(ctx):
        if not outputs(ctx):
            return batch(call("w", "write", dict(path="item", content="keep")))
        return answer()

    agent, pool = setup(tmp_path, step, grant(mode="worktree", files=["item"]))
    async with agent.delegation() as m:
        j = await m.spawn("go", role=DEV, workspace="east")
        assert await asyncio.to_thread(entered.wait, 30)
        cancel = asyncio.create_task(m.cancel(j.agent_id))
        await asyncio.sleep(0)
        assert j.workspace_id in pool.active and not cancel.done()
        release.set()
        assert (await cancel).status == "cancelled"
    h = pool.get(j.workspace_id)
    assert not pool.active and h.resource == "retained"
    assert h.changeset.result_commit == git(h.root, "rev-parse", "HEAD")
    assert h.status == "cancelled" and not (root / "item").exists()
    with pytest.raises(ValueError, match="invalid_changeset"):
        api.validate(root, h, h.changeset)
