"""User requests go through Builtins. Model access is only via external tools."""

import json
from dataclasses import replace

from agent_harness.core.messages import TextBlock
from agent_harness.tools import Tool, ToolResult
from agent_harness.tools.errors import ToolTimeoutError, ToolUncertainError

from . import capabilities as cap
from .config import MCPError, UncertainRequest


def require(s, kind):
    if not s.available() or not cap.permitted(s, kind):
        raise MCPError("MCP capability disabled or unavailable.")


def lookup(s, kind, key):
    require(s, kind)
    if kind in s.stale or key not in s.catalogs.get(kind, {}):
        raise MCPError("Not in current catalog. List this server's capability first.")
    return s.catalogs[kind][key]


def check_uri(s, uri):
    require(s, "resources")
    cap.validate_uri(uri)
    cap.check_private(s, uri)
    if "resources" not in s.stale and uri in s.catalogs.get("resources", {}):
        size = s.catalogs["resources"][uri].size
        if size is not None and size > cap.MAX_RESPONSE_BYTES:
            raise MCPError("Resource exceeds the declared size limit.")
        return
    if "templates" not in s.stale and any(
        cap.matches(k, uri) for k in s.catalogs.get("templates", {})
    ):
        return
    raise MCPError(
        "URI not in this server's current resources or templates. List first."
    )


async def listing(s, kind):
    require(s, kind)
    version = s.serial
    try:
        async with s.request():
            rows = await cap.load(s, kind)
        if version != s.serial or not s.available():
            raise MCPError("Catalog changed. List again.")
    except BaseException:
        s.failed.add(kind)
        if kind in s.catalogs:
            s.stale.add(kind)
        raise
    s.catalogs[kind] = rows
    s.failed.discard(kind)
    s.stale.discard(kind)
    return tuple(rows.values())


async def read(s, uri):
    check_uri(s, uri)
    async with s.request():
        result = await s.client.read_resource(uri)
        return cap.resource_text(s, uri, result)


class Access:
    async def _authorize(self, s, op, params, notify):
        preview = json.dumps(params, ensure_ascii=False)
        cap.check_private(s, preview)
        if not self.policy or not await self.policy.authorize_external(
            "MCP " + s.name, op, preview, notify
        ):
            raise MCPError("MCP access denied.")

    async def _access(
        self, name, kind, op, key="", arguments=None, *, notify=None, revision=None
    ):
        async def perform(s):
            require(s, kind)
            params = {"kind": kind, "target": key, "arguments": arguments}
            version = s.serial
            if op == "read":
                check_uri(s, key)
            elif op in ("get_prompt", "complete"):
                row = lookup(s, kind, key)
                if op == "get_prompt":
                    cap.validate_args(arguments, row.fields())
                else:
                    if "completions" not in s.capabilities or len(arguments) != 1:
                        raise MCPError("Completion unavailable.")
                    cap.validate_args(arguments, dict.fromkeys(row.fields(), False))
            await self._authorize(s, op, params, notify)
            if version != s.serial:
                raise MCPError("MCP catalog changed during approval.")
            if op == "list":
                return await listing(s, kind)
            if op == "read":
                return await read(s, key)
            async with s.request():
                if op == "get_prompt":
                    response = await s.client.get_prompt(key, arguments)
                    return cap.prompt_text(s, key, arguments, response)
                from mcp.types import PromptReference, ResourceTemplateReference

                ref = (
                    PromptReference(name=key)
                    if kind == "prompts"
                    else ResourceTemplateReference(uri=key)
                )
                field, value = next(iter(arguments.items()))
                reply = await s.client.complete(
                    ref, argument={"name": field, "value": value}
                )
                if version != s.serial:
                    raise MCPError("Stale completion.")
                values = tuple(x[:256] for x in reply.completion.values[:20])
                cap.check_private(s, "".join(values))
                return values

        return await self._exclusive(name, perform, revision)

    async def list_resources(self, server_name, **options):
        return await self._access(server_name, "resources", "list", **options)

    async def list_resource_templates(self, server_name, **options):
        return await self._access(server_name, "templates", "list", **options)

    async def list_prompts(self, server_name, **options):
        return await self._access(server_name, "prompts", "list", **options)

    async def read_resource(self, server_name, uri, **options):
        return await self._access(server_name, "resources", "read", uri, **options)

    def expand_template(self, server_name, key, arguments):
        row = lookup(self._server(server_name), "templates", key)
        return cap.expand(row.key, arguments)

    async def get_prompt(self, server_name, name, arguments=None, **options):
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise MCPError("Expected string arguments.")
        return await self._access(
            server_name, "prompts", "get_prompt", name, arguments.copy(), **options
        )

    async def complete(self, server_name, kind, key, field, value, **options):
        if kind not in ("templates", "prompts"):
            raise MCPError("Expected templates or prompts.")
        return await self._access(
            server_name, kind, "complete", key, {field: value}, **options
        )


