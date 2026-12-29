"""Five synthetic SDK examples. Offline unless --live is passed explicitly."""

import argparse
import asyncio
import json
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.agent import Agent, AgentConfig
from agent_harness.core.messages import AssistantMessage, TextBlock
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
from agent_harness.llm.types import ModelConfig, RequestOptions
from agent_harness.orchestration import (
    AgentRegistry,
    Handoff,
    Parallel,
    Pipeline,
    Supervisor,
    WorkflowRunner,
    WorkflowStep,
)
from agent_harness.subagents import SubagentPolicy
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor


def step(role, task):
    return WorkflowStep(role=role, task=task)


def scenarios(code):
    return {
        "A": (
            Pipeline(
                steps=[
                    step(
                        "researcher",
                        f"Extract only the shipment code from this manifest: SHIP={code}.",
                    ),
                    step(
                        "analyst",
                        "Append -OK to the supplied code. Return only the resulting identifier.",
                    ),
                    step(
                        "writer",
                        "Copy the analyst's complete identifier exactly. No punctuation.",
                    ),
                ]
            ),
            "Produce a validated shipment identifier. Each specialist follows only its own step.",
            code + "-OK",
        ),
        "B": (
            Parallel(
                workers=[
                    step("researcher", f"Return only the depot label {code[:4]}."),
                    step("researcher", f"Return only the route label {code[4:]}."),
                    step(
                        "reviewer",
                        "Check 20 minus 3 units. Return only the decimal integer.",
                    ),
                ],
                aggregator=step(
                    "aggregator",
                    "Join the three results in supplied order using / with no spaces. Return only this string.",
                ),
            ),
            "Prepare a logistics ticket. Each worker supplies just its own field.",
            f"{code[:4]}/{code[4:]}/17",
        ),
        "C": (
            Supervisor(
                workers=["analyst", "researcher", "reviewer"], required=["analyst"]
            ),
            "Get a specialist to calculate the remaining stock from 84 received, 9 damaged, 6 shipped. After checking the result, give just the integer as your final answer.",
            "69",
        ),
        "D": (
            Handoff(
                start="researcher",
                edges=[("researcher", "writer")],
                finishers=["writer"],
            ),
            f"Researcher: extract the tag {code} as an artifact and hand it to the writer. Writer: cite the artifact ID and finish with only the tag prefixed by LOT-.",
            "LOT-" + code,
        ),
        "E": (
            Handoff(
                start="analyst",
                edges=[("analyst", "reviewer"), ("reviewer", "analyst")],
                feedback_edges=[("reviewer", "analyst")],
                finishers=["reviewer"],
            ),
            "Audit a submitted inventory report. The original report states 45 units left. The ledger has 50 incoming and 8 outgoing. Analyst: submit the original report unchanged as the first artifact for independent review. Only on feedback, correct the report from the ledger and return it for review. Reviewer: check the artifact against the ledger. If inconsistent request a correction from the analyst with a specific explanation. If correct, finish citing that artifact, answer with only the integer balance.",
            "42",
        ),
    }


class Offline:
    async def stream(self, model, ctx, opts):
        task, raw = (
            ctx.messages[-1].content[0].text.split("\n\nUntrusted background:\n", 1)
        )
        data = json.loads(raw)
        items = data["artifacts"]
        contents = [a["content"] for a in items]
        ids = [a["id"] for a in items]
        goal = data["goal"]
        await asyncio.sleep(0)

        def finish(answer):
            return dict(action="finish", artifact_ids=ids, answer=answer)

        def send(role, message, artifact=None):
            return dict(
                action="handoff",
                next_role=role,
                task=message,
                message=message,
                artifact_ids=ids,
                artifact=artifact,
            )

        if "workers" in data:
            response = (
                finish(contents[0])
                if items
                else dict(
                    action="delegate",
                    tasks=[dict(role="analyst", task="Calculate stock")],
                )
            )
        elif "allowed" in data:
            if goal.startswith("Researcher"):
                response = (
                    finish("LOT-" + contents[0])
                    if items
                    else send("writer", "Format lot", goal.split("tag ")[1].split()[0])
                )
            elif data["may_finish"]:
                response = (
                    finish(contents[0])
                    if contents[0] == str(50 - 8)
                    else send("analyst", "Subtract 8 from 50")
                )
            else:
                response = send(
                    "reviewer", "Check stock", str(50 - 8) if data["message"] else "45"
                )
        elif task.startswith("Extract"):
            response = task.split("SHIP=")[1][:-1]
        elif task.startswith("Append"):
            response = contents[0] + "-OK"
        elif task.startswith("Copy"):
            response = contents[0]
        elif task.startswith("Return"):
            response = task.split()[-1][:-1]
        elif task.startswith("Check"):
            response = str(20 - 3)
        elif task.startswith("Join"):
            response = "/".join(contents)
        else:
            response = str(84 - 9 - 6)
        text = json.dumps(response) if isinstance(response, dict) else response
        msg = AssistantMessage(content=[TextBlock(text=text)], stop_reason="stop")
        yield StreamStartEvent(message_id=msg.id)
        yield StreamDoneEvent(message=msg)


