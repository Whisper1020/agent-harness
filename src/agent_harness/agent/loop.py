import asyncio
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from time import perf_counter

from pydantic import TypeAdapter, ValidationError

from agent_harness.core.messages import (
    AssistantMessage,
    ToolCallBlock,
    Usage,
    UserMessage,
    message_adapter,
)
from agent_harness.core.tool_types import ToolName
from agent_harness.llm.accounting import count_http, count_request, submitted
from agent_harness.llm.client import ModelClient
from agent_harness.llm.errors import (
    ContextOverflow,
    CredentialError,
    ModelAccessError,
    ModelCompatibilityError,
    ModelError,
    ModelProtocolError,
    ModelServiceError,
)
from agent_harness.llm.events import (
    StreamDoneEvent,
    StreamStartEvent,
    TextDeltaEvent,
    ToolCallDeltaEvent,
)
from agent_harness.llm.functions import observe_functions
from agent_harness.subagents.types import RequestCost
from agent_harness.tools import ToolContext, ToolExecutor, to_tool_result_message
from agent_harness.tools.errors import ToolTimeoutError, ToolUncertainError
from agent_harness.tools.exposure import RunExposure

from .context import (
    AgentContext,
    AgentMessage,
    AgentToolResultMessage,
    ConvertToLlm,
    TransformContext,
    build_model_context,
    default_convert_to_llm,
    default_transform_context,
)
from .errors import AgentContextError, AgentProtocolError, PersistenceError
from .progress import (
    MessageCommitted,
    ModelProgress,
    PermissionRequested,
    PermissionResolved,
    ProgressCallback,
    ToolCallEnd,
    ToolCallStart,
    ToolExecutionUpdate,
    TurnEnd,
    TurnStart,
)
from .state import AgentConfig, AgentResult, InterruptedToolBatch, RunStopReason

_tool_name = TypeAdapter(ToolName)


def _reason(error: BaseException) -> RunStopReason:
    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    if isinstance(error, ModelCompatibilityError):
        return "configuration_error"
    if isinstance(error, (AgentProtocolError, ModelProtocolError)):
        return "protocol_error"
    if isinstance(error, AgentContextError):
        return "context_error"
    if isinstance(error, ToolUncertainError):
        return "execution_unknown"
    if isinstance(error, ToolTimeoutError):
        return "tool_timeout"
    if isinstance(error, ModelError):
        return "model_error"
    if isinstance(error, PersistenceError):
        return "persistence_error"
    return "internal_error"


_DIAGNOSTICS = {
    "protocol_error": "Invalid model response or tool-call protocol.",
    "model_error": "Model request or response stream failed.",
    "context_error": "Context transformation produced an invalid model context.",
    "execution_unknown": "External operation may have executed. Check its state before recovery.",
    "tool_timeout": "Tool deadline expired; execution state may be uncertain.",
    "persistence_error": "Session persistence failed. Reopen and inspect the log.",
    "internal_error": "Runtime component failed.",
    "cancelled": "Run was cancelled.",
}


def _total_usage(usages):
    def total(field):
        counts = [getattr(u, field, None) for u in usages]
        return sum(counts) if counts and None not in counts else None

    values = {key: total(key) for key in Usage.model_fields}
    reported = any(
        u and any(getattr(u, key) is not None for key in Usage.model_fields)
        for u in usages
    )
    return Usage(**values) if reported else None


