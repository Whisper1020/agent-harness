"""Explicit, scope-bound operations. No automatic model or history access."""

import hashlib
import json
from pathlib import Path
from uuid import UUID, uuid4

from agent_harness.core.workspace import workspace_id

from .config import MemoryConfig
from .retrieval import markdown, ranked
from .store import SQLiteStore, body_key
from .types import (
    MemoryAccessError,
    MemoryCandidate,
    MemoryNotFound,
    MemoryRecord,
    MemoryResult,
    MemoryScope,
    MemoryStatus,
    MemoryType,
    MemoryValidationError,
    RevisionConflict,
    check_sensitive,
    distinct,
    now,
)


def _digest(*fields):
    return hashlib.sha256(
        json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _fingerprint(candidate):
    text = candidate.content.strip().replace("\r\n", "\n").replace("\r", "\n")
    return _digest(candidate.memory_type, candidate.subject, text)


def _enum(cls, value):
    if isinstance(value, str):
        try:
            return cls(value)
        except ValueError:
            pass
    raise MemoryValidationError("Invalid memory filter or scope.")


def _id(value):
    if isinstance(value, UUID):
        return str(value)
    try:
        if not isinstance(value, str):
            raise ValueError
        return str(UUID(value))
    except ValueError:
        raise MemoryValidationError("Expected a memory UUID.") from None


def _evidence(candidate, workspace, session):
    for source in candidate.sources:
        if source.kind != "session":
            continue
        from agent_harness.session import SessionError, SessionManager

        if (
            not isinstance(session, SessionManager)
            or session.id != source.session_id
            or workspace_id(session.cwd) != workspace
        ):
            raise MemoryAccessError("Expected an open session from this workspace.")
        try:
            entry = session.get_entry(source.entry_id)
            index = session.entry_index(entry.id)
        except (SessionError, ValueError, OSError, AttributeError):
            raise MemoryValidationError("Cannot verify session reference.") from None
        if source.tool_call_id:
            from agent_harness.core.messages import ToolCallBlock

            if not any(
                isinstance(b, ToolCallBlock)
                and b.id == source.tool_call_id
                and b.name == "write_memory"
                for b in getattr(entry.message, "content", ())
            ):
                raise MemoryValidationError("Tool reference mismatch.")
        if (index.type, index.message_id, index.run_id) != (
            "message",
            source.message_id,
            source.run_id,
        ):
            raise MemoryValidationError("Session reference mismatch.")


def _candidate(value, workspace, session):
    if type(value) is not MemoryCandidate:
        raise MemoryValidationError("Expected MemoryCandidate.")
    checked = MemoryCandidate.model_validate(value)
    check_sensitive(checked)
    _evidence(checked, workspace, session)
    return checked


class MemoryManager:
    """Synchronous SDK. Construction is inert until the first explicit operation."""

    def __init__(
        self,
        *,
        workspace=None,
        profile="default",
        config=None,
        actor="sdk",
        extraction_allowed=None,
    ):
        # An application can veto background access but never grant new privileges.
        self.extraction_allowed = extraction_allowed
        cfg = MemoryConfig() if config is None else MemoryConfig.model_validate(config)
        if (
            actor not in ("sdk", "user")
            or not isinstance(profile, str)
            or not profile.strip()
            or len(profile) > 128
        ):
            raise MemoryValidationError("Invalid memory profile or actor.")
        self._config = cfg
        self._actor = actor
        self._closed = False
        self._scopes = {}
        self._workspace = None
        if cfg.enabled and cfg.user_scope:
            self._scopes[MemoryScope.USER] = _digest("user", profile)
        if cfg.enabled and cfg.project_scope and workspace is not None:
            directory = Path(workspace).resolve(strict=True)
            if not directory.is_dir():
                raise MemoryValidationError("Expected project directory.")
            self._workspace = workspace_id(directory)
            self._scopes[MemoryScope.PROJECT] = _digest(
                "project", profile, self._workspace
            )
        self._store = SQLiteStore(
            cfg.storage_path or Path.home() / ".agent-harness" / "memory" / "memory.db",
            cfg.busy_timeout_ms,
        )

    @property
    def config(self):
        return self._config

    @property
    def scopes(self):
        return () if self._closed else tuple(self._scopes)

    @property
    def has_workspace(self):
        return self._workspace is not None

    def check_workspace(self, cwd):
        if self._workspace and self._workspace != workspace_id(cwd):
            raise MemoryAccessError("Memory workspace mismatch.")

    def created_automatically(self, memory_id):
        scopes = self._allowed()
        with self._store.transaction() as tx:
            row = tx.rows(scopes, id=_id(memory_id), limit=1).fetchone()
            if not row:
                return False
            return (
                tx.db.execute(
                    """SELECT 1 FROM memory_changes
                WHERE memory_id=? AND new_revision=1 AND actor='automatic'""",
                    (row["id"],),
                ).fetchone()
                is not None
            )

    def valid_revisions(self, ids):
        """One read transaction. Return only visible active identity metadata."""
        scopes = self._allowed()
        keys = list(dict.fromkeys(_id(i) for i in ids))
        if not keys:
            return set()
        with self._store.transaction() as tx:
            return tx.revisions(scopes, keys)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._closed = True

    def _allowed(self, scope=None):
        if self._closed or not self._scopes:
            raise MemoryAccessError("Memory disabled, unbound or closed.")
        if scope is None:
            return tuple(self._scopes.items())
        scope = _enum(MemoryScope, scope)
        if scope not in self._scopes:
            raise MemoryAccessError("Memory scope disabled or unbound.")
        return ((scope, self._scopes[scope]),)

    def remember(self, candidate, *, scope, session=None):
        return self.remember_many([candidate], scope=scope, session=session)[0]

    def remember_again(self, candidate, *, scope, session=None):
        """Explicitly permit re-creation of this exact forgotten value."""
        binding = self._allowed(_enum(MemoryScope, scope))[0]
        checked = _candidate(candidate, self._workspace, session)
        with self._store.transaction(write=True) as tx:
            return self._add(tx, binding, checked, restore=True)

    def remember_many(self, candidates, *, scope, session=None):
        binding = self._allowed(_enum(MemoryScope, scope))[0]
        if not isinstance(candidates, (list, tuple)) or not 1 <= len(candidates) <= 100:
            raise MemoryValidationError("Expected 1 to 100 candidates.")
        items = [_candidate(c, self._workspace, session) for c in candidates]
        with self._store.transaction(write=True) as tx:
            return tuple(self._add(tx, binding, c) for c in items)

    def _add(self, tx, binding, c, restore=False, *, automatic=False):
        scope, key = binding
        digest = _fingerprint(c)
        if tx.blocked(key, digest) and not restore:
            return MemoryResult(action="blocked")
        prior = tx.get((binding,), fingerprint=digest)
        if prior and automatic:
            return MemoryResult(action="unchanged")
        if prior:
            if prior.status != MemoryStatus.ACTIVE:
                return MemoryResult(action="blocked")
            sources = distinct((*prior.sources, *c.sources))
            if sources == prior.sources:
                return MemoryResult(action="unchanged", record=prior)
            return self._replace(tx, prior, {"sources": sources}, "merged")

        if c.memory_type != MemoryType.EPISODIC:
            current = tx.get(
                (binding,),
                status="active",
                subject=c.subject,
                memory_type=c.memory_type,
            )
            if current:
                return MemoryResult(action="conflict", record=current)
        if restore:
            tx.restore(key, digest)
        stamp = now()
        record = MemoryRecord(
            **c.model_dump(),
            id=uuid4(),
            scope=scope,
            scope_id=key,
            status=MemoryStatus.ACTIVE,
            pinned=False,
            created_at=stamp,
            updated_at=stamp,
            revision=1,
        )
        tx.save(
            record,
            digest,
            "remember_again" if restore else "added",
            "automatic" if automatic else self._actor,
        )
        return MemoryResult(action="added", record=record)

    def get(self, memory_id, *, include_inactive=False):
        if type(include_inactive) is not bool:
            raise MemoryValidationError("Expected boolean include_inactive.")
        scopes = self._allowed()
        key = _id(memory_id)
        with self._store.transaction() as tx:
            return tx.get(scopes, id=key, status=None if include_inactive else "active")

    def _replace(self, tx, current, changes, action):
        record = MemoryRecord.model_validate(current.model_dump() | changes)
        if record == current:
            return MemoryResult(action="unchanged", record=current)
        digest = _fingerprint(record)
        if action == "updated":
            check_sensitive(record)
            if tx.blocked(record.scope_id, digest):
                return MemoryResult(action="blocked")
            binding = ((current.scope, current.scope_id),)
            match = tx.get(binding, fingerprint=digest)
            if not match and current.memory_type != MemoryType.EPISODIC:
                match = tx.get(
                    binding,
                    status="active",
                    subject=record.subject,
                    memory_type=current.memory_type,
                )
            if match and match.id != current.id:
                return MemoryResult(action="conflict")
        record = MemoryRecord.model_validate(
            record.model_dump()
            | dict(
                revision=current.revision + 1, updated_at=max(current.updated_at, now())
            )
        )
        if record.content != current.content:
            # An edit withdraws the old wording from automatic learning too.
            tx.suppress(current.scope_id, body_key(current.content), now().isoformat())
        tx.save(record, digest, action, self._actor)
        return MemoryResult(action=action, record=record)

    def _modify(self, memory_id, expected, action, changes=None):
        scopes = self._allowed()
        key = _id(memory_id)
        if type(expected) is not int or expected < 1:
            raise MemoryValidationError("Expected a positive integer revision.")
        with self._store.transaction(write=True) as tx:
            current = tx.get(scopes, id=key)
            if current is None:
                raise MemoryNotFound("Memory not found.")
            if current.revision != expected:
                raise RevisionConflict("Memory revision changed.")
            if action == "forgotten":
                tx.forget(current, _fingerprint(current), now())
                return MemoryResult(action=action)
            if current.status != MemoryStatus.ACTIVE:
                raise MemoryValidationError("Inactive memories cannot be modified.")
            return self._replace(tx, current, changes, action)

    def update(self, memory_id, changes, *, expected_revision):
        if type(changes) is not dict or changes.keys() - {
            "subject",
            "content",
            "tags",
            "pinned",
        }:
            raise MemoryValidationError("Unsupported memory update.")
        return self._modify(memory_id, expected_revision, "updated", changes)

    def pin(self, memory_id, pinned=True, *, expected_revision):
        return self.update(
            memory_id, {"pinned": pinned}, expected_revision=expected_revision
        )

    def archive(self, memory_id, *, expected_revision):
        return self._modify(
            memory_id,
            expected_revision,
            "archived",
            dict(status=MemoryStatus.ARCHIVED, pinned=False),
        )

    def supersede(self, memory_id, *, expected_revision):
        return self._modify(
            memory_id,
            expected_revision,
            "superseded",
            dict(status=MemoryStatus.SUPERSEDED, pinned=False),
        )

    def forget(self, memory_id, *, expected_revision):
        return self._modify(memory_id, expected_revision, "forgotten")

    def _query(
        self,
        *,
        scope=None,
        memory_type=None,
        subject=None,
        tag=None,
        status="active",
        pinned=None,
        limit,
        offset=0,
        query=None,
    ):
        scopes = self._allowed(scope)
        if (
            type(limit) is not int
            or not 1 <= limit <= 200
            or type(offset) is not int
            or not 0 <= offset < 2**63
        ):
            raise MemoryValidationError("Expected limit 1–200 and nonnegative offset.")
        if pinned is not None and type(pinned) is not bool:
            raise MemoryValidationError("Expected boolean pinned.")
        for field, size in ((subject, 256), (tag, 64)):
            if field is not None and (
                not isinstance(field, str) or not field.strip() or len(field) > size
            ):
                raise MemoryValidationError("Invalid filter.")
        filters = dict(
            status=_enum(MemoryStatus, status),
            memory_type=None if memory_type is None else _enum(MemoryType, memory_type),
            subject=subject,
            tag=tag,
            pinned=pinned,
        )
        with self._store.transaction() as tx:
            if query is None:
                rows = tx.rows(scopes, limit=limit, offset=offset, **filters)
            else:
                rows = ranked(tx.rows(scopes, **filters), query, limit)
            return tuple(tx.record(r) for r in rows)

    def list_memories(
        self,
        *,
        scope=None,
        memory_type=None,
        subject=None,
        tag=None,
        status="active",
        pinned=None,
        limit=50,
        offset=0,
    ):
        return self._query(
            scope=scope,
            memory_type=memory_type,
            subject=subject,
            tag=tag,
            status=status,
            pinned=pinned,
            limit=limit,
            offset=offset,
        )

    def search(
        self,
        query,
        *,
        scope=None,
        memory_type=None,
        subject=None,
        tag=None,
        status="active",
        pinned=None,
        limit=10,
    ):
        if not isinstance(query, str) or len(query) > 256:
            raise MemoryValidationError("Expected a query of at most 256 characters.")
        if not query.strip() or "\x00" in query:
            raise MemoryValidationError("Expected a nonempty text query.")
        return self._query(
            scope=scope,
            memory_type=memory_type,
            subject=subject,
            tag=tag,
            status=status,
            pinned=pinned,
            limit=limit,
            query=query,
        )

    def export_markdown(self, *, scope=None):
        scopes = self._allowed(scope)
        with self._store.transaction() as tx:
            return markdown(tx.record(r) for r in tx.rows(scopes, status="active"))
