"""Local wire projection. Never send, log or include private material in display values."""

import json
from dataclasses import dataclass

from agent_harness.core.estimation import count_text
from agent_harness.core.messages import AssistantMessage

from .adapters.anthropic_messages import build_request
from .adapters.openai_completions import _history
from .adapters.openai_responses import request_for
from .errors import ModelProtocolError
from .functions import function_fields
from .types import RequestOptions


@dataclass(frozen=True)
class WireCost:
    tools: int = 0
    reasoning: int = 0
    opaque: int = 0
    visible: int = 0


def _size(value):
    return count_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def wire_cost(ctx, model, provider, options=None):
    has_private = any(
        isinstance(m, AssistantMessage) and m.provider_data for m in ctx.messages
    )
    if not provider or (not ctx.tools and not has_private):
        return WireCost()
    protocol = provider.api_protocol
    projection = RequestOptions(tool_choice=options.tool_choice if options else None)
    # A reference may still be injected after estimation. Enforce required replay
    # only on the final request, after all transformations.
    if model.reasoning_replay == "required":
        model = model.model_copy(update={"reasoning_replay": "auto"})
    try:
        if protocol == "anthropic-messages":
            req, _, _ = build_request(model, provider, ctx, projection, preview=True)
            items = req["messages"]
            system = req.get("system", [])
        elif protocol == "openai-responses":
            req = request_for(model, provider, ctx, projection)
            items = req["input"]
            system = []
        else:
            req = function_fields(ctx.tools, projection.tool_choice, responses=False)
            items = _history(ctx, model, provider)
            system = []
    except ModelProtocolError:
        # Incomplete history can be inspected before recovery, never submitted.
        return WireCost(opaque=int(has_private))
    visible = _size(system) if system else 0
    reasoning = opaque = 0
    for item in items:
        if item.get("type") == "reasoning":
            opaque += int(bool(item.get("encrypted_content")))
            for key in ("summary", "content"):
                if item.get(key):
                    reasoning += _size(item[key])
            continue
        if protocol == "anthropic-messages" and item["role"] == "assistant":
            public = []
            for block in item["content"]:
                if block["type"] == "thinking":
                    reasoning += count_text(block["thinking"])
                    opaque += int(bool(block.get("signature")))
                elif block["type"] == "redacted_thinking":
                    opaque += 1
                else:
                    public.append(block)
            item = dict(item, content=public)
        if "reasoning_content" in item:
            reasoning += count_text(item["reasoning_content"])
            item = {k: v for k, v in item.items() if k != "reasoning_content"}
        visible += 4 + _size(item)
    return WireCost(
        sum(_size(req[k]) for k in ("tools", "tool_choice") if req.get(k)),
        reasoning,
        opaque,
        visible,
    )
