"""Opt-in synthetic API checks. Never print service payloads or credentials."""

import argparse
import asyncio
import json
import logging
import os
import re
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import dotenv_values

from agent_harness.agent import Agent, AgentConfig, AgentToolResultMessage
from agent_harness.agent.progress import ModelProgress
from agent_harness.config import AppConfig
from agent_harness.core.messages import AssistantMessage, ToolCallBlock
from agent_harness.llm.client import ModelClient
from agent_harness.llm.errors import ModelError
from agent_harness.llm.events import TextDeltaEvent
from agent_harness.llm.types import ModelConfig, ProviderConfig, RequestOptions
from agent_harness.memory.config import MemoryConfig
from agent_harness.memory.manager import MemoryManager
from agent_harness.session import AgentSession, SessionManager
from agent_harness.tools import ToolContext, ToolExecutor, ToolRegistry, tool

CHAT = "openai-completions"
RESP = "openai-responses"
MESSAGES = "anthropic-messages"


@tool
def inventory(sku: str) -> int:
    """Return the current quantity for an exact SKU. Unknown SKUs produce an error."""
    return {"A": 37, "B": 16, "C": 52, "D": 73}[sku]


def profiles(env, selected):
    providers = {}
    models = {}

    def add(alias, url, key, protocol, model, **settings):
        providers[alias] = ProviderConfig(
            id=alias,
            base_url=url,
            api_key_env=key,
            api_protocol=protocol,
            stream_usage=protocol == CHAT,
            signed_thinking=protocol != MESSAGES,
        )
        models[alias] = ModelConfig(id=model, provider=alias, **settings)

    if selected != "bailian":
        add(
            "chat",
            "https://api.openai.com/v1",
            "OPENAI_API_KEY",
            CHAT,
            "gpt-5.4-mini",
            output_token_field="max_completion_tokens",
        )
        add(
            "responses",
            "https://api.openai.com/v1",
            "OPENAI_API_KEY",
            RESP,
            "gpt-5.4-mini",
            reasoning_effort="low",
        )
        models["sol"] = ModelConfig(id="gpt-6.2-sol", provider="responses")
    if selected != "openai":
        raw = os.getenv("DASHSCOPE_BASE_URL") or env.get("DASHSCOPE_BASE_URL") or ""
        match = re.fullmatch(
            r"(https://ws-[a-z0-9]+\.cn-beijing\.maas\.aliyuncs\.com)(?:/compatible-mode/v1|/apps/anthropic)?/?",
            raw,
        )
        if not match:
            raise ValueError("Invalid Beijing workspace URL")
        base = match[1]
        for alias, suffix, protocol in [
            ("qchat", "/compatible-mode/v1", CHAT),
            ("messages", "/apps/anthropic", MESSAGES),
        ]:
            add(
                alias,
                base + suffix,
                "DASHSCOPE_API_KEY",
                protocol,
                "qwen3.7-flash",
                thinking="enabled",
                thinking_budget=1024 if protocol == MESSAGES else None,
            )
    return AppConfig(providers=providers, models=models)


def attach(client, root, memory, alias, sid=None):
    registry = ToolRegistry()
    registry.register(inventory)
    config = client.config
    agent = Agent(
        AgentConfig(
            model=config.select_model(alias),
            max_turns=4,
            request_options=RequestOptions(max_tokens=1536, timeout=50, max_retries=0),
        ),
        client,
        ToolExecutor(),
        registry.select(["inventory"]),
        ToolContext(root),
        memory_manager=memory,
        memory_tools=False,
    )
    return AgentSession(
        agent,
        SessionManager(root / "history", root, session_id=sid),
        config.select_model,
        alias,
    )


async def check(session, case, prompt, answer="", skus=()):
    agent = session.agent
    streamed = False

    def observe(progress):
        nonlocal streamed
        if isinstance(progress, ModelProgress) and isinstance(
            progress.event, TextDeltaEvent
        ):
            streamed = True
            if case == "cancel":
                agent.cancel()

    unsubscribe = agent.subscribe(observe)
    try:
        try:
            result = await agent.run(prompt)
        except asyncio.CancelledError:
            if case != "cancel" or asyncio.current_task().cancelling():
                raise
            result = agent.state.last_result
    finally:
        unsubscribe()
    messages = [m for m in result.new_messages if isinstance(m, AssistantMessage)]
    private = any(
        m.provider_data
        and any(
            i["type"]
            in ("reasoning", "reasoning_content", "thinking", "redacted_thinking")
            for i in m.provider_data.items
        )
        for m in messages
    )
    calls = [
        [
            b.arguments.get("sku") if b.arguments else None
            for b in m.content
            if isinstance(b, ToolCallBlock)
        ]
        for m in messages
    ]
    errors = sum(
        m.message.is_error
        for m in result.new_messages
        if isinstance(m, AgentToolResultMessage)
    )
    if case == "cancel":
        ok = streamed and result.stop_reason == "cancelled" and not messages
    else:
        ok = (
            result.completed
            and streamed
            and answer in result.final_text
            and sorted(str(v) for batch in calls for v in batch) == sorted(skus)
            and errors == int(case == "error")
        )
        if case == "multi":
            ok = ok and [len(b) for b in calls if b] == [2]
        if case == "chain":
            ok = ok and [b for b in calls if b] == [["A"], ["B"]]
    model = session.select(session.alias)
    print(
        json.dumps(
            dict(
                alias=session.alias,
                model=model.id,
                case=case,
                ok=ok,
                stop=result.stop_reason,
                requests=result.http_requests,
                calls=result.model_call_count,
                batches=[len(b) for b in calls if b],
                errors=errors,
                private_items=private,
                usage=result.usage.model_dump() if result.usage else None,
            )
        ),
        flush=True,
    )
    return ok


