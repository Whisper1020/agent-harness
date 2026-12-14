"""A scoped, single-run bridge. No widgets or terminal operations here."""

import asyncio
import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic

from agent_harness.agent import progress as ev
from agent_harness.cli.dispatch import Dispatch
from agent_harness.cli.renderer import safe
from agent_harness.llm.events import TextDeltaEvent
from agent_harness.tools.builtins.files import Workspace

LOG_LIMIT = 8192
HISTORY_LIMIT = 60
SECRET = re.compile(
    r"(?i)(?:authorization[\"']?\s*[:=]\s*|bearer\s+|(?:api[_-]?key|access_token)[\"']?\s*[:=]\s*)[^\r\n]+|\bsk-[a-z0-9_-]{8,}"
)


@dataclass
class Deltas:
    parts: list[str] = field(default_factory=list)


@dataclass
class Output:
    call_id: str
    tail: str


class StreamFilter:
    """Withhold possible key prefixes and sensitive lines across chunk boundaries."""

    markers = (
        "authorization",
        "bearer ",
        "api_key",
        "api-key",
        "apikey",
        "access_token",
        "sk-",
    )

    def __init__(self, credentials):
        self.suppressed = False
        self.keys = credentials
        self.pending = ""

    def feed(self, text):
        if self.suppressed:
            _, newline, text = text.partition("\n")
            if not newline:
                return ""
            self.suppressed = False
            text = newline + text
        text = self.pending + text
        self.pending = ""
        for key in self.keys:
            text = text.replace(key, "[REDACTED]")
        last = text.rsplit("\n", 1)[-1].lower()
        start = len(text)
        for marker in self.markers:
            pos = last.find(marker)
            while marker == "sk-" and pos > 0 and last[pos - 1].isalnum():
                pos = last.find(marker, pos + 1)
            if pos >= 0:
                start = min(start, len(text) - len(last) + pos)
        for marker in (*self.markers, *self.keys):
            for n in range(min(len(marker) - 1, len(text)), 0, -1):
                if text[-n:].lower() == marker[:n].lower():
                    start = min(start, len(text) - n)
                    break
        self.pending = text[start:]
        if len(self.pending) > LOG_LIMIT:
            # Keep the tool preview bounded even for an endless sensitive line.
            self.pending = ""
            self.suppressed = True
        return safe(SECRET.sub("[REDACTED]", text[:start]))


