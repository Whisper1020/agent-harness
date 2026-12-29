from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    field_validator,
)

from agent_harness.core.messages import (
    AssistantMessage,
    BaseMessage,
    Message,
    SystemMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
    message_adapter,
)
from agent_harness.llm.errors import ModelProtocolError
from agent_harness.llm.history import validate_tool_history
from agent_harness.llm.types import ModelContext
from agent_harness.tools import ActiveToolSet
from agent_harness.tools.exposure import RunExposure
from agent_harness.tools.validation import json_text

from .errors import AgentContextError

if TYPE_CHECKING:
    from agent_harness.skills.runtime import SkillRuntime

    from .management import Compaction


class AgentToolResultMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["agent_tool_result"] = "agent_tool_result"
    message: ToolResultMessage
    details: dict[str, JsonValue] | None = None

    @field_validator("details", mode="before")
    @classmethod
    def copy_details(cls, value):
        json_text(value)
        return deepcopy(value)


class CustomAgentMessage(BaseMessage):
    role: Literal["custom"] = "custom"
    custom_type: Annotated[str, Field(pattern=r"\S")]
    data: dict[str, JsonValue]

    @field_validator("data", mode="before")
    @classmethod
    def check_json(cls, value):
        json_text(value)
        return deepcopy(value)


class SummaryMessage(BaseMessage):
    """Effective-history only. Never admitted by the formal message adapter."""

    role: Literal["context_summary"] = "context_summary"
    text: str


AgentMessage = Annotated[
    SystemMessage
    | UserMessage
    | AssistantMessage
    | ToolResultMessage
    | AgentToolResultMessage
    | CustomAgentMessage,
    Field(discriminator="role"),
]
agent_message_adapter = TypeAdapter(AgentMessage)
StandardTypes = (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage)
WorkingMessage = AgentMessage | SummaryMessage
TransformContext = Callable[[list[WorkingMessage]], Awaitable[list[WorkingMessage]]]
ConvertToLlm = Callable[[list[WorkingMessage]], list[Message]]


class CommitSink(Protocol):
    def ensure_writable(self) -> None: ...
    def active_history(self) -> list[AgentMessage]: ...
    def compaction_source(self) -> str | None: ...
    def _commit_compaction(self, data: "Compaction", source: str | None) -> None: ...
    def prompt(self, message: SystemMessage | None) -> None: ...
    def commit(self, msg: AgentMessage, run_id: str | None, turn: int) -> None: ...
    def start(self, run_id: str) -> None: ...
    def end(self, run_id: str, reason: str) -> None: ...
    def tool_start(self, run_id: str, turn: int, call_id: str) -> None: ...


def leading_system(messages):
    return messages[0] if messages and isinstance(messages[0], SystemMessage) else None


def call_ids(message):
    if isinstance(message, AssistantMessage):
        return [
            block.id for block in message.content if isinstance(block, ToolCallBlock)
        ]
    return []


class ActiveHistory:
    """Branch-local identity and position, with exactly one backing history."""

    def __init__(self, messages, sink=None):
        self.sink = sink
        self._compactions = []
        self._memory = list(messages) if sink is None else None
        self.system_prompt = leading_system(messages)
        self.length = len(messages)
        self.used_call_ids = {cid for msg in messages for cid in call_ids(msg)}

    def ensure_writable(self):
        check = getattr(self.sink, "ensure_writable", None)
        if check is not None:
            check()

    def compaction_source(self):
        return self.sink.compaction_source() if self.sink is not None else self.length

    def record_compaction(self, data, source):
        if self.sink is not None:
            self.sink._commit_compaction(data, source)
        else:
            previous = self._compactions[-1][1].id if self._compactions else None
            if source != self.length or previous != data.previous_id:
                raise AgentContextError("History changed during compaction.")
            self._compactions.append(
                (self.length - int(self.system_prompt is not None), data)
            )

    @property
    def last_memory_checkpoint(self):
        return self._compactions[-1][1] if self._compactions else None

    def import_records(self):
        """Interleave memory checkpoints with original messages for atomic import."""
        checkpoints = iter(self._compactions)
        checkpoint = next(checkpoints, None)
        count = 0
        for msg in self._memory:
            yield msg
            if msg is not self.system_prompt:
                count += 1
            while checkpoint and checkpoint[0] == count:
                yield checkpoint[1]
                checkpoint = next(checkpoints, None)

    def snapshot(self):
        if self.sink is not None:
            return self.sink.active_history()
        return deepcopy(self._memory)

    def commit(self, message, run_id, turn):
        ids = call_ids(message)
        if len(ids) != len(set(ids)) or self.used_call_ids.intersection(ids):
            raise ModelProtocolError("Repeated tool call ID on this branch.")
        if self.sink is not None:
            self.sink.commit(message, run_id, turn)
        else:
            self._memory.append(message)
        self.used_call_ids.update(ids)
        if self.length == 0 and isinstance(message, SystemMessage):
            self.system_prompt = message
        self.length += 1

    def prompt(self, replacement):
        had_system = self.system_prompt is not None
        if self.sink is not None:
            self.sink.prompt(replacement[0] if replacement else None)
        else:
            self._memory[: int(had_system)] = replacement
        if had_system and not replacement:
            if self.sink is None:
                self.system_prompt = leading_system(self._memory)
                if self.system_prompt is not None:
                    # Memory imports omit the leading prompt from checkpoint positions.
                    # Promotion makes the former second system message implicit.
                    promoted = self.system_prompt.id
                    self._compactions = [
                        (
                            position - 1,
                            data.model_copy(
                                update={
                                    "retained": tuple(
                                        mid for mid in data.retained if mid != promoted
                                    )
                                }
                            ),
                        )
                        for position, data in self._compactions
                    ]
            elif hasattr(self.sink, "leading_prompt"):
                self.system_prompt = self.sink.leading_prompt()
            else:
                self.system_prompt = leading_system(self.sink.active_history())
        else:
            self.system_prompt = leading_system(replacement)
        delta = len(replacement) - int(had_system)
        self.length += delta
        return delta


