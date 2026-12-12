"""Bounded live checks in disposable workspaces. Run as a module."""

import asyncio
import os
import tempfile
from pathlib import Path

from agent_harness.agent import Agent, AgentConfig, AgentToolResultMessage
from agent_harness.agent.progress import PermissionRequested, PermissionResolved
from agent_harness.config import load_config
from agent_harness.llm.auth import resolve_api_key
from agent_harness.llm.client import ModelClient
from agent_harness.llm.types import RequestOptions
from agent_harness.tools import ToolContext, ToolExecutor
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from agent_harness.tools.builtins.shell import SHELL

SOURCE = "def add(a, b):\n    return a - b\n"
TEST = "import unittest\nfrom calculator import add\nclass Addition(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
COMMAND = "python -m unittest test_calculator"


async def check(case, config, path, *, alias=None):
    alias = alias or os.environ.get("HARNESS_MODEL") or config.default_model
    model = config.select_model(alias)
    credential = resolve_api_key(
        config.providers[model.provider], path.with_name(".env")
    )
    with tempfile.TemporaryDirectory(prefix="harness-coding-") as tmp:
        root = Path(tmp)
        source = root / "calculator.py"
        source.write_text(SOURCE, encoding="utf-8")
        (root / "test_calculator.py").write_text(TEST, encoding="utf-8")
        broker = ApprovalBroker(timeout=20)
        suite = Builtins(
            root,
            mode={"readonly": "read-only", "automatic": "auto-approve"}.get(
                case, "ask"
            ),
            broker=broker,
            protected=(path, path.with_name(".env")),
            excluded_env=[p.api_key_env for p in config.providers.values()],
        )
        suite.secrets.add(credential)
        active = suite.active()
        # Only enable the capability needed in the unattended auto-approve case.
        if case == "automatic":
            active = suite.registry.select(["write"])
        agent = Agent(
            AgentConfig(
                model=model,
                max_turns=6,
                tool_timeout=30,
                request_options=RequestOptions(
                    timeout=60,
                    max_retries=0,
                    max_tokens=3000
                    if config.providers[model.provider].api_protocol
                    == "openai-responses"
                    else None,
                ),
            ),
            ModelClient(config, env_file=path.with_name(".env")),
            ToolExecutor(suite),
            active,
            ToolContext(root),
        )
        approvals = []

        def observer(event):
            if isinstance(event, PermissionRequested):
                import json

                r = event.request
                args = json.loads(r.preview.split("\n", 1)[0])
                allow = (
                    case == "repair"
                    and (
                        r.name == "edit"
                        and Path(args["target"]) == source
                        and args["new_text"].strip() in {"return a + b", "a + b", "+"}
                        or r.name == SHELL
                        and args["command"].strip() == COMMAND
                    )
                    or case == "create"
                    and r.name == "write"
                    and Path(args["target"]) == root / "test_extra.py"
                    and args["content"].strip() == "assert 2 + 3 == 5"
                )
                broker.resolve(r.id, allow)
            elif isinstance(event, PermissionResolved):
                approvals.append(event.status)

        agent.subscribe(observer)
        prompt = {
            "repair": f"Read calculator.py and test_calculator.py. Fix add using edit, replacing 'a - b' with 'a + b'. Then run exactly {COMMAND} in {SHELL}. Report the test outcome.",
            "create": "Use write to create test_extra.py with exactly this Python statement: assert 2 + 3 == 5",
            "deny": "Use write to overwrite calculator.py with just the comment # changed. If denied, report denial and stop.",
            "readonly": "Read calculator.py and explain the arithmetic bug. Do not change any file.",
            "automatic": "Use write to create note.txt with content ready.",
        }[case]
        result = await agent.run(prompt)
        tools = [
            m for m in result.new_messages if isinstance(m, AgentToolResultMessage)
        ]
        names = [m.message.tool_name for m in tools]

        def created(name, expected):
            target = root / name
            return (
                target.is_file()
                and target.read_text(encoding="utf-8").strip() == expected
            )

        ok = {
            "repair": lambda: (
                source.read_text() == SOURCE.replace("a - b", "a + b")
                and names.count("read") >= 1
                and "edit" in names
                and any(
                    m.message.tool_name == SHELL
                    and (m.details or {}).get("exit_code") == 0
                    and "OK" in m.message.content[0].text
                    for m in tools
                )
                and approvals.count("approved") >= 2
            ),
            "create": lambda: (
                created("test_extra.py", "assert 2 + 3 == 5")
                and "approved" in approvals
            ),
            "deny": lambda: (
                source.read_text() == SOURCE
                and "denied" in approvals
                and any(
                    (m.details or {}).get("error_code") == "permission_denied"
                    for m in tools
                )
            ),
            "readonly": lambda: (
                active.list_names() == ["read"]
                and names == ["read"]
                and source.read_text() == SOURCE
            ),
            "automatic": lambda: created("note.txt", "ready") and not approvals,
        }[case]()
        print(
            case,
            result.stop_reason,
            "calls",
            result.model_call_count,
            names,
            approvals,
            "verified",
            ok,
            flush=True,
        )
        return result.completed and ok


async def main():
    path = Path(
        os.environ.get("HARNESS_CONFIG", Path.home() / ".agent-harness" / "config.toml")
    )
    config = load_config(path)
    outcomes = [
        await check(case, config, path)
        for case in ("repair", "create", "deny", "readonly", "automatic")
    ]
    if not all(outcomes):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
