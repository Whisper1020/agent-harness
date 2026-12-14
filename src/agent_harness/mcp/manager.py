"""Application-owned MCP clients and their immutable tool bindings."""

import asyncio
from pathlib import Path

from agent_harness.tools import ActiveToolSet, ToolRegistry

from .access import Access, resource_tool
from .capabilities import KINDS, capability, load, permitted
from .catalog import discover
from .config import MCPError, configs_adapter
from .connection import Connection


class MCPManager(Access):
    def __init__(
        self, configs, *, base_dir, reserved=(), credentials=None, policy=None
    ):
        base = Path(base_dir).expanduser().resolve(strict=True)
        self._reserved = set(reserved)
        self._registry = ToolRegistry()
        self.policy = policy
        self.revision = 0
        self._generic = []
        self._installed = None
        self._scope = None
        self._overrides = {}
        self._agent = self._install = self._busy = self._pending = None
        self._ready = False
        self._started = False
        self._closing = None
        secrets = credentials if credentials is not None else set()
        self._servers = {}
        for name, cfg in configs_adapter.validate_python(configs).items():
            if cfg.enabled:
                secrets.update(cfg.secrets())
            self._servers[name] = Connection(name, cfg, base, secrets)

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def start(self):
        if self._started or self._closing:
            raise MCPError("Create a new MCPManager to restart.")
        self._started = True
        try:
            for server in self._servers.values():
                if self._closing:
                    raise MCPError("MCP manager closed during startup.")
                if not server.config.enabled:
                    continue
                await server.start()
                for entry in server.entries:
                    if entry.name in self._reserved:
                        raise MCPError(f"Conflicting tool: {entry.name}")
                if not server.available():
                    if server.config.required:
                        raise MCPError(f"MCP {server.name}: {server.error}")
                    continue
            if self._closing:
                raise MCPError("MCP manager closed during startup.")
            for server in self._servers.values():
                if server.config.required and not server.available():
                    raise MCPError(f"MCP {server.name}: disconnected during startup.")
            self._publish()
            self._ready = True
        except BaseException:
            await self.close()
            raise

    def bind(self, agent, policy):
        """Bind the single application owner before using runtime management."""
        if self._agent is not None and self._agent is not agent:
            raise MCPError("MCP manager already bound.")
        self._agent = agent
        self.policy = policy

    def _server(self, name):
        s = self._servers.get(name)
        if not s or not s.config.enabled:
            raise MCPError("Unknown or disabled MCP server.")
        return s

    def _capture_selection(self, active):
        """Separate local tools from SDK views of our current bindings.

        A full selection follows manager toggles. An explicit subset limits
        subsequent publication even when the server disappears temporarily.
        Never reuse an old handler when applying a per-tool exposure override.
        """
        local = []
        owned = {}
        for name in active.list_names():
            tool = active.get(name)
            if not self._registry.contains(name):
                local.append(tool)
                continue
            origin = self._registry.get(name)
            if tool.handler is not origin.handler:
                raise MCPError("Conflicting local and MCP tool names.")
            owned[name] = tool

        if active is not self._installed and not (
            self.policy and self.policy.mode == "read-only"
        ):
            # Stale bindings can be missing from get_tools() at the first
            # refresh. Include the previous selection when detecting omissions.
            offered = {
                e.name
                for server in self._servers.values()
                for e in server.entries
                if e.original in server.selected and self._registry.contains(e.name)
            }
            offered.update(t.definition.name for t in self._generic)
            if offered - owned.keys() or self._scope is not None:
                # Preserve constraints for tools temporarily absent from the catalog.
                self._scope = (self._scope or set()).difference(offered) | owned.keys()
            for name, tool in owned.items():
                if tool.exposure != self._registry.get(name).exposure:
                    self._overrides[name] = tool.exposure
                else:
                    self._overrides.pop(name, None)
            self._installed = active
        return active.derive(local)

    def _project(self):
        tools = []
        for tool in self.get_tools():
            name = tool.definition.name
            if self._scope is not None and name not in self._scope:
                continue
            if name in self._overrides:
                tool = tool.with_exposure(self._overrides[name])
            tools.append(tool)
        return tools

    def _publish(self):
        registry = ToolRegistry()

        def register(tool):
            name = tool.definition.name
            if name in self._reserved or registry.contains(name):
                raise MCPError(f"Conflicting tool: {name}")
            registry.register(tool)

        resources = {}
        for name, s in self._servers.items():
            if s.available():
                for e in s.entries:
                    register(e.tool)
                if permitted(s, "resources"):
                    resources[name] = s
        generic = []
        if resources:
            for kind in ("resources", "templates", "read"):
                tool = resource_tool(self, resources, kind)
                register(tool)
                generic.append(tool)
        previous = self._registry, self._generic
        self._registry, self._generic = registry, generic
        try:
            if self._install:
                view = self.combine(self._local)
                self._install(view)
                self._installed = view
        except BaseException:
            self._registry, self._generic = previous
            raise
        self.revision += 1

    async def _exclusive(self, name, operation, revision=None):
        s = self._server(name)
        if (
            not self._ready
            or self._busy
            or self._closing
            or any(x._calls for x in self._servers.values())
        ):
            raise MCPError("MCP manager busy or unavailable.")
        if revision is not None and revision != (self.revision, s.serial):
            raise MCPError("Expired MCP selection. Reopen the menu.")

        async def run(active=None, install=None):
            if self._closing:
                raise MCPError("MCP manager closing.")
            self._pending = asyncio.current_task()
            if install:
                self._local = self._capture_selection(active)
                self._install = install
            try:
                return await operation(s)
            except TimeoutError:
                raise MCPError("MCP request timeout. No automatic retry.") from None
            finally:
                self._local = self._install = None

        self._busy = asyncio.current_task()
        s.blocked = True
        try:
            if self._agent:
                return await self._agent.maintain_tools(run)
            return await asyncio.create_task(run())
        finally:
            self._pending = None
            self._busy = None
            s.blocked = False

    def get_tools(self):
        if self._closing or (self.policy and self.policy.mode == "read-only"):
            return []
        return [
            e.tool
            for s in self._servers.values()
            for e in s.entries
            if s.current(e.tool) and self._registry.contains(e.name)
        ] + [t for t in self._generic if t.available()]

    @staticmethod
    def _retain(s, new):
        old = {e.original: e for e in s.entries}
        return {
            e.original
            for e in new
            if e.enabled
            and e.original in s.selected
            and (prior := old.get(e.original))
            and prior.tool.definition == e.tool.definition
            and prior.output_schema == e.output_schema
            and prior.annotations == e.annotations
        }

    async def set_tool(self, name, original, enabled, *, revision=None):
        async def change(s):
            if (
                not s.available()
                or "tools" in s.stale
                or (self.policy and self.policy.mode == "read-only")
            ):
                raise MCPError("Tool switching unavailable.")
            if not any(e.original == original and e.enabled for e in s.entries):
                raise MCPError("Unknown or prohibited MCP tool.")
            old = s.selected
            s.selected = old | {original} if enabled else old - {original}
            try:
                self._publish()
            except BaseException:
                s.selected = old
                raise

        await self._exclusive(name, change, revision)

    async def refresh(self, name, *, notify=None, revision=None):
        async def update(s):
            if not s.available():
                raise MCPError("MCP server unavailable.")
            kinds = tuple(s.catalogs)
            if kinds:
                await self._authorize(s, "refresh", {"catalogs": kinds}, notify)
            version = s.serial
            try:
                async with s.request():
                    entries = await discover(s, s.client)
                    catalogs = {kind: await load(s, kind) for kind in kinds}
                if version != s.serial or not s.available():
                    raise MCPError("Catalog changed during refresh.")
                old = s.entries, s.selected, s.catalogs, s.stale, s.failed
                selected = self._retain(s, entries)
                s.entries, s.selected, s.catalogs = entries, selected, catalogs
                s.stale = s.stale.difference({"tools", *kinds})
                s.failed = s.failed.difference({"tools", *kinds})
                try:
                    self._publish()
                except BaseException:
                    s.entries, s.selected, s.catalogs, s.stale, s.failed = old
                    raise
                s.error = None
            except BaseException:
                s.stale.update({"tools", *kinds})
                s.failed.add("tools")
                s.error = s.error or "Refresh failed. Catalog paused."
                self.revision += 1
                raise

        await self._exclusive(name, update, revision)

    async def _replace(self, name, action, revision):
        async def change(s):
            if s.config.required and action == "disconnect":
                raise MCPError("Cannot disconnect a required server.")
            if action == "connect" and s.available():
                raise MCPError("Already connected.")
            if action == "disconnect" and not s.available() and not s.owner:
                raise MCPError("Already disconnected.")
            # Release old owner before starting a replacement. Even cancellation
            # must leave its tools unavailable and drain the SDK context.
            closing = asyncio.create_task(s.close())
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                await asyncio.gather(closing, return_exceptions=True)
                raise
            except Exception:
                s.close_error = "MCP shutdown failed."
            finally:
                self._publish()
            if s.close_error:
                s.error = s.close_error
                s.close_error = None
                raise MCPError(s.error)
            if action == "disconnect":
                return
            s.secrets.update(s.config.secrets())
            new = Connection(name, s.config, s.base, s.secrets)
            try:
                await new.start()
                if self._closing or not new.available():
                    s.error = new.error or "MCP connection failed."
                    raise MCPError(s.error)
                if s.protocol:
                    new.selected = (
                        self._retain(s, new.entries)
                        if s.identity == new.identity and s.identity
                        else set()
                    )
                self._servers[name] = new
                self._publish()
            except BaseException:
                self._servers[name] = s
                await new.close()
                raise

        await self._exclusive(name, change, revision)

    async def connect(self, name, *, revision=None):
        await self._replace(name, "connect", revision)

    async def disconnect(self, name, *, revision=None):
        await self._replace(name, "disconnect", revision)

    async def reconnect(self, name, *, revision=None):
        await self._replace(name, "reconnect", revision)

    def combine(self, base: ActiveToolSet):
        if set(base.list_names()).intersection(self._registry.list_names()):
            raise MCPError("Conflicting local and MCP tool names.")
        return base.derive(
            [*(base.get(n) for n in base.list_names()), *self._project()]
        )

    def stale_servers(self):
        """Lightweight UI signal, without materializing full status snapshots."""
        return {
            s.name
            for s in self._servers.values()
            if s.available()
            and any(
                kind == "tools" or (kind in s.catalogs and permitted(s, kind))
                for kind in s.stale
            )
        }

    def status(self, *, active=True):
        enabled = {t.definition.name for t in self.get_tools()} if active else set()
        return {
            name: dict(
                transport=s.config.transport,
                revision=(self.revision, s.serial),
                configured=s.config.enabled,
                required=s.config.required,
                watch=s.watch,
                catalogs={
                    k: dict(
                        declared=capability(k) in s.capabilities,
                        allowed=s.config.enabled
                        and getattr(s.config, capability(k) + "_enabled", True),
                        state="unavailable"
                        if not s.available() or capability(k) not in s.capabilities
                        else "disabled"
                        if k != "tools" and not permitted(s, k)
                        else "stale"
                        if k in s.stale
                        else "failed"
                        if k in s.failed
                        else "loaded"
                        if k == "tools" or k in s.catalogs
                        else "unloaded",
                        count=len(s.entries)
                        if k == "tools"
                        else len(s.catalogs.get(k, {})),
                        failed=k in s.failed,
                    )
                    for k in ("tools", *KINDS)
                },
                state=s.state.value,
                protocol=s.protocol,
                identity=s.identity,
                capabilities=s.capabilities,
                error=s.error,
                tools=[
                    dict(
                        original=e.original,
                        eligible=e.enabled,
                        selected=e.original in s.selected,
                        name=e.name,
                        enabled=e.name in enabled,
                        description=e.tool.definition.description,
                    )
                    for e in s.entries
                ],
            )
            for name, s in self._servers.items()
        }

    def describe(self, server="", *, active=True):
        states = self.status(active=active)
        if server and server not in states:
            raise ValueError("Unknown MCP server. See /mcp.")
        if not states:
            return "No MCP servers."
        rows = ["MCP Servers"]
        for name, s in states.items():
            if server and name != server:
                continue
            tools = s["tools"]
            count = sum(t["enabled"] for t in tools)
            rows.append(
                f"{name}  {s['transport']}  {s['state']}  {s['protocol'] or '-'}  {count}/{len(tools)} tools  {s['error'] or ''}".rstrip()
            )
            rows.append(
                "  "
                + " · ".join(
                    f"{k} {v['state']} ({v['count']})" for k, v in s["catalogs"].items()
                )
                + " · watch "
                + s["watch"]
            )
            if name in self.stale_servers():
                rows.append(f"  Catalog stale. Use /mcp refresh {name}")
            if server:
                for t in tools:
                    description = " ".join(t["description"].split())[:160]
                    if not t["eligible"]:
                        description = "[config blocked] " + description
                    elif t["selected"] and not t["enabled"]:
                        description = "[paused] " + description
                    rows.append(
                        f"  {'on' if t['enabled'] else 'off'}  {t['original']} → {t['name']}  {description}"
                    )
        return "\n".join(rows)

    async def _shutdown(self):
        if self._pending and not self._pending.done():
            self._pending.cancel()
            await asyncio.gather(self._pending, return_exceptions=True)
        self._registry = ToolRegistry()
        self._installed = None
        await asyncio.gather(*(s.close() for s in self._servers.values()))

    async def close(self):
        if not self._closing:
            self._closing = asyncio.create_task(self._shutdown())
        try:
            await asyncio.shield(self._closing)
        except asyncio.CancelledError:
            await asyncio.shield(self._closing)
            raise
