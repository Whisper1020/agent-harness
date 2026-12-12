from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from agent_harness.agent.context import AgentMessage
from agent_harness.agent.management import Compaction
from agent_harness.agent.state import RunStopReason
from agent_harness.core.messages import SystemMessage


def new_id():
    return str(uuid4())


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    timestamp: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


class Header(Record):
    type: Literal["session"] = "session"
    version: Literal[1] = 1
    session_id: str
    cwd: str
    source_session: str | None = None
    source_entry: str | None = None


class Node(Record):
    id: str = Field(default_factory=new_id)
    parent_id: str | None


class MessageEntry(Node):
    type: Literal["message"] = "message"
    message: AgentMessage
    run_id: str | None
    turn: int = Field(ge=0)


class ModelEntry(Node):
    type: Literal["model"] = "model"
    alias: str
    model_id: str
    provider_id: str


class BranchModelEntry(ModelEntry):
    type: Literal["branch_model"] = "branch_model"


class PromptEntry(Node):
    type: Literal["system_prompt"] = "system_prompt"
    message: SystemMessage | None


class ImportStart(Record):
    type: Literal["import_start"] = "import_start"


class ImportReady(Record):
    type: Literal["import_ready"] = "import_ready"


class CompactionEntry(Node):
    type: Literal["compaction"] = "compaction"
    data: Compaction


class ForkReady(Record):
    type: Literal["fork_ready"] = "fork_ready"
    head: str | None


class Head(Record):
    type: Literal["head"] = "head"
    entry_id: str | None


class Name(Record):
    type: Literal["name"] = "name"
    name: str = Field(min_length=1, max_length=120)


class RunStart(Record):
    type: Literal["run_start"] = "run_start"
    run_id: str
    head: str | None


class RunEnd(Record):
    type: Literal["run_end"] = "run_end"
    run_id: str
    reason: RunStopReason
    head: str | None


class ToolStart(Record):
    type: Literal["tool_start"] = "tool_start"
    run_id: str
    turn: int
    assistant_entry: str
    call_id: str


record_adapter = TypeAdapter(
    Annotated[
        MessageEntry
        | PromptEntry
        | BranchModelEntry
        | ModelEntry
        | ImportStart
        | ImportReady
        | CompactionEntry
        | ForkReady
        | Head
        | Name
        | RunStart
        | RunEnd
        | ToolStart,
        Field(discriminator="type"),
    ]
)
