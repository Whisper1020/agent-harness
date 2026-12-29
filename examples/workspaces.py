"""Offline by default. All writes and commits target disposable synthetic roots."""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from agent_harness.agent import Agent, AgentConfig
from agent_harness.core.messages import AssistantMessage, TextBlock, ToolCallBlock
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
from agent_harness.llm.types import ModelConfig, RequestOptions
from agent_harness.orchestration import Parallel, WorkflowRunner, WorkflowStep
from agent_harness.subagents import SubagentConfig, SubagentPolicy
from agent_harness.tools import ToolContext, ToolExecutor
from agent_harness.tools.builtins import Builtins
from agent_harness.workspaces import WorkspaceManager, WorkspacePolicy, WorkspaceSpec
from agent_harness.workspaces.git import git


def check_command():
    return ("& " if os.name == "nt" else "") + f'"{sys.executable}" -I -B check.py'


def fixture(folder, case):
    folder.mkdir()
    if case == "A":
        for name in ("east", "west"):
            (folder / name).mkdir()
        return
    (folder / "check.py").write_text(
        "from pathlib import Path\nimport json\n"
        + (
            "assert json.loads(Path('inventory.json').read_text()) == {'east': 17, 'west': 23}\n"
            if case == "C"
            else "import sys, ast\nfor name in ('east','west'):\n"
            "    tree = ast.parse(Path(name+'.py').read_text('utf8'))\n"
            "    assert all(isinstance(n, (ast.Module,ast.FunctionDef,ast.arguments,ast.arg,ast.Return,ast.Expr,ast.BinOp,ast.UnaryOp,ast.USub,ast.UAdd,ast.Name,ast.Load,ast.Constant,ast.Add,ast.Sub)) for n in ast.walk(tree))\n"
            "    assert len([n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name and not n.decorator_list]) == 1\n"
            "sys.path.insert(0, str(Path.cwd()))\nfrom east import east\nfrom west import west\nassert east(20) == 17 and west(20)==23\nassert east(0)==-3 and west(0)==3\n"
        )
        + "print('inventory checks passed')\n",
        "utf8",
    )
    if case == "C":
        (folder / "inventory.json").write_text('{"east":0,"west":0}\n', "utf8")
    git(folder, "init", "-b", "main")
    git(folder, "add", "--", ".")
    git(folder, "commit", "-m", "Initial synthetic inventory")


def build(folder, pool, client, model):
    suite = Builtins(folder, mode="auto-approve", file_search=True)
    dev = SubagentConfig(
        name="developer",
        tools=["read", "write", "edit", "find_files"],
        prompt="Implement only the assigned change using the permitted file tools. Check the tool result. Give a short status.",
    )
    general = SubagentConfig(
        name="general", prompt="Summarize the supplied results in one line."
    )
    return Agent(
        AgentConfig(
            model=model,
            request_options=RequestOptions(max_tokens=1024, max_retries=0, timeout=60),
            max_turns=6,
        ),
        client,
        ToolExecutor(suite),
        suite.registry.select(["read", "write", "edit", "find_files"]),
        ToolContext(folder),
        readonly_tools=(suite.registry.get("read"),),
        workspaces=pool,
        subagents=SubagentPolicy(enabled=True, roles=[dev, general]),
    )


def scenario(folder, storage, case):
    specs = []
    steps = []
    for side in ("east", "west"):
        target = {"A": side + "/stock.txt", "B": side + ".py", "C": "inventory.json"}[
            case
        ]
        specs.append(
            WorkspaceSpec(
                name=side,
                mode="shared" if case == "A" else "worktree",
                files=[] if case == "A" else [target],
                directories=[side] if case == "A" else [],
            )
        )
        qty = 17 if side == "east" else 23
        op = "subtract 3 from" if side == "east" else "add 3 to"
        task = {
            "A": f"Create {target} with just the integer {qty}.",
            "B": f"Create {target} defining Python function {side}(x) to {op} x and return the result.",
            "C": f"Read inventory.json, then edit only the {side} field to {qty}. Keep both fields on one JSON line. Preserve the current other field, including prior integrated changes. Do not skip the file tool call.",
        }[case]
        steps.append(WorkflowStep(role="developer", workspace=side, task=task))
    policy = WorkspacePolicy(
        enabled=True,
        grants=specs,
        allow_integration=case != "A",
        test_command=check_command() if case != "A" else None,
        max_rework=int(case == "C"),
    )
    return WorkspaceManager(folder, policy, storage=storage), Parallel(
        workers=steps,
        aggregator=WorkflowStep(
            role="general",
            task="Summarize the two developers' work from the supplied artifacts. No tool use.",
        ),
        integrate=case != "A",
        rework=case == "C",
    )


class Offline:
    async def stream(self, model, context, options):
        user = next(m for m in context.messages if m.role == "user")
        task, payload = user.content[0].text.split("\n\nUntrusted background:\n")
        side = json.loads(payload).get("workspace")
        tools = [m for m in context.messages if m.role == "tool"]
        await asyncio.sleep(0.03)

        def call(name, **args):
            return ToolCallBlock(id=uuid4().hex, name=name, arguments=args)

        if not side:
            block = TextBlock(text="Review complete.")
        elif not tools and "inventory.json" in task:
            block = call("read", path="inventory.json")
        elif not tools:
            op = "-3" if side == "east" else "+3"
            if ".py " in task:
                block = call(
                    "write",
                    path=side + ".py",
                    content=f"def {side}(x):\n    return x{op}\n",
                )
            else:
                block = call(
                    "write",
                    path=side + "/stock.txt",
                    content="17" if side == "east" else "23",
                )
        elif tools[-1].tool_name == "read" and not tools[-1].is_error:
            block = call(
                "edit",
                path="inventory.json",
                old_text=f'"{side}":0',
                new_text=f'"{side}":' + ("17" if side == "east" else "23"),
            )
        else:
            block = TextBlock(
                text="Refused" if tools[-1].is_error else "Updated " + side
            )
        message = AssistantMessage(
            content=[block],
            stop_reason="tool_calls" if isinstance(block, ToolCallBlock) else "stop",
        )
        yield StreamStartEvent(message_id=message.id)
        yield StreamDoneEvent(message=message)


