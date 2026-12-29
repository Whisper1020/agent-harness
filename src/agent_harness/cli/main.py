import argparse
import asyncio
import os
import sys
from pathlib import Path

from pydantic import ValidationError

from agent_harness.agent import Agent, AgentConfig
from agent_harness.config import load_config
from agent_harness.extensions import ExtensionError, ExtensionManager
from agent_harness.llm.auth import resolve_api_key
from agent_harness.llm.client import ModelClient
from agent_harness.llm.errors import CredentialError, ModelCompatibilityError
from agent_harness.llm.types import RequestOptions
from agent_harness.mcp import MCPError, MCPManager
from agent_harness.session import AgentSession, SessionError, SessionManager
from agent_harness.skills import SkillError, SkillRegistry
from agent_harness.tools import ToolContext, ToolExecutor, ToolRegistry, tool
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from agent_harness.tools.builtins.shell import SHELL

from .app import Controller
from .renderer import Renderer, safe
from .terminal import chat


@tool
def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="agent-harness",
        description="Run a task or start an interactive conversation (default).",
    )
    commands = parser.add_subparsers(dest="mode", required=True)
    for name in ("run", "chat"):
        sub = commands.add_parser(
            name,
            allow_abbrev=False,
            help="Run one task" if name == "run" else "Start interactive chat",
        )
        sub.add_argument(
            "--config",
            type=Path,
            help="Trusted configuration file (default: ~/.agent-harness/config.toml)",
        )
        sub.add_argument(
            "--model",
            default=os.environ.get("HARNESS_MODEL"),
            help="Configured model alias",
        )
        sub.add_argument(
            "--skill",
            type=Path,
            action="append",
            default=[],
            help="Trust a skill directory or SKILL.md",
        )
        sub.add_argument(
            "--skill-dir",
            type=Path,
            action="append",
            default=[],
            help="Trust a directory of skills",
        )
        sub.add_argument(
            "--trust-project-skills",
            action="store_true",
            help="Enable this workspace's .agent-harness/skills",
        )
        sub.add_argument(
            "--extension",
            type=Path,
            action="append",
            default=[],
            help="Trust and load a Python file (repeatable)",
        )
        sub.add_argument(
            "--trust-project-extensions",
            action="store_true",
            help="Execute Python extensions in this workspace's .agent-harness/extensions",
        )
        sub.add_argument(
            "--enable-extension-tool", action="append", default=[], metavar="NAME"
        )
        sub.add_argument("--max-turns", type=int)
        sub.add_argument(
            "--timeout", type=float, help="Model request timeout in seconds"
        )
        sub.add_argument("--max-retries", type=int)
        sub.add_argument("--max-tokens", type=int)
        sub.add_argument("--temperature", type=float)
        sessions = sub.add_mutually_exclusive_group()
        sessions.add_argument("--no-session", action="store_true")
        sessions.add_argument(
            "--continue", dest="continue_session", action="store_true"
        )
        sessions.add_argument("--resume", action="store_true")
        sessions.add_argument("--session", metavar="ID")
        group = sub.add_mutually_exclusive_group()
        group.add_argument("--no-tools", action="store_true")
        sub.add_argument(
            "--permission-mode", choices=["read-only", "ask", "auto-approve"]
        )
        group.add_argument(
            "--demo-tools", action="store_true", help="Enable the multiply demo"
        )
        if name == "chat":
            sub.add_argument(
                "--tui", action="store_true", help="Use the optional Textual interface"
            )
        if name == "run":
            sub.add_argument(
                "--stream", action="store_true", help="Write draft text immediately"
            )
            sub.add_argument("prompt")
    if not argv or (argv[0].startswith("-") and argv[0] not in {"--help", "-h"}):
        argv = ["chat", *argv]
    args = parser.parse_args(argv)
    if (args.max_turns is not None and args.max_turns < 1) or (
        args.mode == "run" and not args.prompt.strip()
    ):
        parser.error("Expected a positive turn limit and nonempty input.")
    return args


async def run_once(agent, prompt, *, stream=False):
    def output(text):
        print(text, end="", flush=True)

    renderer = Renderer(
        lambda text: print(text, file=sys.stderr, flush=True),
        stream=output if stream else None,
    )
    unsubscribe = agent.subscribe(renderer.handle_event)
    try:
        result = await agent.run(prompt)
        if result.completed:
            if not stream:
                print(safe(result.final_text or ""))
            return 0
        return 130 if result.stop_reason == "cancelled" else 1
    except asyncio.CancelledError:
        return 130
    except SessionError as exc:
        print(safe(str(exc)), file=sys.stderr)
        return 1
    except Exception:
        print("Run failed.", file=sys.stderr)
        return 1
    finally:
        unsubscribe()


