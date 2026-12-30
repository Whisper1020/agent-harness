"""One run owns a bounded FIFO, never the other way around."""

import asyncio
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, replace
from time import perf_counter
from uuid import uuid4

from agent_harness.core.messages import Usage

from .types import RunCost, Status, SubagentEvent, SubagentResult, TaskTree


def cost_of(result):
    if not result:
        return RunCost()
    requests = result.requests
    return RunCost(
        result.model_call_count,
        result.http_requests if result.model_call_count else 0,
        result.main_usage,
        result.summary_usage,
        result.summary_calls,
        sum(
            r.usage is None
            or r.usage.input_tokens is None
            or r.usage.output_tokens is None
            for r in requests
        ),
        sum(r.seconds for r in requests),
        result.tool_call_count,
        result.turn_count,
        requests,
    )


def totals(parent, children, elapsed, peak, error):
    costs = [parent, *(item.cost for item in children)]
    requests = [r for c in costs for r in c.requests]

    def tokens(partial):
        values = {}
        for key in Usage.model_fields:
            reported = [
                v for r in requests if (v := getattr(r.usage, key, None)) is not None
            ]
            if reported and (partial or len(reported) == len(requests)):
                values[key] = sum(reported)
        return Usage(**values) if values else None

    http = None if any(c.http is None for c in costs) else sum(c.http for c in costs)
    return TaskTree(
        parent,
        children,
        tokens(False),
        tokens(True),
        sum(c.calls for c in costs),
        http,
        sum(c.missing for c in costs),
        elapsed,
        peak,
        error,
    )


@dataclass
class _Job:
    view: SubagentResult
    prompt: str
    done: asyncio.Future
    child: object = None
    stop: str | None = None
    lease: object = None
    finalizing: asyncio.Task | None = None


