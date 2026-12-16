"""Durable references and short, fenced transactions in the memory database."""

import json
import time
from contextlib import closing, nullcontext
from uuid import uuid4

from agent_harness.core.messages import UserMessage
from agent_harness.session.entries import MessageEntry, RunEnd
from agent_harness.session.storage import Location, Log, session_path, workspace_dir

from .extraction import eligible
from .manager import _digest
from .store import body_key
from .types import MemorySource, now


def position(loc):
    return [loc.offset, loc.length, loc.digest.hex()]


def work_key(scope, refs):
    return _digest(scope, [(mid, loc[2]) for _, mid, loc in refs["items"]])


def reference(session, run_id, messages):
    items = []
    for message in messages:
        node = session.message_index(message.id)
        if node.run_id != run_id or node.label != "user":
            raise ValueError("Mismatched source.")
        items.append([node.id, message.id, position(node.location)])
    return dict(
        session=session.id,
        run=run_id,
        items=items,
        end=position(session.log.last_write),
    )


def read_evidence(session, refs, secrets):
    sid = refs["session"]
    path = session_path(workspace_dir(session.home, session.cwd), sid)
    # Never seek the foreground descriptor or freeze the writer on an auxiliary error.
    current = sid == session.id
    lock = nullcontext() if current else closing(Log(path, create=False))
    if current and (session.log.frozen or session.log.closed or session.run_id):
        raise ValueError("Active session.")

    with lock, path.open("rb") as stream:

        def read(pos):
            offset, size, digest = pos
            if not (0 < size <= 131072):
                raise ValueError("Oversized record.")
            stream.seek(offset)
            data = stream.read(size)
            if Location.of(offset, data) != Location(
                offset, size, bytes.fromhex(digest)
            ):
                raise ValueError("Changed record.")
            return json.loads(data)

        end = RunEnd.model_validate(read(refs["end"]))
        if end.run_id != refs["run"] or end.reason != "completed":
            raise ValueError("Uncommitted run.")
        result = {}
        for entry_id, mid, loc in refs["items"]:
            entry = MessageEntry.model_validate(read(loc))
            msg = entry.message
            if (
                entry.id != entry_id
                or entry.run_id != end.run_id
                or loc[0] + loc[1] > refs["end"][0]
                or not isinstance(msg, UserMessage)
                or msg.id != mid
                or len(msg.content) != 1
            ):
                raise ValueError("Invalid evidence.")
            text = msg.content[0].text
            if eligible(text, secrets):
                result[mid] = (
                    text,
                    MemorySource(
                        kind="session",
                        session_id=sid,
                        entry_id=entry.id,
                        message_id=mid,
                        run_id=end.run_id,
                    ),
                )
        return result


class Changed(Exception):
    """A concurrent write requires a fresh assessment, never a silent done."""


