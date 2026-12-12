import inspect
import re
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import get_args

from agent_harness.agent.progress import AgentEvent, check_callback
from agent_harness.hooks import validate_hook
from agent_harness.tools import Tool

from .loader import ExtensionError

EVENTS = {
    re.sub(r"(?<!^)(?=[A-Z])", "_", cls.__name__).lower(): cls
    for cls in get_args(AgentEvent)
}
RESERVED = frozenset(
    "help model status follow cancel reset recover context compact exit session resume new tree fork name approve deny permission extensions skills".split()
)


@dataclass
class _Registration:
    identity: str
    source: str
    resources: ExitStack
    tools: list[Tool] = field(default_factory=list)
    hooks: list[tuple[str, Callable]] = field(default_factory=list)
    listeners: list[tuple[str, Callable]] = field(default_factory=list)
    commands: dict[str, tuple[Callable, str]] = field(default_factory=dict)


def check_sync(handler, count):
    try:
        check_callback(handler)
        inspect.signature(handler).bind(*([None] * count))
    except (TypeError, ValueError):
        raise ExtensionError(
            f"Expected synchronous callback accepting {count} arguments."
        ) from None


def invoke(handler, *args):
    result = handler(*args)
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        raise ExtensionError("Unexpected awaitable from synchronous extension.")
    return result


def _cleanup(handler):
    try:
        invoke(handler)
    except Exception as exc:
        raise ExtensionError(
            f"Extension cleanup failed ({type(exc).__name__})."
        ) from None


class ExtensionAPI:
    def __init__(self, registration):
        self._pending = registration

    def _registration(self):
        if self._pending is None:
            raise ExtensionError("Registration has ended.")
        return self._pending

    def register_tool(self, tool: Tool):
        if not isinstance(tool, Tool):
            raise ExtensionError("Expected a Tool.")
        self._registration().tools.append(tool)

    def register_hook(self, name: str, handler: Callable):
        entry = self._registration()
        try:
            kind = validate_hook(name, handler)
        except ValueError as exc:
            raise ExtensionError(str(exc)) from None
        entry.hooks.append((kind, handler))

    def on_event(self, name: str, handler: Callable):
        if name not in EVENTS:
            raise ExtensionError(f"Unknown event: {name}")
        check_sync(handler, 2)
        self._registration().listeners.append((name, handler))

    def register_command(self, name: str, handler: Callable, description: str = ""):
        commands = self._registration().commands
        if (
            not re.fullmatch(r"[a-z][a-z0-9_-]*", name)
            or name in RESERVED
            or name in commands
        ):
            raise ExtensionError(f"Invalid or conflicting command: /{name}")
        if not isinstance(description, str):
            raise ExtensionError("Expected a command description.")
        check_sync(handler, 2)
        commands[name] = handler, description

    def on_dispose(self, handler: Callable):
        check_sync(handler, 0)
        self._registration().resources.callback(_cleanup, handler)
