"""Opt-in Responses metering. Never serialize raw SDK exceptions or reasoning."""

import json
import math
import re
from contextlib import aclosing
from contextvars import ContextVar
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from time import perf_counter

import httpx
import openai

from agent_harness.agent.management import estimate
from agent_harness.llm import accounting
from agent_harness.llm.adapters.openai_responses import request_for
from agent_harness.llm.client import ModelClient
from agent_harness.llm.errors import (
    ContextOverflow,
    CredentialError,
    ModelAccessError,
    ModelCompatibilityError,
    ModelError,
    ModelRequestError,
    ModelStreamError,
)
from agent_harness.llm.events import StreamDoneEvent
from agent_harness.llm.types import ContextPolicy, RequestOptions

from .bfcl import fingerprint
from .reporting import now

_phase = ContextVar("evaluation_phase", default="main")


def check_model(model, provider):
    if (
        model.id != "gpt-6.2-sol"
        or model.provider != "openai"
        or provider.api_protocol != "openai-responses"
        or str(provider.base_url).rstrip("/") != "https://api.openai.com/v1"
        or provider.api_key_env != "OPENAI_API_KEY"
    ):
        raise ValueError("Only the pinned Sol endpoint is permitted")


def failure(exc):
    # The transport removes raw errors from user-facing exceptions. Retain
    # only machine fields and numeric limits, never the response or headers.
    remote = exc.__context__
    status = getattr(remote, "status_code", None)
    data = dict(error=type(exc).__name__, http_status=status)
    kind = getattr(exc, "kind", None)
    for key in ("param", "code"):
        value = getattr(remote, key, None)
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.\[\]-]{1,100}", value):
            data[key] = value
    if status == 429:
        value = getattr(getattr(remote, "response", None), "headers", {}).get(
            "retry-after", ""
        )
        try:
            seconds = float(value)
        except ValueError:
            try:
                seconds = (
                    parsedate_to_datetime(value) - datetime.now(UTC)
                ).total_seconds()
            except (TypeError, ValueError, OverflowError):
                seconds = 0
        if math.isfinite(seconds) and seconds > 0:
            data["retry_after"] = seconds
        kind = kind or "rate"
    if isinstance(exc, CredentialError):
        kind = "authentication"
    elif isinstance(exc, ModelCompatibilityError):
        kind = "configuration"
    elif isinstance(exc, ModelStreamError) and (
        isinstance(remote, (httpx.TransportError, openai.APIConnectionError))
        or str(exc) == "Responses stream ended without terminal event."
    ):
        kind = "stream_interrupted"
    elif isinstance(remote, (httpx.TimeoutException, openai.APITimeoutError)):
        kind = "timeout"
    elif isinstance(
        remote, (httpx.TransportError, openai.APIConnectionError, ConnectionError)
    ):
        kind = "transport"
    elif status in (400, 413, 422):
        message = str(getattr(remote, "body", "")).lower()
        if isinstance(exc, ContextOverflow):
            kind = "context_limit"
        elif "tool" in message and any(
            k in message
            for k in (
                "too many",
                "too long",
                "maximum",
                "at most",
                "array_above_max_length",
                "too_large",
            )
        ):
            kind = "tool_limit"
            data["numbers"] = [int(n) for n in re.findall(r"\b\d{1,6}\b", message)[:5]]
        else:
            kind = "schema"
    elif isinstance(exc, ModelAccessError):
        kind = "authentication"
    elif isinstance(exc, TimeoutError):
        kind = "timeout"
    elif status in (401, 403):
        kind = "authentication"
    elif status and 500 <= status < 600:
        kind = kind or "upstream"
    elif status and 400 <= status < 500:
        kind = kind or "configuration"
    data["kind"] = kind or (
        "network" if isinstance(exc, ModelRequestError) else "protocol"
    )
    return data


