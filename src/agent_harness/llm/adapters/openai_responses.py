"""Stateless Responses protocol conversion. Only completed output enters history."""

import json
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import openai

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
    StreamDoneEvent,
    StreamStartEvent,
    TextDeltaEvent,
    ToolCallDeltaEvent,
)
from ..functions import bind_functions, function_fields
from ..history import (
    Prefix,
    private_data,
    replay,
    require_reasoning,
    validate_tool_history,
)
from .openai_transport import sdk_client


def official_sol(model, provider):
    return (
        model.id == "gpt-6.2-sol"
        and urlsplit(provider.base_url).hostname == "api.openai.com"
    )


def encrypted(items):
    parts = [i for i in items if i.get("type") == "reasoning"]
    return bool(parts) and all(
        isinstance(i.get("encrypted_content"), str) and i["encrypted_content"]
        for i in parts
    )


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
        elif kind == "reasoning":
            if item.get("encrypted_content") is not None and not isinstance(
                item["encrypted_content"], str
            ):
                raise ModelProtocolError("Invalid encrypted reasoning.")
        else:
            raise ModelProtocolError("Unsupported Responses output item.")
    return content


def request_for(model, provider, context, options):
    return _build_request(model, provider, context, options)[0]


def _build_request(model, provider, context, options):
    validate_tool_history(context.messages)
    prefix = Prefix()
    items, append, prefix_digest = prefix.items, prefix.append, prefix.digest

    reference = context.memory_reference
    for msg in context.messages:
        if reference and msg.role != "system":
            append(dict(role="user", content=reference))
            reference = ""
        if isinstance(msg, AssistantMessage):
            original = replay(msg, model, provider, prefix_digest())
            if original and blocks(original) == msg.content:
                require_reasoning(model, msg.content, encrypted(original))
                for item in original:
                    append(item)
                continue
            require_reasoning(model, msg.content, False)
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
    if model.reasoning_effort:
        req["reasoning"] = {"effort": model.reasoning_effort}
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
        reasoning_ids = {}
        fragments = {}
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
                raise service_error(exc) from None
            except (openai.APITimeoutError, httpx.TimeoutException):
                raise ModelServiceError("timeout") from None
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
                            and e.item.type == "reasoning"
                        ):
                            if e.output_index in reasoning_ids:
                                raise ModelProtocolError("Duplicate reasoning item.")
                            reasoning_ids[e.output_index] = e.item.id
                        elif (
                            kind == "response.output_item.added"
                            and e.item.type == "function_call"
                        ):
                            if e.output_index in calls or e.output_index < 0:
                                raise ModelProtocolError(
                                    "Duplicate or invalid tool index."
                                )
                            fragments[e.output_index] = []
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
                            if (
                                e.output_index in finished_arguments
                                or e.output_index in completed_items
                            ):
                                raise ModelProtocolError(
                                    "Unexpected arguments after completion."
                                )
                            fragments[e.output_index].append(e.delta)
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
                            if (
                                e.output_index in finished_arguments
                                or calls[e.output_index][0] != e.item_id
                            ):
                                raise ModelProtocolError(
                                    "Function item identity changed."
                                )
                            finished_arguments[e.output_index] = e.arguments
                        elif kind == "response.output_item.done":
                            if e.output_index in completed_items or e.output_index < 0:
                                raise ModelProtocolError(
                                    "Invalid completed item index."
                                )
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
                            for idx, identity in reasoning_ids.items():
                                if (
                                    idx < 0
                                    or idx >= len(items)
                                    or items[idx]["type"] != "reasoning"
                                    or items[idx].get("id") != identity
                                ):
                                    raise ModelProtocolError(
                                        "Reasoning item identity changed."
                                    )
                            for idx, identity in calls.items():
                                if (
                                    idx < 0
                                    or idx >= len(items)
                                    or items[idx]["type"] != "function_call"
                                    or tuple(
                                        items[idx].get(k)
                                        for k in ("id", "call_id", "name")
                                    )
                                    != identity
                                    or (
                                        fragments[idx]
                                        and "".join(fragments[idx])
                                        != items[idx]["arguments"]
                                    )
                                ):
                                    raise ModelProtocolError(
                                        "Terminal tool call changed."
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
                            if r.status == "completed":
                                require_reasoning(model, content, encrypted(items))
                            final = AssistantMessage(
                                id=message_id,
                                model=r.model,
                                provider=provider.id,
                                content=content,
                                stop_reason=reason,
                                usage=openai_usage(r.usage),
                                provider_data=private_data(
                                    model, provider, input_digest, items, content
                                )
                                if r.status == "completed"
                                else None,
                            )
                except ModelProtocolError:
                    raise
                except (KeyError, ValueError, TypeError, AttributeError):
                    raise ModelProtocolError("Malformed Responses payload.") from None
                except (openai.OpenAIError, httpx.HTTPError):
                    raise ModelStreamError("Responses stream interrupted.") from None
        if final is None:
            raise ModelStreamError("Responses stream ended without terminal event.")
        yield StreamDoneEvent(message=final)
