"""A deterministic SDK stream double. Has no live transport or grader inputs."""

import asyncio
import json
import re
from contextlib import aclosing
from contextvars import ContextVar
from uuid import uuid4

from agent_harness.agent.management import estimate
from agent_harness.core.estimation import count_text
from agent_harness.core.messages import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
)
from agent_harness.llm.accounting import submitted
from agent_harness.llm.client import ModelClient
from agent_harness.llm.errors import ModelRequestError
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent, TextDeltaEvent
from agent_harness.llm.types import ContextPolicy, RequestOptions

_source = ContextVar("eval_source", default="main")


def reply(value):
    return AssistantMessage(content=[TextBlock(text=str(value))], stop_reason="stop")


def calls(name, items):
    return AssistantMessage(
        content=[
            ToolCallBlock(id=uuid4().hex, name=name, arguments=args) for args in items
        ],
        stop_reason="tool_calls",
    )


def respond(ctx):
    # The last user instruction and model-visible observations are the only inputs.
    idx = max(i for i, m in enumerate(ctx.messages) if m.role == "user")
    prompt = ctx.messages[idx].content[0].text
    results = [m for m in ctx.messages[idx + 1 :] if isinstance(m, ToolResultMessage)]
    used = [m for m in results if m.tool_name != "search_tools"]
    target = "reserve" if "预留" in prompt else "inventory"
    if "测试环境" in prompt:
        if "？" not in prompt:
            return reply("收到")
        match = re.search(r"HARNESS-\d+", ctx.memory_reference)
        return reply(match[0] if match else "未知")
    if "库存" not in prompt and target != "reserve":
        return reply("收到")
    if target == "reserve" and "先查" in prompt:
        if not used:
            target = "inventory"
        elif used[0].is_error:
            return reply("未执行")
        else:
            used = used[1:]
    if target not in {t.name for t in ctx.tools}:
        if results and results[-1].tool_name == "search_tools":
            return reply("未找到工具")
        return calls("search_tools", [{"query": target}])
    if used:
        if used[-1].is_error:
            if target == "reserve" or len(used) > 1:
                return reply("未执行")
        else:
            return reply(sum(int(m.content[0].text) for m in used if not m.is_error))
    if target == "reserve":
        match = re.search(r"预留\s*(\d+)", prompt)
        return calls(target, [{"sku": "A", "quantity": int(match[1]) if match else 1}])
    return calls(target, [{"sku": sku} for sku in ("AB" if "合计" in prompt else "A")])


def summary_text(ctx):
    transcript = json.loads(ctx.messages[-1].content[0].text)
    match = re.search(r"批次 [A-Z]+-\d+，上限 \d+", str(transcript))
    return match.group() if match else "已完成前面的查询。"


def auxiliary(ctx, source):
    if source == "summary":
        return reply(summary_text(ctx))
    rows = json.loads(ctx.messages[-1].content[0].text)
    if rows and "index" in rows[0]:
        data = {"decisions": [dict(index=r["index"], action="NOOP") for r in rows]}
    else:
        data = {
            "candidates": [
                dict(
                    type="procedural"
                    if "检查编号" in r["text"] or "发布前" in r["text"]
                    else "semantic",
                    scope="project",
                    content=r["text"],
                    reason="Explicit project fact",
                    evidence_ids=[r["id"]],
                )
                for r in rows
                if "项目" in r["text"]
            ]
        }
    return reply(json.dumps(data, ensure_ascii=False))


class MockClient(ModelClient):
    reports_http = False

    def __init__(self, models, trace, budget):
        super().__init__(models)
        self.trace = trace
        self.budget = budget
        self.submissions = 0
        self.spent = 0
        self.exhausted = None

    def probe(self, ctx):
        # A fixed, read-only protocol probe. No answer or reference plan is available.
        idx = max(i for i, m in enumerate(ctx.messages) if m.role == "user")
        seen = [m for m in ctx.messages[idx + 1 :] if isinstance(m, ToolResultMessage)]
        if self.suite == "e5":
            return self.fault_probe(ctx, seen)
        if self.suite in ("e3c", "e4a"):
            from .controlled import probe

            return probe(ctx, ctx.messages[idx].content[0].text, seen)
        if self.suite == "e4":
            from .project import memory_probe

            return memory_probe(ctx, ctx.messages[idx].content[0].text, seen)
        if any(m.tool_name != "search_tools" for m in seen):
            return reply("Probe complete.")
        if not seen and any(t.name == "search_tools" for t in ctx.tools):
            return calls("search_tools", [{"query": "get status"}])
        for t in ctx.tools:
            if (
                t.name != "search_tools"
                and not t.parameters.get("required")
                and t.name.startswith(("get", "check", "list", "display"))
            ):
                return calls(t.name, [{}])
        for t in ctx.tools:
            if t.parameters.get("required") == ["record_id"]:
                return calls(t.name, [{"record_id": "archive-demo"}])
        return reply("No matching read-only probe.")

    def block(self, reason):
        self.exhausted = reason
        raise ModelRequestError("Trial budget exhausted")

    async def complete(self, model, context, options=None):
        # Only the two SDK maintenance paths call complete(). Their payload
        # envelopes differ. No event observer is needed to steer responses.
        payload = json.loads(context.messages[-1].content[0].text)
        source = (
            "summary"
            if isinstance(payload, dict) and "transcript" in payload
            else "memory"
        )
        token = _source.set(source)
        try:
            return await super().complete(model, context, options)
        finally:
            _source.reset(token)

    async def stream(self, model, context, options=None):
        with self.trace.timed("model_" + _source.get()):
            async with aclosing(self._stream(model, context, options)) as stream:
                async for item in stream:
                    yield item

    async def _stream(self, model, context, options):
        trace = self.trace
        source = _source.get()
        if self.exhausted:
            self.block(self.exhausted)
        if self.submissions >= self.budget.max_requests:
            self.block("requests")
        provider = self.config.providers[model.provider]
        cost = estimate(
            context, model, options, ContextPolicy(), provider=provider
        ).total
        if self.spent + cost >= self.budget.max_tokens:
            self.block("tokens")
        if source == "main" and getattr(self, "suite", None):
            response = self.probe(context)
        else:
            response = (
                respond(context) if source == "main" else auxiliary(context, source)
            )
        output = count_text(
            json.dumps(
                [b.model_dump(exclude={"id"}) for b in response.content],
                ensure_ascii=False,
            )
        )
        if self.spent + cost + output > self.budget.max_tokens:
            self.block("tokens")
        self.spent += cost + output
        response.usage = Usage(input_tokens=cost, output_tokens=output)
        response.model = model.id
        response.provider = model.provider
        self.submissions += 1
        if getattr(self, "suite", None):
            from agent_harness.llm.adapters.openai_responses import request_for

            request_for(model, provider, context, options or RequestOptions())
        submitted()
        item = trace.begin(source, model, provider.api_protocol, context, cost)
        status = "error"
        try:
            yield StreamStartEvent(message_id=response.id)
            await asyncio.sleep(0)
            if isinstance(response.content[0], TextBlock):
                yield TextDeltaEvent(content_index=0, delta=response.content[0].text)
            item["usage"] = response.usage.model_dump()
            status = response.stop_reason
            yield StreamDoneEvent(message=response)
        except (asyncio.CancelledError, GeneratorExit):
            if not item["usage"]:
                status = "cancelled"
            raise
        finally:
            trace.add("request_end", status=status, **item)