class AgentUIAdapter:
    def __init__(
        self,
        agent,
        model,
        *,
        suite=None,
        session=None,
        credentials=(),
        alias=None,
        models=None,
        select=None,
        extensions=None,
        protected=(),
    ):
        self.dispatch = Dispatch(
            agent,
            alias or (session.alias if session else model),
            models or {},
            select,
            suite=suite,
            session=session,
            extensions=extensions,
        )
        self.workspace = suite.workspace if suite else Workspace(Path.cwd(), protected)
        self.maintenance = False
        self.agent = agent
        self._initial_model = model
        self.session = session
        self.broker = suite.broker if suite else None
        self._credential_source = credentials
        self.task = None
        self.closed = False
        self.run_id = None
        self._cancel_start = False
        self._unsubscribe = None

    @property
    def model(self):
        selected = self.dispatch.models.get(self.dispatch.alias)
        return selected.id if selected else self._initial_model

    @property
    def mode(self):
        return self.dispatch.suite.mode if self.dispatch.suite else None

    @property
    def _credentials(self):
        return tuple(k for k in self._credential_source if k)

    def clean(self, text):
        for secret in self._credentials:
            text = text.replace(secret, "[REDACTED]")
        return safe(SECRET.sub("[REDACTED]", text))

    def stream_filter(self):
        return StreamFilter(self._credentials)

    def recent(self):
        if not self.session:
            return [], False
        manager = self.session.manager
        head = manager.head
        ids = []
        while head:
            item = manager.entry_index(head)
            if item.type == "message":
                if len(ids) == HISTORY_LIMIT:
                    break
                ids.append(item.id)
            head = item.parent_id
        return (manager.get_entry(i).message for i in reversed(ids)), bool(head)

    def pending(self, request):
        if self.closed or not self.broker:
            return False
        entry = self.broker.pending.get(request.id)
        return bool(entry and entry[0] == request and not entry[1].done())

    def decide(self, request, allow):
        return self.pending(request) and self.broker.resolve(request.id, allow)

    @property
    def can_accept_input(self):
        return bool(not self.closed and self.run_id and self.agent.can_accept_input)

    @property
    def can_cancel(self):
        return bool(not self.closed and self.task and self.agent.can_cancel)

    def cancel(self):
        if self.maintenance:
            self._cancel_start = True
            return self.agent.cancel()
        if self.task and not self.task.done() and self.run_id is None:
            self._cancel_start = True
            return True
        return self.agent.cancel() if self.task else False

    async def maintain(self, name, arg, *, controls_changed=None, callback=None):
        if self.task or self.closed:
            raise RuntimeError("Interface unavailable")
        self.maintenance = True
        self._cancel_start = False

        async def operation():
            if self._cancel_start:
                raise asyncio.CancelledError
            if controls_changed:
                asyncio.get_running_loop().call_soon(controls_changed)
            if callback:
                return await callback()
            return await self.dispatch.context(name, arg)

        self.task = asyncio.create_task(operation())
        try:
            return await asyncio.shield(self.task)
        finally:
            if not self.task.done():
                self.cancel()
            await self._join()
            self.task = None
            self.maintenance = False

    async def submit(self, prompt, render, *, controls_changed=None, **options):
        if self.task or self.closed:
            raise RuntimeError("Interface unavailable")
        queue = deque()
        wake = asyncio.Event()
        ended = False
        damaged = False
        turn = 0
        self._cancel_start = False

        def receive(event):
            nonlocal ended, turn
            if self.closed or ended:
                return
            if isinstance(event, ev.RunStart) and self.run_id is None:
                self.run_id = event.run_id
            if (
                self.run_id is None
                or getattr(event, "run_id", self.run_id) != self.run_id
            ):
                return
            if controls_changed and isinstance(
                event, (ev.RunStart, ev.TurnEnd, ev.RunEnd)
            ):
                # Let controls track the runtime even while an earlier render awaits.
                asyncio.get_running_loop().call_soon(controls_changed)
            if isinstance(event, ev.TurnStart):
                turn = event.turn_index
            if isinstance(event, ev.ModelProgress):
                if event.turn_index != turn or not isinstance(
                    event.event, TextDeltaEvent
                ):
                    return
                if not queue or not isinstance(queue[-1][0], Deltas):
                    queue.append((Deltas(), monotonic()))
                queue[-1][0].parts.append(event.event.delta)
            elif isinstance(event, ev.ToolExecutionUpdate):
                if (
                    not queue
                    or not isinstance(queue[-1][0], Output)
                    or queue[-1][0].call_id != event.tool_call_id
                ):
                    queue.append((Output(event.tool_call_id, ""), monotonic()))
                output = queue[-1][0]
                output.tail = (output.tail + event.output)[-LOG_LIMIT:]
            else:
                ended = isinstance(event, ev.RunEnd)
                queue.append((event, monotonic()))
            wake.set()

        async def run():
            try:
                if not self.closed and not self._cancel_start:
                    await self.agent.run(prompt, **options)
            except asyncio.CancelledError:
                if not ended:
                    raise
            except Exception:
                if not ended:
                    raise
            finally:
                wake.set()

        self._unsubscribe = self.agent.subscribe(receive)
        self.task = asyncio.create_task(run())
        try:
            while queue or not self.task.done():
                if not queue:
                    await wake.wait()
                    wake.clear()
                while queue:
                    event, when = queue.popleft()
                    try:
                        await render(event, when)
                    except Exception:
                        # A failed view must never cancel the run or grant permission.
                        damaged = True
                        if isinstance(event, ev.PermissionRequested):
                            self.decide(event.request, False)
            await asyncio.shield(self.task)
            return damaged
        finally:
            if not self.task.done():
                self.cancel()
            await self._join()
            self.task = self.run_id = None

    async def _join(self):
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        task = self.task
        if task:
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    self.cancel()
            if not task.cancelled():
                task.exception()

    async def close(self):
        self.closed = True
        self.cancel()
        await self._join()
