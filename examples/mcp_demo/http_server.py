"""Loopback-only Streamable HTTP demo and ephemeral integration-test listener."""

import asyncio
import os
import socket
from contextlib import asynccontextmanager

import uvicorn
from starlette.responses import PlainTextResponse

if __package__:
    from .stdio_server import server
else:
    from stdio_server import server


def application(token=None):
    app = server.streamable_http_app(stateless_http=True, json_response=True)

    async def authenticated(scope, receive, send):
        if (
            token
            and scope["type"] == "http"
            and dict(scope["headers"]).get(b"authorization")
            != f"Bearer {token}".encode()
        ):
            return await PlainTextResponse("Unauthorized", 401)(scope, receive, send)
        await app(scope, receive, send)

    return authenticated


@asynccontextmanager
async def listener(token=None, *, app=None):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        config = uvicorn.Config(
            app or application(token), log_config=None, access_log=False, ws="none"
        )
        host = uvicorn.Server(config)
        task = asyncio.create_task(host.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not host.started:
                    if task.done():
                        await task
                        raise RuntimeError("HTTP demo failed to start")
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        finally:
            host.should_exit = True
            await task


if __name__ == "__main__":
    uvicorn.run(
        application(os.getenv("HARNESS_DEMO_BEARER")),
        host="127.0.0.1",
        port=8765,
        access_log=False,
    )
