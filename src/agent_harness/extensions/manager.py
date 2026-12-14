from contextlib import ExitStack
from os.path import normpath
from pathlib import Path

from agent_harness.agent import Agent
from agent_harness.tools import ActiveToolSet, ToolRegistry

from .api import (
    EVENTS,
    ExtensionAPI,
    _Registration,
    check_sync,
    invoke,
)
from .loader import ExtensionError, discover, module_setup


def _listener(manager, event_type, handler):
    def receive(event):
        if manager._agent is not None and isinstance(event, event_type):
            return handler(event, manager._agent._hook_context())

    return receive


class ExtensionManager:
    """One application-owned group of extensions, bound once to one agent."""

    def __init__(self, *, reserved_tools=()):
        self._reserved = set(reserved_tools)
        self._entries = {}
        self._registry = ToolRegistry()
        self._commands = {}
        self._resources = ExitStack()
        self._agent = None
        self._enabled = ()
        self._closed = False

    def _open(self):
        if self._closed or self._agent is not None:
            raise ExtensionError("Extension registration is closed.")

    def load_factory(self, factory, *, name=None):
        check_sync(factory, 1)
        if not name and not hasattr(factory, "__qualname__"):
            raise ExtensionError("Provide a name for a callable factory object.")
        identity = name or f"{factory.__module__}.{factory.__qualname__}"
        self._load(identity, "sdk", factory=factory)

    def load_file(self, path):
        try:
            self._load(str(Path(path).expanduser().absolute()), "explicit")
        except (OSError, ValueError) as exc:
            raise ExtensionError(
                f"Invalid extension file: {path} ({type(exc).__name__})"
            ) from None

    def load_directory(self, root: Path, *, source: str):
        """Explicit authorization of exactly root/.agent-harness/extensions."""
        self._open()
        for item in discover(root, source=source):
            self._load(str(item.path), item.source)

    def _load(self, identity, source, *, factory=None):
        self._open()
        path = None
        if source != "sdk":
            path = Path(identity)
            resolved = path.resolve(strict=True)
            if Path(normpath(path)) != resolved:
                raise ExtensionError(f"Extension outside authorized path: {path}")
            identity = str(resolved)
            if any(
                Path(key) == resolved
                for key, entry in self._entries.items()
                if entry.source != "sdk"
            ):
                raise ExtensionError(f"Duplicate extension: {identity}")
        if identity in self._entries:
            raise ExtensionError(f"Duplicate extension: {identity}")
        with ExitStack() as resources:
            if path is not None:
                factory = resources.enter_context(module_setup(path))
            entry = _Registration(identity, source, resources)
            api = ExtensionAPI(entry)
            try:
                check_sync(factory, 1)
                invoke(factory, api)
            except ExtensionError:
                raise
            except Exception as exc:
                raise ExtensionError(
                    f"Setup failed: {identity} ({type(exc).__name__})"
                ) from None
            finally:
                api._pending = None

            registry = ToolRegistry()
            for item in [*self._registry.list_tools(), *entry.tools]:
                name = item.definition.name
                if name in self._reserved or registry.contains(name):
                    raise ExtensionError(f"Conflicting tool: {name}")
                if name == "search_tools":
                    raise ExtensionError("Conflicting tool: search_tools")
                registry.register(item)
            for command in entry.commands:
                if command in self._commands:
                    raise ExtensionError(f"Conflicting command: /{command}")
            entry.resources = resources.pop_all()
            self._resources.callback(entry.resources.close)
            self._entries[identity] = entry
            self._registry = registry
            self._commands.update(entry.commands)

    @property
    def tool_names(self):
        return tuple(self._registry.list_names())

    def combine(self, base: ActiveToolSet) -> ActiveToolSet:
        return self._combine(base, self._enabled)

    def _combine(self, base, enabled):
        for name in base.list_names():
            if self._registry.contains(name):
                raise ExtensionError(f"Conflicting tool: {name}")
        return base.derive(
            [
                *(base.get(n) for n in base.list_names()),
                *(self._registry.get(n) for n in enabled),
            ],
            source_overrides=dict.fromkeys(enabled, "extension"),
        )

    def bind(self, agent: Agent, *, enable=(), activate=True):
        self._open()
        agent._idle()
        enabled = tuple(enable)
        if len(set(enabled)) != len(enabled) or any(
            not self._registry.contains(n) for n in enabled
        ):
            raise ExtensionError("Unknown or duplicate extension tool in enable list.")
        with ExitStack() as subscriptions:
            selected = self._combine(agent._tools, enabled)
            for entry in self._entries.values():
                owner = (
                    entry.identity
                    if entry.source == "sdk"
                    else Path(entry.identity).name
                )
                for kind, handler in entry.hooks:
                    subscriptions.callback(agent._register_hook(kind, handler, owner))
                for name, handler in entry.listeners:
                    subscriptions.callback(
                        agent.subscribe(_listener(self, EVENTS[name], handler))
                    )
            if enabled and activate:
                agent.set_active_tools(selected)
            self._resources.callback(subscriptions.pop_all().close)
            self._enabled = enabled
            self._agent = agent

    @property
    def commands(self):
        return (
            {name: pair[1] for name, pair in self._commands.items()}
            if self._agent
            else {}
        )

    def execute(self, name, argument=""):
        agent = self._agent
        if agent is None or name not in self._commands:
            raise ExtensionError(f"Unavailable command: /{name}")
        if agent.is_running or agent.requires_recovery:
            raise ExtensionError(
                "Extension commands require an idle agent without pending recovery."
            )
        handler, _ = self._commands[name]
        try:
            result = invoke(handler, argument, agent._hook_context())
            if not isinstance(result, str):
                raise TypeError
            return result
        except Exception as exc:
            raise ExtensionError(
                f"Command /{name} failed ({type(exc).__name__})."
            ) from None

    def describe(self):
        rows = []
        for item in self._entries.values():
            tools = [t.definition.name for t in item.tools]
            active = self._agent._tools if self._agent else None
            enabled = [
                n
                for n in tools
                if active
                and active.contains(n)
                and active.get(n) is self._registry.get(n)
            ]
            rows.append(
                f"{item.identity} ({item.source}, {'bound' if active else 'loaded'}) "
                f"tools={tools} enabled={enabled} commands={list(item.commands)} events={[n for n, _ in item.listeners]} hooks={[kind.value for kind, _ in item.hooks]}"
            )
        return "\n".join(rows) or "No extensions."

    def dispose(self):
        if self._closed:
            return
        agent = self._agent
        if agent is not None:
            agent._idle()
            current = agent._tools
            retained = [
                current.get(n)
                for n in current.list_names()
                if n not in self._enabled or current.get(n) is not self._registry.get(n)
            ]
            if len(retained) != len(current.list_names()):
                agent.set_active_tools(current.derive(retained))
        self._closed = True
        self._agent = None
        self._enabled = ()
        self._entries.clear()
        self._commands.clear()
        self._registry = ToolRegistry()
        self._resources.close()
