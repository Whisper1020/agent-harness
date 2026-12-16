"""SQLite is the sole authority. One short-lived connection per operation."""

import hashlib
import json
import os
import sqlite3
import stat
import unicodedata
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from .types import (
    MemoryBusy,
    MemoryRecord,
    MemorySource,
    MemoryStoreError,
    RevisionConflict,
)

_VERSION = 1
_SCHEMA = (
    """CREATE TABLE memories (
 id TEXT PRIMARY KEY, scope TEXT NOT NULL, scope_id TEXT NOT NULL,
 memory_type TEXT NOT NULL, subject TEXT NOT NULL, content TEXT NOT NULL,
 tags TEXT NOT NULL, pinned INTEGER NOT NULL CHECK(pinned IN (0,1)),
 status TEXT NOT NULL CHECK(status IN ('active','archived','superseded')),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 revision INTEGER NOT NULL CHECK(revision > 0), fingerprint TEXT NOT NULL
) STRICT""",
    """CREATE TABLE memory_sources (
 memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
 position INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(memory_id,position)
) STRICT""",
    """CREATE TABLE memory_changes (
 memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
 operation TEXT NOT NULL, old_revision INTEGER NOT NULL, new_revision INTEGER NOT NULL,
 changed_at TEXT NOT NULL, actor TEXT NOT NULL, PRIMARY KEY(memory_id,new_revision)
) STRICT""",
    """CREATE TABLE memory_tombstones (
 scope_id TEXT NOT NULL, fingerprint TEXT NOT NULL, deleted_at TEXT NOT NULL,
 PRIMARY KEY(scope_id,fingerprint)
) STRICT""",
    """CREATE UNIQUE INDEX memory_content ON memories(scope_id,fingerprint)""",
    """CREATE UNIQUE INDEX active_subject ON memories(scope_id,memory_type,subject) WHERE status='active' AND memory_type!='episodic'""",
    """CREATE INDEX by_scope ON memories(scope_id,status,updated_at DESC,id)""",
)


_EXTRACTION = (
    """CREATE TABLE extraction_runs (
 key TEXT PRIMARY KEY, partition TEXT NOT NULL, origin TEXT NOT NULL, refs TEXT NOT NULL,
 created REAL NOT NULL, state TEXT NOT NULL, owner TEXT, available REAL NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, budget INTEGER NOT NULL DEFAULT 0
) STRICT""",
    """CREATE INDEX extraction_ready ON extraction_runs(partition,state,available,created)""",
    """CREATE TABLE extraction_epochs (scope_id TEXT PRIMARY KEY, epoch INTEGER NOT NULL) STRICT""",
    """CREATE INDEX extraction_body ON memories(scope_id,content)""",
    """CREATE INDEX extraction_owner ON extraction_runs(owner) WHERE owner IS NOT NULL""",
)


def body_key(content):
    normalized = " ".join(unicodedata.normalize("NFKC", content).casefold().split())
    return hashlib.sha256(
        ("auto-body:" + normalized.rstrip(".。!！ ")).encode()
    ).hexdigest()


def _schema(db, initialize):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, _VERSION, 2):
        raise MemoryStoreError("Unsupported memory database version.")
    existing = {
        r[0] for r in db.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL")
    }
    if not version and initialize and not existing:
        for statement in _SCHEMA:
            db.execute(statement)
        db.execute(f"PRAGMA user_version={_VERSION}")
    elif not version or existing != set(
        _SCHEMA + (_EXTRACTION if version == 2 else ())
    ):
        raise MemoryStoreError("Incompatible memory database schema.")


def _prepare(path: Path, write):
    home = Path.home() / ".agent-harness"
    if path.resolve().is_relative_to((home / "sessions").resolve()):
        raise MemoryStoreError("Cannot store memory in the session directory.")
    if path.is_relative_to(home) and (home.is_symlink() or home.is_junction()):
        raise MemoryStoreError("Memory storage links are unsupported.")
    for item in (
        path.parent,
        path,
        *(Path(str(path) + x) for x in ("-journal", "-wal", "-shm")),
    ):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise MemoryStoreError("Memory storage links are unsupported.")
        if item != path.parent and (
            not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
        ):
            raise MemoryStoreError("Expected ordinary database files.")
        if item == path and write and not info.st_mode & 0o222:
            raise MemoryStoreError("Read-only memory database.")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)