class ProbeClient(ModelClient):
    """Report safe failure categories, including errors absorbed by Agent.run."""

    async def stream(self, model, context, options=None):
        try:
            async with aclosing(super().stream(model, context, options)) as source:
                async for event in source:
                    yield event
        except ModelError as error:
            cause = error.__context__
            status = getattr(cause, "status_code", None)
            print(
                json.dumps(
                    {
                        "failure": type(error).__name__,
                        "http_status": status if isinstance(status, int) else None,
                    }
                ),
                flush=True,
            )
            raise


async def run(selection, suites=None):
    path = Path.home() / ".agent-harness" / ".env"
    env = dotenv_values(path, interpolate=False)
    cfg = profiles(env, selection)
    if suites and set(suites) - set(cfg.models) - {"switch"}:
        raise ValueError("Select a suite for the chosen provider")
    if not all(
        os.environ.get(p.api_key_env) or env.get(p.api_key_env)
        for p in cfg.providers.values()
    ):
        raise ValueError("Missing key")
    client = ProbeClient(cfg, env_file=path)
    passed = True
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        memory = MemoryManager(
            workspace=root,
            config=MemoryConfig(
                enabled=True,
                user_scope=False,
                storage_path=root / "isolated.db",
                write_policy="disabled",
            ),
        )
        try:
            for alias in cfg.models:
                if alias == "sol" or (suites and alias not in suites):
                    continue
                for params in [
                    ("text", "Without tools reply exactly OK-91.", "OK-91"),
                    (
                        "multi",
                        "Call inventory for C and D together in a single response. Return only the sum of quantities.",
                        "125",
                        ("C", "D"),
                    ),
                    (
                        "chain",
                        "Call inventory for A first. Only after seeing its result, if A exceeds 20 call inventory for B, else C. Return only the sum of both results.",
                        "53",
                        ("A", "B"),
                    ),
                    (
                        "error",
                        "Call inventory once for Z. On error reply exactly MISSING. Never retry.",
                        "MISSING",
                        ("Z",),
                    ),
                    ("cancel", "Write 80 lines of text about rain without tools."),
                ]:
                    session = attach(client, root, memory, alias)
                    try:
                        passed &= await check(session, *params)
                    finally:
                        session.close()
            if suites and "switch" not in suites:
                return passed
            aliases = list(cfg.models)
            session = attach(client, root, memory, aliases[0])
            try:
                passed &= await check(
                    session,
                    "seed",
                    "The batch code is AZ-948. Reply AZ-948 without tools.",
                    "AZ-948",
                )
                sid = session.manager.id
                session.close()
                session = attach(client, root, memory, aliases[0], sid)
                passed &= await check(
                    session, "resume", "Repeat the batch code. No tools.", "AZ-948"
                )
                route = aliases[1:] + [aliases[0]]
                for i, alias in enumerate(route):
                    session.change_model(alias)
                    sku = "ABCD"[i % 4]
                    expected = (37, 16, 52, 73)[i % 4]
                    passed &= await check(
                        session,
                        "switch",
                        f"Call inventory once for {sku}, even if known. Reply with earlier batch code, slash, quantity. No spaces.",
                        f"AZ-948/{expected}",
                        (sku,),
                    )
            finally:
                session.close()
        finally:
            memory.close()
    return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", choices=["openai", "bailian", "both"], required=True)
    parser.add_argument(
        "--suite",
        nargs="+",
        choices=["chat", "responses", "qchat", "messages", "switch"],
    )
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        success = asyncio.run(run(args.live, args.suite))
    except Exception as exc:
        print("Aborted safely:", type(exc).__name__)
        raise SystemExit(2) from None
    raise SystemExit(0 if success else 1)
