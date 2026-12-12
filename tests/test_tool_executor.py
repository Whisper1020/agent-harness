import asyncio
import threading
from pathlib import Path

import pytest

from agent_harness.core.messages import ToolCallBlock
from agent_harness.tools import (
    PermissionDecision,
    ToolContext,
    ToolExecutor,
    ToolRegistry,
    to_tool_result_message,
    tool,
)
from agent_harness.tools.errors import ToolExecutionError, ToolTimeoutError

pytestmark = pytest.mark.asyncio


def setup_call(func, arguments):
    registry = ToolRegistry()
    registry.register(func)
    name = func.definition.name
    active = registry.select([name])
    call = ToolCallBlock(id="call-1", name=name, arguments=arguments)
    return call, active, ToolContext(Path.cwd())


async def test_checked_operation_matches_execution(tmp_path):
    calls = []

    @tool
    def work(values: list[int], *, ctx: ToolContext):
        calls.append((values, ctx.cwd))
        return sum(values)

    call, active, _ = setup_call(work, {"values": [2, 3]})
    ctx = ToolContext(tmp_path)

    class Policy:
        async def check(self, requested, args, context):
            assert (
                requested.id == call.id
                and args.values == [2, 3]
                and context.cwd == tmp_path
            )
            args.values.clear()
            requested.arguments["values"].append(9)
            return PermissionDecision(True)

    result = await ToolExecutor(Policy()).execute(call, active, ctx)
    assert calls == [([2, 3], tmp_path)] and call.arguments == {"values": [2, 3]}
    msg = to_tool_result_message(call, result)
    assert (msg.tool_call_id, msg.tool_name, msg.content[0].text) == (
        "call-1",
        "work",
        "5",
    )


async def test_rejections_precede_execution():
    called = []

    @tool
    def run(x: int):
        called.append(x)

    call, active, ctx = setup_call(run, {"x": 1})
    checks = []

    class Deny:
        async def check(self, request, args, context):
            checks.append(args.x)
            return PermissionDecision(False, "private reason")

    executor = ToolExecutor(Deny())
    for changes, code in [
        ({"name": "disabled"}, "tool_not_available"),
        ({"arguments": None, "raw_arguments": "private raw"}, "invalid_json_arguments"),
        ({"arguments": {"x": "private value"}}, "invalid_arguments"),
        ({}, "permission_denied"),
    ]:
        result = await executor.execute(call.model_copy(update=changes), active, ctx)
        assert result.is_error and result.details == {"error_code": code}
        assert "private" not in result.model_dump_json()
    assert called == [] and checks == [1]
    reg = ToolRegistry()
    reg.register(run)
    with pytest.raises(TypeError):
        await executor.execute(call, reg, ctx)


async def test_empty_arguments():
    @tool
    def ping():
        return "pong"

    call, active, ctx = setup_call(ping, {})
    assert (await ToolExecutor().execute(call, active, ctx)).content[0].text == "pong"


@pytest.mark.parametrize(
    "decision", [None, True, PermissionDecision(1), RuntimeError("private")]
)
async def test_policy_fails_closed(decision):
    @tool
    def never():
        pytest.fail("handler ran")

    class Invalid:
        async def check(self, *args):
            if isinstance(decision, Exception):
                raise decision
            return decision

    with pytest.raises(ToolExecutionError) as error:
        await ToolExecutor(Invalid()).execute(*setup_call(never, {}))
    assert "private" not in str(error.value)


async def test_policy_cancellation():
    waiting = asyncio.Event()

    @tool
    def never():
        pytest.fail("handler ran")

    class Wait:
        async def check(self, *args):
            waiting.set()
            await asyncio.Future()

    task = asyncio.create_task(ToolExecutor(Wait()).execute(*setup_call(never, {})))
    await asyncio.wait_for(waiting.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancelled_permission_cannot_authorize_handler():
    entered = asyncio.Event()

    class Interrupted:
        async def check(self, *args):
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return PermissionDecision(True)

    @tool
    def never():
        pytest.fail("cancelled permission authorized a handler")

    task = asyncio.create_task(
        ToolExecutor(Interrupted()).execute(*setup_call(never, {}))
    )
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize(
    "failure", [RuntimeError("secret"), TimeoutError("handler timeout")]
)
async def test_business_error_not_retried(failure):
    calls = []

    @tool
    async def fail():
        calls.append(1)
        raise failure

    result = await ToolExecutor().execute(*setup_call(fail, {}), timeout=5)
    assert result.is_error and result.details == {"error_code": "execution_error"}
    assert str(failure) not in result.model_dump_json() and calls == [1]


async def test_contract_error():
    @tool
    def broken():
        return object()

    with pytest.raises(ToolExecutionError):
        await ToolExecutor().execute(*setup_call(broken, {}))


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True])
async def test_invalid_timeout(timeout):
    @tool
    def never():
        pytest.fail("handler ran")

    with pytest.raises(ValueError):
        await ToolExecutor().execute(*setup_call(never, {}), timeout=timeout)


@pytest.mark.parametrize("cancel", [True, False])
async def test_async_cleanup(cancel):
    entered = asyncio.Event()
    cleaned = asyncio.Event()

    @tool
    async def wait():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cleaned.set()

    task = asyncio.create_task(
        ToolExecutor().execute(*setup_call(wait, {}), timeout=None if cancel else 0.1)
    )
    await asyncio.wait_for(entered.wait(), 2)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else ToolTimeoutError):
        await task
    assert cleaned.is_set()


@pytest.mark.parametrize("cancel", [True, False])
async def test_worker_can_continue_after_wait_ends(cancel):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    finished = asyncio.Event()
    release = threading.Event()
    calls = []

    @tool
    def work():
        calls.append(threading.get_ident())
        loop.call_soon_threadsafe(entered.set)
        release.wait(5)
        loop.call_soon_threadsafe(finished.set)

    task = asyncio.create_task(
        ToolExecutor().execute(*setup_call(work, {}), timeout=None if cancel else 0.3)
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else ToolTimeoutError):
            await task
        assert (
            not finished.is_set()
            and len(calls) == 1
            and calls[0] != threading.get_ident()
        )
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), 2)