class SQLiteStore:
    def __init__(self, path, timeout_ms):
        self.path = path
        self.timeout = timeout_ms / 1000
        self.opened = False

    @contextmanager
    def transaction(self, *, write=False):
        try:
            if self.opened and (not self.path.exists() or not self.path.stat().st_size):
                raise MemoryStoreError("Memory database disappeared or was truncated.")
            _prepare(self.path, write)
            with closing(
                sqlite3.connect(
                    self.path.as_uri() + "?mode=rw",
                    uri=True,
                    timeout=self.timeout,
                    isolation_level=None,
                )
            ) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA trusted_schema=OFF")
                initialize = not self.path.stat().st_size
                db.execute("BEGIN IMMEDIATE" if write or initialize else "BEGIN")
                _schema(db, initialize)
                yield Transaction(db)
                db.commit()
                self.opened = True
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            if code in (sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY):
                raise MemoryBusy("Memory database busy. Retry later.") from None
            if code == sqlite3.SQLITE_READONLY:
                raise MemoryStoreError("Read-only memory database.") from None
            raise MemoryStoreError("Memory database operation failed.") from None
        except OSError:
            raise MemoryStoreError("Cannot access memory storage.") from None


def decode_tags(data):
    try:
        tags = json.loads(data)
        if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
            raise ValueError
        return tags
    except (ValueError, TypeError, RecursionError):
        raise MemoryStoreError("Invalid stored memory tags.") from None


