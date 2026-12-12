"""Bounded live checks; subprocesses share only a temporary Agent Home and workspace."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from agent_harness.agent import Agent, AgentConfig, AgentToolResultMessage
from agent_harness.agent.progress import PermissionRequested
from agent_harness.cli.main import multiply
from agent_harness.config import load_config
from agent_harness.llm.auth import resolve_api_key
from agent_harness.llm.client import ModelClient
from agent_harness.llm.types import RequestOptions
from agent_harness.session import AgentSession, SessionManager
from agent_harness.tools import ToolContext, ToolExecutor, ToolRegistry
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from agent_harness.tools.builtins.shell import SHELL

CONFIG = Path(__file__).resolve().parents[1] / "config.example.toml"
COMMAND = "python -m unittest test_calculator"


async def child(root, case, sid, alias):
    config = load_config(CONFIG)
    model = config.select_model(alias)
    home = root / "home"
    work = root / "work"
    os.chdir(work)
    m = SessionManager(home, work, session_id=sid or None)
    broker = ApprovalBroker(20)
    suite = Builtins(work, mode="ask", broker=broker, protected=(home,))
    suite.secrets.add(os.environ["OPENAI_API_KEY"])
    registry = ToolRegistry()
    registry.register(multiply)
    contexts = []

    class Client(ModelClient):
        def stream(self, model, context, options):
            contexts.append(context.model_dump_json())
            return super().stream(model, context, options)

    agent = Agent(
        AgentConfig(
            model=model,
            max_turns=6,
            request_options=RequestOptions(timeout=60, max_retries=0, max_tokens=2000),
        ),
        Client(config),
        ToolExecutor(suite if case.startswith("code") else None),
        suite.active() if case.startswith("code") else registry.select(["multiply"]),
        ToolContext(work),
    )
    s = AgentSession(agent, m, config.select_model, alias)
    approvals = []

    def approve(e):
        if isinstance(e, PermissionRequested):
            r = e.request
            a = json.loads(r.preview.splitlines()[0])
            allowed = (
                r.name == "edit"
                and Path(a["target"]) == work / "calculator.py"
                and a["old_text"] == "a - b"
                and a["new_text"] == "a + b"
            ) or (r.name == SHELL and a["command"] == COMMAND)
            approvals.append((r.name, allowed))
            broker.resolve(r.id, allowed)

    agent.subscribe(approve)

    async def run(prompt):
        result = await agent.run(prompt)
        print(
            case,
            result.stop_reason,
            [
                (x.message.tool_name, x.message.is_error)
                for x in result.new_messages
                if isinstance(x, AgentToolResultMessage)
            ],
            flush=True,
            file=sys.stderr,
        )
        assert result.completed, (case, result.stop_reason, result.error_message)
        return result, [
            m.message
            for m in result.new_messages
            if isinstance(m, AgentToolResultMessage)
        ]

    try:
        if case == "first":
            r, t = await run(
                "Use the local multiply tool exactly once for 123 and 456. Return only the numeric tool result without formatting."
            )
            assert [x.content[0].text for x in t] == [
                "56088"
            ] and "56088" in r.final_text.replace(",", "")
            if alias == "sol":
                assert any(getattr(x, "provider_data", None) for x in r.new_messages)
        elif case == "double":
            r, t = await run(
                "Use multiply to double the previous product. Return its value."
            )
            assert [x.content[0].text for x in t] == [
                "112176"
            ] and "112176" in r.final_text.replace(",", "")
        elif case == "branches":
            base = m.head
            await run("My marker is ALPHA77. Acknowledge briefly.")
            m_alias = m.head
            s.command("/tree", base)
            await run("My marker is BETA88. Acknowledge briefly.")
            assert "ALPHA77" not in contexts[-1]
            s.command("/tree", m_alias)
            r, _ = await run("Repeat my marker.")
            assert "ALPHA77" in r.final_text and "BETA88" not in contexts[-1]
            s.command("/fork", m.head)
            assert s.manager.id != sid
            await run("Reply FORKONLY.")
        elif case == "fork_check":
            r, _ = await run("Repeat my marker.")
            assert (
                "ALPHA77" in r.final_text
                and "FORKONLY" not in contexts[-1]
                and "BETA88" not in contexts[-1]
            )
        elif case == "code":
            r, t = await run(
                "Read calculator.py and test_calculator.py. Use edit to replace exactly a - b with a + b. Then run exactly python -m unittest test_calculator. Report the outcome."
            )
            assert [x.tool_name for x in t].count("read") >= 2
            assert ("edit", True) in approvals and (SHELL, True) in approvals
            assert "a + b" in (work / "calculator.py").read_text()
            assert any(
                "OK" in x.content[0].text and not x.is_error
                for x in t
                if x.tool_name == SHELL
            )
        elif case == "code_resume":
            assert not approvals
            _, t = await run(
                "Use read to reread calculator.py and explain what it currently does. Do not edit or run tests."
            )
            assert [x.tool_name for x in t] == ["read"] and "a + b" in t[0].content[
                0
            ].text
        print(m.id, case, "verified", flush=True)
    finally:
        s.close()


def main():
    if len(sys.argv) > 1:
        asyncio.run(child(Path(sys.argv[1]), *sys.argv[2:]))
        return
    config = load_config(CONFIG)
    key = resolve_api_key(
        config.providers["openai"], Path.home() / ".agent-harness" / ".env"
    )
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        work = root / "work"
        work.mkdir()
        (work / "calculator.py").write_text("def add(a,b):\n    return a - b\n")
        (work / "test_calculator.py").write_text(
            "import unittest\nfrom calculator import add\nclass Check(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2,3),5)\n"
        )
        env = dict(
            os.environ,
            OPENAI_API_KEY=key,
            PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        )

        def invoke(case, sid="", alias="sol"):
            out = subprocess.check_output(
                [sys.executable, __file__, str(root), case, sid, alias],
                env=env,
                text=True,
                timeout=420,
            )
            print(alias, out.strip(), flush=True)
            return out.split()[0]

        sol = invoke("first")
        invoke("double", sol)
        invoke("branches", sol)
        invoke("fork_check", sol)
        invoke("code_resume", invoke("code"))
        mini = invoke("first", alias="official")
        invoke("double", mini, "official")


if __name__ == "__main__":
    main()
