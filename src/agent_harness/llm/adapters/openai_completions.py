"""OpenAI Chat Completions request conversion and streaming."""

import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from uuid import uuid4

import httpx
import openai
from openai.types.chat import ChatCompletionChunk
from openai.types.chat.chat_completion_chunk import (
    Choice,
    ChoiceDelta,
    ChoiceDeltaToolCall,
    ChoiceDeltaToolCallFunction,
)
from pydantic import ValidationError

from agent_harness.core.messages import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
)
from agent_harness.llm.errors import ContextOverflow

from ..accounting import openai_usage, submitted
from ..errors import (
    ModelProtocolError,
    ModelRequestError,
    ModelServiceError,
    ModelStreamError,
    service_error,
)
from ..events import (
    ModelStreamEvent,
    StreamDoneEvent,
    StreamStartEvent,
    TextDeltaEvent,
    ToolCallDeltaEvent,
)
from ..functions import bind_functions, function_fields
from ..history import (
    Prefix,
    digest,
    private_data,
    replay,
    require_reasoning,
    validate_tool_history,
)
from ..types import ModelConfig, ModelContext, ProviderConfig, RequestOptions
from .openai_transport import sdk_client


def _history(context: ModelContext, model=None, provider=None):
    validate_tool_history(context.messages)
    prefix = Prefix()
    reference = context.memory_reference
    for msg in context.messages:
        if reference and msg.role != "system":
            prefix.append({"role": "user", "content": reference})
            reference = ""
        text = "".join(b.text for b in msg.content if isinstance(b, TextBlock))
        item = {"role": msg.role, "content": text}
        if isinstance(msg, ToolResultMessage):
            item["tool_call_id"] = msg.tool_call_id
            if msg.is_error:
                item["content"] = "Tool execution failed: " + text
        elif isinstance(msg, AssistantMessage):
            calls = []
            for b in msg.content:
                if isinstance(b, ToolCallBlock):
                    args = (
                        b.raw_arguments
                        if b.arguments is None
                        else json.dumps(
                            b.arguments, ensure_ascii=False, allow_nan=False
                        )
                    )
                    calls.append(
                        {
                            "id": b.id,
                            "type": "function",
                            "function": {"name": b.name, "arguments": args},
                        }
                    )
            if calls:
                item.update(content=text or None, tool_calls=calls)
            items = (
                replay(msg, model, provider, prefix.digest())
                if model and provider
                else []
            )
            if (
                items
                and len(items) == 1
                and items[0].get("type") == "reasoning_content"
                and isinstance(items[0].get("text"), str)
            ):
                item["reasoning_content"] = items[0]["text"]
            if model:
                require_reasoning(
                    model,
                    msg.content,
                    bool(item.get("reasoning_content")),
                    all_turns=bool(context.tools),
                )
        prefix.append(item)
    return prefix.items


def _request(model, provider, context, options):
    request = {
        "model": model.id,
        "stream": True,
        "messages": _history(context, model, provider),
    }
    request.update(function_fields(context.tools, options.tool_choice, responses=False))
    if options.max_tokens is not None:
        request[model.output_token_field] = options.max_tokens
    if options.temperature is not None:
        request["temperature"] = options.temperature
    if provider.stream_usage:
        request["stream_options"] = {"include_usage": True}
    if model.reasoning_effort:
        request["reasoning_effort"] = model.reasoning_effort
    thinking = "disabled" if model.disable_thinking else model.thinking
    if thinking:
        request["extra_body"] = (
            {"enable_thinking": thinking == "enabled"}
            if provider.chat_thinking_field == "enable_thinking"
            else {"thinking": {"type": thinking}}
        )
    return request


@dataclass
class _Call:
    content_index: int
    id: str = ""
    name: str = ""
    fragments: list[str] = field(default_factory=list)

    def finish(self) -> ToolCallBlock:
        if not self.id.strip() or not self.name.strip():
            raise ModelProtocolError("incomplete tool identity")
        raw = "".join(self.fragments)
        try:
            return ToolCallBlock(
                id=self.id, name=self.name, arguments=json.loads(raw), raw_arguments=raw
            )
        except (ValueError, RecursionError):
            return ToolCallBlock(
                id=self.id, name=self.name, arguments=None, raw_arguments=raw
            )


