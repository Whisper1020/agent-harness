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
        manager.workflow_id = state.id
        self.integrating = None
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
            if job.workspace is not None:
                try:
                    grant = self.manager.check_workspace(job.role, job.workspace)
                except (OSError, ValueError):
                    raise Stop("unauthorized_grant") from None
                payload["workspace"] = grant.name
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

    async def dispatch(self, batch, base=None):
        s = self.s
        if any(j.workspace for j, _ in batch):
            try:
                rows = await self.manager.spawn_many(
                    [(j.task, j.role, ctx, j.workspace) for j, ctx in batch], _base=base
                )
            except (OSError, ValueError) as exc:
                self.check()
                safe = {
                    "write_scope_conflict",
                    "workspace_limit",
                    "dirty_repository",
                    "source_head_changed",
                    "git_failed",
                    "git_unavailable",
                }
                raise Stop(
                    str(exc) if str(exc) in safe else "workspace_setup_failed"
                ) from None
            tasks = [
                s.assign(c.agent_id, j) for c, (j, _) in zip(rows, batch, strict=True)
            ]
            for task, c in zip(tasks, rows, strict=True):
                self.check()
                s.emit("task_assigned", task)
                self.check()
                if c.workspace_id:
                    s.emit("workspace_assigned", task, reference=c.workspace_id)
                self.check()
                s.message(task, "task", task.role, task.task, task.inputs)
            children = await self.manager.wait_all([c.agent_id for c in rows])
            self.check()
            return [(s.tasks[c.agent_id], c) for c in children]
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

    async def work(
        self, jobs, *, supervised=False, base=None, integration_id=None, **extra
    ):
        s = self.s
        rows = await self.dispatch(self.prepare(jobs, **extra), base)
        produced = []
        failure = None
        for task, c in rows:
            item = None
            if c.status == Status.COMPLETED and c.answer.strip():
                item = s.commit(
                    task,
                    c.answer,
                    task.inputs,
                    truncated=c.truncated,
                    parent=task.inputs[0] if extra.get("feedback") else None,
                    child=c,
                    integration_id=integration_id,
                )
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

    async def integrate(self, step, inputs):
        from agent_harness.workspaces import IntegrationManager

        s = self.s
        pool = self.manager.workspaces
        engine = IntegrationManager(pool)
        changes = [pool.get(s.artifacts[k].workspace_id).changeset for k in inputs]
        require(all(c and c.result_commit for c in changes), "missing_changeset")
        parent = changes[0].parent_run_id

        async def apply(changes, previous=None):
            self.check()
            self.integrating = asyncio.current_task()
            try:
                row = await engine.integrate(
                    changes,
                    parent_run_id=parent,
                    workflow_id=s.id,
                    continuation=previous,
                )
            except asyncio.CancelledError:
                if self.cancelled:
                    raise Stop("cancelled", WorkflowStatus.CANCELLED) from None
                raise
            finally:
                self.integrating = None
                if engine.results and engine.results[-1] not in s.integrations:
                    s.integrations.append(engine.results[-1])
            self.check()
            s.emit(
                "integration_finished", status=row.status, reference=row.workspace_id
            )
            return row

        result = await apply(changes)
        if (
            result.conflict
            and step.rework
            and not s.reworked
            and pool.policy.max_rework
        ):
            budget(
                s.remaining >= 2 and s.stage + 2 <= s.policy.max_collaboration_rounds,
                "rework_budget",
            )
            budget(s.policy.max_feedback_rounds >= 1, "feedback_limit")
            index = next(
                i
                for i, c in enumerate(changes)
                if c.changeset_id == result.conflict.changeset_id
            )
            w = step.workers[index]
            source = s.artifacts[inputs[index]]
            task = s.tasks[changes[index].agent_id]
            note = (
                "Integration "
                + result.status
                + " on "
                + ", ".join(result.conflict.files)
                + ". Read current files, preserve prior integrated work, then resolve your assignment."
            )
            require(len(note) <= s.policy.max_message_chars, "message_size")
            s.reworked = True
            message = s.message(
                task, "feedback", w.role, note, (source.artifact_id,), host=True
            )
            s.emit("feedback_requested", task, reference=message.message_id)
            self.stage()
            revised = await self.work(
                [Job(w.role, w.task, (source.artifact_id,), workspace=w.workspace)],
                base=result.commit,
                feedback=note,
                integration_id=result.workspace_id,
            )
            item = s.artifacts[revised[0]]
            replacement = pool.get(item.workspace_id).changeset
            require(replacement and replacement.result_commit, "missing_revision")
            inputs = (*inputs[:index], *revised, *inputs[index + 1 :])
            result = await apply([replacement, *changes[index + 1 :]], result)
        require(result.status == "completed", "integration_" + result.status)
        return inputs, result.workspace_id

    async def static(self, spec):
        ids = ()
        for step in spec.steps if isinstance(spec, Pipeline) else (spec,):
            self.stage()
            integration_id = None
            if isinstance(step, Parallel):
                if step.integrate:
                    pool = self.manager.workspaces
                    require(
                        pool
                        and pool.policy.allow_integration
                        and all(
                            w.workspace in pool.grants
                            and pool.grants[w.workspace].mode == "worktree"
                            for w in step.workers
                        ),
                        "integration_not_authorized",
                    )
                budget(len(step.workers) + 1 <= self.s.remaining, "run_limit")
                inputs = await self.work(
                    [
                        Job(w.role, w.task, ids, w.optional, w.workspace)
                        for w in step.workers
                    ]
                )
                require(inputs, "no_worker_result")
                if step.integrate:
                    inputs, integration_id = await self.integrate(step, inputs)
                step = step.aggregator
                self.stage()
            else:
                inputs = ids
            new = await self.work(
                [Job(step.role, step.task, inputs, step.optional, step.workspace)],
                integration_id=integration_id,
            )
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
        if self._active.integrating:
            self._active.integrating.cancel()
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