@dataclass
class _Record:
    run_id: str
    messages: list[AgentMessage] = field(default_factory=list)
    batch_assistant_id: str | None = None
    turn: int = 0
    usages: list[Usage | None] = field(default_factory=list)
    model_attempts: int = 0
    meter: bool = False
    requests: list[RequestCost] = field(default_factory=list)
    http: int | None = None
    summary_http: int | None = None
    turn_attempt_start: int = 0
    compaction_attempts: int = 0
    compaction_successes: int = 0
    summary_indices: list[int] = field(default_factory=list)

    task_start: int = 0
    diagnostic: str | None = None
    stream_started: bool = False
    tool_count: int = 0
    batch_index: int | None = None
    pending: list[str] = field(default_factory=list)
    dispatched: bool = False
    final: AssistantMessage | None = None

    steering: deque[UserMessage] = field(default_factory=deque)
    follow_up: deque[UserMessage] = field(default_factory=deque)
    stop_reason: RunStopReason | None = None
    model_access_denied: bool = False

    @contextmanager
    def request(self, client, *, summary=False):
        self.model_attempts += 1

        def submitted():
            if summary:
                self.summary_indices.append(len(self.usages))
            self.usages.append(None)

        if getattr(client, "reports_http", False) and self.http is None:
            self.http = self.summary_http = 0

        def sent():
            self.http = (self.http or 0) + 1
            if summary:
                self.summary_http = (self.summary_http or 0) + 1

        before = len(self.usages)
        previous_http = self.http
        started = perf_counter() if self.meter else None
        try:
            with count_request(client, submitted), count_http(sent):
                yield
        finally:
            if self.meter and len(self.usages) > before:
                self.requests.append(
                    RequestCost(
                        summary,
                        perf_counter() - started,
                        None if self.http is None else self.http - previous_http,
                        None,
                    )
                )

    @property
    def summary_calls(self):
        return len(self.summary_indices)

    @property
    def has_input(self):
        return bool(self.steering or self.follow_up)

    @property
    def task_instructions(self):
        return [
            m for m in self.messages[self.task_start :] if isinstance(m, UserMessage)
        ]

    async def commit_inputs(self, context, emit, *, natural_stop):
        await _checkpoint()
        queue = self.steering
        count = len(queue)
        if not count and natural_stop and self.follow_up:
            queue = self.follow_up
            self.task_start = len(self.messages)
            count = 1
        for index in range(count):
            if index:
                await _checkpoint()
            message = queue[0]
            context.commit(message, self.run_id, self.turn)
            queue.popleft()
            emit(MessageCommitted(self.run_id, self.turn, message))

    def finish(self, reason: RunStopReason):
        if self.stop_reason is None:
            if self.final is not None and reason == "cancelled":
                reason = "completed"
            self.stop_reason = reason
        return self.stop_reason

    def result(self, reason):
        reason = self.finish(reason)
        batch = None
        if self.pending:
            batch = InterruptedToolBatch(
                self.run_id,
                self.turn,
                self.batch_assistant_id,
                self.batch_index,
                self.pending[0] if self.dispatched else None,
                tuple(self.pending[1:] if self.dispatched else self.pending),
                reason,
            )
        return AgentResult(
            self.run_id,
            reason,
            tuple(deepcopy(self.messages)),
            deepcopy(self.final) if reason == "completed" else None,
            self.turn,
            len(self.usages),
            self.tool_count,
            _total_usage(self.usages),
            "Provider rejected authentication or access. Check the configured API key and model permissions."
            if reason == "model_error" and self.model_access_denied
            else self.diagnostic or _DIAGNOSTICS.get(reason),
            batch,
            deepcopy(tuple(self.steering)),
            deepcopy(tuple(self.follow_up)),
            self.compaction_attempts,
            self.compaction_successes,
            self.summary_calls,
            _total_usage([self.usages[i] for i in self.summary_indices]),
            model_attempt_count=self.model_attempts,
            main_usage=_total_usage(
                [u for i, u in enumerate(self.usages) if i not in self.summary_indices]
            ),
            http_requests=self.http,
            summary_http_requests=self.summary_http,
            # Summary usage arrives after its request scope has closed.
            requests=tuple(
                replace(r, usage=self.usages[i]) for i, r in enumerate(self.requests)
            ),
        )


async def _checkpoint():
    await asyncio.sleep(0)
    if asyncio.current_task().cancelling():
        raise asyncio.CancelledError


@asynccontextmanager
async def _model_stream(stream, record):
    try:
        yield stream
    except ContextOverflow:
        if record.stream_started:
            record.finish("model_error")
            raise ModelError("Capacity error after stream start.") from None
        raise
    except BaseException as exc:
        record.finish(_reason(exc))
        raise
    finally:
        await stream.aclose()


async def _stream_assistant(record, config, client, model_context, emit, exposure):
    snapshot = exposure.snapshot(model_context.tools, record)

    def restrict(definitions, allowed):
        nonlocal snapshot
        snapshot = snapshot.restrict(definitions, allowed)
        exposure.request_count = len(definitions)

    with record.request(client), observe_functions(restrict, exposure.choice):
        done = await _consume_stream(record, config, client, model_context, emit)
    return done, snapshot