async def launch(args):
    if getattr(args, "tui", False):
        try:
            import textual  # noqa: F401
        except ImportError:
            print(
                'Textual unavailable. Install with python -m pip install "agent-harness[tui]" or python -m pip install -e ".[tui]" from source.',
                file=sys.stderr,
            )
            return 2
    path = args.config
    if path is None:
        configured = os.environ.get("HARNESS_CONFIG")
        path = (
            Path(configured).expanduser()
            if configured
            else Path.home() / ".agent-harness" / "config.toml"
        )
        if not path.is_absolute():
            print(
                "Use an absolute path for HARNESS_CONFIG, or pass --config explicitly.",
                file=sys.stderr,
            )
            return 2
    path = path.expanduser().absolute()
    try:
        config = load_config(path)
    except (ValueError, OSError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else str(exc)
        print(
            safe(
                f"{path}: {reason}. Create or correct this file using [defaults], [providers.NAME] and [models.ALIAS], or pass --config PATH."
            ),
            file=sys.stderr,
        )
        return 2
    env_file = path.with_name(".env")
    suite = None
    if not (args.demo_tools or args.no_tools):
        suite = Builtins(
            Path.cwd(),
            protected=(path, env_file),
            mode=args.permission_mode or config.permission_mode,
            broker=ApprovalBroker() if args.mode == "chat" else None,
            excluded_env=[p.api_key_env for p in config.providers.values()],
        )

    credentials = set()
    if suite:
        for server in config.mcp_servers.values():
            if server.enabled:
                credentials.update(server.secrets())
                if server.bearer_token_env_var:
                    suite.excluded_env.add(server.bearer_token_env_var.upper())
        suite.secrets.update(credentials)

    def select(alias):
        model = config.select_model(alias)
        key = resolve_api_key(config.providers[model.provider], env_file)
        credentials.add(key)
        if suite:
            suite.secrets.add(key)
        return model

    home = Path.home() / ".agent-harness"
    manager = None
    try:
        sid = args.session
        if args.continue_session or args.resume:
            ids = SessionManager.list_ids(home, Path.cwd())
            if args.resume:
                print(
                    "Workspace sessions (use --session ID):",
                    *[safe(row) for row in SessionManager.catalog(home, Path.cwd())],
                    sep="\n",
                )
                if not ids or not sys.stdin.isatty():
                    return 0
                sid = input("Session ID (Enter to exit): ").strip()
                if not sid:
                    return 0
            if not ids:
                raise SessionError("No sessions for this workspace.")
            if args.continue_session:
                sid = ids[0]
        if sid:
            try:
                manager = SessionManager(
                    home, Path.cwd(), session_id=sid, secrets=credentials
                )
            except (SessionError, OSError) as exc:
                if args.continue_session:
                    raise SessionError(
                        f"Cannot continue latest session {sid}: {exc} "
                        "Use --resume to list sessions or --session ID to choose one."
                    ) from exc
                raise
        return await launch_selected(
            args, config, path, env_file, suite, select, home, manager, credentials
        )
    except (SkillError, ExtensionError, ModelCompatibilityError, MCPError) as exc:
        print(safe(suite.redact(str(exc)) if suite else str(exc)), file=sys.stderr)
        return 2
    except (SessionError, OSError) as exc:
        print(safe(str(exc)), file=sys.stderr)
        return 1
    finally:
        if manager:
            manager.close()


def project_prompt(cwd, *, protected=(), credentials=()):
    import stat

    path = cwd / "AGENTS.md"
    sections = [
        "Help with the user's project. Read files before editing. Respect the configured permission mode.",
        f"Working directory: {cwd}",
    ]
    if path in protected or path.is_relative_to(Path.home() / ".agent-harness"):
        return "\n".join(sections)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "\n".join(sections)
    if (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and not getattr(info, "st_file_attributes", 0)
        & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise OSError("Project instructions changed during startup.")
            raw = stream.read(16384)
        reference = raw.decode("utf-8-sig", errors="replace")
        for key in credentials:
            if key:
                reference = reference.replace(key, "[REDACTED]")
        sections.append(
            f"Project reference ({path}, UTF-8, first 16 KiB):\n" + reference
        )
    return "\n".join(sections)


async def launch_selected(
    args, config, path, env_file, suite, select, home, manager, credentials
):
    alias = args.model if args.model is not None else config.default_model
    if manager and not args.model:
        historical = manager.model_at(manager.head)
        if historical:
            alias = historical.alias
    try:
        model = select(alias)
    except CredentialError as exc:
        print(
            safe(f"{exc}. Use the process environment or {env_file}."), file=sys.stderr
        )
        return 2
    except (OSError, UnicodeError):
        print(
            safe(f"Cannot read {env_file}. Check permissions and UTF-8 encoding."),
            file=sys.stderr,
        )
        return 2
    except ValueError as exc:
        print(
            safe(
                f"{path}: {exc}. Set [defaults].model or use --model. Available: {', '.join(config.models)}."
            ),
            file=sys.stderr,
        )
        return 2
    overrides = {
        key: getattr(args, key)
        for key in ("timeout", "max_retries", "temperature", "max_tokens")
        if getattr(args, key) is not None
    }
    try:
        options = RequestOptions.model_validate(
            config.request_options.model_dump() | overrides
        )
    except ValidationError as exc:
        issue = exc.errors(include_input=False)[0]
        print(
            f"Invalid --{issue['loc'][0].replace('_', '-')}: {issue['msg']}",
            file=sys.stderr,
        )
        return 2
    registry = ToolRegistry()
    if args.demo_tools:
        registry.register(multiply)
    memory = None
    if config.memory.enabled and not args.no_session and not args.demo_tools:
        from agent_harness.memory import MemoryManager

        # Use a trusted default even on resume. The historical model alias is
        # only a foreground selection, never authority to route auxiliary data.
        settings = config.memory
        if settings.extraction.enabled:
            target = settings.extraction.model or args.model or config.default_model
            options_update = {"model": target, "enabled": bool(target)}
            if (args.permission_mode or config.permission_mode) == "read-only":
                options_update["auto_add"] = False
            settings = settings.model_copy(
                update={
                    "extraction": settings.extraction.model_copy(update=options_update)
                }
            )
        memory = MemoryManager(
            workspace=Path.cwd(),
            config=settings,
            actor="user",
            extraction_allowed=lambda: load_config(path) == config,
        )
    agent = Agent(
        AgentConfig(
            model=model,
            max_turns=args.max_turns
            if args.max_turns is not None
            else config.max_turns,
            request_options=options.model_copy(update={"tool_choice": None})
            if getattr(options.tool_choice, "name", None)
            else options,
            context=config.context,
            tool_exposure=config.tool_exposure,
            application_prompt=project_prompt(
                Path.cwd(), protected=(path, env_file), credentials=credentials
            ),
        ),
        ModelClient(config, env_file=env_file),
        ToolExecutor(suite),
        suite.active() if suite else registry.select(registry.list_names()),
        ToolContext(Path.cwd()),
        **(
            {
                "subagents": config.subagents,
                "readonly_tools": (suite.registry.get("read"),),
            }
            if suite and config.subagents.enabled
            else {}
        ),
        credentials=credentials,
        **(
            {"memory_manager": memory, "memory_tools": suite is not None}
            if memory
            else {}
        ),
    )
    delegation_tools = (
        agent._delegation_tools if suite and config.subagents.enabled else ()
    )
    memory_tools = agent._memory_tools if memory else {}
    if suite:
        for item in memory_tools.values():
            suite.registry.register(item)
        if memory_tools:
            agent.set_active_tools(suite.active())
        skills = SkillRegistry(credentials=credentials)
        settings = config.skills
        if settings.global_directory:
            skills.discover(home / "skills", source="global", optional=True)
        for directory in settings.directories:
            skills.discover(path.parent / Path(directory).expanduser(), source="config")
        for file in settings.files:
            skills.register(path.parent / Path(file).expanduser(), source="config")
        for directory in args.skill_dir:
            skills.discover(directory, source="explicit")
        for file in args.skill:
            skills.register(file, source="explicit")
        if args.trust_project_skills:
            skills.discover(
                Path.cwd() / ".agent-harness" / "skills",
                source="project",
                optional=True,
            )
        available = skills.select()
        if available:
            agent.set_skills(
                available, catalog_token_budget=settings.catalog_token_budget
            )
            suite.registry.register(agent._skills.loader)
    elif args.skill or args.skill_dir or args.trust_project_skills:
        raise SkillError("Skills unavailable with --no-tools or --demo-tools.")
    extensions = ExtensionManager(
        reserved_tools={
            "read",
            "write",
            "edit",
            SHELL,
            "multiply",
            "load_skill",
            *memory_tools,
            *delegation_tools,
        }
    )
    try:
        cwd = Path.cwd()
        settings = config.extensions
        if settings.global_directory:
            extensions.load_directory(home.parent, source="global")
        for file in settings.files:
            extensions.load_file(path.parent / Path(file).expanduser())
        for file in args.extension:
            extensions.load_file(cwd / file.expanduser())
        if args.trust_project_extensions:
            extensions.load_directory(cwd, source="project")
        if Path.cwd() != cwd:
            raise ExtensionError(
                "Extension changed the working directory during setup."
            )
        enabled = [*settings.enable_tools, *args.enable_extension_tool]
        if not suite:
            if args.enable_extension_tool:
                raise ExtensionError(
                    "Cannot enable extension tools with --no-tools or --demo-tools."
                )
            enabled = []
        if (
            settings.global_directory
            or settings.files
            or args.extension
            or args.trust_project_extensions
            or enabled
        ):
            extensions.bind(
                agent,
                enable=enabled,
                activate=bool(suite and suite.mode != "read-only"),
            )
            if suite:
                suite.extension_tools = frozenset(enabled)
        if suite and config.mcp_servers:
            suite.mcp = MCPManager(
                config.mcp_servers,
                base_dir=path.parent,
                reserved=(
                    *suite.registry.list_names(),
                    *extensions.tool_names,
                    *delegation_tools,
                ),
                credentials=credentials,
            )
            await suite.mcp.start()
            suite.mcp.bind(agent, suite)
            for name, info in suite.mcp.status().items():
                if info["error"]:
                    print(safe(f"MCP {name}: {info['error']}"), file=sys.stderr)
            active = suite.active()
            if suite.mode != "read-only":
                active = extensions.combine(active)
            agent.set_active_tools(active)
        if getattr(options.tool_choice, "name", None):
            agent.set_config(
                agent._config.model_copy(update={"request_options": options})
            )
        return await serve(
            args,
            agent,
            extensions,
            home,
            manager,
            credentials,
            select,
            alias,
            suite,
            config,
            protected=(path, env_file),
        )
    finally:
        try:
            if suite and suite.mcp:
                await suite.mcp.close()
        finally:
            extensions.dispose()
            if memory:
                memory.close()


async def serve(
    args,
    agent,
    extensions,
    home,
    manager,
    credentials,
    select,
    alias,
    suite,
    config,
    *,
    protected,
):
    session = None
    if not args.no_session:
        manager = manager or SessionManager(
            home, Path.cwd(), secrets=credentials, deferred=True
        )
        try:
            session = AgentSession(agent, manager, select, alias, override=args.model)
        except BaseException:
            manager.close()
            raise
    try:
        if args.mode == "run":
            if suite:
                print(safe(suite.description()), file=sys.stderr)
            result = await run_once(agent, args.prompt, stream=args.stream)
            if result == 0 and session and session.scheduler:
                # Give normal threshold / startup work a bounded opportunity.
                # Never force an underfilled batch, or wait after cancellation.
                await session.scheduler.drain_on_exit()
            return result
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            print(
                "Interactive chat needs a terminal. Use agent-harness run for scripts.",
                file=sys.stderr,
            )
            return 2
        if getattr(args, "tui", False):
            from agent_harness.tui.adapter import AgentUIAdapter
            from agent_harness.tui.app import HarnessApp

            adapter = AgentUIAdapter(
                agent,
                config.select_model(alias).id,
                suite=suite,
                session=session,
                credentials=credentials,
                alias=alias,
                models=config.models,
                select=select,
                extensions=extensions,
                protected=protected,
            )
            try:
                app = HarnessApp(adapter)
                await app.run_async()
                return app.return_code or 0
            finally:
                await adapter.close()
        renderer = Renderer(lambda text: print(text, flush=True), interactive=True)
        if args.session or args.continue_session:
            renderer.line(session.command("/session", ""))
            renderer.line(
                "Session restored. Read workspace files again before making changes."
            )
        return await chat(
            Controller(
                agent,
                renderer,
                alias,
                config.models,
                select,
                suite=suite,
                extensions=extensions,
                session=session,
            )
        )
    finally:
        if session:
            await session.aclose()


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return asyncio.run(launch(args))
    except KeyboardInterrupt:
        return 130
    except (EOFError, OSError):
        print("Terminal unavailable.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
