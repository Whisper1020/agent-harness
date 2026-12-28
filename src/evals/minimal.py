"""Reference-free Responses control loop. The client only handles wire I/O and accounting."""

from contextlib import aclosing
from uuid import uuid4

from agent_harness.agent import progress as ev
from agent_harness.agent.context import AgentToolResultMessage
from agent_harness.agent.management import estimate
from agent_harness.core.messages import TextBlock, ToolCallBlock, UserMessage
from agent_harness.llm.errors import ModelStreamError
from agent_harness.llm.events import StreamDoneEvent
from agent_harness.llm.history import validate_tool_history
from agent_harness.llm.types import ModelContext
from agent_harness.tools import ToolContext
from agent_harness.tools.result import to_tool_result_message

from .collector import aggregate
from .environment import ObservedExecutor


async def run(steps, env, config, client):
    trace = client.trace
    if env.suite not in ("e1", "e2", "e3") or config.context.auto:
        raise ValueError("Minimal requires a direct public task")
    history = []
    if env.suite == "e3":
        from .bfcl import fingerprint
        from .public import prehistory

        history = list(prehistory())
        trace.add(
            "preset",
            messages=len(history),
            digest=fingerprint([m.model_dump(exclude={"timestamp"}) for m in history]),
        )
    tools = env.tools("direct")
    executor = ObservedExecutor(env, trace)
    trace.opened(uuid4().hex, False)
    provider = client.config.providers[config.model.provider]
    for number, prompt in enumerate(steps, 1):
        rid = uuid4().hex
        trace.user_turn = number
        trace.observe(ev.RunStart(rid))
        history.append(UserMessage(content=[TextBlock(text=prompt)]))
        start = len(trace.requests)
        calls = 0
        answer = ""
        stop = "max_turns"
        for index in range(1, config.max_turns + 1):
            trace.observe(ev.TurnStart(rid, index))
            validate_tool_history(history)
            context = ModelContext(messages=history, tools=tools.get_definitions())
            u = estimate(
                context,
                config.model,
                config.request_options,
                config.context,
                provider=provider,
            )
            trace.add(
                "context",
                estimated=u.total,
                hard=u.hard,
                threshold=u.threshold,
                memory=u.memory,
                tools=u.tools,
            )
            if u.hard is not None and u.total > u.hard:
                stop = "context_error"
                break
            message = None
            async with aclosing(
                client.stream(config.model, context, config.request_options)
            ) as stream:
                async for event in stream:
                    if message is not None:
                        raise ModelStreamError("Unexpected event after terminal")
                    if isinstance(event, StreamDoneEvent):
                        message = event.message
            if message is None:
                raise ModelStreamError("Missing terminal message")
            # Retain the original provider items including encrypted reasoning.
            history.append(message)
            trace.observe(ev.MessageCommitted(rid, index, message))
            batch = [b for b in message.content if isinstance(b, ToolCallBlock)]
            answer = "".join(
                b.text for b in message.content if isinstance(b, TextBlock)
            )
            if not batch or message.stop_reason != "tool_calls":
                stop = (
                    "completed"
                    if message.stop_reason == "stop"
                    else message.stop_reason
                )
                break
            if len({b.id for b in batch}) != len(batch):
                raise ModelStreamError("Duplicate tool ID")
            for call in batch:
                trace.observe(ev.ToolCallStart(rid, index, call.id, call.name))
                result = await executor.execute(call, tools, ToolContext(env.workspace))
                feedback = to_tool_result_message(call, result)
                history.append(feedback)
                calls += 1
                trace.observe(
                    ev.ToolCallEnd(
                        rid,
                        index,
                        call.id,
                        call.name,
                        "result",
                        AgentToolResultMessage(
                            message=feedback, details=result.details
                        ),
                    )
                )
        requests = trace.requests[start:]
        usage = aggregate(requests)["all"]
        trace.stop = stop
        trace.add(
            "run_end",
            stop=stop,
            calls=len(requests),
            attempts=len(requests),
            summary_calls=0,
            http=sum(r.get("http", 0) for r in requests),
            tools=calls,
            turns=index,
            usage={k: usage[k] for k in ("input_tokens", "output_tokens")},
        )
        trace.add(
            "user_turn_end",
            answer=answer,
            state=(await env.snapshot())["state"],
            stop=stop,
        )
        if stop != "completed" or client.exhausted:
            break
    return answer
