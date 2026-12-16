"""Public SDK contracts and workspace isolation."""

import os
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from agent_harness.config import load_config
from agent_harness.core.workspace import workspace_id
from agent_harness.memory import (
    MemoryAccessError,
    MemoryCandidate,
    MemoryConfig,
    MemoryManager,
    MemoryNotFound,
    MemoryRecord,
    MemoryScope,
    MemorySource,
    MemoryType,
    MemoryValidationError,
    RevisionConflict,
)
from agent_harness.session.storage import workspace_dir


def candidate(**kw):
    return MemoryCandidate(
        **(
            dict(
                subject="tool_exposure.default",
                content="默认使用 Direct。",
                memory_type=MemoryType.SEMANTIC,
            )
            | kw
        )
    )


def manager(tmp, workspace=None, profile="default", **kw):
    return MemoryManager(
        config=MemoryConfig(enabled=True, storage_path=tmp / "memory.db", **kw),
        workspace=workspace or tmp,
        profile=profile,
    )


@pytest.mark.parametrize(
    "kw",
    [
        dict(subject=" "),
        dict(subject="x" * 257),
        dict(content="\t"),
        dict(content="界" * 5462),
        dict(content=1),
        dict(content="aaa\x00"),
        dict(tags=["foo", "FOO"]),
        dict(tags=["x" * 65]),
        dict(tags=[" "]),
        dict(tags=[str(i) for i in range(17)]),
        dict(tags="api"),
        dict(tags=[1]),
        dict(memory_type="invalid"),
        dict(memory_type=b"semantic"),
        dict(sources=[]),
        dict(sources=[MemorySource()] * 33),
        dict(sources=[{"kind": "model"}]),
        dict(sources=[{"kind": "session", "entry_id": "incomplete"}]),
        dict(sources=[{"kind": "sdk", "session_id": "unexpected"}]),
        dict(sources=[{"created_at": datetime(2001, 1, 1)}]),
        dict(revision=1),
        dict(id=uuid4()),
        dict(status="active"),
        dict(scope="user"),
    ],
)
def test_invalid_candidate(kw):
    with pytest.raises(ValidationError):
        candidate(**kw)


def test_multiline_source_rejected():
    with pytest.raises(ValidationError):
        MemorySource(
            kind="session", session_id="s", entry_id="e", message_id="msg\n# heading"
        )


def test_record_and_snapshot(tmp_path):
    source = MemorySource(
        kind="user",
        created_at=datetime(2025, 1, 1, tzinfo=timezone(timedelta(hours=8))),
    )
    c = candidate(content="a" * 16384, sources=[source, source])
    with manager(tmp_path) as m:
        r = m.remember(c, scope=MemoryScope.PROJECT).record
        assert r.sources == (source,) and source.created_at.tzinfo == UTC
        assert isinstance(r.id, UUID) and r.created_at.tzinfo == UTC and r.revision == 1
        with pytest.raises(ValidationError):
            r.content = "overwrite"
        assert m.get(str(r.id)) == r
        for invalid in (
            dict(revision=0),
            dict(revision=True),
            dict(updated_at=datetime(2020, 1, 1)),
            dict(updated_at=r.created_at - timedelta(days=1)),
            dict(status="unknown"),
            dict(scope="session"),
        ):
            with pytest.raises(ValidationError):
                MemoryRecord.model_validate(r.model_dump() | invalid)


