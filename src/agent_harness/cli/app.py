import asyncio

from agent_harness.agent.errors import AgentError
from agent_harness.extensions import ExtensionError
from agent_harness.llm.errors import CredentialError, ModelCompatibilityError
from agent_harness.session import SessionError
from agent_harness.skills import SkillError

from .renderer import usage

HELP = """/help   /model [ALIAS]   /status   /follow TEXT   /cancel   /reset   /recover   /context   /compact [instructions]   /exit
Enter starts a run or queues Steering after the current tool batch.
Esc clears input or cancels a run. Ctrl+C cancels, clears input, or exits when empty."""
ACK = "--acknowledge-uncertain-execution"


class Controller:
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
        self.extensions = extensions
        self.session = session
        self.agent = agent
        self.suite = suite
        self.renderer = renderer
        self.alias = alias
        self.models = models
        self.select = select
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
            parts = text.split(maxsplit=1)
            if len(parts) == 2 and parts[0].startswith("/skill:"):
                return self.command(parts[0], parts[1], prefix=text[: -len(parts[1])])
            return self.command(parts[0], parts[1] if len(parts) > 1 else "")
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
            mid = self.agent.follow_up(text) if follow else self.agent.steer(text)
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
                data = await self.agent.compact(arg)
                self.renderer.line(
                    f"Compacted {data.before} -> {data.after} estimated tokens; summary calls=1 actual usage={usage(data.usage)}"
                )
            else:
                u = await self.agent.context_usage()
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
        if name == "/skills":
            line(self.agent.describe_skills())
            return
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
        if name == "/extensions":
            line(self.extensions.describe() if self.extensions else "No extensions.")
            return
        if self.extensions and name[1:] in self.extensions.commands:
            if self.task:
                line("Wait for the run to finish.")
                return
            try:
                line(self.extensions.execute(name[1:], arg))
            except ExtensionError as exc:
                line(str(exc))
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
        if name in {"/session", "/resume", "/new", "/tree", "/fork", "/name"} or (
            self.session and name == "/reset"
        ):
            if self.task:
                line("Wait for the run to finish.")
            elif not self.session:
                line("Session persistence disabled.")
            else:
                try:
                    line(self.session.command(name, arg))
                    self.alias = self.session.alias
                except (SessionError, ValueError, OSError, CredentialError) as exc:
                    line(
                        str(exc)
                        if isinstance(exc, (SessionError, ModelCompatibilityError))
                        else "Session operation refused. Check configuration and arguments."
                    )
            return
        if name in ("/approve", "/deny"):
            broker = self.suite.broker if self.suite else None
            if not broker or not broker.resolve(arg, name == "/approve"):
                line("Invalid or expired approval request.")
        elif name == "/permission":
            if not self.suite:
                line("Built-in tools are disabled.")
            elif not arg:
                line(self.suite.description())
            elif self.task or arg not in ("read-only", "ask", "auto-approve"):
                line(
                    "Change mode only while idle: /permission read-only|ask|auto-approve"
                )
            else:
                previous = self.suite.mode
                self.suite.mode = arg
                try:
                    active = self.suite.active()
                    if self.extensions and arg != "read-only":
                        active = self.extensions.combine(active)
                    self.agent.set_active_tools(active)
                except (ExtensionError, ModelCompatibilityError, AgentError) as exc:
                    self.suite.mode = previous
                    line(str(exc))
                    return
                line(self.suite.description())
        elif arg and name not in {"/model", "/follow", "/recover"}:
            line("Unexpected command argument. See /help.")
        elif name == "/help":
            line(HELP)
            line("/extensions   /skills   /skill:NAME TASK")
            if self.extensions:
                for command, description in self.extensions.commands.items():
                    line(f"/{command}   {description}")
            line(
                "/session   /name NAME   /new   /resume [ID]   /tree [ID|root]   /fork [ID|root]"
            )
            line("/permission [MODE]   /approve REQUEST_ID   /deny REQUEST_ID")
        elif name == "/exit":
            self.exiting = True
        elif name == "/cancel":
            self.cancel()
        elif name == "/status":
            s = self.agent.status
            m = self.models[self.alias]
            phase = (
                "starting"
                if self.starting
                else ("running/finishing" if self.task else "idle")
            )
            last = (
                f"{s.last_stop_reason} tokens(in/out)={usage(s.last_usage)}"
                if s.last_stop_reason
                else "-"
            )
            line(
                f"{self.alias} ({m.id}, {m.provider}) | {phase} | turn={s.turn_index} history={s.message_count} steering={s.steering_count} follow_up={s.follow_up_count} recovery={s.requires_recovery} last={last}"
            )
        elif name == "/follow":
            if arg:
                return self.enqueue(arg, follow=True)
            else:
                line("Usage: /follow TEXT")
        elif name == "/model" and not arg:
            model = self.models[self.alias]
            line(
                f"Current: {self.alias} ({model.id}, {model.provider}); available: {', '.join(self.models)}"
            )
        elif name in {"/model", "/reset", "/recover"}:
            if self.task is not None:
                line("Wait for the run to finish.")
                return
            try:
                if name == "/model":
                    if arg not in self.models:
                        line("Unknown model alias. See /model.")
                        return
                    if self.session:
                        self.session.change_model(arg)
                    else:
                        self.agent.set_model(self.select(arg))
                    self.alias = arg
                    line(f"Model: {arg}")
                elif name == "/reset":
                    self.agent.reset()
                    line("Conversation reset.")
                else:
                    self.recover(arg)
            except (SessionError, ModelCompatibilityError) as exc:
                line(str(exc))
            except CredentialError:
                line("Missing credential for selected provider.")
            except (AgentError, ValueError):
                line("Action refused. Check model configuration or /recover.")
        else:
            line("Unknown command. Type /help.")

    def recover(self, arg):
        line = self.renderer.line
        if arg not in ("", ACK):
            line(f"Usage: /recover [{ACK}]")
            return
        batch = self.agent.interrupted_batch
        if batch is None:
            line("No interrupted tool batch.")
            return
        line(f"Not executed: {', '.join(batch.unstarted_call_ids) or '-'}")
        if batch.uncertain_call_id is not None:
            line(
                f"Unknown execution: {batch.uncertain_call_id}. External work may still be running."
            )
            if arg != ACK:
                line(f"Check external state first, then confirm with /recover {ACK}")
                return
        self.agent.recover_interrupted_run(acknowledge_uncertain_execution=arg == ACK)
        line("History repaired. Tools were not retried.")