class _Response:
    def __init__(self, model: ModelConfig, provider: ProviderConfig, messages):
        self.requested, self.profile, self.messages = model, provider, messages
        self.reasoning = []
        self.id = str(uuid4())
        self.model = model.id
        self.provider = provider.id
        self.blocks: list[list[str] | _Call] = []
        self.calls: dict[int, _Call] = {}
        self.text_index: int | None = None
        self.finish_reason = None
        self.usage = None

    def consume(self, chunk: ChatCompletionChunk):
        if getattr(chunk, "model", None):
            if not isinstance(chunk.model, str):
                raise ModelProtocolError("invalid model identifier")
            self.model = chunk.model
        if chunk.usage is not None:
            self.usage = openai_usage(chunk.usage, chat=True)
        choices = getattr(chunk, "choices", None)
        if choices == []:
            return
        if (
            not isinstance(choices, list)
            or len(choices) != 1
            or not isinstance(choices[0], Choice)
            or getattr(choices[0], "index", None) != 0
        ):
            raise ModelProtocolError("expected one completion choice at index zero")
        choice = chunk.choices[0]
        if self.finish_reason is not None:
            raise ModelProtocolError("unexpected choice after finish reason")
        delta = getattr(choice, "delta", None)
        if not isinstance(delta, ChoiceDelta):
            raise ModelProtocolError("missing completion delta")
        if any(
            getattr(delta, key, None)
            for key in (
                "reasoning",
                "reasoning_details",
                "thinking",
                "function_call",
                "refusal",
                "audio",
            )
        ):
            raise ModelProtocolError(
                "unsupported reasoning, refusal, audio or legacy function delta"
            )
        thought = getattr(delta, "reasoning_content", None)
        if thought is not None:
            if not isinstance(thought, str):
                raise ModelProtocolError("Invalid reasoning_content delta.")
            self.reasoning.append(thought)
        if delta.role not in (None, "assistant"):
            raise ModelProtocolError("unexpected response role")
        if delta.content is not None and not isinstance(delta.content, str):
            raise ModelProtocolError("invalid text delta")
        if delta.content:
            if self.text_index is None:
                self.text_index = len(self.blocks)
                self.blocks.append([])
            self.blocks[self.text_index].append(delta.content)
            yield TextDeltaEvent(content_index=self.text_index, delta=delta.content)
        for part in delta.tool_calls or []:
            if (
                not isinstance(part, ChoiceDeltaToolCall)
                or type(getattr(part, "index", None)) is not int
                or part.index < 0
                or part.type not in (None, "function")
            ):
                raise ModelProtocolError("invalid tool delta index or type")
            self.text_index = None
            call = self.calls.get(part.index)
            if call is None:
                call = _Call(len(self.blocks))
                self.blocks.append(call)
                self.calls[part.index] = call
            if part.id is not None and not isinstance(part.id, str):
                raise ModelProtocolError("invalid tool ID fragment")
            call.id += part.id or ""
            args = ""
            if part.function is not None:
                if not isinstance(part.function, ChoiceDeltaToolCallFunction) or any(
                    value is not None and not isinstance(value, str)
                    for value in (part.function.name, part.function.arguments)
                ):
                    raise ModelProtocolError("invalid function delta")
                call.name += part.function.name or ""
                args = part.function.arguments or ""
                call.fragments.append(args)
            yield ToolCallDeltaEvent(
                content_index=call.content_index,
                tool_call_id=call.id or None,
                tool_name=call.name or None,
                arguments_delta=args,
            )
        if choice.finish_reason:
            if not isinstance(choice.finish_reason, str):
                raise ModelProtocolError("invalid finish reason")
            self.finish_reason = choice.finish_reason

    def finish(self):
        if self.finish_reason is None:
            if self.reasoning:
                raise ModelProtocolError("Incomplete reasoning stream.")
            raise ModelStreamError("stream ended without a finish reason")
        content = [
            b.finish() if isinstance(b, _Call) else TextBlock(text="".join(b))
            for b in self.blocks
        ]
        if len({c.id for c in self.calls.values()}) != len(self.calls):
            raise ModelProtocolError("duplicate tool call ID in response")
        reason = (
            self.finish_reason
            if self.finish_reason in {"stop", "length", "tool_calls", "content_filter"}
            else "unknown"
        )
        thought = "".join(self.reasoning)
        require_reasoning(self.requested, content, bool(thought))
        if thought and not content and reason == "stop":
            raise ModelProtocolError("Missing visible completion.")
        return AssistantMessage(
            id=self.id,
            provider_data=private_data(
                self.requested,
                self.profile,
                digest(self.messages),
                [{"type": "reasoning_content", "text": thought}],
                content,
            )
            if thought and reason in {"stop", "tool_calls"}
            else None,
            content=content,
            provider=self.provider,
            model=self.model,
            usage=self.usage,
            stop_reason=reason,
        )


class OpenAICompletionsAdapter:
    async def stream(
        self,
        model: ModelConfig,
        provider: ProviderConfig,
        context: ModelContext,
        options: RequestOptions,
        *,
        api_key: str,
    ) -> AsyncGenerator[ModelStreamEvent, None]:
        request = _request(model, provider, context, options)
        response = _Response(model, provider, request["messages"])
        async with sdk_client(provider, options, api_key) as sdk:
            try:
                bind_functions(request)
                submitted()
                stream = await sdk.chat.completions.create(**request)
            except openai.APIStatusError as exc:
                if exc.status_code in (400, 413) and exc.code in (
                    "context_length_exceeded",
                    "context_window_exceeded",
                ):
                    raise ContextOverflow("Model context window exceeded.") from None
                raise service_error(exc) from None
            except (openai.APITimeoutError, httpx.TimeoutException):
                raise ModelServiceError("timeout") from None
            except (openai.OpenAIError, httpx.HTTPError):
                raise ModelRequestError("could not open model response") from None
            async with stream:
                yield StreamStartEvent(message_id=response.id)
                try:
                    async for chunk in stream:
                        if not isinstance(chunk, ChatCompletionChunk):
                            raise ModelProtocolError("invalid completion chunk")
                        for event in response.consume(chunk):
                            yield event
                except (ValidationError, json.JSONDecodeError, UnicodeDecodeError):
                    raise ModelProtocolError("malformed completion payload") from None
                except (openai.OpenAIError, httpx.HTTPError):
                    raise ModelStreamError("model stream interrupted") from None
        yield StreamDoneEvent(message=response.finish())
