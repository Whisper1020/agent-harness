from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from agent_harness.core.messages import AssistantMessage, TextBlock, Usage, UserMessage
from agent_harness.core.tool_types import ExposurePolicy
from agent_harness.llm.types import ContextPolicy, ModelConfig, RequestOptions
from agent_harness.subagents import TaskTree
from agent_harness.subagents.types import RequestCost

from .context import AgentMessage, WorkingMessage


class AgentConfig(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", allow_inf_nan=False
    )
    tool_exposure: ExposurePolicy = ExposurePolicy()
    context: ContextPolicy = ContextPolicy()
    application_prompt: str = ""
    model: ModelConfig
    request_options: RequestOptions | None = None
    max_turns: PositiveInt = 20
    hook_timeout: Annotated[float, Field(gt=0)] = 10.0
    tool_timeout: Annotated[float, Field(gt=0)] | None = None


RunStopReason = Literal[
    "completed",
    "max_turns",
    "length",
    "content_filter",
    "unknown",
    "model_error",
    "protocol_error",
    "configuration_error",
    "context_error",
    "tool_timeout",
    "execution_unknown",
    "hook_blocked",
    "cancelled",
    "internal_error",
    "persistence_error",
]


@dataclass(frozen=True)
class InterruptedToolBatch:
    run_id: str
    turn_index: int
    assistant_id: str
    assistant_index: int
    uncertain_call_id: str | None
    unstarted_call_ids: tuple[str, ...]
    reason: RunStopReason


@dataclass(frozen=True)
class AgentResult:
    run_id: str
    stop_reason: RunStopReason
    new_messages: tuple[AgentMessage, ...]
    final_message: AssistantMessage | None
    turn_count: int
    model_call_count: int
    tool_call_count: int
    usage: Usage | None
    error_message: str | None
    interrupted_batch: InterruptedToolBatch | None
    pending_steering: tuple[UserMessage, ...] = ()
    pending_follow_up: tuple[UserMessage, ...] = ()

    compaction_attempts: int = 0
    compaction_successes: int = 0
    summary_calls: int = 0
    summary_usage: Usage | None = None
    model_attempt_count: int = 0
    main_usage: Usage | None = None
    http_requests: int | None = None
    summary_http_requests: int | None = None
    requests: tuple[RequestCost, ...] = ()
    tree: TaskTree | None = None

    @property
    def completed(self):
        return self.stop_reason == "completed"

    @property
    def final_text(self):
        if self.final_message is None:
            return None
        return "".join(
            block.text
            for block in self.final_message.content
            if isinstance(block, TextBlock)
        )


@dataclass
class StreamingToolCall:
    tool_call_id: str | None = None
    name: str | None = None
    raw_arguments: str = ""


@dataclass
class StreamingMessage:
    message_id: str
    text_blocks: dict[int, str] = field(default_factory=dict)
    tool_calls: dict[int, StreamingToolCall] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentStatus:
    turn_index: int | None
    message_count: int
    steering_count: int
    follow_up_count: int
    requires_recovery: bool
    last_stop_reason: RunStopReason | None
    last_usage: Usage | None


@dataclass
class AgentState:
    """Working state; messages contains the current effective history."""

    messages: list[WorkingMessage] = field(default_factory=list)
    current_run_id: str | None = None
    turn_index: int | None = None
    streaming_message: StreamingMessage | None = None
    interrupted_batch: InterruptedToolBatch | None = None
    last_result: AgentResult | None = None
    pending_steering: tuple[UserMessage, ...] = ()
    pending_follow_up: tuple[UserMessage, ...] = ()

    @property
    def is_running(self):
        return self.current_run_id is not None

    @property
    def requires_recovery(self):
        return self.interrupted_batch is not None
