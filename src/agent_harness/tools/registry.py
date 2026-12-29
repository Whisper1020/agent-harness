from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType

from agent_harness.core.tool_types import ToolDefinition

from .base import Tool
from .errors import ToolNotFoundError, ToolRegistrationError


@dataclass(frozen=True, slots=True)
class CatalogItem:
    name: str
    original_name: str
    description: str
    source: str
    server_name: str | None
    exposure: str
    available: bool
    revision: str
    parameter_names: str = ""
    parameter_descriptions: str = ""
    aliases: tuple[str, ...] = ()

    @classmethod
    def of(cls, name, tool, source):
        from .search import schema_terms

        definition = tool.definition
        return cls(
            name,
            tool.original_name or name,
            definition.description,
            source,
            tool.server_name,
            tool.exposure,
            tool.available is None or tool.available(),
            sha256(tool._declaration).hexdigest(),
            *schema_terms(definition.parameters),
            tool.search_aliases,
        )


class ActiveToolSet:
    def __init__(self, tools: Sequence[Tool], *, source_overrides=None):
        selected = {t.definition.name: t for t in tools}
        if len(selected) != len(tools):
            raise ToolRegistrationError("Duplicate active tool name.")
        self._tools = MappingProxyType(selected)
        self._sources = MappingProxyType(dict(source_overrides or {}))

    def derive(self, tools, *, source_overrides=None):
        """Carry source labels only for the same surviving bindings."""
        sources = {
            n: self._sources[n]
            for tool in tools
            if (n := tool.definition.name) in self._sources and self.get(n) is tool
        }
        sources.update(source_overrides or {})
        return ActiveToolSet(tools, source_overrides=sources)

    def metadata(self, name):
        tool = self.get(name)
        return CatalogItem.of(name, tool, self._sources.get(name, tool.source))

    def contains(self, name: str) -> bool:
        return name in self._tools

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError:
            raise ToolNotFoundError("Tool is not active.") from None

    def list_names(self) -> list[str]:
        return list(self._tools)

    def catalog(self):
        """Metadata projection. Membership means enabled, not permission to execute."""
        return tuple(self.metadata(n) for n in self._tools)

    def available_definitions(self) -> list[ToolDefinition]:
        """Project availability for the next request without mutating a batch."""
        return [
            tool.definition
            for tool in self._tools.values()
            if tool.available is None or tool.available()
        ]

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

    def select(self, names: Sequence[str], *, exposure=None) -> ActiveToolSet:
        modes = {} if exposure is None else exposure
        if not isinstance(modes, dict) or modes.keys() - set(names):
            raise ToolRegistrationError("Exposure override must name a selected tool.")
        return ActiveToolSet(
            [
                self.get(n).with_exposure(modes[n]) if n in modes else self.get(n)
                for n in names
            ]
        )
