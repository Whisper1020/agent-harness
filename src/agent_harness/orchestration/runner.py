"""One Workflow, one SDK scope. All queueing and worker lifetimes belong to Phase 18."""

import asyncio
import json
from copy import deepcopy
from time import perf_counter

from agent_harness.agent.progress import check_callback
from agent_harness.subagents import Status

from .dynamic import handoff, supervise
from .specs import Handoff, Parallel, Pipeline, Supervisor, WorkflowPolicy, WorkflowSpec
from .state import SharedState, Stop, budget, require
from .types import Job, WorkflowResult, WorkflowStatus


class Execution:
    def __init__(self, manager, state):
        self.manager = manager
        self.s = state
        self.cancelled = False
        self.deadline = perf_counter() + state.policy.workflow_timeout_seconds

    def check(self):
        if self.cancelled:
            raise Stop("cancelled", WorkflowStatus.CANCELLED)
        if perf_counter() >= self.deadline:
            raise Stop("workflow_timeout", WorkflowStatus.TIMEOUT)

    def stage(self):
        self.check()
        budget(self.s.stage < self.s.policy.max_collaboration_rounds, "round_limit")
        self.s.stage += 1
        self.s.emit("stage_started")

    def prepare(self, jobs, *, preview=None, next_stage=False, **extra):
        self.check()
        s = self.s
        budget(len(jobs) <= s.remaining, "run_limit")
        batch = []
        for job in jobs:
            require(job.role in s.workflow.roles, "unauthorized_role")
            require(len(job.task) <= s.policy.max_message_chars, "message_size")
            artifacts = s.refs(job.ids)
            if preview is not None:
                artifacts.append(preview)
            payload = dict(
                goal=s.goal,
                stage=s.stage + int(next_stage),
                artifacts=[
                    dict(
                        id=a.artifact_id,
                        role=a.producer_role,
                        version=a.version,
                        content=a.content,
                    )
                    for a in artifacts
                ],
                **extra,
            )
            context = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            require(
                len(context) <= self.manager.policy.max_context_chars, "context_budget"
            )
            require(len(job.task) <= self.manager.policy.max_task_chars, "task_budget")
            try:
                self.manager.validate_spawn(job.task, role=job.role, context=context)
            except ValueError:
                raise Stop("assignment_refused") from None
            batch.append((job, context))
        return batch

    async def dispatch(self, batch):
        s = self.s
        ids = []
        for job, context in batch:
            self.check()
            try:
                child = await self.manager.spawn(
                    job.task, role=job.role, context=context
                )
            except BaseException as exc:
                # Registration may have succeeded before the SDK returned the ID.
                # This scope has only one producer and one outstanding spawn.
                for row in self.manager.list():
                    if row.agent_id not in s.tasks:
                        s.assign(row.agent_id, job)
                if not isinstance(exc, Exception):
                    raise
                self.check()
                raise Stop("dispatch_failed") from None
            task = s.assign(child.agent_id, job)
            ids.append(child.agent_id)
            s.emit("task_assigned", task)
            self.check()
            s.message(task, "task", job.role, job.task, job.ids)
        self.check()
        rows = await self.manager.wait_all(ids)
        self.check()
        return [(s.tasks[c.agent_id], c) for c in rows]

    async def work(self, jobs, *, supervised=False, **extra):
        s = self.s
        rows = await self.dispatch(self.prepare(jobs, **extra))
        produced = []
        failure = None
        for task, c in rows:
            item = None
            if c.status == Status.COMPLETED and c.answer.strip():
                item = s.commit(task, c.answer, task.inputs, truncated=c.truncated)
            ok = item and not item.truncated
            reason = (
                "incomplete_artifact"
                if item
                else c.reason
                if c.status != Status.COMPLETED
                else "empty_result"
            )
            if ok:
                produced.append(item.artifact_id)
            elif not task.optional and not supervised:
                failure = failure or reason
            if c.reason in ("execution_unknown", "tool_timeout"):
                failure = "uncertain_execution"
            s.message(
                task,
                "result" if ok else "status",
                "supervisor" if supervised else "@runner",
                "completed" if ok else reason,
                (item.artifact_id,) if ok else (),
            )
        if failure:
            raise Stop(failure)
        return tuple(produced)

    async def static(self, spec):
        ids = ()
        for step in spec.steps if isinstance(spec, Pipeline) else (spec,):
            self.stage()
            if isinstance(step, Parallel):
                budget(len(step.workers) + 1 <= self.s.remaining, "run_limit")
                inputs = await self.work(
                    [Job(w.role, w.task, ids, w.optional) for w in step.workers]
                )
                require(inputs, "no_worker_result")
                step = step.aggregator
                self.stage()
            else:
                inputs = ids
            new = await self.work([Job(step.role, step.task, inputs, step.optional)])
            ids = new or ids
        require(ids, "no_result")
        self.s.final = self.s.artifacts[ids[0]]

    async def execute(self):
        s = self.s
        s.emit("workflow_started")
        self.check()
        require(s.workflow.roles <= s.registry.names, "unregistered_role")
        if isinstance(s.workflow, Supervisor):
            await supervise(self, s.workflow)
        elif isinstance(s.workflow, Handoff):
            await handoff(self, s.workflow)
        else:
            await self.static(s.workflow)
        self.check()
        require(s.final and not s.final.truncated, "no_result")


