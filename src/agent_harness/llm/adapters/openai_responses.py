"""Stateless Responses protocol conversion. Only completed output enters history."""

import hashlib
import json
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import openai

from agent_harness.core.messages import (
    AssistantMessage,
    ProviderMessageData,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
)
from agent_harness.llm.errors import ContextOverflow

from ..accounting import observe_usage, submitted
from ..errors import (
    ModelAccessError,
    ModelProtocolError,
    ModelRequestError,
    ModelStreamError,
)
from ..events import (
    StreamDoneEvent,
    StreamStartEvent,
    TextDeltaEvent,
    ToolCallDeltaEvent,
)
from ..functions import bind_functions, function_fields
from ..history import validate_tool_history
from .openai_transport import sdk_client


def official_sol(model, provider):
    return (
        model.id == "gpt-6.2-sol"
        and urlsplit(provider.base_url).hostname == "api.openai.com"
    )


def digest(items):
    return hashlib.sha256(
        json.dumps(
            items, sort_keys=True, ensure_ascii=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def blocks(items):
    content = []
    ids = set()
    for item in items:
        kind = item["type"]
        if kind == "function_call":
            call_id, name, raw = item["call_id"], item["name"], item["arguments"]
            if not call_id or not name or call_id in ids:
                raise ModelProtocolError("Invalid function call identity.")
            ids.add(call_id)
            try:
                block = ToolCallBlock(
                    id=call_id, name=name, arguments=json.loads(raw), raw_arguments=raw
                )
            except (ValueError, RecursionError):
                block = ToolCallBlock(
                    id=call_id, name=name, arguments=None, raw_arguments=raw
                )
            content.append(block)
        elif kind == "message":
            for part in item["content"]:
                if part["type"] not in {"output_text", "refusal"}:
                    raise ModelProtocolError("Unsupported response message content.")
                content.append(
                    TextBlock(
                        text=part["text"]
                        if part["type"] == "output_text"
                        else part["refusal"]
                    )
                )
        elif kind != "reasoning":
            raise ModelProtocolError("Unsupported Responses output item.")
    return content


def request_for(model, provider, context, options):
    return _build_request(model, provider, context, options)[0]


def _build_request(model, provider, context, options):
    validate_tool_history(context.messages)
    items = []
    # Canonical JSON of the open array. Snapshot only the hash, not the full prefix.
    prefix = hashlib.sha256(b"[")

    def append(item):
        if items:
            prefix.update(b",")
        prefix.update(
            json.dumps(
                item, sort_keys=True, ensure_ascii=True, separators=(",", ":")
            ).encode()
        )
        items.append(item)

    def prefix_digest():
        snapshot = prefix.copy()
        snapshot.update(b"]")
        return snapshot.hexdigest()

    reference = context.memory_reference
    for msg in context.messages:
        if reference and msg.role != "system":
            append(dict(role="user", content=reference))
            reference = ""
        if isinstance(msg, AssistantMessage):
            data = msg.provider_data
            if (
                data
                and data.protocol == provider.api_protocol
                and data.provider == provider.id
                and data.endpoint == provider.base_url
                and data.model == model.id
                and data.prefix_digest == prefix_digest()
                and blocks(data.items) == msg.content
            ):
                for item in data.items:
                    append(item)
                continue
            for block in msg.content:
                if isinstance(block, TextBlock):
                    append(dict(role="assistant", content=block.text))
                else:
                    append(
                        dict(
                            type="function_call",
                            call_id=block.id,
                            name=block.name,
                            arguments=block.raw_arguments
                            if block.arguments is None
                            else json.dumps(block.arguments),
                        )
                    )
        else:
            text = "".join(b.text for b in msg.content)
            if isinstance(msg, ToolResultMessage):
                append(
                    dict(
                        type="function_call_output",
                        call_id=msg.tool_call_id,
                        output=("Tool execution failed: " if msg.is_error else "")
                        + text,
                    )
                )
            else:
                append(dict(role=msg.role, content=text))
    req = dict(
        model=model.id,
        input=items,
        store=False,
        stream=True,
        include=["reasoning.encrypted_content"],
    )
    req.update(function_fields(context.tools, options.tool_choice, responses=True))
    if options.max_tokens is not None:
        req["max_output_tokens"] = options.max_tokens
    if options.temperature is not None:
        if official_sol(model, provider):
            raise ModelProtocolError("Remove temperature for GPT-6.2 Sol.")
        req["temperature"] = options.temperature
    return req, prefix_digest()


class OpenAIResponsesAdapter:
    async def stream(self, model, provider, context, options, *, api_key):
        request, input_digest = _build_request(model, provider, context, options)
        message_id = str(uuid4())
        indices = {}
        calls = {}
        finished_arguments = {}
        completed_items = {}
        final = None
        async with sdk_client(provider, options, api_key) as sdk:
            try:
                bind_functions(request)
                submitted()
                stream = await sdk.responses.create(**request)
            except openai.APIStatusError as exc:
                if exc.status_code in (400, 413) and exc.code in (
                    "context_length_exceeded",
                    "context_window_exceeded",
                ):
                    raise ContextOverflow("Model context window exceeded.") from None
                if exc.status_code in (401, 403):
                    raise ModelAccessError() from None
                raise ModelRequestError(
                    f"model request failed (HTTP {exc.status_code})"
                ) from None
            except (openai.OpenAIError, httpx.HTTPError):
                raise ModelRequestError("could not open model response") from None
            async with stream:
                yield StreamStartEvent(message_id=message_id)
                try:
                    async for e in stream:
                        kind = e.type
                        if final is not None:
                            raise ModelProtocolError("Event after terminal response.")
                        if (
                            kind == "response.output_item.added"
                            and e.item.type == "function_call"
                        ):
                            calls[e.output_index] = (
                                e.item.id,
                                e.item.call_id,
                                e.item.name,
                            )
                            idx = indices.setdefault((e.output_index, 0), len(indices))
                            yield ToolCallDeltaEvent(
                                content_index=idx,
                                tool_call_id=e.item.call_id,
                                tool_name=e.item.name,
                            )
                        elif kind == "response.function_call_arguments.delta":
                            item_id, call_id, name = calls[e.output_index]
                            if item_id != e.item_id:
                                raise ModelProtocolError(
                                    "Function item identity changed."
                                )
                            yield ToolCallDeltaEvent(
                                content_index=indices[e.output_index, 0],
                                tool_call_id=call_id,
                                tool_name=name,
                                arguments_delta=e.delta,
                            )
                        elif kind == "response.function_call_arguments.done":
                            if calls[e.output_index][0] != e.item_id:
                                raise ModelProtocolError(
                                    "Function item identity changed."
                                )
                            finished_arguments[e.output_index] = e.arguments
                        elif kind == "response.output_item.done":
                            completed_items[e.output_index] = e.item.model_dump(
                                mode="json", exclude_none=True
                            )
                        elif kind in (
                            "response.output_text.delta",
                            "response.refusal.delta",
                        ):
                            idx = indices.setdefault(
                                (e.output_index, e.content_index), len(indices)
                            )
                            yield TextDeltaEvent(content_index=idx, delta=e.delta)
                        elif kind in ("response.failed", "error"):
                            raise ModelStreamError("Responses stream reported failure.")
                        elif kind in ("response.completed", "response.incomplete"):
                            r = e.response
                            if kind != "response." + r.status:
                                raise ModelProtocolError(
                                    "Inconsistent terminal status."
                                )
                            items = [
                                i.model_dump(mode="json", exclude_none=True)
                                for i in r.output
                            ]
                            if any(
                                idx >= len(items) or items[idx] != item
                                for idx, item in completed_items.items()
                            ):
                                raise ModelProtocolError(
                                    "Terminal output differs from completed items."
                                )
                            for idx, arguments in finished_arguments.items():
                                if (
                                    idx >= len(items)
                                    or items[idx].get("arguments") != arguments
                                ):
                                    raise ModelProtocolError(
                                        "Terminal function arguments changed."
                                    )
                            if r.status == "completed" and any(
                                i.get("status")
                                in ("incomplete", "in_progress", "failed")
                                for i in items
                            ):
                                raise ModelProtocolError(
                                    "Unfinished output item in completed response."
                                )
                            content = blocks(items)
                            reason = (
                                "tool_calls"
                                if any(isinstance(b, ToolCallBlock) for b in content)
                                else "stop"
                            )
                            if r.status == "incomplete":
                                reason = {
                                    "max_output_tokens": "length",
                                    "content_filter": "content_filter",
                                }.get(
                                    getattr(r.incomplete_details, "reason", None),
                                    "unknown",
                                )
                            observe_usage(r.usage)
                            final = AssistantMessage(
                                id=message_id,
                                model=r.model,
                                provider=provider.id,
                                content=content,
                                stop_reason=reason,
                                usage=Usage(
                                    input_tokens=getattr(r.usage, "input_tokens", None),
                                    output_tokens=getattr(
                                        r.usage, "output_tokens", None
                                    ),
                                )
                                if r.usage
                                else None,
                                provider_data=ProviderMessageData(
                                    provider=provider.id,
                                    protocol=provider.api_protocol,
                                    model=model.id,
                                    endpoint=provider.base_url,
                                    prefix_digest=input_digest,
                                    items=items,
                                )
                                if r.status == "completed"
                                else None,
                            )
                except (KeyError, ValueError, TypeError, AttributeError):
                    raise ModelProtocolError("Malformed Responses payload.") from None
                except (openai.OpenAIError, httpx.HTTPError):
                    raise ModelStreamError("Responses stream interrupted.") from None
        if final is None:
            raise ModelStreamError("Responses stream ended without terminal event.")
        yield StreamDoneEvent(message=final)