async def _consume_stream(record, config, client, model_context, emit):
    record.stream_started = False
    started = None
    done = None
    kinds = {}
    options = config.request_options
    if options and options.tool_choice in ("auto", "none") and not model_context.tools:
        options = options.model_copy(update={"tool_choice": None})
    async with _model_stream(
        client.stream(config.model, model_context, options), record
    ) as stream:
        async for event in stream:
            record.stream_started = True
            if done is not None:
                raise AgentProtocolError("Unexpected event after stream_done.")
            if (
                isinstance(event, StreamStartEvent)
                and started is None
                and event.message_id
            ):
                started = event.message_id
            elif started is None:
                raise AgentProtocolError("Missing stream_start.")
            elif isinstance(event, StreamDoneEvent) and event.message.id == started:
                try:
                    done = message_adapter.validate_python(
                        event.message.model_dump(warnings="error")
                    )
                    if not isinstance(done, AssistantMessage):
                        raise AgentProtocolError("Expected assistant message.")
                    for index, kind in kinds.items():
                        if (
                            index >= len(done.content)
                            or done.content[index].type != kind
                        ):
                            raise AgentProtocolError(
                                "Delta index disagrees with final content."
                            )
                except (ValueError, TypeError):
                    raise AgentProtocolError("Invalid final message.") from None
                # A listener may cancel at StreamDone. Keep reported costs even
                # if the assistant message never commits. Submission is idempotent.
                submitted()
                record.usages[-1] = done.usage
            elif isinstance(event, (TextDeltaEvent, ToolCallDeltaEvent)):
                kind = "text" if isinstance(event, TextDeltaEvent) else "tool_call"
                if kinds.setdefault(event.content_index, kind) != kind:
                    raise AgentProtocolError("Conflicting content index.")
            else:
                raise AgentProtocolError("Unexpected stream event or message ID.")
            emit(ModelProgress(record.run_id, record.turn, event))
            await _checkpoint()
    if done is None:
        raise AgentProtocolError("Missing stream_done.")
    return done


def classify_response(message, history, used_call_ids):
    calls = [b for b in message.content if isinstance(b, ToolCallBlock)]
    reason = message.stop_reason
    if reason in ("length", "content_filter", "unknown"):
        return reason, []
    if reason == "stop" and not calls:
        return "completed", []
    if reason != "tool_calls" or not calls:
        raise AgentProtocolError("Stop reason disagrees with content.")
    seen = {
        b.id
        for m in history
        if isinstance(m, AssistantMessage)
        for b in m.content
        if isinstance(b, ToolCallBlock)
    }
    for call in calls:
        if not call.id.strip() or call.id in seen or call.id in used_call_ids:
            raise AgentProtocolError("Invalid or repeated tool call ID.")
        try:
            _tool_name.validate_python(call.name)
        except ValidationError:
            raise AgentProtocolError("Invalid tool name.") from None
        seen.add(call.id)
    return "continue", calls


async def execute_tool_calls(
    calls, context, executor, tool_context, timeout, record, emit, snapshot
):
    if context.before_batch:
        context.before_batch(calls)
    for call in calls:
        await _checkpoint()
        identity = (record.run_id, record.turn, call.id, call.name)
        wrapped = None
        try:
            emit(ToolCallStart(*identity))
            await _checkpoint()

            def approval(request, status):
                if status == "requested":
                    emit(PermissionRequested(record.run_id, record.turn, request))
                else:
                    emit(
                        PermissionResolved(record.run_id, record.turn, request, status)
                    )

            def handler_start():
                if context.sink:
                    context.sink.tool_start(record.run_id, record.turn, call.id)
                record.dispatched = True

            call_context = replace(
                tool_context,
                on_output=lambda text: emit(ToolExecutionUpdate(*identity, text)),
                on_approval=approval,
                on_handler_start=handler_start,
            )
            context.history.ensure_writable()
            record.tool_count += 1
            result = await executor.execute(
                call,
                snapshot.allowed,
                call_context,
                timeout=timeout,
                **({"before_tool": context.before_tool} if context.before_tool else {}),
            )
            tool_message = AgentToolResultMessage(
                message=to_tool_result_message(call, result), details=result.details
            )
            context.commit(tool_message, record.run_id, record.turn)
            wrapped = tool_message
            record.pending.pop(0)
            record.dispatched = False
            context.exposure.committed(snapshot, call, wrapped)
            if context.after_tool_commit:
                context.after_tool_commit(snapshot, call, wrapped)
            if context.skills and snapshot.allowed.contains(call.name):
                context.skills.committed(snapshot.allowed, record, call, wrapped)
            emit(MessageCommitted(record.run_id, record.turn, wrapped))
        except BaseException as exc:
            record.finish(_reason(exc))
            raise
        finally:
            status = (
                "result"
                if wrapped is not None
                else ("execution_unknown" if record.dispatched else "not_executed")
            )
            emit(ToolCallEnd(*identity, status, wrapped))
    record.batch_index = None


