import json
import os
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from agent_harness.agent.context import AgentToolResultMessage, SummaryMessage
from agent_harness.agent.state import InterruptedToolBatch
from agent_harness.core.messages import (
    AssistantMessage,
    ToolCallBlock,
    ToolResultMessage,
)

from .entries import (
    BranchModelEntry,
    CompactionEntry,
    ForkReady,
    Head,
    Header,
    ImportReady,
    ImportStart,
    MessageEntry,
    ModelEntry,
    Name,
    Node,
    PromptEntry,
    RunEnd,
    RunStart,
    ToolStart,
    new_id,
    record_adapter,
)
from .index import BranchIndex, EntryIndex
from .storage import Log, SessionError, session_path, workspace_dir


class _Writes:
    """Construct records for standalone sessions and the bound runtime writer."""

    def commit(self, msg, run_id=None, turn=0):
        self.append(
            MessageEntry(
                parent_id=self.head, message=deepcopy(msg), run_id=run_id, turn=turn
            )
        )

    def start(self, run_id):
        self.append(RunStart(run_id=run_id, head=self.head))

    def tool_start(self, run_id, turn, call_id):
        if self.assistant is None:
            raise SessionError("No pending assistant tool batch.")
        self.append(
            ToolStart(
                run_id=run_id,
                turn=turn,
                assistant_entry=self.assistant.id,
                call_id=call_id,
            )
        )

    def end(self, run_id, reason):
        self.append(RunEnd(run_id=run_id, head=self.head, reason=reason))

    def model(self, alias, model):
        self.append(
            ModelEntry(
                parent_id=self.head,
                alias=alias,
                model_id=model.id,
                provider_id=model.provider,
            )
        )

    def prompt(self, message):
        self.append(PromptEntry(parent_id=self.head, message=message))


class _BoundSink(_Writes):
    def subagent_journal(self, run_id, views):
        from agent_harness.subagents.journal import save

        save(self._manager.log.path.with_suffix(".subagents"), run_id, views)

    def __init__(self, manager):
        self._manager = manager

    @property
    def head(self):
        return self._manager.head

    @property
    def assistant(self):
        return self._manager.assistant

    def append(self, record):
        self._manager._append(record)

    def ensure_writable(self):
        self._manager.log.ensure_writable()

    def active_history(self):
        return self._manager.active_history()

    def history_tail(self, start):
        return self._manager.history_tail(start)

    def leading_prompt(self):
        return self._manager.leading_prompt()

    def compaction_source(self):
        return self.head

    def _commit_compaction(self, data, source):
        self._manager._commit_compaction(data, source)