class Progress:
    def __init__(self, memory, partition):
        self.memory = memory
        self.binding = memory._allowed("project")[0]
        self.partition = partition
        # A foreground run and startup may share the same Windows wall-clock tick.
        self.origin = uuid4().hex
        self.scope = self.binding[1]
        self.transaction = memory._store.transaction

    def _withdraw(self, tx, request):
        # Partition contains provider and permissions. Withdrawal follows the
        # original session across those changes, but never another profile.
        rows = tx.db.execute(
            """SELECT key,refs FROM extraction_runs
            WHERE state IN ('pending','active','oversized')
            AND CASE WHEN json_valid(refs) THEN json_extract(refs,'$.session') END=?""",
            (request["withdraw"],),
        )
        for row in rows:
            try:
                source = json.loads(row["refs"])
                if (
                    source["end"][0] >= request["before"]
                    or work_key(self.scope, source) != row["key"]
                ):
                    continue
            except (KeyError, ValueError, IndexError, TypeError):
                continue
            tx.db.execute(
                """UPDATE extraction_runs SET state='revoked',owner=NULL,refs='{}'
                    WHERE key=?""",
                (row["key"],),
            )
        tx.changed(self.scope)

    def persist(self, items):
        with self.transaction(write=True) as tx:
            if (
                self.partition is None
                and tx.db.execute("PRAGMA user_version").fetchone()[0] != 2
            ):
                return
            tx.enable_extraction()
            for created, refs, denied in items:
                for digest in denied:
                    tx.suppress(self.scope, digest, now().isoformat())
                if refs and "withdraw" in refs:
                    self._withdraw(tx, refs)
                elif refs:
                    # Fork copies the original message IDs. Branch-local commits get fresh IDs.
                    key = work_key(self.scope, refs)
                    tx.db.execute(
                        """INSERT OR IGNORE INTO extraction_runs
                        (key,partition,origin,refs,created,state,available) VALUES (?,?,?,?,?,'pending',0)""",
                        (key, self.partition, self.origin, json.dumps(refs), created),
                    )

    def claim(self, limit, timeout, *, startup=None, force=False, budget=8000):
        with self.transaction(write=True) as tx:
            tx.enable_extraction()
            if startup:
                tx.db.execute(
                    """UPDATE extraction_runs SET state='pending'
                    WHERE rowid IN (SELECT rowid FROM extraction_runs WHERE partition=?
                    AND state='oversized' AND budget<? LIMIT ?)""",
                    (self.partition, budget, limit),
                )
            stamp = time.time()
            rows = tx.db.execute(
                """SELECT key,refs,attempts,state FROM extraction_runs
                WHERE partition=? AND state IN ('pending','active') AND available<=?
                AND created<=? AND origin<>? ORDER BY created,rowid LIMIT ?""",
                (
                    self.partition,
                    stamp,
                    startup if startup is not None else stamp,
                    self.origin if startup is not None else "",
                    limit,
                ),
            ).fetchall()
            if not rows or (
                len(rows) < limit
                and not startup
                and not force
                and not any(r["attempts"] for r in rows)
            ):
                return None
            owner = uuid4().hex
            tx.db.executemany(
                """UPDATE extraction_runs SET state='active',owner=?,available=?
                WHERE key=?""",
                [(owner, stamp + 2 * timeout + 30, r["key"]) for r in rows],
            )
            return owner, tx.epoch(self.scope), rows

    def filter_known(self, payload, stats):
        # A quote must match the entire message. Known exact matches and
        # suppressions therefore need no model request, even to extract them.
        keep = []
        with self.transaction() as tx:
            for item in payload:
                text = item["text"]
                if tx.blocked(self.scope, body_key(text)):
                    stats.rejected += 1
                elif tx.db.execute(
                    "SELECT 1 FROM memories WHERE scope_id=? AND content=?",
                    (self.scope, text),
                ).fetchone():
                    stats.duplicates += 1
                else:
                    keep.append(item)
        return keep

    def release(self, owner, keys, state="pending", delay=0, budget=0):
        with self.transaction(write=True) as tx:
            tx.db.executemany(
                """UPDATE extraction_runs SET state=?,owner=NULL,available=?,budget=?
                WHERE key=? AND owner=?""",
                [(state, time.time() + delay, budget, key, owner) for key in keys],
            )

    def check_claim(self, owner, keys, epoch):
        with self.transaction() as tx:
            if tx.epoch(self.scope) != epoch:
                raise Changed
            live = {
                row[0]
                for row in tx.db.execute(
                    "SELECT key FROM extraction_runs WHERE owner=? AND available>?",
                    (owner, time.time()),
                )
            }
            return bool(keys) and live == set(keys)

    def retry_changed(self, owner):
        with self.transaction(write=True) as tx:
            tx.db.execute(
                """UPDATE extraction_runs SET owner=NULL,attempts=attempts+1,
                state=CASE WHEN attempts>=2 THEN 'failed' ELSE 'pending' END,
                available=CASE WHEN attempts=0 THEN 0 ELSE ? END WHERE owner=?""",
                (time.time() + 5, owner),
            )

    def fail(self, owner):
        with self.transaction(write=True) as tx:
            tx.db.execute(
                """UPDATE extraction_runs SET attempts=attempts+1,owner=NULL,
                state=CASE WHEN attempts>=2 THEN 'failed' ELSE 'pending' END,
                available=?+5*(1<<attempts) WHERE owner=?""",
                (time.time(), owner),
            )

    def finish(self, owner, epoch, keys, candidates, guard):
        added = 0
        with self.transaction(write=True) as tx:
            active = {
                r[0]
                for r in tx.db.execute(
                    "SELECT key FROM extraction_runs WHERE owner=? AND available>?",
                    (owner, time.time()),
                )
            }
            if not keys or active != set(keys):
                raise ValueError("Lost claim.")
            guard()
            cfg = self.memory.config
            if cfg.extraction.auto_add and cfg.write_policy != "disabled":
                if candidates and tx.epoch(self.scope) != epoch:
                    raise Changed
                for c in candidates:
                    if not tx.blocked(self.scope, body_key(c.content)):
                        result = self.memory._add(tx, self.binding, c, automatic=True)
                        added += int(result.action == "added")
            guard()
            changed = tx.db.execute(
                "UPDATE extraction_runs SET state='done',owner=NULL,refs='{}' WHERE owner=? AND available>?",
                (owner, time.time()),
            )
            if changed.rowcount != len(keys):
                raise ValueError("Expired claim.")
        return added