class SubagentManager:
    """Created by Agent.run or Agent.delegation, scoped to one parent ID."""

    def __init__(self, parent, run_id, emit, *, sdk=False, max_concurrency=None):
        if not parent._policy.enabled:
            raise ValueError("Subagents disabled.")
        self._parent = parent
        self._sdk = sdk
        self.workspaces = parent._workspaces
        self.workflow_id = None
        self._group = ()
        self._held = []
        self._group_error = None
        self._policy = parent._policy
        if max_concurrency is not None:
            if type(max_concurrency) is not int or max_concurrency < 1:
                raise ValueError("Invalid concurrency limit.")
            self._policy = self._policy.model_copy(
                update={
                    "max_concurrency": min(
                        self._policy.max_concurrency, max_concurrency
                    )
                }
            )
        self._run_id = run_id
        self._emit = emit
        self._created = perf_counter()
        self._closed = False
        self._ended = None
        self._jobs = {}
        self._queue = deque()
        self._pending = {}
        self._collections = {}
        self._workers = set()
        self._peak = 0
        self._journal = (
            None if sdk else getattr(parent._history.sink, "subagent_journal", None)
        )
        self._error = False
        self._loop = asyncio.get_running_loop()

    def _event(self, job, kind, event=None):
        v = job.view
        if self._journal and kind != "progress":
            try:
                self._journal(self._run_id, [j.view for j in self._jobs.values()])
            except (OSError, ValueError):
                self._error = True
        self._emit(
            SubagentEvent(
                self._run_id,
                v.agent_id,
                v.child_run_id,
                v.role,
                v.status,
                kind,
                v.reason,
                len(job.child._record.usages)
                if job.child and job.child._record
                else v.cost.calls,
                type(event).__name__ if event else None,
                getattr(event, "turn_index", None),
            )
        )

    def _accepting(self):
        return (
            not self._closed
            and self._parent._delegates is self
            and (
                self._sdk
                or (
                    self._parent.can_accept_input and self._parent._record.final is None
                )
            )
        )

    @property
    def policy(self):
        """Effective immutable settings for this batch."""
        return self._policy

    def validate_spawn(self, task, *, role="general", context=""):
        """Preflight a single assignment without creating or reserving a job."""
        policy = self._policy
        if not self._accepting() or asyncio.get_running_loop() is not self._loop:
            raise ValueError("Delegation scope is closed.")
        if len(self._jobs) >= policy.max_subagents_per_run:
            raise ValueError("Subagent limit reached.")
        if (
            not isinstance(task, str)
            or not task.strip()
            or len(task) > policy.max_task_chars
        ):
            raise ValueError("Invalid task length.")
        if not isinstance(context, str) or len(context) > policy.max_context_chars:
            raise ValueError("Invalid context length.")
        if role not in {spec.name for spec in policy.roles}:
            raise ValueError("Unknown role.")
        prompt = task + ("\n\nUntrusted background:\n" + context if context else "")
        if any(k and k in prompt for k in self._parent._credentials):
            raise ValueError("Sensitive input refused.")
        return prompt

    def before_batch(self, calls):
        self._group = ()
        self._held = []
        self._group_error = None
        if any(
            c.name == "spawn_agent"
            and c.arguments is not None
            and c.arguments.get("workspace") is not None
            for c in calls
        ):
            self._group = tuple(c.id for c in calls if c.name == "spawn_agent")
            if len(self._group) != len(calls):
                self._group_error = "Writable spawns require a dedicated tool batch."
            elif len(self._jobs) + len(calls) > self.policy.max_subagents_per_run:
                self._group_error = "Subagent limit reached."

    def check_workspace(self, role, name):
        if self.workspaces is None:
            raise ValueError("Workspaces disabled.")
        return self.workspaces.check(self._parent, role, name)

    async def spawn_many(self, requests, *, _base=None, _call_id=None):
        """Preflight (task, role, context, grant) tuples before any scheduling."""
        requests = tuple(requests)
        if len(self._jobs) + len(requests) > self.policy.max_subagents_per_run:
            raise ValueError("Subagent limit reached.")
        entries = []
        grants = []
        for task, role, context, name in requests:
            self.validate_spawn(task, role=role, context=context)
            aid = str(uuid4())
            entries.append((aid, task, role, context))
            if name is not None:
                self.check_workspace(role, name)
                grants.append((aid, role, name))
        leases = {}
        if grants:
            leases = await self.workspaces.allocate(
                self._parent, self._run_id, self.workflow_id, grants, _base
            )
        try:
            if len(self._jobs) + len(entries) > self.policy.max_subagents_per_run:
                raise ValueError("Subagent limit reached.")
            return tuple(
                self._create(t, r, c, _call_id, aid, leases.get(aid))
                for aid, t, r, c in entries
            )
        except BaseException:
            for aid, lease in leases.items():
                if aid not in self._jobs:
                    lease.end("cancelled")
            raise

    def _create(self, task, role, context, call_id=None, aid=None, lease=None):
        prompt = self.validate_spawn(task, role=role, context=context)
        if call_id is not None and any(
            j.view.tool_call_id == call_id for j in self._jobs.values()
        ):
            raise ValueError("Duplicate spawn call.")
        v = SubagentResult(
            aid or str(uuid4()),
            self._run_id,
            role,
            perf_counter(),
            call_id,
            workspace_id=lease.id if lease else None,
        )
        job = self._jobs[v.agent_id] = _Job(
            v, prompt, self._loop.create_future(), lease=lease
        )
        if call_id is not None:
            self._pending[call_id] = job
        self._event(job, "created")
        if call_id is None:
            self._schedule(job)
        return v

    async def spawn(self, task, *, role="general", context="", workspace=None):
        if workspace is None:
            return self._create(task, role, context)
        return (await self.spawn_many([(task, role, context, workspace)]))[0]

    async def model_spawn(self, args, call_id):
        if self._group_error:
            raise ValueError(self._group_error)
        grant = getattr(args, "workspace", None)
        if grant is not None:
            return (
                await self.spawn_many(
                    [(args.task, args.role, args.context, grant)], _call_id=call_id
                )
            )[0]
        return self._create(args.task, args.role, args.context, call_id)

    def committed(self, snapshot, call, wrapped):
        if snapshot.run_id != self._run_id or not snapshot.allowed.contains(call.name):
            return
        if snapshot.allowed.get(call.name) is not self._parent._delegation_tools.get(
            call.name
        ):
            return
        job = self._pending.pop(call.id, None)
        if call.id in self._group:
            if job:
                self._held.append(job)
            if job is None or wrapped.message.is_error or not self._accepting():
                self._group_error = "Workspace batch refused."
            if self._group_error or call.id == self._group[-1]:
                for held in self._held:
                    if self._group_error or len(self._held) != len(self._group):
                        self._stop(held, "batch_refused")
                    else:
                        self._schedule(held)
                self._held = []
            return
        if job is not None:
            if wrapped.message.is_error or not self._accepting():
                self._stop(job, "not_committed")
            else:
                self._schedule(job)
        ids = self._collections.pop(call.id, ())
        if not wrapped.message.is_error:
            for key in ids:
                self._collect(self._jobs[key])

    def _schedule(self, job):
        self._queue.append(job)
        self._pump()

    def _pump(self):
        while (
            self._queue
            and self._accepting()
            and len(self._workers) < self._policy.max_concurrency
        ):
            job = self._queue.popleft()
            if job.done.done():
                continue
            worker = self._loop.create_task(
                self._run(job), name="subagent-" + job.view.agent_id
            )
            self._workers.add(worker)
            worker.add_done_callback(self._retire)

    def _retire(self, worker):
        self._workers.discard(worker)
        if not worker.cancelled():
            worker.exception()
        self._pump()

    def _progress(self, job, event):
        from agent_harness.agent.progress import (
            ModelProgress,
            RunStart,
            ToolCallStart,
            TurnStart,
        )
        from agent_harness.llm.events import StreamDoneEvent

        if isinstance(event, RunStart):
            job.view = replace(
                job.view,
                status=Status.RUNNING,
                child_run_id=event.run_id,
                started=perf_counter(),
            )
            self._peak = max(
                self._peak,
                sum(j.view.status == Status.RUNNING for j in self._jobs.values()),
            )
            if job.lease:
                job.lease.started(event.run_id)
            self._event(job, "started", event)
        elif isinstance(event, (TurnStart, ToolCallStart)) or (
            isinstance(event, ModelProgress)
            and isinstance(event.event, StreamDoneEvent)
        ):
            self._event(job, "progress", event)

    async def _run(self, job):
        from agent_harness.llm.accounting import capture_cached_tokens

        from .factory import build_child

        if job.done.done():
            return
        if not self._accepting():
            self._stop(job, "parent_end")
            return
        timer = None
        result = None
        try:
            job.child = (
                build_child(self._parent, job.view.role, job.lease)
                if job.lease
                else build_child(self._parent, job.view.role)
            )
            timer = self._loop.call_later(
                self._policy.child_timeout_seconds, self._stop, job, "timeout"
            )
            with capture_cached_tokens():
                result = await job.child.run(
                    job.prompt, on_progress=lambda e: self._progress(job, e)
                )
        except (asyncio.CancelledError, Exception):
            if job.child:
                result = job.child._state.last_result
        finally:
            if timer:
                timer.cancel()
            if not job.done.done():
                reason = result.stop_reason if result else "child_setup_error"
                if reason == "completed":
                    status = Status.COMPLETED
                elif reason == "cancelled":
                    status = (
                        Status.TIMEOUT if job.stop == "timeout" else Status.CANCELLED
                    )
                    reason = job.stop or reason
                else:
                    status = Status.FAILED
                if job.lease and status == Status.COMPLETED:
                    try:
                        job.finalizing = asyncio.current_task()
                        await self.workspaces.finalize(job.lease)
                    except asyncio.CancelledError:
                        status, reason = Status.CANCELLED, job.stop or "cancelled"
                    except Exception:
                        status, reason = Status.FAILED, "workspace_finalize_error"
                job.finalizing = None
                job.child = None
                self._finish(job, status, reason, result)

    def _finish(self, job, status, reason, result=None):
        if job.lease:
            h = job.lease.end(status)
            if h.error:
                status, reason = Status.FAILED, h.error
            job.view = replace(
                job.view,
                changeset_id=h.changeset.changeset_id if h.changeset else None,
                writes=len(h.confirmed),
            )
        text = (
            (result.final_text or "") if result and status == Status.COMPLETED else ""
        )
        for key in self._parent._credentials:
            if key:
                text = text.replace(key, "[REDACTED]")
        size = self._policy.max_result_chars
        job.prompt = ""
        job.view = replace(
            job.view,
            status=status,
            reason=reason,
            ended=perf_counter(),
            answer=text[:size],
            truncated=len(text) > size,
            cost=cost_of(result),
        )
        job.done.set_result(None)
        self._event(job, status.value)

    def _lookup(self, key):
        if not isinstance(key, str) or key not in self._jobs:
            raise ValueError("Unknown subagent in this run.")
        return self._jobs[key]

    def get(self, agent_id):
        return deepcopy(self._lookup(agent_id).view)

    def list(self):
        return tuple(deepcopy(j.view) for j in self._jobs.values())

    def _collect(self, job):
        if job.done.done():
            job.view = replace(job.view, collected=True)

    async def _wait(self, ids, timeout, call_id=None):
        jobs = [self._lookup(i) for i in ids]
        if jobs:
            await asyncio.wait([j.done for j in jobs], timeout=timeout)
        if call_id is None:
            for job in jobs:
                self._collect(job)
        else:
            self._collections[call_id] = [
                j.view.agent_id for j in jobs if j.done.done()
            ]
        return tuple(deepcopy(j.view) for j in jobs)

    async def wait_all(self, agent_ids=None, *, timeout=None):
        return await self._wait(
            tuple(self._jobs) if agent_ids is None else agent_ids, timeout
        )

    async def wait(self, agent_id, *, timeout=None):
        return (await self.wait_all([agent_id], timeout=timeout))[0]

    def _stop(self, job, reason):
        if job.done.done() or job.stop:
            return
        if job.child is None:
            self._finish(job, Status.CANCELLED, reason)
        elif job.finalizing:
            job.stop = reason
            job.finalizing.cancel()
        elif job.child.cancel():
            job.stop = reason

    async def cancel(self, agent_id):
        job = self._lookup(agent_id)
        self._stop(job, "cancelled")
        await asyncio.shield(job.done)
        return self.get(agent_id)

    def stop(self):
        if self._closed:
            return
        self._closed = True
        self._queue.clear()
        for job in self._jobs.values():
            self._stop(job, "parent_end")

    async def close(self):
        self.stop()
        cancelled = False
        while self._workers:
            try:
                await asyncio.wait(tuple(self._workers))
            except asyncio.CancelledError:
                cancelled = True
        if self.workspaces and self.workspaces.policy.cleanup_success:
            for job in self._jobs.values():
                if (
                    job.lease
                    and job.lease.view.resource == "retained"
                    and job.view.status == Status.COMPLETED
                ):
                    try:
                        await self.workspaces.cleanup(job.lease.id)
                    except (ValueError, OSError):
                        self._error = True
        self._ended = self._ended or perf_counter()
        self._emit = lambda _: None
        if cancelled:
            raise asyncio.CancelledError

    def summary(self, parent_result=None):
        return totals(
            cost_of(parent_result),
            self.list(),
            (self._ended or perf_counter()) - self._created,
            self._peak,
            self._error,
        )