class LiveClient(ModelClient):
    def __init__(self, models, trace, budget):
        super().__init__(models, env_file=Path.home() / ".agent-harness/.env")
        self.trace = trace
        self.budget = budget
        self.spent = 0
        self.exhausted = None
        self.last_failure = None
        self.session_index = 0

    async def complete(self, model, context, options=None):
        payload = json.loads(context.messages[-1].content[0].text)
        phase = (
            "summary"
            if isinstance(payload, dict) and "transcript" in payload
            else (
                "consolidation" if payload and "index" in payload[0] else "extraction"
            )
        )
        token = _phase.set(phase)
        try:
            return await super().complete(model, context, options)
        finally:
            _phase.reset(token)

    async def stream(self, model, context, options=None):
        options = options or RequestOptions()
        provider = self.config.providers[model.provider]
        check_model(model, provider)
        options = options.model_copy(update={"max_retries": 0})
        cost = estimate(
            context, model, options, ContextPolicy(), provider=provider
        ).total
        trace = self.trace
        if (
            len(trace.requests) >= self.budget.max_requests
            or self.spent + cost >= self.budget.max_tokens
            or self.exhausted
        ):
            self.exhausted = self.exhausted or (
                "requests"
                if len(trace.requests) >= self.budget.max_requests
                else "tokens"
            )
            raise ModelRequestError("Trial budget exhausted")
        phase = _phase.get()
        source = "memory" if phase in ("extraction", "consolidation") else phase
        wire = request_for(model, provider, context, options)
        tools = wire.get("tools", [])
        start = perf_counter()
        item = trace.begin(source, model, provider.api_protocol, context, cost)
        row = trace.rows[-1]
        item.update(
            phase=phase,
            stage=self.session_index,
            started=now(),
            http=0,
            submitted=False,
        )
        row.update(
            item,
            tool_bytes=len(
                json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode()
            ),
            message_count=len(context.messages),
            reference_sha256=fingerprint(context.memory_reference)
            if context.memory_reference
            else None,
            input_sha256=fingerprint(wire.get("input", [])),
            instructions_sha256=fingerprint(wire.get("instructions", "")),
            item_types=[r.get("type", r.get("role")) for r in wire.get("input", [])],
            tools_sha256=fingerprint(tools),
            max_output=wire.get("max_output_tokens"),
            timeout=options.timeout,
            reasoning=wire.get("reasoning"),
            temperature=wire.get("temperature"),
        )
        # Forward SDK accounting to the Agent or MemoryScheduler in this task.
        parent_http = accounting._http.get()
        parent_submit = accounting._on_submit.get()

        def sent():
            item["http"] += 1
            trace.counts["http_requests"] += 1
            if trace.journal:
                trace.add("http_attempt", request=item["request"])
            if parent_http:
                parent_http()

        def submitted():
            row["submitted"] = item["submitted"] = True
            if parent_submit:
                parent_submit()

        token = accounting._on_submit.set(submitted)
        status = "cancelled"
        try:
            with trace.timed("model_" + phase), accounting.count_http(sent):
                async with aclosing(super().stream(model, context, options)) as stream:
                    async for event in stream:
                        if isinstance(event, StreamDoneEvent):
                            response = event.message
                            status = response.stop_reason
                            item["server_model"] = response.model
                            item["usage"] = (
                                response.usage.model_dump() if response.usage else {}
                            )
                            if phase == "extraction":
                                self.candidates(context, response)
                            if source == "main":
                                text = "".join(
                                    getattr(b, "text", "") for b in response.content
                                )
                                if re.search(
                                    r"^(?:I (?:can[’']t|cannot|must decline)|抱歉|我无法)",
                                    text,
                                    re.I,
                                ):
                                    trace.counts["possible_refusals"] += 1
                        yield event
        except (ModelError, TimeoutError) as exc:
            status = "error"
            info = failure(exc)
            self.last_failure = info["kind"]
            trace.add("service_failure", phase=phase, request=item["request"], **info)
            raise
        finally:
            accounting._on_submit.reset(token)
            row["http"] = item["http"]
            u = item["usage"]
            self.spent += (u.get("input_tokens") or cost) + (
                u.get("output_tokens") or 0
            )
            if self.spent >= self.budget.max_tokens:
                self.exhausted = "tokens"
            trace.add(
                "request_end",
                ended=now(),
                seconds=perf_counter() - start,
                status=status,
                **item,
            )

    def candidates(self, ctx, message):
        from agent_harness.memory.extraction import Quotes

        try:
            rows = json.loads(ctx.messages[-1].content[0].text)
            evidence = {r["id"]: r["text"] for r in rows}
            quotes = Quotes.model_validate_json(message.content[0].text).candidates
        except (ValueError, AttributeError, IndexError, KeyError, TypeError):
            self.trace.counts["invalid_candidate_responses"] += 1
            return
        for q in quotes:
            supported = (
                len(q.evidence_ids) == 1
                and evidence.get(q.evidence_ids[0]) == q.content
            )
            self.trace.add(
                "candidate",
                digest=fingerprint([q.content]),
                supported=supported,
                stage=self.session_index,
                scope=q.scope,
                category=q.type,
            )