class Transaction:
    def __init__(self, db):
        self.db = db

    def enable_extraction(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] == 1:
            for statement in _EXTRACTION:
                self.db.execute(statement)
            self.db.execute("PRAGMA user_version=2")

    def epoch(self, scope_id):
        row = self.db.execute(
            "SELECT epoch FROM extraction_epochs WHERE scope_id=?", (scope_id,)
        ).fetchone()
        return row[0] if row else 0

    def changed(self, scope_id):
        if self.db.execute("PRAGMA user_version").fetchone()[0] == 2:
            self.db.execute(
                """INSERT INTO extraction_epochs VALUES (?,1)
                ON CONFLICT(scope_id) DO UPDATE SET epoch=epoch+1""",
                (scope_id,),
            )

    def suppress(self, scope_id, digest, stamp):
        self.db.execute(
            "INSERT OR IGNORE INTO memory_tombstones VALUES (?,?,?)",
            (scope_id, digest, stamp),
        )
        self.changed(scope_id)

    def record(self, row):
        try:
            values = dict(row)
            values.pop("fingerprint")
            values["tags"] = decode_tags(values["tags"])
            values["pinned"] = bool(values["pinned"])
            for name in ("created_at", "updated_at"):
                values[name] = datetime.fromisoformat(values[name])
            values["sources"] = tuple(
                MemorySource.model_validate_json(r[0])
                for r in self.db.execute(
                    "SELECT data FROM memory_sources WHERE memory_id=? ORDER BY position",
                    (row["id"],),
                )
            )
            return MemoryRecord.model_validate(values)
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise MemoryStoreError("Invalid stored memory record.") from None

    def rows(self, scopes, *, status=None, tag=None, limit=None, offset=0, **filters):
        where = ["scope=?", "scope_id=?"]
        params = []
        for field, value in dict(filters, status=status).items():
            if field not in (
                "id",
                "status",
                "memory_type",
                "subject",
                "pinned",
                "fingerprint",
            ):
                raise ValueError("Invalid filter.")
            if value is not None:
                where.append(field + "=?")
                params.append(value)
        # SQLite cannot infer this partial-index predicate from a bound type.
        if filters.get("subject") is not None and filters.get("memory_type") in (
            "semantic",
            "procedural",
        ):
            where.append("memory_type!='episodic'")
        if tag is not None:
            where.append(
                "EXISTS (SELECT 1 FROM json_each(memories.tags) WHERE value=?)"
            )
            params.append(tag)
        # Merge the two ordered index scans instead of sorting all matching bodies.
        select = "SELECT * FROM memories WHERE " + " AND ".join(where)
        sql = (
            " UNION ALL ".join(select for _ in scopes) + " ORDER BY updated_at DESC,id"
        )
        params = [v for kind, key in scopes for v in (kind, key, *params)]
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        return self.db.execute(sql, params)

    def get(self, scopes, **filters):
        row = self.rows(scopes, limit=1, **filters).fetchone()
        return self.record(row) if row else None

    def revisions(self, scopes, keys):
        found = set()
        for start in range(0, len(keys), 200):
            chunk = keys[start : start + 200]
            values = ",".join("(?)" for _ in chunk)
            bounds = " OR ".join("(scope=? AND scope_id=?)" for _ in scopes)
            # Drive the lookup by the small key list, even on large active scopes.
            rows = self.db.execute(
                f"""WITH wanted(key) AS (VALUES {values})
                SELECT id, revision, scope, scope_id FROM wanted
                CROSS JOIN memories ON id=wanted.key
                WHERE status='active' AND ({bounds})""",
                [*chunk, *(v for pair in scopes for v in pair)],
            )
            found.update(tuple(row) for row in rows)
        return found

    def blocked(self, scope_id, fingerprint):
        return (
            self.db.execute(
                "SELECT 1 FROM memory_tombstones WHERE scope_id=? AND fingerprint=?",
                (scope_id, fingerprint),
            ).fetchone()
            is not None
        )

    def restore(self, scope_id, fingerprint):
        self.db.execute(
            "DELETE FROM memory_tombstones WHERE scope_id=? AND fingerprint=?",
            (scope_id, fingerprint),
        )

    def save(self, record, fingerprint, operation, actor):
        self.changed(record.scope_id)
        data = record.model_dump(mode="json", exclude={"sources"})
        data["tags"] = json.dumps(data["tags"], ensure_ascii=False)
        data["fingerprint"] = fingerprint
        data["previous"] = record.revision - 1
        if record.revision == 1:
            self.db.execute(
                """INSERT INTO memories VALUES (
                :id,:scope,:scope_id,:memory_type,:subject,:content,:tags,:pinned,
                :status,:created_at,:updated_at,:revision,:fingerprint)""",
                data,
            )
        else:
            cursor = self.db.execute(
                """UPDATE memories SET subject=:subject,content=:content,
                tags=:tags,pinned=:pinned,status=:status,updated_at=:updated_at,
                revision=:revision,fingerprint=:fingerprint
                WHERE id=:id AND scope=:scope AND scope_id=:scope_id AND revision=:previous""",
                data,
            )
            if not cursor.rowcount:
                raise RevisionConflict("Memory revision changed.")
            self.db.execute(
                "DELETE FROM memory_sources WHERE memory_id=?", (data["id"],)
            )
        self.db.executemany(
            "INSERT INTO memory_sources VALUES (?,?,?)",
            (
                (data["id"], i, s.model_dump_json())
                for i, s in enumerate(record.sources)
            ),
        )
        self.db.execute(
            "INSERT INTO memory_changes VALUES (?,?,?,?,?,?)",
            (
                data["id"],
                operation,
                data["previous"],
                record.revision,
                data["updated_at"],
                actor,
            ),
        )

    def forget(self, record, fingerprint, deleted_at):
        self.suppress(record.scope_id, body_key(record.content), deleted_at.isoformat())
        cursor = self.db.execute(
            "DELETE FROM memories WHERE id=? AND scope=? AND scope_id=? AND revision=?",
            (str(record.id), record.scope, record.scope_id, record.revision),
        )
        if not cursor.rowcount:
            raise RevisionConflict("Memory revision changed.")
        self.db.execute(
            "INSERT OR REPLACE INTO memory_tombstones VALUES (?,?,?)",
            (record.scope_id, fingerprint, deleted_at.isoformat()),
        )
