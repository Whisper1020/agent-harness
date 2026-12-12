"""Body-free tree and active path metadata."""

from dataclasses import dataclass, field

from agent_harness.agent.context import AgentToolResultMessage, call_ids

from .entries import CompactionEntry, MessageEntry, ModelEntry, PromptEntry
from .storage import Location, SessionError


@dataclass(frozen=True, slots=True)
class EntryIndex:
    id: str
    parent_id: str | None
    type: str
    location: Location
    label: str
    safe: bool
    message_id: str | None = None
    calls: tuple[str, ...] = ()
    result_for: str | None = None
    run_id: str | None = None
    turn: int = 0
    summary_id: str | None = None
    previous_id: str | None = None
    retained: tuple[str, ...] = ()

    @classmethod
    def create(cls, r, location, safe):
        base = (r.id, r.parent_id, r.type, location)
        if isinstance(r, MessageEntry):
            m = (
                r.message.message
                if isinstance(r.message, AgentToolResultMessage)
                else r.message
            )
            return cls(
                *base,
                r.message.role,
                safe,
                m.id,
                tuple(call_ids(m)),
                getattr(m, "tool_call_id", None),
                r.run_id,
                r.turn,
            )
        if isinstance(r, CompactionEntry):
            return cls(
                *base,
                "compaction",
                True,
                summary_id=r.data.id,
                retained=r.data.retained,
            )
        if isinstance(r, PromptEntry):
            return cls(
                *base,
                "system prompt",
                safe,
                r.message.id if r.message is not None else None,
            )
        if isinstance(r, ModelEntry):
            return cls(*base, r.alias, safe)
        raise SessionError("Unknown node type.")

    @property
    def system(self):
        return self.type == "system_prompt" or (
            self.type == "message" and self.label == "system"
        )


@dataclass(slots=True)
class BranchIndex:
    original: list[EntryIndex] = field(default_factory=list)
    working: list[EntryIndex] = field(default_factory=list)
    original_ids: set[str] = field(default_factory=set)
    model: EntryIndex | None = None
    checkpoint: EntryIndex | None = None

    def select(self, retained):
        # The log already validated call IDs and result names in execution order.
        wanted = set(retained)
        if not self.original_ids.issuperset(wanted):
            raise SessionError("Retained message outside the original branch.")
        kept = []
        pending = set()
        for i, item in enumerate(self.working):
            if item.type == "compaction":
                continue
            if item.message_id not in wanted:
                if i and item.system:
                    raise SessionError("Missing system message.")
                continue
            if not i and item.system:
                raise SessionError("Repeated leading system message.")
            if item.result_for is not None:
                if item.result_for not in pending:
                    raise SessionError("Unmatched retained tool result.")
                pending.remove(item.result_for)
            elif pending:
                raise SessionError("Incomplete retained tool batch.")
            pending.update(item.calls)
            kept.append(item)
        if (
            pending
            or len(wanted) != len(kept)
            or tuple(x.message_id for x in kept) != retained
        ):
            raise SessionError(
                "Invalid retained history. Cannot restore previously summarized messages."
            )
        return kept

    def add(self, item, kept=None):
        if item.type == "message":
            self.original.append(item)
            self.original_ids.add(item.message_id)
            self.working.append(item)
        elif item.type == "system_prompt":
            if self.original and self.original[0].system:
                old = self.original.pop(0)
                self.original_ids.remove(old.message_id)
                self.working.remove(old)
            if item.message_id is not None:
                self.original.insert(0, item)
                self.original_ids.add(item.message_id)
                self.working.insert(0, item)
            elif self.original and self.original[0].system:
                # A second system message may follow the summary in working history.
                promoted = self.original[0]
                self.working.remove(promoted)
                self.working.insert(0, promoted)
        elif item.type == "compaction":
            if kept is None:
                kept = self.select(item.retained)
            prefix = self.working[:1] if self.working and self.working[0].system else []
            self.working = [*prefix, item, *kept]
            self.checkpoint = item
        else:
            self.model = item
