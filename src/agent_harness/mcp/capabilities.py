"""Lazy capability metadata and bounded external snapshots. No URI is opened locally."""

import json
import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from .catalog import collect
from .config import MCPError

KINDS = ("resources", "templates", "prompts")
MAX_ARGUMENTS = 4096
MAX_SNAPSHOT = 32768
MAX_RESPONSE_BYTES = 1024 * 1024


def capability(kind):
    return "resources" if kind == "templates" else kind


def permitted(server, kind):
    cap = capability(kind)
    return (
        server.config.enabled
        and getattr(server.config, cap + "_enabled")
        and cap in server.capabilities
    )


def check_private(server, value):
    if any(secret and secret in value for secret in server.secrets):
        raise MCPError("Configured credential in external content.")


def validate_args(arguments, fields):
    if not isinstance(arguments, dict) or any(
        type(k) is not str or type(v) is not str for k, v in arguments.items()
    ):
        raise MCPError("Expected a JSON object of string arguments.")
    if len(json.dumps(arguments, ensure_ascii=False).encode()) > MAX_ARGUMENTS:
        raise MCPError("Arguments exceed 4096 bytes.")
    if arguments.keys() - fields.keys() or any(
        required and not arguments.get(key) for key, required in fields.items()
    ):
        raise MCPError("Unknown or missing required argument.")


def template(value):
    from mcp.shared.uri_template import UriTemplate

    try:
        parsed = UriTemplate.parse(value)
        if "*" in value or not parsed.variable_names:
            raise ValueError
        return parsed
    except ValueError:
        raise MCPError("Unsupported URI template.") from None


def validate_uri(uri):
    if (
        not isinstance(uri, str)
        or not uri
        or len(uri) > 2048
        or re.search(r"[\s{}\\\x00-\x1f]|%(?![a-fA-F0-9]{2})", uri)
    ):
        raise MCPError("Invalid resource URI.")
    try:
        parts = urlsplit(uri)
        if not parts.scheme or parts.username is not None or parts.password is not None:
            raise ValueError
    except ValueError:
        raise MCPError("Invalid resource URI.") from None


def expand(value, arguments):
    parsed = template(value)
    validate_args(
        arguments,
        {k: k not in parsed.query_variable_names for k in parsed.variable_names},
    )
    uri = parsed.expand(arguments)
    validate_uri(uri)
    path = unquote(urlsplit(uri).path)
    if (
        "\\" in path
        or any(x in {".", ".."} for x in path.split("/"))
        or not path.isprintable()
    ):
        raise MCPError("Invalid template path.")
    return uri


def matches(value, uri):
    try:
        values = template(value).match(uri)
        return values is not None and expand(value, values) == uri
    except (MCPError, ValueError):
        return False


@dataclass(frozen=True)
class Parameter:
    name: str
    required: bool
    description: str = ""


@dataclass(frozen=True)
class Metadata:
    server: str
    kind: str
    key: str
    name: str
    title: str
    description: str
    mime_type: str = ""
    size: int | None = None
    arguments: tuple[Parameter, ...] = ()
    unsupported: bool = False

    def fields(self):
        return {p.name: p.required for p in self.arguments}


async def load(server, kind):
    field = "resource_templates" if kind == "templates" else kind
    method = getattr(server.client, "list_" + field)
    items = await collect(server, method, field)
    rows = {}
    for item in items:
        args = ()
        unsupported = False
        if kind == "prompts":
            key = item.name
            args = tuple(
                Parameter(p.name, bool(p.required), p.description or "")
                for p in item.arguments or ()
            )
        elif kind == "resources":
            key = str(item.uri)
            validate_uri(key)
        else:
            key = item.uri_template
            try:
                parsed = template(key)
                args = tuple(
                    Parameter(k, k not in parsed.query_variable_names)
                    for k in parsed.variable_names
                )
            except MCPError:
                unsupported = True
        if (
            not key
            or not key.isprintable()
            or len(key) > 2048
            or any(
                not p.name or len(p.name) > 256 or not p.name.isprintable()
                for p in args
            )
            or len({p.name for p in args}) != len(args)
        ):
            raise MCPError("Invalid capability metadata.")
        if key in rows:
            raise MCPError("Duplicate capability identity.")
        rows[key] = Metadata(
            server.name,
            kind,
            key,
            item.name,
            item.title or "",
            item.description or "",
            getattr(item, "mime_type", None) or "",
            getattr(item, "size", None),
            args,
            unsupported,
        )
    return rows


def bounded(server, prefix, parts):
    remaining = MAX_SNAPSHOT - len(prefix)
    if remaining < 256:
        raise MCPError("External metadata too large.")
    body = []
    marker = "\n[MCP content truncated]"
    for index, part in enumerate(parts):
        if index >= 256 or len(part) > remaining - len(marker):
            if index < 256:
                body.append(part[: remaining - len(marker)])
            body.append(marker)
            break
        body.append(part)
        remaining -= len(part)
    result = prefix + "".join(body)
    check_private(server, result)
    return result


def check_response(response):
    # The SDK has already received/decoded the frame. Bound subsequent use.
    if len(response.model_dump_json(exclude_unset=True).encode()) > MAX_RESPONSE_BYTES:
        raise MCPError("MCP response exceeds the decoded size limit (1 MiB).")


def resource_text(server, uri, response):
    check_response(response)

    def parts():
        for item in response.contents:
            if str(item.uri) != uri:
                yield "\n[Unrequested resource omitted]\n"
                continue
            text = getattr(item, "text", None)
            size = len(text.encode()) if text is not None else "?"
            yield f"\nMIME {item.mime_type or 'unknown'} · {size} bytes\n"
            yield text if text is not None else "[Unsupported binary resource omitted]"

    return bounded(
        server, f"[MCP Resource · external data] {server.name} · {uri}\n", parts()
    )


def prompt_text(server, name, args, response):
    check_response(response)

    def parts():
        for msg in response.messages:
            content = msg.content
            yield f"\n[{msg.role}]\n"
            yield (
                content.text
                if content.type == "text"
                else f"[Unsupported {content.type} content omitted]"
            )
            yield "\n"

    prefix = f"[MCP Prompt · external data] {server.name} · {name}\nArguments {json.dumps(args, ensure_ascii=False)}\n"
    return bounded(server, prefix, parts())
