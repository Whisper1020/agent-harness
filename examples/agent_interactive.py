"""Run with python -m examples.agent_interactive."""

import asyncio

from agent_harness.agent.progress import MessageCommitted, RunStart, ToolCallStart
from agent_harness.core.messages import UserMessage
from examples.agent_run import create_agent, multiply, show_progress


async def main():
    agent = create_agent(multiply)
    steering_id = None

    def interact(event):
        nonlocal steering_id
        if isinstance(event, RunStart):
            agent.follow_up("Next, use multiply to calculate 3 times 9.")
        elif isinstance(event, ToolCallStart) and steering_id is None:
            steering_id = agent.steer("Report the first product in decimal digits.")
        elif isinstance(event, MessageCommitted) and isinstance(
            event.message, UserMessage
        ):
            print(
                f"\nCommitted input {event.message.id}: {event.message.content[0].text}"
            )

    unsubscribe_display = agent.subscribe(show_progress)
    unsubscribe_control = agent.subscribe(interact)
    try:
        result = await agent.run("Use multiply to calculate 12 times 7.")
        print(
            "\n",
            result.stop_reason,
            result.final_text,
            result.turn_count,
            result.model_call_count,
            result.tool_call_count,
            result.usage,
        )
        if not result.completed:
            raise SystemExit(1)
    finally:
        unsubscribe_control()
        unsubscribe_display()


if __name__ == "__main__":
    asyncio.run(main())