async def _agent_loop(
    context: AgentContext,
    config: AgentConfig,
    model_client: ModelClient,
    tool_executor: ToolExecutor,
    tool_context: ToolContext,
    *,
    record: _Record,
    emit: ProgressCallback,
    prepare_context=None,
    prepare_history=None,
    transform_context: TransformContext = default_transform_context,
    convert_to_llm: ConvertToLlm = default_convert_to_llm,
) -> AgentResult:
    exposure = context.exposure or RunExposure(
        context.active_tools,
        config.tool_exposure,
        config.request_options.tool_choice if config.request_options else None,
    )
    context = replace(context, run_messages=record.messages, exposure=exposure)
    run_id = record.run_id
    for turn in range(1, config.max_turns + 1):
        await _checkpoint()
        exposure.advance()
        record.turn = turn
        record.turn_attempt_start = record.compaction_attempts
        reason = "internal_error"
        try:
            emit(TurnStart(run_id, turn))
            if turn == 1:
                await record.commit_inputs(context, emit, natural_stop=False)
            await _checkpoint()
            if prepare_history is not None:
                try:
                    candidate = prepare_history(turn)
                except Exception as exc:
                    raise AgentContextError(
                        "Invalid effective history selection."
                    ) from exc
                await _checkpoint()
                if candidate is not None:
                    context.messages[:] = candidate
            model_context = (
                await prepare_context(context, record, emit)
                if prepare_context
                else await build_model_context(
                    context, transform_context, convert_to_llm
                )
            )
            if not prepare_context:
                await _checkpoint()
            try:
                response, snapshot = await _stream_assistant(
                    record, config, model_client, model_context, emit, exposure
                )
            except ContextOverflow:
                if not prepare_context or not config.context.auto:
                    raise
                model_context = await prepare_context(
                    context, record, emit, overflow=True
                )
                response, snapshot = await _stream_assistant(
                    record, config, model_client, model_context, emit, exposure
                )
            await _checkpoint()
            reason, calls = classify_response(
                response, model_context.messages, context.history.used_call_ids
            )
            if reason in ("completed", "continue"):
                context.commit(response, run_id, turn)
                if calls:
                    record.batch_index = context.history.length - 1
                    record.batch_assistant_id = response.id
                    record.pending = [c.id for c in calls]
                if reason == "completed" and not record.has_input:
                    record.final = response
                emit(MessageCommitted(run_id, turn, response))
                if calls:
                    await execute_tool_calls(
                        calls,
                        context,
                        tool_executor,
                        tool_context,
                        config.tool_timeout,
                        record,
                        emit,
                        snapshot,
                    )
                # A listener may already have cancelled while the turn was open.
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError
                if turn == config.max_turns and (calls or record.has_input):
                    reason = "max_turns"
            if reason not in ("continue", "completed"):
                record.finish(reason)
            elif record.final is None:
                await _checkpoint()
        except (
            AgentProtocolError,
            AgentContextError,
            ModelError,
            ToolTimeoutError,
            ToolUncertainError,
        ) as exc:
            if isinstance(
                exc, (AgentContextError, ModelCompatibilityError, ModelServiceError)
            ):
                record.diagnostic = str(exc)
            if isinstance(exc, CredentialError):
                record.diagnostic = "Missing model credential. Check the configured API key environment variable or .env file."
            record.model_access_denied = isinstance(exc, ModelAccessError)
            reason = _reason(exc)
        except BaseException as exc:
            reason = _reason(exc)
            raise
        finally:
            if reason not in ("continue", "completed"):
                reason = record.finish(reason)
            turn_reason = (
                "continue" if reason == "completed" and record.has_input else reason
            )
            emit(TurnEnd(run_id, turn, turn_reason))
        if record.stop_reason is not None:
            return record.result(record.stop_reason)
        if reason == "completed" and not record.has_input:
            return record.result("completed")
        if turn == config.max_turns:
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            return record.result("max_turns")
        await _checkpoint()
        await record.commit_inputs(context, emit, natural_stop=reason == "completed")
    raise AssertionError("max_turns must be positive")
