import asyncio

from agent_harness.agent.errors import AgentError
from agent_harness.commands import ACK as ACK
from agent_harness.commands import parse_command
from agent_harness.extensions import ExtensionError
from agent_harness.llm.errors import CredentialError, ModelCompatibilityError
from agent_harness.session import SessionError
from agent_harness.skills import SkillError

from .dispatch import Dispatch
from .renderer import usage

HELP = """Enter starts a run or queues Steering after the current tool batch.
Esc clears input or cancels a run. Ctrl+C cancels, clears input, or exits when empty."""


class Controller(Dispatch):
    def __init__(
        self,
        agent,
        renderer,
        alias,
        models,
        select,
        *,
        suite=None,
        session=None,
        extensions=None,
    ):
        super().__init__(
            agent,
            alias,
            models,
            select,
            suite=suite,
            session=session,
            extensions=extensions,
        )
        self.renderer = renderer
        self.task = None
        self.starting = False
        self.cancel_before_start = False
        self.exiting = False
        self.unsubscribe = agent.subscribe(renderer.handle_event)

    def cancel(self):
        if self.task is None:
            self.renderer.line("Idle.")
        elif self.starting:
            self.cancel_before_start = True
            self.renderer.line("Cancelled before startup.")
        elif self.agent.cancel():
            self.renderer.line("Cancellation requested.")
        else:
            self.renderer.line("Run is already finishing.")

    async def _run(self, text, skill=None, prefix=""):
        self.starting = False
        try:
            if not self.cancel_before_start:
                if skill is not None:
                    await self.agent.run(text, skill=skill, skill_prefix=prefix)
                else:
                    await self.agent.run(text)
        except asyncio.CancelledError:
            pass
        except (SkillError, SessionError, ModelCompatibilityError) as exc:
            self.renderer.line(str(exc))
        except Exception:
            self.renderer.line("Run failed. Inspect /status and /recover.")
        finally:
            self.task = None

    async def close(self):
        self.exiting = True
        try:
            task = self.task
            if task is not None:
                try:
                    self.cancel()
                finally:
                    await task
        finally:
            self.unsubscribe()

    def submit(self, text):
        text = text.strip()
        if not text or self.exiting:
            return
        if text.startswith("/"):
            name, arg, prefix = parse_command(text)
            return self.command(name, arg, prefix=prefix)
        elif self.task is not None:
            return self.enqueue(text, follow=False)
        elif self.agent.requires_recovery:
            self.renderer.line("Resolve the interrupted batch with /recover first.")
            return False
        else:
            self.starting = True
            self.cancel_before_start = False
            self.task = asyncio.create_task(self._run(text))

    def enqueue(self, text, *, follow):
        try:
            mid = super().enqueue(text, follow=follow)
        except RuntimeError:
            self.renderer.line("Input not submitted: no run is accepting input.")
            return False
        else:
            self.renderer.accepted("Follow-up" if follow else "Steering", mid)

    async def _context_command(self, name, arg):
        self.starting = False
        try:
            if self.cancel_before_start:
                return
            if name == "/compact":
                data = await self.context(name, arg)
                self.renderer.line(
                    f"Compacted {data.before} -> {data.after} estimated tokens; summary calls=1 actual usage={usage(data.usage)}"
                )
            else:
                u = await self.context(name, arg)
                last = self.agent.last_compaction
                self.renderer.line(
                    f"Estimated input={u.total} (system={u.systems}, messages={u.messages}, tools={u.tools}); window={u.window or 'unknown'} hard={u.hard} remaining={u.remaining} threshold={u.threshold} opaque_reasoning_items={u.opaque_items} auto={self.agent.auto_compaction} latest={last.reason if last else '-'}"
                )
        except asyncio.CancelledError:
            self.renderer.line("Context operation cancelled.")
        except (AgentError, ValueError) as exc:
            self.renderer.line(str(exc))
        finally:
            self.task = None

    def command(self, name, arg, *, prefix=""):
        line = self.renderer.line
        if name.startswith("/skill:"):
            skill = name.removeprefix("/skill:")
            if not skill or not arg:
                line("Usage: /skill:NAME TASK")
            elif self.task or self.agent.is_running or self.agent.requires_recovery:
                line("Skills require an idle agent without pending recovery.")
            else:
                self.starting = True
                self.cancel_before_start = False
                self.task = asyncio.create_task(
                    self._run(arg, skill, prefix or name + " ")
                )
            return
        if name in ("/context", "/compact"):
            if self.task:
                line("Wait for the run to finish.")
            elif name == "/context" and arg:
                line("Usage: /context")
            else:
                self.starting = True
                self.cancel_before_start = False
                self.task = asyncio.create_task(self._context_command(name, arg))
            return
        if name == "/follow":
            if arg:
                return self.enqueue(arg, follow=True)
            line("Usage: /follow TEXT")
        elif name == "/help" and not arg:
            line(HELP)
            for item in self.commands.values():
                line(
                    f"{item.name}{'' if item.name.endswith(':') else ' '}{item.arguments}   {item.description}"
                )
        elif name == "/exit" and not arg:
            self.exiting = True
        elif name == "/cancel" and not arg:
            self.cancel()
        else:
            try:
                result = self.execute(
                    name, arg, busy=self.task is not None, starting=self.starting
                )
                if result:
                    line(result)
            except (
                AgentError,
                ExtensionError,
                ModelCompatibilityError,
                ValueError,
            ) as exc:
                line(str(exc))
            except (CredentialError, OSError):
                line("Session operation refused. Check configuration and arguments.")
