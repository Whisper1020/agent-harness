"""Shared application commands. Scheduling and rendering belong to each terminal."""

from agent_harness.commands import ACK, SESSION_COMMANDS, catalog
from agent_harness.llm.errors import CredentialError

from .renderer import usage


class Dispatch:
    def __init__(
        self, agent, alias, models, select, *, suite=None, session=None, extensions=None
    ):
        from .memory import Management

        self.memory = Management(agent)
        self.agent = agent
        self.alias = alias
        self.models = models
        self.select = select
        self.suite = suite
        self.session = session
        self.extensions = extensions

    @property
    def commands(self):
        return catalog(self.extensions)

    def unavailable(self, name, *, busy=False):
        cmd = self.commands.get("/skill:" if name.startswith("/skill:") else name)
        if not cmd:
            return "Unknown command. Type /help."
        if (busy or self.agent.is_running) and not cmd.during_run:
            return "Wait for the run to finish."
        if name in SESSION_COMMANDS and not self.session:
            return "Session persistence disabled."
        if name == "/permission" and not self.suite:
            return "Built-in tools are disabled."
        if self.agent.requires_recovery and (
            name.startswith("/skill:")
            or name
            in {
                "/new",
                "/reset",
                "/resume",
                "/model",
                "/tree",
                "/fork",
                "/name",
                "/compact",
                "/permission",
                "/memory",
            }
            or cmd.source == "extension"
        ):
            return "Resolve the interrupted batch with /recover first."
        return None

    def enqueue(self, text, *, follow):
        return self.agent.follow_up(text) if follow else self.agent.steer(text)

    async def context(self, name, arg):
        if name == "/compact":
            return await self.agent.compact(arg)
        if arg:
            raise ValueError("Usage: /context")
        return await self.agent.context_usage()

    def execute(self, name, arg, *, busy=False, starting=False):
        error = self.unavailable(name, busy=busy)
        if error:
            raise ValueError(error)
        cmd = self.commands[name]
        if arg and not cmd.arguments:
            raise ValueError("Unexpected command argument. See /help.")
        if cmd.source == "extension":
            return self.extensions.execute(name[1:], arg)
        if name in SESSION_COMMANDS or (name == "/reset" and self.session):
            result = self.session.command(name, arg)
            self.alias = self.session.alias
            return result
        if name == "/reset":
            self.agent.reset()
            return "Conversation reset."
        if name == "/memory":
            return self.memory.command(arg)
        if name == "/skills":
            return self.agent.describe_skills()
        if name == "/mcp":
            manager = getattr(self.suite, "mcp", None)
            if not manager:
                return "No MCP servers."
            return manager.describe(arg, active=self.suite.mode != "read-only")
        if name == "/extensions":
            return self.extensions.describe() if self.extensions else "No extensions."
        if name == "/model":
            if not arg:
                model = self.models[self.alias]
                return f"Current: {self.alias} ({model.id}, {model.provider}); available: {', '.join(self.models)}"
            if arg not in self.models:
                raise ValueError("Unknown model alias. See /model.")
            try:
                if self.session:
                    self.session.change_model(arg)
                else:
                    self.agent.set_model(self.select(arg))
            except CredentialError:
                raise ValueError("Missing credential for selected provider.") from None
            self.alias = arg
            chosen = self.models[arg]
            return f"Model: {arg} ({chosen.id}, {chosen.provider}) window={chosen.context_window or 'unknown'}"
        if name == "/permission":
            if arg:
                if arg not in ("read-only", "ask", "auto-approve"):
                    raise ValueError(
                        "Change mode only while idle: /permission read-only|ask|auto-approve"
                    )
                previous = self.suite.mode
                self.suite.mode = arg
                try:
                    active = self.suite.active()
                    if self.extensions and arg != "read-only":
                        active = self.extensions.combine(active)
                    self.agent.set_active_tools(active)
                except Exception:
                    self.suite.mode = previous
                    raise
            return self.suite.description()
        if name in ("/approve", "/deny"):
            broker = self.suite.broker if self.suite else None
            if not broker or not broker.resolve(arg, name == "/approve"):
                raise ValueError("Invalid or expired approval request.")
            return ""
        if name == "/status":
            status = self.agent.status
            model = self.models.get(self.alias)
            title = (
                f"{self.alias} ({model.id}, {model.provider})" if model else self.alias
            )
            phase = (
                "starting" if starting else ("running/finishing" if busy else "idle")
            )
            last = (
                f"{status.last_stop_reason} tokens(in/out)={usage(status.last_usage)}"
                if status.last_stop_reason
                else "-"
            )
            return f"{title} | {phase} | turn={status.turn_index} history={status.message_count} steering={status.steering_count} follow_up={status.follow_up_count} recovery={status.requires_recovery} last={last}"
        if name == "/recover":
            if arg not in ("", ACK):
                raise ValueError(f"Usage: /recover [{ACK}]")
            batch = self.agent.interrupted_batch
            if not batch:
                return "No interrupted tool batch."
            result = f"Not executed: {', '.join(batch.unstarted_call_ids) or '-'}\n"
            if batch.uncertain_call_id:
                result += f"Unknown execution: {batch.uncertain_call_id}. External work may still be running.\n"
                if arg != ACK:
                    return (
                        result
                        + f"Check external state first, then confirm with /recover {ACK}"
                    )
            self.agent.recover_interrupted_run(
                acknowledge_uncertain_execution=arg == ACK
            )
            return result + "History repaired. Tools were not retried."
        raise ValueError("Unknown command. Type /help.")
