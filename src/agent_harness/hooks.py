"""Ordered, per-agent control callbacks. No extension loading or session dependency."""

from __future__ import annotations

import asyncio
import inspect
import logging
from copy import deepcopy
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .agent.context import WorkingMessage
    from .agent.management import ContextUsage


class HookType(StrEnum):
    BEFORE_RUN = "before_run"
    BEFORE_TOOL_CALL = "before_tool_call"
    TRANSFORM_CONTEXT = "transform_context"
    BEFORE_COMPACTION = "before_compaction"


class RunDecision(StrEnum):
    PASS = "pass"
    BLOCK = "block"


class ToolCallDecision(StrEnum):
    PASS = "pass"
    BLOCK = "block"
    REQUIRE_APPROVAL = "require_approval"


@dataclass(frozen=True, slots=True)
class ExtensionContext:
    cwd: Path
    model: str
    provider: str
    active_tools: tuple[str, ...]


@dataclass(frozen=True)
class BeforeRun:
    run_id: str
    prompt: str
    skill: str | None = None


@dataclass(frozen=True)
class BeforeRunResult:
    decision: RunDecision
    reason: str | None = None


@dataclass(frozen=True)
class BeforeToolCall:
    run_id: str
    turn_index: int
    tool_call_id: str
    tool_name: str
    arguments: dict[str, object]


@dataclass(frozen=True)
class BeforeToolCallResult:
    decision: ToolCallDecision
    reason: str | None = None


@dataclass(frozen=True)
class TransformContext:
    messages: list[WorkingMessage]


@dataclass(frozen=True)
class TransformContextResult:
    messages: list[WorkingMessage]


@dataclass(frozen=True)
class BeforeCompaction:
    reason: str
    usage: ContextUsage
    older_count: int
    instructions: str | None


@dataclass(frozen=True)
class BeforeCompactionResult:
    instructions: str


def validate_hook(name, handler):
    try:
        kind = HookType(name)
        inspect.signature(handler).bind(None, None)
        for target in (handler, getattr(handler, "__call__", None)):
            if inspect.isgeneratorfunction(target) or inspect.isasyncgenfunction(
                target
            ):
                raise TypeError
        return kind
    except (ValueError, TypeError):
        raise ValueError(
            "Expected a supported hook and a (event, ctx) callback."
        ) from None


class HookFailure(Exception):
    pass


def _validate(result, expected):
    if result is None:
        return
    if type(result) is not expected:
        raise TypeError
    if expected is BeforeCompactionResult:
        if (
            type(result.instructions) is not str
            or not result.instructions.strip()
            or len(result.instructions) > 2048
        ):
            raise ValueError
    elif expected is not TransformContextResult:
        enum = RunDecision if expected is BeforeRunResult else ToolCallDecision
        if type(result.decision) is not enum or (
            result.reason is not None and type(result.reason) is not str
        ):
            raise TypeError


async def _invoke(kind, entry, event, ctx, timeout, expected):
    owner, handler = entry
    task = asyncio.current_task()
    if task.cancelling():
        raise asyncio.CancelledError
    limit = asyncio.timeout(timeout)
    try:
        async with limit:
            value = handler(deepcopy(event), ctx)
            if inspect.isawaitable(value):
                value = await value
        if limit.expired() or asyncio.get_running_loop().time() >= limit.when():
            raise TimeoutError
        _validate(value, expected)
        return value
    except Exception as exc:
        why = "timed out" if isinstance(exc, TimeoutError) else "failed"
        raise HookFailure(f"{kind} hook ({owner}) {why}.") from None
    finally:
        if task.cancelling():
            raise asyncio.CancelledError


class HookDispatcher:
    def __init__(self):
        self._entries = {kind: {} for kind in HookType}

    def register(self, name, handler, owner, idle):
        idle()
        entries = self._entries[validate_hook(name, handler)]
        token = object()
        entries[token] = (owner, handler)

        def remove():
            idle()
            entries.pop(token, None)

        return remove

    def fork(self):
        child = HookDispatcher()
        child._entries = {
            kind: entries.copy() for kind, entries in self._entries.items()
        }
        return child

    def has(self, kind):
        return bool(self._entries[kind])

    async def before_run(self, event, ctx, timeout):
        for entry in self._entries[HookType.BEFORE_RUN].values():
            try:
                result = await _invoke(
                    HookType.BEFORE_RUN, entry, event, ctx, timeout, BeforeRunResult
                )
            except HookFailure as exc:
                return str(exc)
            if result and result.decision is RunDecision.BLOCK:
                return f"before_run blocked ({entry[0]}): {(result.reason or 'Task denied')[:300]}"
        return None

    async def before_tool_call(self, event, ctx, timeout):
        reasons = []
        for entry in self._entries[HookType.BEFORE_TOOL_CALL].values():
            try:
                result = await _invoke(
                    HookType.BEFORE_TOOL_CALL,
                    entry,
                    event,
                    ctx,
                    timeout,
                    BeforeToolCallResult,
                )
            except HookFailure as exc:
                return BeforeToolCallResult(ToolCallDecision.BLOCK, str(exc))
            if result is None or result.decision is ToolCallDecision.PASS:
                continue
            reason = f"{entry[0]}: {(result.reason or result.decision.value)[:300]}"
            if result.decision is ToolCallDecision.BLOCK:
                return replace(result, reason=reason)
            reasons.append(reason)
        if reasons:
            return BeforeToolCallResult(
                ToolCallDecision.REQUIRE_APPROVAL, " | ".join(reasons)
            )
        return None

    async def transform(self, messages, ctx, timeout, validate):
        removed = set()
        for entry in self._entries[HookType.TRANSFORM_CONTEXT].values():
            result = await _invoke(
                HookType.TRANSFORM_CONTEXT,
                entry,
                TransformContext(messages),
                ctx,
                timeout,
                TransformContextResult,
            )
            if result is not None:
                try:
                    messages = validate(messages, result.messages, removed)
                except Exception:
                    raise HookFailure(
                        f"transform_context hook ({entry[0]}) returned invalid messages."
                    ) from None
        return messages

    async def guidance(self, event, ctx, timeout):
        extra = []
        for entry in self._entries[HookType.BEFORE_COMPACTION].values():
            try:
                result = await _invoke(
                    HookType.BEFORE_COMPACTION,
                    entry,
                    event,
                    ctx,
                    timeout,
                    BeforeCompactionResult,
                )
            except HookFailure as exc:
                logging.getLogger(__name__).warning("%s", exc)
                continue
            if result:
                extra.append(result.instructions)
        return extra
