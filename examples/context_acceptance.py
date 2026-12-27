"""Opt-in live context acceptance. Only synthetic messages and a local arithmetic tool."""

import asyncio
import subprocess
import sys
import tempfile
from contextlib import aclosing
from pathlib import Path

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.management import estimate
from agent_harness.agent.progress import CompactionEnd, TurnStart
from agent_harness.config import load_config
from agent_harness.core.messages import AssistantMessage, TextBlock, UserMessage
from agent_harness.llm.adapters.openai_responses import request_for
from agent_harness.llm.client import ModelClient
from agent_harness.llm.events import StreamDoneEvent
from agent_harness.llm.history import digest
from agent_harness.llm.types import ContextPolicy, RequestOptions
from agent_harness.session import AgentSession, SessionManager
from agent_harness.tools import ToolContext, ToolExecutor, ToolRegistry, tool


@tool
def multiply(a: int, b: int) -> str:
    """Return the product, followed by synthetic test padding."""
    return str(a * b) + "; test padding " + "pad " * 400


class ObservedClient(ModelClient):
    remaining: int

    async def stream(self, model, context, options=None):
        if self.remaining <= 0:
            raise RuntimeError("Acceptance request budget exhausted")
        self.remaining -= 1
        provider = self.config.providers[model.provider]
        if provider.api_protocol == "openai-responses":
            req = request_for(model, provider, context, options or RequestOptions())
            assert req["store"] is False and "previous_response_id" not in req
            if any(
                "[Historical summary]" in b.text
                for m in context.messages
                for b in m.content
                if isinstance(b, TextBlock)
            ):
                # A summary changes the prefix preceding the retained tool call.
                for index, msg in enumerate(context.messages):
                    if isinstance(msg, AssistantMessage) and msg.provider_data:
                        prefix = context.model_copy(
                            update={"messages": context.messages[:index]}
                        )
                        prefix_items = request_for(
                            model, provider, prefix, options or RequestOptions()
                        )["input"]
                        if digest(prefix_items) == msg.provider_data.prefix_digest:
                            continue
                        for item in msg.provider_data.items:
                            if item.get("type") == "reasoning":
                                assert item not in req["input"]
        predicted = estimate(
            context, model, options, ContextPolicy(), provider=provider
        )
        async with aclosing(super().stream(model, context, options)) as stream:
            async for event in stream:
                if isinstance(event, StreamDoneEvent) and event.message.usage:
                    actual = event.message.usage
                    print(
                        "usage",
                        model.id,
                        "estimated",
                        predicted.total,
                        "input",
                        actual.input_tokens,
                        "output",
                        actual.output_tokens,
                        "opaque",
                        predicted.opaque_items,
                        flush=True,
                    )
                yield event


async def scenario(root, mode, sid=None):
    home = Path.home() / ".agent-harness"
    app = load_config(home / "config.toml")
    model = app.select_model()
    provider = app.providers[model.provider]
    if (
        provider.base_url.rstrip("/") != "https://api.openai.com/v1"
        or provider.api_key_env != "OPENAI_API_KEY"
        or provider.api_protocol != "openai-responses"
        or model.id != "gpt-6.2-sol"
    ):
        raise ValueError("Expected the configured official OpenAI endpoint")
    # Deliberately small local working budget for an inexpensive compression test.
    model = model.model_copy(
        update={
            "context_window": 8000,
            "effective_context_percent": None,
            "auto_compact_percent": None,
        }
    )
    opts = RequestOptions(max_tokens=700, timeout=45, max_retries=0)
    policy = ContextPolicy(keep_recent_tokens=1, summary_tokens=500, summary_timeout=45)
    registry = ToolRegistry()
    registry.register(multiply)
    client = ObservedClient(app, env_file=home / ".env")
    client.remaining = {"run": 3, "resume": 1, "manual": 2}[mode]
    a = Agent(
        AgentConfig(
            model=model,
            context=policy,
            request_options=opts,
            max_turns=2 if mode == "run" else 1,
        ),
        client,
        ToolExecutor(),
        registry.select(["multiply"]),
        ToolContext(root),
    )
    if mode == "manual" or not sid:
        a.append_message(
            UserMessage(
                content=[
                    TextBlock(
                        text="The project passphrase is KESTREL-27. Preserve it. "
                        + "Filler. " * 240
                    )
                ]
            )
        )
        a.append_message(
            AssistantMessage(
                content=[TextBlock(text="Acknowledged.")], stop_reason="stop"
            )
        )
    if mode == "run":
        u = await a.context_usage()
        # The first request fits; the padded tool output crosses the threshold.
        policy = policy.model_copy(
            update={"safety_margin": max(0, u.hard - u.total - 220)}
        )
        a.set_config(a._config.model_copy(update={"context": policy}))
    m = SessionManager(root / "home", root, session_id=sid)
    session = AgentSession(a, m, lambda _: model, app.default_model)
    try:
        if mode == "run":
            turns = []

            def observe(e):
                if isinstance(e, TurnStart):
                    turns.append(e.turn_index)
                if isinstance(e, CompactionEnd) and e.after:
                    print("automatic compaction at turn", turns[-1], flush=True)

            r = await a.run(
                "Use multiply exactly once for 123 times 456. Then answer with the product and the saved passphrase.",
                on_progress=observe,
            )
            assert (
                r.completed
                and r.tool_call_count == 1
                and r.compaction_successes == 1
                and "56088" in r.final_text.replace(",", "")
                and "KESTREL-27" in r.final_text
            ), (r.stop_reason, r.tool_call_count, r.compaction_successes)
        else:
            if mode == "manual":
                await a.compact("Preserve the project passphrase exactly.")
            else:
                assert a.last_compaction
            r = await a.run(
                "What was the project passphrase? Reply with just the passphrase."
            )
            assert r.completed and "KESTREL-27" in r.final_text, r.stop_reason
        expected = 3 if mode == "run" else 1
        assert r.model_attempt_count == r.model_call_count == expected
        assert r.summary_calls == int(mode == "run")
        print(mode, "OK", model.id, r.model_call_count, flush=True)
        return m.id
    finally:
        session.close()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        asyncio.run(
            scenario(
                Path(sys.argv[2]),
                sys.argv[1],
                sys.argv[3] if len(sys.argv) > 3 else None,
            )
        )
    else:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            failures = []
            for mode in ("run", "manual"):
                try:
                    sid = asyncio.run(scenario(root, mode))
                    if mode == "run":
                        subprocess.run(
                            [sys.executable, __file__, "resume", tmp, sid],
                            check=True,
                            timeout=90,
                        )
                except Exception as exc:
                    print(mode, "FAILED", type(exc).__name__, flush=True)
                    failures.append(mode)
            if failures:
                raise SystemExit(1)