class SessionManager(_Writes):
    requires_session_binding = True

    def __init__(
        self,
        home,
        cwd,
        *,
        session_id=None,
        source=None,
        secrets=(),
        deferred=False,
        inspect_only=False,
    ):
        self.cwd = str(Path(cwd).resolve())
        self.home = Path(home)
        self.directory = workspace_dir(home, cwd)
        self._nodes = {}
        self._compaction_ids = set()
        self._prompt_ids = set()
        self._messages = {}
        self.message_ids = self._messages.keys()
        self._active = BranchIndex()
        self.call_ids = set()
        self._head = None
        self._bound = False
        self.importing = False
        self.name = ""
        self.run_id = None
        self.run_ids = set()
        self.last_reason = "cancelled"
        self.pending = []
        self.started = None
        self.fork_sealed = False
        self.assistant = None
        self.secrets = secrets
        self.id = session_id or new_id()
        self.log = Log(
            session_path(self.directory, self.id),
            create=session_id is None,
            deferred=deferred and session_id is None,
        )
        try:
            if session_id is None:
                self.header = Header(
                    session_id=self.id,
                    cwd=self.cwd,
                    source_session=source[0] if source else None,
                    source_entry=source[1] if source else None,
                )
                self.log.append(self.header)
            else:
                self._load()
                if self.importing:
                    raise SessionError(
                        "Incomplete history import; original history was not fully copied."
                    )
                if self.header.source_session and not self.fork_sealed:
                    raise SessionError("Incomplete fork; original session is intact.")
                if self.pending and self.assistant.run_id is None:
                    raise SessionError(
                        "Incomplete historical tool batch without a recorded run; execution cannot be inferred."
                    )
                if self.run_id and not inspect_only:
                    self.end(self.run_id, "cancelled")
        except BaseException:
            self.close()
            raise

    def _load(self):
        for index, (line, location) in enumerate(self.log.lines(), 1):
            try:
                if not line.endswith(b"\n"):
                    raise SessionError(
                        "Incomplete final line; log preserved for inspection."
                    )
                raw = json.loads(line)
                if index == 1 and raw.get("version") != 1:
                    raise SessionError("Unsupported session format version.")
                if raw.get("type") == "message":
                    original = raw["message"]
                    if original.get("role") == "agent_tool_result":
                        original = original["message"]
                    if not original.get("id") or not original.get("timestamp"):
                        raise ValueError("Missing original message identity")
                if raw.get("type") in ("compaction", "system_prompt"):
                    nested = (
                        raw.get("data")
                        if raw["type"] == "compaction"
                        else raw.get("message")
                    )
                    if nested is not None and (
                        not nested.get("id") or not nested.get("timestamp")
                    ):
                        raise ValueError("Missing historical identity")
                record = (
                    Header.model_validate(raw)
                    if index == 1
                    else record_adapter.validate_python(raw)
                )
                if record.model_fields_set != type(record).model_fields.keys():
                    raise ValueError
                if index == 1:
                    if record.session_id != self.id or os.path.normcase(
                        record.cwd
                    ) != os.path.normcase(self.cwd):
                        raise ValueError
                    self.header = record
                else:
                    self._apply(record, location=location)
            except Exception as exc:
                if isinstance(exc, SessionError):
                    raise
                raise SessionError(
                    f"Invalid session record at line {index}; original log preserved."
                ) from exc
        if not hasattr(self, "header"):
            raise SessionError("Session header missing.")

    def _validate_identity(self, r):
        if isinstance(r, Node) and (not r.id.strip() or r.id in self._nodes):
            raise SessionError("Invalid entry identity.")
        if isinstance(r, (RunStart, RunEnd, ToolStart)) and not r.run_id.strip():
            raise SessionError("Invalid run identity.")
        if isinstance(r, CompactionEntry):
            value = r.data
            kind = "compaction"
        elif isinstance(r, (MessageEntry, PromptEntry)):
            value = (
                r.message.message
                if isinstance(r.message, AgentToolResultMessage)
                else r.message
            )
            kind = "message"
        else:
            return
        if value is None:
            return
        if not value.id.strip() or value.timestamp is None:
            raise SessionError(f"Invalid {kind} identity.")
        if (
            value.id in self._messages
            or value.id in self._compaction_ids
            or value.id in self._prompt_ids
        ):
            raise SessionError(f"Duplicate {kind} identity.")

    def _validate_record(self, r):
        self._validate_identity(r)
        if isinstance(r, ImportStart):
            if (
                self.importing
                or self._nodes
                or self.run_id
                or self.header.source_session
            ):
                raise SessionError("Invalid history import start.")
        elif isinstance(r, ImportReady):
            if not self.importing or self.pending or self.run_id:
                raise SessionError("Invalid history import completion.")
        elif self.importing and not isinstance(
            r, (MessageEntry, ModelEntry, CompactionEntry)
        ):
            raise SessionError("Unexpected record during history import.")
        elif isinstance(r, Node):
            if isinstance(r, BranchModelEntry):
                if self.run_id or self.pending:
                    raise SessionError("Resolve interrupted run first.")
                return self.safe(r.parent_id)
            if r.parent_id != self.head:
                raise SessionError("Invalid entry parent.")
            if isinstance(r, MessageEntry):
                msg = (
                    r.message.message
                    if isinstance(r.message, AgentToolResultMessage)
                    else r.message
                )
                if r.run_id != self.run_id:
                    raise SessionError("Message run mismatch.")
                if self.pending:
                    if (
                        not isinstance(msg, ToolResultMessage)
                        or (msg.tool_call_id, msg.tool_name) != self.pending[0]
                    ):
                        raise SessionError("Expected next tool result.")
                elif isinstance(msg, ToolResultMessage):
                    raise SessionError("Unexpected tool result.")
                if isinstance(msg, AssistantMessage):
                    pending = [
                        (b.id, b.name)
                        for b in msg.content
                        if isinstance(b, ToolCallBlock)
                    ]
                    ids = {k for k, _ in pending}
                    if len(ids) != len(pending) or any(
                        not k.strip() or k in self.call_ids or not n.strip()
                        for k, n in pending
                    ):
                        raise SessionError("Invalid or repeated tool call identity.")
                    return pending
            elif isinstance(r, CompactionEntry):
                if self.pending:
                    raise SessionError("Resolve the pending tool batch first.")
                latest = self._active.checkpoint
                if "previous_id" in r.data.model_fields_set and r.data.previous_id != (
                    latest.summary_id if latest else None
                ):
                    raise SessionError("Compaction conflicts with the active branch.")
                if not r.data.summary.strip():
                    raise SessionError("Invalid compaction summary.")
                return self._active.select(r.data.retained)
            elif self.run_id or (self.pending and not isinstance(r, ModelEntry)):
                raise SessionError("Model change during unresolved run.")
        elif isinstance(r, ForkReady):
            if (
                not self.header.source_session
                or self.fork_sealed
                or self.pending
                or self.run_id
                or r.head != self.head
            ):
                raise SessionError("Invalid fork completion record.")
        elif isinstance(r, Head):
            if self.pending or self.run_id:
                raise SessionError("Resolve interrupted run first.")
            return self.safe(r.entry_id)
        elif isinstance(r, RunStart):
            if (
                self.pending
                or self.run_id
                or r.run_id in self.run_ids
                or r.head != self.head
            ):
                raise SessionError("Invalid run start.")
        elif isinstance(r, RunEnd):
            if (
                r.run_id != self.run_id
                or self.head != r.head
                or (r.reason == "completed" and self.pending)
            ):
                raise SessionError("Invalid run end.")
        elif isinstance(r, ToolStart):
            if (
                not self.pending
                or self.started
                or r.run_id != self.run_id
                or r.assistant_entry != self.assistant.id
                or r.turn != self.assistant.turn
                or r.call_id != self.pending[0][0]
            ):
                raise SessionError("Invalid tool execution start.")

    def _apply(self, r, *, persist=False, location=None):
        index = self._validate_record(r)
        if persist:
            try:
                self.log.append(r)
                location = self.log.last_write
            except BaseException:
                self.log.frozen = True
                raise
        try:
            self._publish(r, index, location)
        except BaseException as exc:
            if persist:
                self.log.frozen = True
                if isinstance(exc, Exception):
                    raise SessionError(
                        "Session index update failed after append. Close and reopen the log."
                    ) from exc
            raise

    def _publish(self, r, index, location):
        if isinstance(r, (ImportStart, ImportReady)):
            self.importing = isinstance(r, ImportStart)
        elif isinstance(r, Node):
            branch = (
                self._view(r.parent_id)
                if isinstance(r, BranchModelEntry)
                else self._active
            )
            last = branch.original[-1].label if branch.original else None
            pending = bool(self.pending)
            if isinstance(r, MessageEntry):
                last = r.message.role
                if last == "assistant":
                    pending = bool(index)
                elif last in ("tool", "agent_tool_result"):
                    pending = len(self.pending) > 1
            safe = not pending and last in (
                None,
                "assistant",
                "system",
                "system prompt",
                "tool",
                "agent_tool_result",
            )
            item = EntryIndex.create(r, location, safe)
            if isinstance(r, CompactionEntry) and branch.checkpoint:
                item = replace(item, previous_id=branch.checkpoint.summary_id)
            branch.add(item, index if isinstance(r, CompactionEntry) else None)
            if isinstance(r, MessageEntry):
                self._messages[item.message_id] = item.id
                if item.result_for is not None:
                    self.pending.pop(0)
                    self.started = None
                elif item.label == "assistant":
                    self.assistant = item
                    self.pending = index
                    self.call_ids.update(item.calls)
            elif isinstance(r, BranchModelEntry):
                self._active = branch
                self.call_ids = index
            elif isinstance(r, CompactionEntry):
                self._compaction_ids.add(item.summary_id)
            elif isinstance(r, PromptEntry) and item.message_id is not None:
                self._prompt_ids.add(item.message_id)
            self._nodes[r.id] = item
            self._head = r.id
        elif isinstance(r, Head):
            self._active = self._view(r.entry_id)
            self._head = r.entry_id
            self.call_ids = index
        elif isinstance(r, ForkReady):
            self.fork_sealed = True
        elif isinstance(r, Name):
            self.name = r.name
        elif isinstance(r, RunStart):
            self.run_id = r.run_id
            self.run_ids.add(r.run_id)
        elif isinstance(r, RunEnd):
            self.run_id = None
            self.last_reason = r.reason
        elif isinstance(r, ToolStart):
            self.started = r.call_id

    @property
    def head(self):
        return self._head

    def append(self, r):
        if isinstance(r, CompactionEntry):
            raise SessionError("Use Agent.compact() to publish a summary.")
        if self._bound:
            raise SessionError("Use Agent or AgentSession to update a bound session.")
        self._append(r)

    def _append(self, r):
        if self.log.frozen:
            raise SessionError("Session frozen; reopen and inspect.")
        encoded = r.model_dump_json()
        if any(
            key and json.dumps(key, ensure_ascii=False)[1:-1] in encoded
            for key in self.secrets
        ):
            self.log.frozen = True
            raise SessionError(
                "Session contains a configured credential; persistence stopped."
            )
        self._apply(r, persist=True)

    @property
    def nodes(self):
        return {key: self.get_entry(key) for key in self._nodes}

    @property
    def entry_count(self):
        return len(self._nodes)

    def iter_index(self):
        return iter(self._nodes.values())

    def entry_index(self, entry_id):
        if entry_id not in self._nodes:
            raise SessionError("Unknown session entry.")
        return self._nodes[entry_id]

    def get_entry(self, entry_id):
        item = self.entry_index(entry_id)
        data = self.log.read(item.location)
        try:
            entry = record_adapter.validate_python(json.loads(data))
            if not isinstance(entry, Node) or (
                entry.id,
                entry.parent_id,
                entry.type,
            ) != (item.id, item.parent_id, item.type):
                raise ValueError
            if (
                isinstance(entry, CompactionEntry)
                and "previous_id" not in entry.data.model_fields_set
            ):
                data = entry.data.model_copy(update={"previous_id": item.previous_id})
                entry = entry.model_copy(update={"data": data})
            return entry
        except Exception as exc:
            self.log.frozen = True
            raise SessionError("Invalid indexed session entry.") from exc

    def message_index(self, message_id):
        return self.entry_index(self._messages[message_id])

    def get_message(self, message_id):
        if message_id not in self._messages:
            raise SessionError("Unknown message.")
        return self.get_entry(self._messages[message_id]).message

    def _path(self, head):
        if self.log.frozen:
            raise SessionError("Reopen frozen session.")
        path = []
        while head is not None:
            if head not in self._nodes:
                raise SessionError("Unknown session entry.")
            node = self._nodes[head]
            path.append(node)
            head = node.parent_id
        path.reverse()
        return path

    def _view(self, head):
        if self.log.frozen or self.log.closed:
            raise SessionError("Session unavailable for reads.")
        if head == self.head:
            return self._active
        view = BranchIndex()
        for item in self._path(head):
            view.add(item)
        return view

    def iter_branch(self, head, start=0, stop=None):
        for item in self._path(head)[start:stop]:
            yield self.get_entry(item.id)

    def branch(self, head):
        return list(self.iter_branch(head))

    def model_at(self, head):
        item = self._view(head).model
        return self.get_entry(item.id) if item else None

    def projection(self, head):
        view = self._view(head)
        return [self.get_entry(i.id).message for i in view.original], self.get_entry(
            view.model.id
        ) if view.model else None

    @property
    def history_length(self):
        return len(self._active.original)

    def leading_prompt(self):
        path = self._active.original
        return self.get_entry(path[0].id).message if path and path[0].system else None

    def history_tail(self, start):
        return [self.get_entry(i.id).message for i in self._active.original[start:]]

    def compact(self, data):
        raise SessionError("Use Agent.compact() to publish a summary.")

    def compaction_source(self):
        return self.head

    def _commit_compaction(self, data, source):
        if source != self.head:
            raise SessionError("Active branch changed during compaction.")
        self._append(CompactionEntry(parent_id=source, data=data))

    def effective_projection(self, head):
        view = self._view(head)
        if not view.checkpoint:
            return None
        messages = []
        for item in view.working:
            entry = self.get_entry(item.id)
            if isinstance(entry, CompactionEntry):
                data = entry.data
                messages.append(
                    SummaryMessage(
                        id=data.id, timestamp=data.timestamp, text=data.summary
                    )
                )
            else:
                messages.append(entry.message)
        return messages, data

    def active_history(self):
        return self.history_tail(0)

    def safe(self, head):
        if head is not None:
            if head not in self._nodes:
                raise SessionError("Unknown session entry.")
            if not self._nodes[head].safe:
                raise SessionError(
                    "Branch has unresolved tool calls or an incomplete reply."
                )
        return {cid for item in self._path(head) for cid in item.calls}

    def interrupted(self):
        if not self.pending:
            return None
        a = self.assistant
        return InterruptedToolBatch(
            a.run_id,
            a.turn,
            a.message_id,
            self._active.original.index(a),
            self.started,
            tuple(k for k, _ in self.pending if k != self.started),
            self.last_reason,
        )

    def navigate(self, head, *, initial_model=None):
        if self._bound:
            raise SessionError("Use AgentSession to navigate a bound session.")
        self._navigate(head, initial_model=initial_model)

    def _navigate(self, head, *, initial_model=None):
        record = Head(entry_id=head)
        if initial_model is not None:
            alias, model = initial_model
            record = BranchModelEntry(
                parent_id=head,
                alias=alias,
                model_id=model.id,
                provider_id=model.provider,
            )
        self._append(record)

    def fork(self, head, *, initial_model=None):
        if self.run_id or self.pending:
            raise SessionError("Resolve or finish the current run before forking.")
        self.safe(head)
        new = SessionManager(
            self.home,
            self.cwd,
            secrets=self.secrets,
            source=(self.id, head),
            deferred=True,
        )
        try:
            for node in self.iter_branch(head):
                data = node.model_copy(update={"id": new_id(), "parent_id": new.head})
                if isinstance(data, MessageEntry):
                    data = data.model_copy(update={"run_id": None, "turn": 0})
                if isinstance(data, CompactionEntry):
                    new._commit_compaction(data.data, new.head)
                else:
                    new.append(data)
            if initial_model is not None:
                new.model(*initial_model)
            new.append(ForkReady(head=new.head))
            return new
        except BaseException:
            try:
                # Remove only this unpublished copy while its writer lock is held.
                if new.log.file is not None:
                    new.log.file.close()
                    new.log.path.unlink()
            finally:
                new.close()
            raise

    @staticmethod
    def list_ids(home, cwd):
        paths = workspace_dir(home, cwd).glob("*.jsonl")
        return [
            p.stem
            for p in sorted(
                paths, key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True
            )
        ]

    @staticmethod
    def _latest_name(stream):
        """Scan backwards in bounded chunks. Never decode conversation records."""
        pos = stream.seek(0, os.SEEK_END)
        suffix = b""
        while pos:
            size = min(pos, 65536)
            pos -= size
            stream.seek(pos)
            lines = (stream.read(size) + suffix).split(b"\n")
            # The first fragment may span multiple chunks. A valid Name is
            # at most 120 characters. Discard oversized records in pieces.
            suffix = lines.pop(0)[:4097] if pos else b""
            for line in reversed(lines):
                if len(line) <= 4096 and b'"type":"name"' in line.replace(b" ", b""):
                    try:
                        return Name.model_validate_json(line).name
                    except ValueError:
                        continue
        return ""

    def listing(self):
        """Lightweight picker hints. Only activation validates and replays history."""
        from datetime import datetime

        ids = self.list_ids(self.home, self.cwd)
        if self.id not in ids:
            ids.insert(0, self.id)
        for sid in ids:
            try:
                path = session_path(self.directory, sid)
                if sid == self.id:
                    name = self.name
                    stamp = None if self.log.deferred else path.stat().st_mtime
                else:
                    log = Log(path, create=False)
                    try:
                        stamp = os.fstat(log.file.fileno()).st_mtime
                        name = self._latest_name(log.file)
                    finally:
                        log.close()
                when = (
                    datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M")
                    if stamp is not None
                    else ""
                )
                yield sid, name, when, True
            except (SessionError, OSError, ValueError, OverflowError):
                yield sid, "占用或不可用", "", False

    @classmethod
    def catalog(cls, home, cwd, current=None):
        rows = []
        for sid in cls.list_ids(home, cwd):
            if current and current.id == sid:
                rows.append(current.summary())
                continue
            try:
                item = cls(home, cwd, session_id=sid, inspect_only=True)
                try:
                    rows.append(item.summary())
                finally:
                    item.close()
            except (SessionError, OSError):
                rows.append(f"{sid} [locked or unavailable]")
        return rows

    def summary(self):
        state = "recovery required" if self.pending else "ready"
        return f"{self.id}  {self.header.timestamp.isoformat()}  {self.name or '(unnamed)'}  [{state}]"

    def close(self):
        self.log.close()