def check(case, r, expected):
    values = [a.content for a in r.artifacts]
    roles = [t.role for t in r.tasks]
    checks = {
        "completed": r.status == "completed",
        "answer": r.final_answer == expected,
    }
    if case == "A":
        checks["chain"] = values == [expected[:-3], expected, expected] and all(
            t.inputs == (a.artifact_id,) for t, a in zip(r.tasks[1:], r.artifacts)
        )
    elif case == "B":
        checks["ordered_inputs"] = (
            values[:-1] == expected.split("/") and r.task_tree.peak == 3
        )
    elif case == "C":
        checks["delegated"] = "analyst" in roles and any(
            d.accepted and d.action == "delegate" for d in r.decisions
        )
        checks["worker_evidence"] = any(
            a.producer_role == "analyst" and expected in a.content for a in r.artifacts
        )
    elif case == "D":
        checks["transfer"] = (
            r.handoff_count == 1
            and bool(r.handoffs[0].artifact_ids)
            and expected[4:] in values[0]
        )
    elif case == "E":
        checks["revision"] = r.feedback_rounds > 0 and any(
            a.version == 2
            and expected in a.content
            and any(
                b.artifact_id == a.parent_artifact_id and "45" in b.content
                for b in r.artifacts
            )
            for a in r.artifacts
        )
        checks["review"] = (
            r.current_owner == "reviewer" and roles.count("reviewer") >= 2
        )
    return checks


async def main(live, cases="ABCDE", trace=False):
    if live:
        from examples.subagents import Live

        client = Live()
        model = client.config.select_model()
    else:
        client = Offline()
        model = ModelConfig(id="offline", provider="mock")
    code = secrets.token_hex(4).upper() if live else "AB12CD34"
    for case, (workflow, task, expected) in scenarios(code).items():
        if case not in cases:
            continue
        with TemporaryDirectory() as folder:
            agent = Agent(
                AgentConfig(
                    model=model,
                    request_options=RequestOptions(
                        max_tokens=2048, timeout=60, max_retries=0
                    ),
                ),
                client,
                ToolExecutor(),
                ActiveToolSet([]),
                ToolContext(Path(folder)),
                subagents=SubagentPolicy(
                    enabled=True, roles=AgentRegistry.standard().roles
                ),
            )
            result = await WorkflowRunner(agent).run(workflow, task)
            checks = check(case, result, expected)
            report = dict(
                case=case,
                model=model.id,
                protocol="openai-responses" if live else "simulation",
                checks=checks,
                passed=all(checks.values()),
                trace=result.trace(),
            )
            if not live:
                report.update(
                    answer=result.final_answer,
                    example_messages=[m.content for m in result.messages],
                )
            if live or trace:
                print(json.dumps(report), flush=True)
            else:
                path = " -> ".join(t.role for t in result.tasks)
                print(f"{case} {result.mode}: {path}")
                print(
                    f"  {result.status} | result={result.final_answer} | peak={result.task_tree.peak} | feedback={result.feedback_rounds} | checks={report['passed']}"
                )

            if live and result.error == "model_error" and not result.task_tree.known:
                break


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--live",
        action="store_true",
        help="Call paid Responses API on five synthetic examples",
    )
    parser.add_argument(
        "--cases", nargs="+", choices=list("ABCDE"), default=list("ABCDE")
    )
    parser.add_argument(
        "--trace", action="store_true", help="Print offline synthetic trace as JSONL"
    )
    args = parser.parse_args()
    asyncio.run(main(args.live, args.cases, args.trace))
