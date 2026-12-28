"""Capacity probes and independent tool replay. No model is passed a reference."""

import json
from types import SimpleNamespace

from agent_harness.agent.context import AgentToolResultMessage
from agent_harness.core.messages import ToolCallBlock
from agent_harness.tools import ToolContext, ToolExecutor
from agent_harness.tools.exposure import RunExposure
from agent_harness.tools.result import to_tool_result_message

from . import bfcl
from .catalog import registry


async def reference_replay(task, root):
    objects = bfcl.instances(task)
    active = registry(task, objects, 0)
    tools = active.select(active.list_names())
    executor = ToolExecutor()
    _, _, checker, utils = bfcl.upstream()
    prefix = "audit" + bfcl.digest(task.encode())[:16]
    try:
        turns = bfcl.reference_batches(task)
        for index, turn in enumerate(turns):
            expected, truth = utils.execute_multi_turn_func_call(
                bfcl.reference(task)[index],
                bfcl.entry(task)["initial_config"],
                bfcl.entry(task)["involved_classes"],
                prefix,
                task,
                long_context="long_context" in task,
                is_evaL_run=True,
            )
            actual = []
            for batch in turn:
                for name, args in batch:
                    result = await executor.execute(
                        ToolCallBlock(
                            id=f"call{len(actual)}", name=name, arguments=args
                        ),
                        tools,
                        ToolContext(root),
                    )
                    if result.is_error:
                        raise ValueError("Rejected reference: " + task)
                    actual.append(result.content[0].text)
            if not checker.state_checker(objects, truth)["valid"] or actual != expected:
                raise ValueError(
                    f"Reference replay divergence: {task} turn {index + 1}"
                )
        native = checker.multi_turn_checker(
            [[turn] if turn else [] for turn in bfcl.reference(task)],
            bfcl.reference(task),
            bfcl.entry(task),
            task.rsplit("_", 1)[0],
            prefix + "_native",
        )
        if not native["valid"]:
            raise ValueError("Native reference failed: " + task)
        result = bfcl.official(task, turns)
        if not result["valid"]:
            raise ValueError("Checker rejected " + task)
        return len(turns)
    finally:
        for name in list(vars(utils)):
            if name.startswith(prefix + "_"):
                delattr(utils, name)


async def capacity(task, size, model, provider, root):
    from agent_harness.core.messages import TextBlock, UserMessage
    from agent_harness.llm.adapters.openai_responses import request_for
    from agent_harness.llm.types import ModelContext, RequestOptions

    from .public import inspect_capacity

    result = inspect_capacity(model, provider, task, size)
    reg = registry(task, bfcl.instances(task), size)
    names = reg.list_names()
    deferred = reg.select(names, exposure=dict.fromkeys(names, "deferred"))
    exposure = RunExposure(deferred)
    defs = exposure.definitions()
    snap = exposure.snapshot(
        defs, SimpleNamespace(run_id="probe", turn=1, model_attempts=0)
    )
    if snap.allowed.list_names() != ["search_tools"] or set(exposure.deferred) != set(
        names
    ):
        raise ValueError("Deferred initial set")
    prompt = UserMessage(content=[TextBlock(text=bfcl.steps(task)[0])])

    def wire(tools):
        return request_for(
            model,
            provider,
            ModelContext(messages=[prompt], tools=tools),
            RequestOptions(),
        )["tools"]

    initial = wire(defs)
    call = ToolCallBlock(
        id="lookup", name="search_tools", arguments={"query": names[0]}
    )
    hit = await ToolExecutor().execute(call, snap.allowed, ToolContext(root))
    if hit.is_error:
        raise ValueError("Search unavailable")
    exposure.committed(
        snap, call, AgentToolResultMessage(message=to_tool_result_message(call, hit))
    )
    scheduled = json.loads(hit.content[0].text)["scheduled_tools"]
    if not scheduled or len(exposure.definitions()) != 1:
        raise ValueError("Unexpected activation timing")
    exposure.advance()
    final = wire(exposure.definitions())
    if (
        len(final) != len(scheduled) + 1
        or sum(exposure.loaded.values()) > exposure.policy.max_deferred_schema_tokens
    ):
        raise ValueError("Deferred budget")
    return result | dict(
        deferred_initial=len(initial),
        deferred_next=len(final),
        loaded_cost=sum(exposure.loaded.values()),
    )
