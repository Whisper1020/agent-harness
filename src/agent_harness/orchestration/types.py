"""Value snapshots. Diagnostic export omits all application and model prose."""

from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Literal

from agent_harness.core.messages import Usage
from agent_harness.subagents import Status, TaskTree
from agent_harness.workspaces.types import IntegrationResult


@dataclass(frozen=True)
class Job:
    role: str
    task: str
    ids: tuple[str, ...] = ()
    optional: bool = False
    workspace: str | None = None


@dataclass(frozen=True)
class RoleCost:
    calls: int
    http: int | None
    missing: int
    total: Usage | None
    known: Usage | None
    summary_calls: int
    cumulative_seconds: float


class WorkflowStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    BUDGET_EXHAUSTED = "budget_exhausted"


MessageKind = Literal["task", "result", "feedback", "status", "handoff"]
EventKind = Literal[
    "workspace_assigned",
    "integration_finished",
    "workflow_started",
    "stage_started",
    "task_assigned",
    "agent_started",
    "agent_ended",
    "artifact_committed",
    "message_delivered",
    "decision_validated",
    "decision_rejected",
    "handoff_committed",
    "feedback_requested",
    "workflow_completed",
    "workflow_failed",
    "workflow_cancelled",
    "workflow_timeout",
    "workflow_budget_exhausted",
]


@dataclass(frozen=True)
class WorkflowEvent:
    workflow_id: str
    kind: EventKind
    created_at: float
    stage: int
    workflow_task_id: str | None = None
    role: str | None = None
    subagent_id: str | None = None
    child_run_id: str | None = None
    status: str | None = None
    reference: str | None = None


@dataclass(frozen=True)
class WorkflowTask:
    workflow_task_id: str
    role: str
    stage: int
    task: str
    subagent_id: str
    inputs: tuple[str, ...]
    optional: bool = False
    child_run_id: str | None = None
    status: Status = Status.PENDING
    reason: str | None = None


@dataclass(frozen=True)
class Artifact:
    artifact_id: str
    workflow_id: str
    producer_role: str
    workflow_task_id: str
    child_run_id: str
    content: str
    created_at: float
    sources: tuple[str, ...]
    truncated: bool = False
    version: int = 1
    parent_artifact_id: str | None = None
    artifact_type: str = "text"
    workspace_id: str | None = None
    changeset_id: str | None = None
    integration_id: str | None = None
    writes: int = 0


@dataclass(frozen=True)
class CollaborationMessage:
    message_id: str
    workflow_id: str
    sender: str
    recipient: str
    message_type: MessageKind
    content: str
    artifact_ids: tuple[str, ...]
    related_task_id: str
    created_at: float


@dataclass(frozen=True)
class Decision:
    workflow_task_id: str
    action: str
    accepted: bool
    error: str | None = None


@dataclass(frozen=True)
class Transition:
    workflow_task_id: str
    sender: str
    recipient: str
    artifact_ids: tuple[str, ...]
    feedback: bool


@dataclass(frozen=True)
class WorkflowResult:
    workflow_id: str
    mode: str
    status: WorkflowStatus
    final_answer: str | None
    final_artifact_id: str | None
    tasks: tuple[WorkflowTask, ...]
    artifacts: tuple[Artifact, ...]
    messages: tuple[CollaborationMessage, ...]
    decisions: tuple[Decision, ...]
    handoffs: tuple[Transition, ...]
    events: tuple[WorkflowEvent, ...]
    current_owner: str | None
    rounds: int
    remaining_runs: int
    integrations: tuple[IntegrationResult, ...]
    task_tree: TaskTree
    wall_seconds: float
    error: str | None

    @property
    def agent_run_count(self):
        return sum(t.child_run_id is not None for t in self.tasks)

    @property
    def handoff_count(self):
        return len(self.handoffs)

    @property
    def feedback_rounds(self):
        return sum(m.message_type == "feedback" for m in self.messages)

    @property
    def usage(self):
        return self.task_tree.total

    @property
    def role_costs(self):
        from agent_harness.subagents.manager import totals
        from agent_harness.subagents.types import RunCost

        # Same missing-field rules as TaskTree. No extra model requests.
        costs = {}
        for role in dict.fromkeys(t.role for t in self.tasks):
            children = tuple(c for c in self.task_tree.children if c.role == role)
            group = totals(RunCost(), children, 0, 0, False)
            costs[role] = RoleCost(
                group.calls,
                group.http,
                group.missing,
                group.total,
                group.known,
                sum(c.cost.summary_calls for c in children),
                group.cumulative_seconds,
            )
        return costs

    def trace(self):
        def metadata(item):
            return {
                k: v for k, v in asdict(item).items() if k not in ("content", "task")
            }

        tree = self.task_tree
        return dict(
            workflow_id=self.workflow_id,
            integrations=[
                dict(
                    workspace_id=i.workspace_id,
                    status=i.status,
                    applied=i.applied,
                    git_seconds=i.git_seconds,
                    test_status=i.test.status if i.test else None,
                    test_seconds=i.test.seconds if i.test else None,
                )
                for i in self.integrations
            ],
            mode=self.mode,
            status=self.status,
            final_artifact_id=self.final_artifact_id,
            error=self.error,
            wall_seconds=self.wall_seconds,
            rounds=self.rounds,
            remaining_runs=self.remaining_runs,
            current_owner=self.current_owner,
            agent_run_count=self.agent_run_count,
            feedback_rounds=self.feedback_rounds,
            handoff_count=self.handoff_count,
            **{
                k: [metadata(i) for i in getattr(self, k)]
                for k in (
                    "tasks",
                    "artifacts",
                    "messages",
                    "decisions",
                    "handoffs",
                    "events",
                )
            },
            calls=tree.calls,
            http=tree.http,
            missing=tree.missing,
            peak=tree.peak,
            cumulative_seconds=tree.cumulative_seconds,
            usage=tree.total.model_dump() if tree.total else None,
            known=tree.known.model_dump() if tree.known else None,
            requests=[
                dict(
                    subagent_id=c.agent_id,
                    child_run_id=c.child_run_id,
                    role=c.role,
                    summary=r.summary,
                    seconds=r.seconds,
                    http=r.http,
                    usage=r.usage.model_dump() if r.usage else None,
                )
                for c in tree.children
                for r in c.cost.requests
            ],
        )