def test_trusted_configuration_and_laziness(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    path = tmp_path / "memory" / "state.db"
    db = tmp_path / ".agent-harness" / "memory" / "memory.db"
    source = Path("config.example.toml").read_text(encoding="utf8")
    cfg = tmp_path / "config.toml"

    def load(extra):
        cfg.write_text(source + "\n[memory]\n" + extra, encoding="utf8")
        return load_config(cfg).memory

    assert not load("").enabled
    with MemoryManager() as m, pytest.raises(MemoryAccessError):
        m.get(uuid4())
    settings = load(
        f'enabled=true\nstorage_path="{path.as_posix()}"\nproject_scope=false'
    )
    with MemoryManager(config=settings):
        pass
    assert not path.parent.exists() and not db.parent.exists()
    with MemoryManager(config=settings) as m:
        m.remember(candidate(), scope="user")
    assert path.is_file() and not db.parent.exists()
    with MemoryManager(config=MemoryConfig(enabled=True)) as m:
        m.remember(candidate(), scope="user")
    assert db.exists()
    for invalid in (
        'enabled="yes"',
        "auto_extract=true",
        'storage_path="local.db"',
        'storage_path="/tmp/x.jsonl"',
        "busy_timeout_ms=0",
    ):
        with pytest.raises(ValueError):
            load(invalid)


def test_scope_and_id_guards(tmp_path):
    other = tmp_path / "B"
    other.mkdir()
    a = manager(tmp_path)
    b = manager(tmp_path, other)
    shared = a.remember(candidate(), scope="user").record
    private = a.remember(
        candidate(content="Only A_private_439"), scope="project"
    ).record
    b.remember(candidate(content="Only B"), scope="project")
    assert (
        b.get(shared.id) == shared and b.get(private.id, include_inactive=True) is None
    )
    assert a.search("A_private_439") == (private,)
    assert not b.search("A_private_439") and not b.search(
        "A_private_439", scope="project"
    )
    assert "Only A" not in b.export_markdown() and "Only B" not in a.export_markdown()
    for operation in [
        b.archive,
        b.pin,
        b.supersede,
        b.forget,
        lambda i, **k: b.update(i, {"pinned": True}, **k),
    ]:
        with pytest.raises(MemoryNotFound):
            operation(private.id, expected_revision=1)
    assert a.get(private.id) == private
    assert not manager(tmp_path, profile="different").list_memories()
    for scope, disabled, forbidden in [
        ("user", dict(user_scope=False), shared),
        ("project", dict(project_scope=False), private),
    ]:
        m = manager(tmp_path, **disabled)
        assert m.get(forbidden.id) is None and forbidden not in m.list_memories()
        with pytest.raises(MemoryNotFound):
            m.forget(forbidden.id, expected_revision=1)
        with pytest.raises(MemoryAccessError):
            m.export_markdown(scope=scope)
        with pytest.raises(MemoryAccessError):
            m.remember(candidate(), scope=scope)
    for bad in ("session", None, "", True):
        with pytest.raises(MemoryValidationError):
            a.remember(candidate(), scope=bad)


def test_path_identity(tmp_path, monkeypatch):
    folder = tmp_path / "Project"
    folder.mkdir()
    monkeypatch.chdir(tmp_path)
    r = manager(tmp_path, "Project").remember(candidate(), scope="project").record
    assert workspace_dir(tmp_path, "Project").name == workspace_id(folder)
    assert manager(tmp_path, folder / ".").get(r.id) == r
    if os.name == "nt":
        assert manager(tmp_path, folder.as_posix().swapcase()).get(r.id) == r
    else:
        assert workspace_id("project") != workspace_id(folder)


def test_resolved_alias(tmp_path):
    folder = tmp_path / "source"
    folder.mkdir()
    link = tmp_path / "alias"
    try:
        link.symlink_to(folder, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi

        _winapi.CreateJunction(str(folder), str(link))
    try:
        r = manager(tmp_path, folder).remember(candidate(), scope="project").record
        assert manager(tmp_path, link).get(r.id) == r
    finally:
        if link.is_symlink():
            link.unlink()
        else:
            link.rmdir()


@pytest.mark.parametrize("kind", list(MemoryType))
def test_duplicate_and_conflict(tmp_path, kind):
    m = manager(tmp_path)
    c = candidate(memory_type=kind, content="  Python 3.12\r\nD:/A  ")
    r = m.remember(c, scope="project")
    assert r.action == "added"
    same = candidate(memory_type=kind, content="Python 3.12\nD:/A")
    assert m.remember(same, scope="project").action == "unchanged"
    merged = m.remember(
        same.model_copy(update={"sources": (MemorySource(kind="user"),)}),
        scope="project",
    )
    assert merged.action == "merged" and len(merged.record.sources) == 2
    assert merged.record.revision == 2 and merged.record.content == c.content
    changed = m.remember(
        candidate(memory_type=kind, content="Python 3.12\nD:/a"), scope="project"
    )
    assert changed.action == ("added" if kind == MemoryType.EPISODIC else "conflict")
    assert m.get(r.record.id) == merged.record


def test_versions_updates(tmp_path):
    a, b = manager(tmp_path), manager(tmp_path)
    r = a.remember(candidate(), scope="project").record
    assert b.get(r.id).revision == 1
    assert a.update(r.id, {"tags": []}, expected_revision=1).action == "unchanged"
    change = a.update(
        r.id, {"tags": ["tools"], "content": "Direct v2"}, expected_revision=1
    )
    assert change.action == "updated" and change.record.revision == 2
    for op in (b.archive, b.forget, b.supersede, b.pin):
        with pytest.raises(RevisionConflict):
            op(r.id, expected_revision=1)
    with pytest.raises(RevisionConflict):
        b.update(r.id, {"content": "stale"}, expected_revision=1)
    for field in [
        "scope",
        "scope_id",
        "revision",
        "status",
        "sources",
        "memory_type",
        "id",
    ]:
        with pytest.raises(MemoryValidationError):
            a.update(r.id, {field: "user"}, expected_revision=2)
    with pytest.raises(ValidationError):
        b.update(r.id, {"content": ""}, expected_revision=2)
    other = a.remember(candidate(subject="other"), scope="project").record
    assert (
        b.update(r.id, {"subject": other.subject}, expected_revision=2).action
        == "conflict"
    )
    assert b.get(r.id) == change.record


@pytest.mark.parametrize("status", ["archived", "superseded"])
def test_inactive(tmp_path, status):
    m = manager(tmp_path)
    c = candidate()
    r = m.remember(c, scope="user").record
    p = m.pin(r.id, expected_revision=1)
    assert m.list_memories(pinned=True) == (p.record,)
    op = m.archive if status == "archived" else m.supersede
    old = op(r.id, expected_revision=2).record
    assert old.status == status and not old.pinned
    assert m.get(r.id) is None and m.get(r.id, include_inactive=True) == old
    assert m.search("Direct", status=status) == (old,) and m.list_memories(
        status=status
    ) == (old,)
    assert not m.search("Direct") and c.content not in m.export_markdown()
    assert m.remember(c, scope="user").action == "blocked"
    with pytest.raises(MemoryValidationError):
        op(r.id, expected_revision=3)
    assert m.forget(r.id, expected_revision=3).action == "forgotten"


@pytest.mark.parametrize(
    "value",
    [
        "sk-" + "a" * 30,
        "测试密钥sk-" + "a" * 30,
        "ghp_" + "x" * 24,
        "Bearer " + "a" * 30,
        "-----BEGIN " + "RSA PRIVATE KEY-----",
        "api_key=" + "test" * 8,
    ],
)
def test_sensitive(tmp_path, value):
    m = manager(tmp_path)
    r = m.remember(candidate(), scope="project").record
    for key in ("content", "subject", "tags"):
        change = {key: [value] if key == "tags" else value}
        with pytest.raises(MemoryValidationError) as err:
            m.remember(candidate(**change), scope="project")
        assert value not in str(err.value)
        with pytest.raises(MemoryValidationError):
            m.update(r.id, change, expected_revision=1)
    assert m.get(r.id) == r
