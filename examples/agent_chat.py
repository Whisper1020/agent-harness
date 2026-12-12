import asyncio

from examples.agent_run import create_agent, multiply, single_run


async def chat(agent):
    first = await single_run(agent)
    second = await agent.run("请用工具将刚刚的计算结果乘以 2。")
    print(
        second.final_text,
        second.run_id,
        second.stop_reason,
        second.turn_count,
        second.tool_call_count,
    )
    print("History:", len(agent.state.messages), "Running:", agent.state.is_running)
    return first, second


if __name__ == "__main__":
    asyncio.run(chat(create_agent(multiply)))
