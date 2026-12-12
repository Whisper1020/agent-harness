"""Run bounded official API checks using config.example.toml and local credentials."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.agent import Agent, AgentConfig, AgentToolResultMessage
from agent_harness.cli.main import multiply
from agent_harness.config import load_config
from agent_harness.llm.client import ModelClient
from agent_harness.llm.types import RequestOptions
from agent_harness.tools import ToolContext, ToolExecutor, ToolRegistry
from examples.verify_coding_agent_live import check


async def main():
    path = Path(__file__).resolve().parents[1] / "config.example.toml"
    config = load_config(path)
    registry = ToolRegistry()
    registry.register(multiply)
    with TemporaryDirectory() as tmp:
        for alias in ("sol", "official"):
            agent = Agent(
                AgentConfig(
                    model=config.select_model(alias),
                    max_turns=5,
                    request_options=RequestOptions(
                        timeout=60, max_tokens=2048, max_retries=0
                    ),
                ),
                ModelClient(config, env_file=path.with_name(".env")),
                ToolExecutor(),
                registry.select([]),
                ToolContext(Path(tmp)),
            )

            async def run(prompt, answer, expected):
                r = await agent.run(prompt)
                actual = [
                    m.message.content[0].text
                    for m in r.new_messages
                    if isinstance(m, AgentToolResultMessage)
                ]
                print(alias, r.stop_reason, actual, r.final_text, r.usage, flush=True)
                assert (
                    r.completed
                    and answer in r.final_text
                    and actual == expected
                    and r.usage is not None
                )

            await run("Reply exactly READY.", "READY", [])
            agent.set_active_tools(registry.select(["multiply"]))
            await run(
                "Call multiply for 123 times 456. Output only its result.",
                "56088",
                ["56088"],
            )
            if alias == "sol":
                await run(
                    "Use the previous product and multiply it by 2 with the tool. Then call multiply again on that result times 3. Return the final number.",
                    "336528",
                    ["112176", "336528"],
                )
    assert await check("repair", config, path, alias="sol")


if __name__ == "__main__":
    asyncio.run(main())
