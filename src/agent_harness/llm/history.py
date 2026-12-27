import hashlib
import json
from collections.abc import Iterable

from agent_harness.core.messages import (
    AssistantMessage,
    Message,
    ProviderMessageData,
    ToolCallBlock,
    ToolResultMessage,
)

from .errors import ModelCompatibilityError, ModelProtocolError


def validate_tool_history(messages: Iterable[Message]) -> set[str]:
    seen = set()
    pending = {}
    for message in messages:
        if isinstance(message, ToolResultMessage):
            if pending.pop(message.tool_call_id, None) != message.tool_name:
                raise ModelProtocolError("unmatched, duplicate or misnamed tool result")
        elif pending:
            raise ModelProtocolError("expected results for preceding tool calls")
        elif isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ToolCallBlock):
                    if (
                        not block.id.strip()
                        or not block.name.strip()
                        or block.id in seen
                    ):
                        raise ModelProtocolError(
                            "empty tool identity or duplicate call ID"
                        )
                    seen.add(block.id)
                    pending[block.id] = block.name
    if pending:
        raise ModelProtocolError("missing results for preceding tool calls")
    return seen


def digest(items):
    return hashlib.sha256(
        json.dumps(
            items, sort_keys=True, ensure_ascii=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


class Prefix:
    """Hash the exact wire prefix once, preserving legacy Responses digests."""

    def __init__(self):
        self.items = []
        self._hash = hashlib.sha256(b"[")

    def append(self, item):
        if self.items:
            self._hash.update(b",")
        self._hash.update(
            json.dumps(
                item, sort_keys=True, ensure_ascii=True, separators=(",", ":")
            ).encode()
        )
        self.items.append(item)

    def digest(self):
        state = self._hash.copy()
        state.update(b"]")
        return state.hexdigest()


def _integrity(data, content):
    # Corruption check, not a substitute for the vendor signature.
    raw = data.model_dump(exclude={"integrity"})
    raw["visible"] = [b.model_dump() for b in content]
    return hashlib.sha256(
        json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def private_data(model, provider, prefix, items, content):
    if model.reasoning_replay == "never":
        return None
    data = ProviderMessageData(
        provider=provider.id,
        protocol=provider.api_protocol,
        endpoint=provider.base_url,
        model=model.id,
        prefix_digest=prefix,
        items=items,
    )
    data.integrity = _integrity(data, content)
    return data


def compatible(msg, model, provider):
    data = msg.provider_data
    return bool(
        model.reasoning_replay != "never"
        and data
        and data.protocol == provider.api_protocol
        and data.provider == provider.id
        and data.model == model.id
        and data.endpoint == provider.base_url
        and (not msg.provider or msg.provider == provider.id)
    )


def replay(msg, model, provider, prefix):
    data = msg.provider_data
    if compatible(msg, model, provider) and data.prefix_digest == prefix:
        if data.integrity is not None:
            if data.integrity == _integrity(data, msg.content):
                return data.items
        elif provider.api_protocol == "openai-responses":
            return data.items  # pre-15 sessions still check the visible projection
    return []


def require_reasoning(model, content, available, *, all_turns=False):
    if (
        model.reasoning_replay == "required"
        and not available
        and (all_turns or any(isinstance(b, ToolCallBlock) for b in content))
    ):
        raise ModelCompatibilityError(
            "Required tool reasoning is missing or incompatible. Restore the original model and prefix or start a new session."
        )
