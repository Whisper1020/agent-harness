"""Single-writer ledger. Workers only see serialized projections."""

from dataclasses import replace
from time import time
from uuid import uuid4

from agent_harness.agent.progress import notify
from agent_harness.subagents import Status, SubagentEvent

from .specs import AgentRegistry
from .types import (
    Artifact,
    CollaborationMessage,
    Decision,
    Transition,
    WorkflowEvent,
    WorkflowResult,
    WorkflowStatus,
    WorkflowTask,
)


class Stop(Exception):
    def __init__(self, code, status=WorkflowStatus.FAILED):
        self.code = code
        self.status = status
        super().__init__(code)


def require(condition, code):
    if not condition:
        raise Stop(code)


def budget(condition, code):
    if not condition:
        raise Stop(code, WorkflowStatus.BUDGET_EXHAUSTED)


class SharedState:
    def __init__(self, manager, workflow, goal, policy, callback):
        self.id = uuid4().hex
        self.workflow = workflow
        self.goal = goal
        self.policy = policy
        self.registry = AgentRegistry(roles=manager.policy.roles)
        self.limit = min(policy.max_agent_runs, manager.policy.max_subagents_per_run)
        self.size = min(policy.max_artifact_chars, manager.policy.max_result_chars)
        self.callback = callback
        self.stage = 0
        self.owner = None
        self.tasks: dict[str, WorkflowTask] = {}
        self.artifacts: dict[str, Artifact] = {}
        self.messages: list[CollaborationMessage] = []
        self.decisions: list[Decision] = []
        self.handoffs: list[Transition] = []
        self.events: list[WorkflowEvent] = []
        self.final = None
        self.integrations = []
        self.reworked = False

    @property
    def remaining(self):
        return self.limit - len(self.tasks)

    def emit(self, kind, task=None, *, reference=None, status=None):
        event = WorkflowEvent(
            self.id,
            kind,
            time(),
            self.stage,
            task.workflow_task_id if task else None,
            task.role if task else self.owner,
            task.subagent_id if task else None,
            task.child_run_id if task else None,
            status or (task.status if task else None),
            reference,
        )
        self.events.append(event)
        notify(self.callback, event)

    def assign(self, agent_id, job):
        task = self.tasks[agent_id] = WorkflowTask(
            uuid4().hex, job.role, self.stage, job.task, agent_id, job.ids, job.optional
        )
        return task

    def observe(self, event):
        if (
            not isinstance(event, SubagentEvent)
            or event.agent_id not in self.tasks
            or event.kind == "progress"
        ):
            return
        task = self.tasks[event.agent_id] = replace(
            self.tasks[event.agent_id],
            child_run_id=event.child_run_id,
            status=event.status,
            reason=event.reason,
        )
        self.emit("agent_started" if event.kind == "started" else "agent_ended", task)

    def refs(self, ids, visible=None):
        require(
            len(set(ids)) == len(ids)
            and all(
                k in self.artifacts and (visible is None or k in visible) for k in ids
            ),
            "invalid_reference",
        )
        require(
            all(not self.artifacts[k].truncated for k in ids), "incomplete_artifact"
        )
        return [self.artifacts[k] for k in ids]

    def message(self, task, kind, recipient, content, ids=(), *, host=False):
        require(self.tasks.get(task.subagent_id) == task, "unknown_sender")
        require(
            recipient in self.workflow.roles or recipient == "@runner",
            "invalid_recipient",
        )
        self.refs(ids)
        require(len(content) <= self.policy.max_message_chars, "message_size")
        msg = CollaborationMessage(
            uuid4().hex,
            self.id,
            "@runner" if host or kind == "task" else task.role,
            recipient,
            kind,
            content,
            tuple(ids),
            task.workflow_task_id,
            time(),
        )
        self.messages.append(msg)
        self.emit("message_delivered", task, reference=msg.message_id)
        return msg

    def draft(self, task, text, sources, *, truncated=False, parent=None):
        require(
            self.tasks.get(task.subagent_id) == task
            and task.status == Status.COMPLETED
            and task.child_run_id
            and text.strip(),
            "invalid_result",
        )
        require(
            not any(
                a.workflow_task_id == task.workflow_task_id
                for a in self.artifacts.values()
            ),
            "duplicate_result",
        )
        self.refs(sources)
        require(
            not parent
            or (
                parent in sources and self.artifacts[parent].producer_role == task.role
            ),
            "invalid_revision",
        )
        return Artifact(
            "a_" + uuid4().hex,
            self.id,
            task.role,
            task.workflow_task_id,
            task.child_run_id,
            text[: self.size],
            time(),
            tuple(sources),
            truncated or len(text) > self.size,
            self.artifacts[parent].version + 1 if parent else 1,
            parent,
        )

    def commit(
        self,
        task,
        text,
        sources,
        *,
        truncated=False,
        parent=None,
        child=None,
        integration_id=None,
    ):
        item = self.draft(task, text, sources, truncated=truncated, parent=parent)
        if child:
            item = replace(
                item,
                workspace_id=child.workspace_id,
                changeset_id=child.changeset_id,
                writes=child.writes,
                integration_id=integration_id,
            )
        return self.publish(task, item)

    def publish(self, task, item):
        self.artifacts[item.artifact_id] = item
        self.emit("artifact_committed", task, reference=item.artifact_id)
        return item

    def snapshot(self, tree, status, error, elapsed):
        # Reconcile queued cancellations and setup failures even without a RunStart.
        tasks = tuple(
            replace(
                self.tasks[c.agent_id],
                status=c.status,
                child_run_id=c.child_run_id,
                reason=c.reason,
            )
            for c in tree.children
        )
        final = self.final if status == WorkflowStatus.COMPLETED else None
        return WorkflowResult(
            self.id,
            type(self.workflow).__name__.lower(),
            status,
            final.content if final else None,
            final.artifact_id if final else None,
            tasks,
            tuple(self.artifacts.values()),
            tuple(self.messages),
            tuple(self.decisions),
            tuple(self.handoffs),
            tuple(self.events),
            self.owner,
            self.stage,
            self.remaining,
            tuple(self.integrations),
            tree,
            elapsed,
            error,
        )
