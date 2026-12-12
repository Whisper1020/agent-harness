from collections.abc import Sequence
from types import MappingProxyType

from agent_harness.core.tool_types import ToolDefinition

from .base import Tool
from .errors import ToolNotFoundError, ToolRegistrationError


class ActiveToolSet:
    def __init__(self, tools: Sequence[Tool]):
        selected = {t.definition.name: t for t in tools}
        if len(selected) != len(tools):
            raise ToolRegistrationError("Duplicate active tool name.")
        self._tools = MappingProxyType(selected)

    def contains(self, name: str) -> bool:
        return name in self._tools

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError:
            raise ToolNotFoundError("Tool is not active.") from None

    def list_names(self) -> list[str]:
        return list(self._tools)

    def get_definitions(self) -> list[ToolDefinition]:
        return [t.definition for t in self._tools.values()]


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        name = tool.definition.name
        if name in self._tools:
            raise ToolRegistrationError("Duplicate registered tool name.")
        self._tools[name] = tool

    def unregister(self, name: str) -> None:
        self.get(name)
        del self._tools[name]

    def contains(self, name: str) -> bool:
        return name in self._tools

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError:
            raise ToolNotFoundError("Tool is not registered.") from None

    def list_names(self) -> list[str]:
        return list(self._tools)

    def list_tools(self) -> list[Tool]:
        return list(self._tools.values())

    def select(self, names: Sequence[str]) -> ActiveToolSet:
        return ActiveToolSet([self.get(name) for name in names])
