"""One owner task per SDK context. Requests run in their caller's cancel scope."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from enum import StrEnum
from importlib.metadata import version

from agent_harness.core.messages import TextBlock
from agent_harness.tools import ToolResult
from agent_harness.tools.errors import ToolTimeoutError, ToolUncertainError

from . import notifications
from .adapter import convert_result
from .catalog import discover
from .config import MCPError, UncertainRequest

INSTALL = 'Install MCP support with python -m pip install -e ".[mcp]".'
_private = ContextVar("harness_mcp_private", default=False)


class State(StrEnum):
    DISABLED = "Disabled"
    CONFIGURED = "Configured"
    CONNECTING = "Connecting"
    READY = "Ready"
    FAILED = "Failed"
    DISCONNECTED = "Disconnected"
    CLOSING = "Closing"


def _sdk():
    try:
        from mcp.client import Client
        from mcp.client.stdio import stdio_client
        from mcp.client.streamable_http import streamable_http_client

        if not version("mcp").startswith("2.3."):
            raise MCPError(INSTALL)
    except ImportError:
        raise MCPError(INSTALL) from None
    return Client, stdio_client, streamable_http_client


@asynccontextmanager
async def _quiet_sdk():
    # SDK diagnostics can contain RPC payloads, session ids and URLs. Limit the
    # filter to our context (and its child tasks), leaving unrelated logs alone.
    def allow(record):
        return not _private.get()

    loggers = [
        logger
        for name, logger in list(logging.root.manager.loggerDict.items())
        if name.startswith(("mcp.", "httpcore2.", "httpx2."))
        and isinstance(logger, logging.Logger)
    ]
    for logger in loggers:
        logger.addFilter(allow)
    token = _private.set(True)
    try:
        yield
    finally:
        _private.reset(token)
        for logger in loggers:
            logger.removeFilter(allow)


class Connection:
    def __init__(self, name, config, base, secrets):
        self.name = name
        self.config = config
        self.base = base
        self.secrets = secrets
        self.state = State.CONFIGURED if config.enabled else State.DISABLED
        self.error = None
        self.protocol = None
        self.identity = None
        self.capabilities = ()
        self.entries = ()
        self.selected = set()
        self.catalogs = {}
        self.failed = set()
        self.stale = set()
        self.serial = 0
        self.watch = "off"
        self.blocked = False
        self.close_error = None
        self.owner = None
        self._client = None
        self._settled = asyncio.Event()
        self._stop = asyncio.Event()
        self._idle = asyncio.Event()
        self._idle.set()
        self._calls = 0
        self._stdio = None
        self._http_error = None
        self._params = None

    @property
    def client(self):
        if not self.available():
            raise MCPError("MCP server unavailable.")
        return self._client

    def invalidate(self, kind):
        self.serial += 1
        self.stale.add(kind)
        if kind == "resources":
            self.stale.add("templates")

    def current(self, tool):
        return (
            self.available()
            and "tools" not in self.stale
            and any(
                e.tool is tool and e.original in self.selected for e in self.entries
            )
        )

    @asynccontextmanager
    async def request(self):
        if not self.available():
            raise MCPError("MCP server unavailable.")
        self._calls += 1
        self._idle.clear()
        token = _private.set(True)
        try:
            async with asyncio.timeout(self.config.tool_timeout_sec):
                yield
        except TimeoutError:
            raise
        except MCPError:
            if self._http_error:
                self.disconnect(self._http_error)
            raise
        except Exception as exc:
            from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
            from mcp.shared.exceptions import MCPError as RemoteError
            from mcp_types import (
                CONNECTION_CLOSED,
                INVALID_PARAMS,
                INVALID_REQUEST,
                METHOD_NOT_FOUND,
                REQUEST_TIMEOUT,
            )

            if isinstance(exc, RemoteError) and exc.code == REQUEST_TIMEOUT:
                raise TimeoutError from None
            lost = isinstance(
                exc,
                (
                    BrokenResourceError,
                    ClosedResourceError,
                    EndOfStream,
                    ConnectionError,
                ),
            ) or (isinstance(exc, RemoteError) and exc.code == CONNECTION_CLOSED)
            if lost or self._http_error or not self.available():
                self.disconnect(self._http_error or "MCP transport closed.")
            # The SDK also reports transport failures (including HTTP 502)
            # as INTERNAL_ERROR. Only explicit RPC rejections are conclusive.
            if (
                isinstance(exc, RemoteError)
                and exc.code in (INVALID_REQUEST, INVALID_PARAMS, METHOD_NOT_FOUND)
                and self.available()
            ):
                raise MCPError("MCP request rejected by server.") from None
            raise UncertainRequest(
                "MCP request failed. Execution unknown. Check before retrying."
            ) from None
        finally:
            _private.reset(token)
            self._calls -= 1
            if not self._calls:
                self._idle.set()

    async def _notice(self, message):
        # Modern subscriptions also surface through message_handler.
        if self.protocol and self.protocol != "2026-07-28":
            await notifications.legacy(self, message)

    def available(self):
        if (
            self.state == State.READY
            and self._stdio
            and not self._stdio.statistics().open_send_streams
        ):
            self.disconnect("stdio closed.")
        return self.state == State.READY

    def disconnect(self, reason):
        self.state = State.DISCONNECTED
        self.error = reason
        self._stop.set()

    async def _response(self, response):
        if response.is_redirect or response.status_code in (401, 403):
            self._http_error = (
                "HTTP redirect rejected."
                if response.is_redirect
                else "HTTP authentication failed."
            )
            raise MCPError(self._http_error)

    @asynccontextmanager
    async def _transport(self, stdio, http):
        cfg = self.config
        if cfg.transport == "stdio":
            with open(os.devnull, "w") as err:
                async with stdio(self._params, errlog=err) as streams:
                    self._stdio = streams[0]
                    yield streams
        else:
            import httpx2

            headers = {}
            if cfg.bearer_token_env_var:
                token = os.environ.get(cfg.bearer_token_env_var)
                if (
                    not token
                    or not token.strip()
                    or not token.isascii()
                    or not token.isprintable()
                ):
                    raise MCPError("Missing or invalid MCP bearer token.")
                self.secrets.add(token)
                headers["Authorization"] = "Bearer " + token
            async with httpx2.AsyncClient(
                headers=headers,
                trust_env=False,
                follow_redirects=False,
                timeout=httpx2.Timeout(
                    5, read=max(cfg.startup_timeout_sec, cfg.tool_timeout_sec)
                ),
                event_hooks={"response": [self._response]},
            ) as http_client:
                async with http(cfg.url, http_client=http_client) as streams:
                    yield streams

    async def start(self):
        self.state = State.CONNECTING
        self.owner = asyncio.create_task(self._own(), name="mcp:" + self.name)
        await self._settled.wait()

    async def _own(self):
        try:
            Client, stdio, http = _sdk()
            async with (
                asyncio.timeout(self.config.startup_timeout_sec) as deadline,
                _quiet_sdk(),
            ):
                if self.config.transport == "stdio":
                    self._params = await asyncio.to_thread(
                        self.config.stdio_parameters, self.base
                    )
                async with Client(
                    self._transport(stdio, http),
                    cache=None,
                    mode="auto",
                    input_required_max_rounds=0,
                    message_handler=self._notice if self.config.watch_changes else None,
                ) as client:
                    info = client.server_info
                    self.protocol = client.protocol_version
                    if info and not any(
                        k and k in info.model_dump_json() for k in self.secrets
                    ):
                        self.identity = (info.name[:128], info.version[:64])
                    self.capabilities = tuple(
                        name
                        for name in ("tools", "resources", "prompts", "completions")
                        if getattr(client.server_capabilities, name, None) is not None
                    )
                    try:
                        entries = await discover(self, client)
                    except MCPError as exc:
                        # Exit normally so the transport's AnyIO task group cannot
                        # wrap a safe catalog diagnostic in an ExceptionGroup.
                        self.error = str(exc)
                        return
                    if asyncio.get_running_loop().time() >= deadline.when():
                        raise TimeoutError
                    deadline.reschedule(None)
                    self.entries = entries
                    self.selected = {e.original for e in entries if e.enabled}
                    self._client = client
                    self.state = State.READY
                    self._settled.set()
                    watcher = None
                    if self.config.watch_changes:
                        if self.protocol == "2026-07-28":
                            self.watch = "starting"
                            watcher = asyncio.create_task(
                                notifications.watch(self), name="mcp:watch:" + self.name
                            )
                        else:
                            self.watch = "legacy notifications"
                    try:
                        await self._stop.wait()
                        await self._idle.wait()
                    finally:
                        if watcher:
                            watcher.cancel()
                            await asyncio.gather(watcher, return_exceptions=True)
                        self.watch = "off"
        except TimeoutError:
            self.error = "MCP startup timeout."
        except MCPError as exc:
            self.error = str(exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            if self.state == State.CLOSING:
                self.close_error = "MCP shutdown failed."
            self.error = (
                self.error or self._http_error or "MCP connection or discovery failed."
            )
        finally:
            self._client = None
            self._params = None
            self._stdio = None
            if self.state == State.CONNECTING:
                self.state = State.FAILED
                self.error = self.error or "MCP startup interrupted."
            elif self.state == State.READY:
                self.disconnect(self.error or "MCP transport closed.")
            elif self.state == State.CLOSING:
                self.state = State.DISCONNECTED
            self._settled.set()

    async def close(self):
        if self.owner is None:
            return
        if self.state == State.CONNECTING:
            self.owner.cancel()
        if self.state != State.FAILED:
            self.state = State.CLOSING
        self._stop.set()
        await asyncio.gather(self.owner, return_exceptions=True)
        self.owner = None
        self._settled.set()
        if self.state == State.CLOSING:
            self.state = State.DISCONNECTED

    async def call(self, name, arguments):
        from mcp.types import InputRequiredResult

        if not self.available():
            return ToolResult(
                content=[TextBlock(text="MCP disconnected. Call not sent.")],
                is_error=True,
                details={"error_code": "not_executed"},
            )
        self._calls += 1
        self._idle.clear()
        token = _private.set(True)
        try:
            # Client.call_tool retries HEADER_MISMATCH and drives input-required.
            # The public session method performs exactly one call, with the
            # negotiated transport, cancellation and output validation intact.
            async with asyncio.timeout(self.config.tool_timeout_sec):
                result = await self._client.session.call_tool(
                    name, arguments, allow_input_required=True
                )
            if isinstance(result, InputRequiredResult):
                return ToolResult(
                    content=[
                        TextBlock(
                            text="MCP input-required is unsupported. No follow-up sent."
                        )
                    ],
                    is_error=True,
                    details={"error_code": "input_required"},
                )
            return convert_result(result, self.secrets)
        except TimeoutError:
            raise ToolTimeoutError("MCP timeout. Execution unknown.") from None
        except Exception:
            self.disconnect(self._http_error or "MCP call failed. Execution unknown.")
            raise ToolUncertainError(self.error) from None
        finally:
            _private.reset(token)
            self._calls -= 1
            if not self._calls:
                self._idle.set()
