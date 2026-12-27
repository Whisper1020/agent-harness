"""Anthropic Messages. Only complete client tool blocks enter the runtime."""

import json
import os
from uuid import uuid4

import httpx
from pydantic import ValidationError

from agent_harness.core.messages import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
)

from ..accounting import http_attempt, observe_usage, submitted
from ..errors import (
    ContextOverflow,
    ModelCompatibilityError,
    ModelProtocolError,
    ModelRequestError,
    ModelServiceError,
    ModelStreamError,
    service_error,
)
from ..events import (
    StreamDoneEvent,
    StreamStartEvent,
    TextDeltaEvent,
    ToolCallDeltaEvent,
)
from ..functions import bind_functions, resolve_functions
from ..history import (
    Prefix,
    private_data,
    replay,
    require_reasoning,
    validate_tool_history,
)
from ..types import NamedFunction, RequiredChoice


def load_sdk():
    try:
        import anthropic
    except ImportError:
        raise ModelCompatibilityError(
            "Install agent-harness[anthropic] for anthropic-messages."
        ) from None
    return anthropic


def message_limit(model, options):
    return options.max_tokens or min(
        model.max_output_tokens or 4096,
        4096,
        max(1, model.context_window // 8) if model.context_window else 4096,
    )


def _visible(block):
    if isinstance(block, TextBlock):
        return block.model_dump()
    if block.arguments is None:
        raise ModelCompatibilityError("Messages cannot replay malformed tool input.")
    return dict(type="tool_use", id=block.id, name=block.name, input=block.arguments)


def _assistant(msg, model, provider, prefix):
    visible = [_visible(b) for b in msg.content]
    items = replay(msg, model, provider, prefix)
    private = {"thinking", "redacted_thinking"}
    public = [i for i in items if i.get("type") not in private]
    # The API may attach a direct caller tag. Retain the original block verbatim.
    if (
        items
        and [
            {
                k: v
                for k, v in i.items()
                if not (k == "caller" and v == {"type": "direct"})
            }
            for i in public
        ]
        == visible
    ):
        for i in items:
            if (
                i.get("type") == "thinking"
                and provider.signed_thinking
                and not i.get("signature")
            ):
                raise ModelCompatibilityError("Missing Messages thinking signature.")
        require_reasoning(
            model, msg.content, any(i.get("type") in private for i in items)
        )
        return items
    require_reasoning(model, msg.content, False)
    return visible


def build_request(model, provider, context, options, *, preview=False):
    seen = validate_tool_history(context.messages)
    prefix = Prefix()
    system = []
    messages = []
    pending = []

    def add(role, blocks):
        if not blocks:
            raise ModelCompatibilityError("Empty message in Messages history.")
        entry = dict(role=role, content=blocks)
        messages.append(entry)
        prefix.append(entry)

    def flush_results():
        if pending:
            # Histories imported from other protocols may return results in reverse order.
            results = {r["tool_use_id"]: r for r in pending}
            add(
                "user",
                [
                    results[b["id"]]
                    for b in messages[-1]["content"]
                    if b["type"] == "tool_use"
                ],
            )
            pending.clear()

    started = False
    for msg in context.messages:
        if msg.role == "system":
            if started:
                raise ModelCompatibilityError(
                    "Messages requires leading system instructions."
                )
            system.extend(b.model_dump() for b in msg.content if b.text)
            continue
        if not started:
            started = True
            prefix.append({"system": system})
            if context.memory_reference:
                add("user", [dict(type="text", text=context.memory_reference)])
        if isinstance(msg, ToolResultMessage):
            pending.append(
                dict(
                    type="tool_result",
                    tool_use_id=msg.tool_call_id,
                    content="".join(b.text for b in msg.content),
                    is_error=msg.is_error,
                )
            )
            continue
        flush_results()
        if isinstance(msg, AssistantMessage):
            add("assistant", _assistant(msg, model, provider, prefix.digest()))
        else:
            add("user", [b.model_dump() for b in msg.content if b.text])
    flush_results()
    if not preview and (
        not messages or messages[0]["role"] != "user" or messages[-1]["role"] != "user"
    ):
        raise ModelCompatibilityError(
            "Messages requires a user start and no assistant prefill."
        )
    req = dict(
        model=model.id,
        messages=messages,
        stream=True,
        max_tokens=message_limit(model, options),
    )
    if system:
        req["system"] = system
    if options.temperature is not None:
        req["temperature"] = options.temperature
    if model.thinking:
        req["thinking"] = {"type": model.thinking}
        if model.thinking_budget:
            req["thinking"]["budget_tokens"] = model.thinking_budget
    choice = options.tool_choice
    tools, _ = resolve_functions(context.tools, choice)
    if tools:
        req["tools"] = [
            dict(name=t.name, description=t.description, input_schema=t.parameters)
            for t in tools
        ]
    if isinstance(choice, NamedFunction):
        req["tool_choice"] = dict(type="tool", name=choice.name)
    elif choice is not None:
        req["tool_choice"] = dict(
            type="any" if isinstance(choice, RequiredChoice) else choice
        )
    return req, prefix.digest(), seen


def _usage(fields):
    # Messages reports uncached input and two disjoint cache buckets.
    total = fields.get("input_tokens")
    read = fields.get("cache_read_input_tokens")
    created = fields.get("cache_creation_input_tokens")
    if total is not None:
        total += (read or 0) + (created or 0)
    return (
        Usage(
            input_tokens=total,
            output_tokens=fields.get("output_tokens"),
            cached_input_tokens=read,
            cache_creation_input_tokens=created,
        )
        if fields
        else None
    )


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ModelProtocolError("Duplicate JSON keys in tool input.")
    return result


class _State:
    def __init__(self, model, provider, prefix, seen):
        self.id = str(uuid4())
        self.model, self.provider, self.prefix = model, provider, prefix
        self.seen = seen
        self.started = self.stopped = False
        self.reason = None
        self.items = []
        self.content = []
        self.current = None
        self.usage = {}

    def _counts(self, usage):
        if usage is not None:
            for key in (
                "input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            ):
                value = getattr(usage, key, None)
                if value is not None:
                    if type(value) is not int or value < 0:
                        raise ModelProtocolError("Invalid token count.")
                    self.usage[key] = value

    def consume(self, e):
        kind = e.type
        if self.stopped:
            raise ModelProtocolError("Event after message_stop.")
        if kind == "ping":
            return
        if kind == "message_start" and not self.started:
            if (
                e.message.role != "assistant"
                or e.message.content != []
                or e.message.stop_reason is not None
            ):
                raise ModelProtocolError("Invalid message_start.")
            self.started = True
            self.served = e.message.model
            self._counts(e.message.usage)
            yield StreamStartEvent(message_id=self.id)
            return
        if not self.started:
            raise ModelProtocolError("Expected message_start.")
        if kind == "message_stop" and self.reason is not None:
            self.stopped = True
            return
        if self.reason is not None:
            raise ModelProtocolError("Expected message_stop.")
        if kind == "message_delta" and self.current is None:
            self.reason = e.delta.stop_reason
            if self.reason not in {
                "end_turn",
                "stop_sequence",
                "tool_use",
                "max_tokens",
                "refusal",
                "model_context_window_exceeded",
            }:
                raise ModelProtocolError("Unsupported Messages stop reason.")
            self._counts(e.usage)
            return
        if type(e.index) is not int or e.index != len(self.items):
            raise ModelProtocolError("Non-contiguous block index.")
        idx = len(self.content)
        if kind == "content_block_start" and self.current is None:
            block = e.content_block.model_dump(
                mode="json", exclude_none=True, exclude_unset=True
            )
            self.current = block
            self.fragments = []
            self.signatures = []
            match block["type"]:
                case "text":
                    if block["text"]:
                        yield TextDeltaEvent(content_index=idx, delta=block["text"])
                case "tool_use":
                    if block.get("caller", {"type": "direct"}) != {"type": "direct"}:
                        raise ModelProtocolError("Unsupported server-side tool caller.")
                    if (
                        not block["id"].strip()
                        or not block["name"].strip()
                        or block["id"] in self.seen
                        or not isinstance(block["input"], dict)
                    ):
                        raise ModelProtocolError("Invalid or repeated tool identity.")
                    self.seen.add(block["id"])
                    yield ToolCallDeltaEvent(
                        content_index=idx,
                        tool_call_id=block["id"],
                        tool_name=block["name"],
                    )
                case "thinking":
                    if not isinstance(block["thinking"], str) or not isinstance(
                        block.get("signature", ""), str
                    ):
                        raise ModelProtocolError("Invalid thinking block.")
                case "redacted_thinking":
                    if not isinstance(block["data"], str) or not block["data"]:
                        raise ModelProtocolError("Invalid redacted thinking.")
                case _:
                    raise ModelProtocolError(
                        "Unsupported Messages content or server tool."
                    )
        elif kind == "content_block_delta" and self.current is not None:
            block = self.current
            delta = e.delta
            match block["type"], delta.type:
                case "text", "text_delta":
                    self.fragments.append(delta.text)
                    yield TextDeltaEvent(content_index=idx, delta=delta.text)
                case "tool_use", "input_json_delta":
                    self.fragments.append(delta.partial_json)
                    yield ToolCallDeltaEvent(
                        content_index=idx,
                        tool_call_id=block["id"],
                        tool_name=block["name"],
                        arguments_delta=delta.partial_json,
                    )
                case "thinking", "thinking_delta" if (
                    not self.signatures and not block.get("signature")
                ):
                    self.fragments.append(delta.thinking)
                case "thinking", "signature_delta" if not block.get("signature"):
                    self.signatures.append(delta.signature)
                case _:
                    raise ModelProtocolError("Unexpected Messages delta.")
        elif kind == "content_block_stop" and self.current is not None:
            self.close_block()
        else:
            raise ModelProtocolError("Unexpected Messages event order.")

    def close_block(self):
        block = self.current
        raw = "".join(self.fragments)
        match block["type"]:
            case "text":
                block["text"] += raw
                self.content.append(TextBlock(text=block["text"]))
            case "tool_use":
                if raw:
                    if block["input"]:
                        raise ModelProtocolError("Ambiguous tool input.")
                    block["input"] = json.loads(raw, object_pairs_hook=_unique)
                if not isinstance(block["input"], dict):
                    raise ModelProtocolError("Expected object tool input.")
                self.content.append(
                    ToolCallBlock(
                        id=block["id"],
                        name=block["name"],
                        arguments=block["input"],
                        raw_arguments=raw or None,
                    )
                )
            case "thinking":
                block["thinking"] += raw
                if self.signatures:
                    block["signature"] = "".join(self.signatures)
                if (
                    self.provider.signed_thinking
                    and not block.get("signature", "").strip()
                ):
                    raise ModelProtocolError("Missing Messages thinking signature.")
        self.items.append(block)
        self.current = None

    def finish(self):
        if not self.stopped:
            raise ModelStreamError("Messages stream ended before message_stop.")
        calls = any(isinstance(b, ToolCallBlock) for b in self.content)
        reason = {
            "tool_use": "tool_calls",
            "max_tokens": "length",
            "model_context_window_exceeded": "length",
            "refusal": "content_filter",
        }.get(self.reason, "stop")
        if calls != (reason == "tool_calls") or (reason == "stop" and not self.content):
            raise ModelProtocolError(
                "Messages terminal state disagrees with tool calls or text."
            )
        hidden = any(i["type"] in ("thinking", "redacted_thinking") for i in self.items)
        require_reasoning(self.model, self.content, hidden)
        usage = _usage(self.usage)
        return AssistantMessage(
            id=self.id,
            content=self.content,
            provider=self.provider.id,
            model=self.served,
            usage=usage,
            stop_reason=reason,
            provider_data=private_data(
                self.model, self.provider, self.prefix, self.items, self.content
            )
            if hidden
            else None,
        )


class AnthropicMessagesAdapter:
    async def stream(self, model, provider, context, options, *, api_key):
        sdk = load_sdk()
        if os.getenv("ANTHROPIC_CUSTOM_HEADERS"):
            raise ModelRequestError("Ambient SDK headers are not permitted.")
        request, prefix, seen = build_request(model, provider, context, options)
        state = _State(model, provider, prefix, seen)
        async with httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            event_hooks={"request": [http_attempt]},
        ) as transport:
            async with sdk.AsyncAnthropic(
                api_key=api_key,
                base_url=provider.base_url,
                http_client=transport,
                timeout=options.timeout or 120,
                max_retries=options.max_retries
                if options.max_retries is not None
                else 2,
            ) as client:
                bind_functions(request, messages=True)
                submitted()
                try:
                    stream = await client.messages.create(**request)
                except sdk.APIStatusError as exc:
                    if exc.status_code in (400, 413) and (
                        "prompt is too long" in str(exc).lower()
                        or "context_window_exceeded" in str(exc)
                    ):
                        raise ContextOverflow(
                            "Model context window exceeded."
                        ) from None
                    raise service_error(exc) from None
                except (sdk.APITimeoutError, httpx.TimeoutException):
                    raise ModelServiceError("timeout") from None
                except (sdk.AnthropicError, httpx.HTTPError):
                    raise ModelRequestError("Could not open Messages stream.") from None
                async with stream:
                    try:
                        async for event in stream:
                            for progress in state.consume(event):
                                yield progress
                        result = state.finish()
                    except ModelProtocolError:
                        raise
                    except (
                        KeyError,
                        AttributeError,
                        TypeError,
                        ValueError,
                        RecursionError,
                        ValidationError,
                    ):
                        raise ModelProtocolError(
                            "Malformed Messages payload."
                        ) from None
                    except (sdk.AnthropicError, httpx.HTTPError):
                        raise ModelStreamError("Messages stream interrupted.") from None
        observe_usage(result.usage)
        yield StreamDoneEvent(message=result)