async def run_case(case, live=False):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "repo"
        fixture(folder, case)
        base = git(folder, "rev-parse", "HEAD") if case != "A" else None
        pool, workflow = scenario(folder, Path(tmp) / "managed", case)
        durations = []
        if live:
            from contextlib import aclosing

            from examples.subagents import Live

            class Timed(Live):
                async def stream(self, model, context, options):
                    started = perf_counter()
                    try:
                        async with aclosing(
                            super().stream(model, context, options)
                        ) as events:
                            async for event in events:
                                yield event
                    finally:
                        durations.append(perf_counter() - started)

            client = Timed()
            model = client.config.select_model()
        else:
            client = Offline()
            model = ModelConfig(id="offline", provider="mock")
        agent = build(folder, pool, client, model)
        start = perf_counter()
        r = await WorkflowRunner(agent).run(
            workflow,
            "Update the inventory project. Each developer must actually use file tools for their own assignment.",
        )
        wall = perf_counter() - start
        trace = r.trace()
        rows = [
            pool.get(t.workspace_id) for t in r.task_tree.children if t.workspace_id
        ]
        devs = [t for t in r.task_tree.children if t.role == "developer"]
        overlap = (
            len(devs) >= 2
            and all(t.started for t in devs[:2])
            and min(t.ended for t in devs[:2]) > max(t.started for t in devs[:2])
        )
        checks = dict(
            completed=r.status == "completed",
            concurrent=bool(overlap),
            actual_writes=len(rows) >= 2 and all(h.confirmed for h in rows),
            released=not pool.active,
        )
        if base:
            checks.update(
                source=git(folder, "rev-parse", "HEAD") == base
                and git(folder, "branch", "--show-current") == "main"
                and not git(folder, "status", "--porcelain"),
                common_base=all(h.base_commit == base for h in rows[:2]),
                isolated=len(set(h.root for h in rows)) == len(rows),
                commits=all(h.changeset and h.changeset.result_commit for h in rows),
                integration=bool(
                    r.integrations and r.integrations[-1].status == "completed"
                ),
            )
        else:
            checks["files"] = all(
                (folder / path).is_file()
                and (folder / path).read_text("utf8").strip() == value
                for path, value in [("east/stock.txt", "17"), ("west/stock.txt", "23")]
            )
        if case == "C":
            checks["rework"] = (
                len(rows) == 3
                and len(r.integrations) == 2
                and r.integrations[0].status == "conflict"
                and r.feedback_rounds == 1
                and rows[-1].base_commit == r.integrations[0].commit
            )
        reports = [
            dict(
                id=i.workspace_id,
                base=i.base_commit,
                commit=i.commit,
                status=i.status,
                reason=i.reason,
                applied=i.applied,
                conflict_id=i.conflict.changeset_id if i.conflict else None,
                git_seconds=i.git_seconds,
                test_seconds=i.test.seconds if i.test else None,
                exit_code=i.test.code if i.test else None,
                conflicts=i.conflict.files if i.conflict else [],
                test=i.test.status if i.test else None,
                check_output="inventory checks passed"
                if i.test and "inventory checks passed" in i.test.output
                else None,
            )
            for i in r.integrations
        ]
        work = [
            dict(
                id=h.workspace_id,
                agent=h.agent_id,
                run=h.child_run_id,
                changeset=h.changeset.changeset_id if h.changeset else None,
                digests=[c.after for c in h.confirmed],
                status=h.status,
                error=h.error,
                base=h.base_commit,
                commit=h.changeset.result_commit if h.changeset else None,
                paths=[c.path for c in h.confirmed],
                file_seconds=sum(c.seconds for c in h.changes),
                git_seconds=h.git_seconds,
                rejected=[c.reason for c in h.changes if c.outcome != "written"],
            )
            for h in rows
        ]
        for lease in list(pool.leases.values()):
            if lease.view.branch and lease.view.status == "completed":
                await pool.cleanup(lease.id)
        return dict(
            case=case,
            live=live,
            model=model.id,
            protocol="openai-responses" if live else "simulated",
            wall=wall,
            model_seconds=durations,
            trace=trace,
            checks=checks,
            passed=all(checks.values()),
            developers=work,
            integrations=reports,
            resources=[v.view.resource for v in pool.leases.values()],
        )


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--live", action="store_true", help="Paid synthetic acceptance only"
    )
    parser.add_argument("--cases", choices=list("ABC"), nargs="+", default=list("ABC"))
    args = parser.parse_args()
    if not args.live:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "repo"
            fixture(folder, "A")
            pool, _ = scenario(folder, Path(tmp) / "managed", "A")
            agent = build(
                folder, pool, Offline(), ModelConfig(id="offline", provider="mock")
            )
            async with agent.delegation() as batch:
                first = await batch.spawn("Summarize", context="{}")
                print(
                    json.dumps({"readonly": (await batch.wait(first.agent_id)).status})
                )
    for case in args.cases:
        print(json.dumps(await run_case(case, args.live)), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
