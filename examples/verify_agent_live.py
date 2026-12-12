"""Five opt-in live checks. Run from the project root with python -m examples.verify_agent_live."""

import asyncio
import json
import re
import secrets

from agent_harness.agent import AgentToolResultMessage
from agent_harness.core.messages import AssistantMessage, ToolCallBlock
from agent_harness.tools import tool
from examples.agent_chat import chat
from examples.agent_run import create_agent, multiply, single_run


def report(label, result):
    batches = []
    outputs = []
    for msg in result.new_messages:
        if isinstance(msg, AssistantMessage):
            calls = [b for b in msg.content if isinstance(b, ToolCallBlock)]
            if calls:
                batches.append([(b.id, b.name, b.arguments) for b in calls])
        if isinstance(msg, AgentToolResultMessage):
            outputs.append(
                (
                    msg.message.tool_call_id,
                    msg.message.tool_name,
                    msg.message.content[0].text,
                    msg.message.is_error,
                )
            )
    linked = [(i, n) for batch in batches for i, n, _ in batch] == [
        (i, n) for i, n, _, _ in outputs
    ]
    print(
        json.dumps(
            dict(
                case=label,
                run=result.run_id,
                reason=result.stop_reason,
                model=result.final_message.model if result.final_message else None,
                turns=result.turn_count,
                model_calls=result.model_call_count,
                tool_calls=result.tool_call_count,
                batches=batches,
                outputs=outputs,
                linked=linked,
                text=result.final_text,
                usage=result.usage.model_dump() if result.usage else None,
            ),
            ensure_ascii=False,
        ),
        flush=True,
    )
    return (
        batches,
        outputs,
        result.completed and linked and not any(x[3] for x in outputs),
    )


def mentions(result, n):
    return str(n) in re.findall(r"\d+", (result.final_text or "").replace(",", ""))


async def main():
    passed = []
    plain = await create_agent().run("请用一句话介绍 Python 的异步编程。")
    _, _, ok = report("plain", plain)
    passed.append(
        ok
        and bool(plain.final_text)
        and (plain.turn_count, plain.model_call_count, plain.tool_call_count)
        == (1, 1, 0)
    )

    one = await single_run(create_agent(multiply))
    _, outputs, ok = report("multiply", one)
    passed.append(ok and [o[2] for o in outputs] == ["56088"] and mentions(one, 56088))

    number = secrets.randbelow(8000) + 1000

    @tool
    def get_number() -> int:
        """Return the number chosen at runtime."""
        return number

    dependent = await create_agent(get_number, multiply).run(
        "先调用 get_number 获取数字，等待真实结果，再调用 multiply 将该数字乘以 7，最后报告结果。"
    )
    batches, outputs, ok = report("dependent", dependent)
    passed.append(
        ok
        and [[c[1] for c in b] for b in batches] == [["get_number"], ["multiply"]]
        and sorted(batches[1][0][2].values()) == sorted([number, 7])
        and [o[2] for o in outputs] == [str(number), str(number * 7)]
        and mentions(dependent, number * 7)
    )

    multi = await create_agent(multiply).run(
        "请分别调用 multiply 计算 12×34、56×78、91×23，取得结果后报告三个答案。"
    )
    _, outputs, ok = report("multiple", multi)
    passed.append(
        ok
        and sorted(o[2] for o in outputs) == sorted(["408", "4368", "2093"])
        and all(mentions(multi, n) for n in (408, 4368, 2093))
    )

    agent = create_agent(multiply)
    first, second = await chat(agent)
    _, out1, ok1 = report("chat-first", first)
    _, out2, ok2 = report("chat-second", second)
    passed.append(
        ok1
        and ok2
        and first.run_id != second.run_id
        and [o[2] for o in out1] == ["56088"]
        and [o[2] for o in out2] == ["112176"]
        and mentions(first, 56088)
        and mentions(second, 112176)
        and agent.state.messages[1:] == list(first.new_messages + second.new_messages)
    )
    print("Live checks:", passed)
    if not all(passed):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
