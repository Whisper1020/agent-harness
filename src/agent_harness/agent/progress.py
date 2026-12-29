import inspect
import logging
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Literal

from agent_harness.core.messages import Usage
from agent_harness.llm.events import ModelStreamEvent
from agent_harness.subagents import SubagentEvent
from agent_harness.tools.approval import Approval

from .context import AgentMessage, AgentToolResultMessage
from .management import ContextUsage
from .planning import CompactionPlan
from .state import AgentResult, RunStopReason


@dataclass(frozen=True)
class RunStart:
    run_id: str


@dataclass(frozen=True)
class TurnStart:
    run_id: str
    turn_index: int


@dataclass(frozen=True)
class ModelProgress:
    run_id: str
    turn_index: int
    event: ModelStreamEvent


@dataclass(frozen=True)
class MessageCommitted:
    run_id: str
    turn_index: int
    message: AgentMessage


@dataclass(frozen=True)
class ToolCallStart:
    run_id: str
    turn_index: int
    tool_call_id: str
    tool_name: str


@dataclass(frozen=True)
class ToolCallEnd:
    run_id: str
    turn_index: int
    tool_call_id: str
    tool_name: str
    status: Literal["result", "not_executed", "execution_unknown"]
    message: AgentToolResultMessage | None


@dataclass(frozen=True)
class TurnEnd:
    run_id: str
    turn_index: int
    reason: RunStopReason | Literal["continue"]


@dataclass(frozen=True)
class RunEnd:
    run_id: str
    result: AgentResult


@dataclass(frozen=True)
class ToolExecutionUpdate:
    run_id: str
    turn_index: int
    tool_call_id: str
    tool_name: str
    output: str


@dataclass(frozen=True)
class PermissionRequested:
    run_id: str
    turn_index: int
    request: Approval


@dataclass(frozen=True)
class PermissionResolved:
    run_id: str
    turn_index: int
    request: Approval
    status: str


@dataclass(frozen=True)
class ContextUsageUpdated:
    usage: ContextUsage


@dataclass(frozen=True)
class CompactionStart:
    reason: str
    before: int


@dataclass(frozen=True)
class CompactionEnd:
    reason: str
    before: int
    after: int | None
    diagnostic: str | None
    model_calls: int
    usage: Usage | None
    plan: CompactionPlan | None = None
    returned: bool = False
    summary_seconds: float | None = None


AgentEvent = (
    ContextUsageUpdated
    | CompactionStart
    | CompactionEnd
    | SubagentEvent
    | RunStart
    | TurnStart
    | ModelProgress
    | MessageCommitted
    | ToolCallStart
    | ToolCallEnd
    | TurnEnd
    | RunEnd
    | ToolExecutionUpdate
    | PermissionRequested
    | PermissionResolved
)
AgentProgress = AgentEvent
EventListener = Callable[[AgentEvent], None]
ProgressCallback = EventListener


def check_callback(callback):
    if callback is None:
        return
    for target in (callback, getattr(callback, "__call__", None)):
        if (
            inspect.iscoroutinefunction(target)
            or inspect.isgeneratorfunction(target)
            or inspect.isasyncgenfunction(target)
        ):
            raise TypeError("on_progress must be an ordinary synchronous callback.")
    if not callable(callback):
        raise TypeError("on_progress must be callable.")


def notify(callback, progress):
    if callback is None:
        return
    snapshot = deepcopy(progress)
    try:
        returned = callback(snapshot)
    except Exception:
        logging.getLogger(__name__).warning("Agent progress callback failed.")
    else:
        if inspect.isawaitable(returned):
            if inspect.iscoroutine(returned):
                returned.close()
            logging.getLogger(__name__).warning(
                "Agent progress callback returned an unsupported awaitable."
            )