class WorkflowRunner:
    def __init__(self, agent, *, policy: WorkflowPolicy = WorkflowPolicy()):
        self.agent = agent
        self.policy = WorkflowPolicy.model_validate(policy.model_dump())
        self._active = None
        self.last_result = None

    def cancel(self):
        """Request orderly cancellation on the executing loop."""
        if self._active is None or self._active.cancelled:
            return False
        self._active.cancelled = True
        self._active.manager.stop()
        return True

    async def run(
        self, workflow: WorkflowSpec, task: str, *, on_event=None
    ) -> WorkflowResult:
        check_callback(on_event)
        if self._active is not None:
            from agent_harness.agent.errors import AgentBusyError

            raise AgentBusyError("Workflow is busy.")
        if not isinstance(task, str) or not task.strip() or len(task) > 16000:
            raise ValueError("Invalid workflow goal")
        if type(workflow) not in (Pipeline, Parallel, Supervisor, Handoff):
            raise ValueError("Invalid workflow")
        workflow = type(workflow).model_validate(workflow.model_dump())
        start = perf_counter()
        status, error = WorkflowStatus.COMPLETED, None
        cancelled = None
        unsubscribe = None
        try:
            async with self.agent.delegation(
                max_concurrency=self.policy.max_concurrency
            ) as manager:
                s = SharedState(manager, workflow, task, self.policy, on_event)
                self.last_result = None
                self._active = execution = Execution(manager, s)
                unsubscribe = self.agent.subscribe(s.observe)
                async with asyncio.timeout(self.policy.workflow_timeout_seconds):
                    try:
                        await execution.execute()
                    except Stop:
                        raise
                    except Exception:
                        # Preserve partial results and costs without leaking task data.
                        raise Stop("workflow_error") from None
        except Stop as exc:
            status, error = exc.status, exc.code
        except TimeoutError:
            status, error = WorkflowStatus.TIMEOUT, "workflow_timeout"
        except asyncio.CancelledError as exc:
            if unsubscribe is None:
                raise
            status, error = WorkflowStatus.CANCELLED, "cancelled"
            cancelled = exc
        finally:
            if unsubscribe:
                unsubscribe()
                self._active = None
        tree = manager.summary()
        s.emit("workflow_" + status.value, status=status)
        result = s.snapshot(tree, status, error, perf_counter() - start)
        self.last_result = deepcopy(result)
        if cancelled:
            raise cancelled
        return result