def page_text(s, rows, offset):
    if offset > len(rows):
        raise MCPError("Invalid catalog offset.")
    page = []
    for row in rows[offset : offset + 10]:
        page.append(
            dict(
                name=row.name[:128],
                uri=row.key,
                description=row.description[:512],
                arguments=list(row.fields())[:16],
                unsupported=row.unsupported,
            )
        )
        if len(json.dumps(page, ensure_ascii=False)) > 30000:
            page.pop()
            break
    end = offset + len(page)
    return json.dumps(
        dict(
            server=s.name,
            items=page,
            total=len(rows),
            next_offset=end if end < len(rows) else None,
        ),
        ensure_ascii=False,
    )


def resource_tool(manager, servers, kind):
    reading = kind == "read"
    name = {
        "read": "read_mcp_resource",
        "resources": "list_mcp_resources",
        "templates": "list_mcp_resource_templates",
    }[kind]
    about = {
        "read": "Read external text by exact listed URI or concrete URI from a listed template. List first.",
        "resources": "Discover external resources and URIs. Use next_offset for another page.",
        "templates": "Discover URI templates for parameterized resources. Expand before reading.",
    }[kind]

    def available():
        return (
            manager._registry.contains(name)
            and manager._registry.get(name) is bound
            and any(s.available() for s in servers.values())
        )

    async def invoke(server_name, uri=None, offset=0):
        s = servers.get(server_name)
        if s and not s.available():
            return ToolResult(
                content=[TextBlock(text="MCP disconnected. Request not sent.")],
                is_error=True,
                details={"error_code": "not_executed"},
            )
        try:
            if not s or s.blocked or not available():
                raise MCPError("MCP resource server unavailable.")
            if reading:
                result = await read(s, uri)
            else:
                rows = await listing(s, kind)
                result = page_text(s, rows, offset)
            return ToolResult(
                content=[TextBlock(text=result)],
                details={"source": "mcp", "server": server_name},
            )
        except TimeoutError:
            raise ToolTimeoutError("MCP resource timeout. Execution unknown.") from None
        except UncertainRequest:
            raise ToolUncertainError(
                "MCP resource request failed. Execution unknown."
            ) from None
        except MCPError as exc:
            if s and not s.available():
                raise ToolUncertainError(
                    "MCP disconnected. Execution unknown."
                ) from None
            return ToolResult(
                content=[TextBlock(text=str(exc))],
                is_error=True,
                details={"error_code": "execution_error"},
            )

    props = {"server_name": {"type": "string", "enum": list(servers)}}
    if reading:
        props["uri"] = {"type": "string", "maxLength": 2048}
    else:
        props["offset"] = {"type": "integer", "minimum": 0}
    tool = Tool.from_schema(
        name=name,
        description=about,
        parameters={
            "type": "object",
            "properties": props,
            "required": ["server_name", "uri"] if reading else ["server_name"],
            "additionalProperties": False,
        },
        handler=invoke,
    )
    bound = replace(
        tool,
        source="mcp-resource",
        external_source="MCP external resource",
        available=available,
    )
    return bound