@dataclass(frozen=True)
class AgentContext:
    messages: list[WorkingMessage]
    active_tools: ActiveToolSet
    sink: CommitSink | None = None

    history: ActiveHistory | None = None
    run_messages: list[AgentMessage] | None = None

    before_tool: Callable | None = None
    skills: "SkillRuntime | None" = None
    exposure: RunExposure | None = None
    after_tool_commit: Callable | None = None
    before_batch: Callable | None = None

    def __post_init__(self):
        if self.history is None:
            object.__setattr__(self, "history", ActiveHistory(self.messages, self.sink))

    def commit(self, msg, run_id, turn):
        self.history.commit(msg, run_id, turn)
        self.messages.append(msg)
        if self.run_messages is not None:
            self.run_messages.append(msg)


async def default_transform_context(
    messages: list[WorkingMessage],
) -> list[WorkingMessage]:
    return messages


def default_convert_to_llm(messages: list[WorkingMessage]) -> list[Message]:
    output = []
    for message in messages:
        if isinstance(message, AgentToolResultMessage):
            output.append(message.message)
        elif isinstance(message, SummaryMessage):
            output.append(
                UserMessage(
                    id=message.id,
                    timestamp=message.timestamp,
                    content=[TextBlock(text="[Historical summary]\n" + message.text)],
                )
            )
        elif isinstance(message, StandardTypes):
            output.append(message)
        elif not isinstance(message, CustomAgentMessage):
            raise AgentContextError("Unsupported agent message.")
    return output


def validate_projection(original, candidate, removed):
    """Revalidate untrusted mutable copies and keep tool identities tied to their source."""
    if not isinstance(candidate, list):
        raise ValueError

    def inner(m):
        return m.message if isinstance(m, AgentToolResultMessage) else m

    sources = {inner(m).id: m for m in original}
    seen = set()
    checked = []
    for m in candidate:
        adapter = SummaryMessage if isinstance(m, SummaryMessage) else None
        data = m.model_dump(warnings="error")
        item = (
            adapter.model_validate(data)
            if adapter
            else agent_message_adapter.validate_python(data)
        )
        msg = inner(item)
        old = sources.get(msg.id)
        if (
            not msg.id.strip()
            or msg.id in removed
            or msg.id in seen
            or (old is not None and type(old) is not type(item))
        ):
            raise ValueError
        seen.add(msg.id)
        if isinstance(msg, ToolResultMessage):
            if old is None or msg.model_dump(exclude={"content"}) != inner(
                old
            ).model_dump(exclude={"content"}):
                raise ValueError
        elif isinstance(msg, (AssistantMessage, SummaryMessage)):
            if old is None or msg.model_dump_json() != old.model_dump_json():
                raise ValueError
        checked.append(item)
    removed.update(sources.keys() - seen)
    validate_tool_history(default_convert_to_llm(checked))
    return checked


async def build_model_context(
    context: AgentContext,
    transform_context: TransformContext = default_transform_context,
    convert_to_llm: ConvertToLlm = default_convert_to_llm,
) -> ModelContext:
    try:
        transformed = await transform_context(deepcopy(context.messages))
        if not isinstance(transformed, list) or any(
            not isinstance(
                m,
                (
                    *StandardTypes,
                    AgentToolResultMessage,
                    CustomAgentMessage,
                    SummaryMessage,
                ),
            )
            for m in transformed
        ):
            raise ValueError
        projected = convert_to_llm(transformed)
        if not isinstance(projected, list) or any(
            not isinstance(m, StandardTypes) for m in projected
        ):
            raise ValueError
        # Validate mutable snapshots again, including nested content.
        messages = [
            message_adapter.validate_python(m.model_dump(warnings="error"))
            for m in projected
        ]
        validate_tool_history(messages)
        return ModelContext(
            messages=messages,
            tools=(context.exposure or RunExposure(context.active_tools)).definitions(),
        )
    except Exception:
        raise AgentContextError(
            "Invalid model context or context transformation."
        ) from None
