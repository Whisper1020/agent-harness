"""Trusted workflow definitions and a separate, closed model decision language."""

import json
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from agent_harness.subagents import SubagentConfig

Role = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
Text = Annotated[str, Field(pattern=r"\S", max_length=16000)]
IDs = Annotated[
    tuple[Annotated[str, Field(pattern=r"^a_[a-f0-9]{32}$")], ...], Field(max_length=32)
]
Edge = tuple[Role, Role]


class Strict(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )


class Spec(Strict):
    @field_validator("*", mode="before")
    @classmethod
    def sequence(cls, v):
        return tuple(v) if isinstance(v, list) else v


class AgentRegistry(Spec):
    roles: tuple[SubagentConfig, ...] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def unique(self):
        if len(self.names) != len(self.roles):
            raise ValueError("Duplicate role")
        return self

    @property
    def names(self):
        return frozenset(r.name for r in self.roles)

    @classmethod
    def standard(cls):
        return cls(
            roles=tuple(
                SubagentConfig(
                    name=name,
                    prompt=prompt
                    + (
                        " For JSON workflow tasks, analyze the supplied case and write a routing recommendation. "
                        "A delegate or handoff JSON object is an allowed read-only proposal for the host to evaluate. "
                        "You cannot call another agent, grant permission or take any action yourself."
                    ),
                    tools=(),
                )
                for name, prompt in {
                    "supervisor": "Coordinate specialists. Follow the decision contract exactly.",
                    "researcher": "Extract relevant evidence and cite its source.",
                    "analyst": "Analyze supplied evidence and check calculations.",
                    "reviewer": "Check correctness and request specific fixes when needed.",
                    "writer": "Write a concise final response grounded in the supplied data.",
                    "aggregator": "Combine independent results in the given order.",
                    "general": "Solve the assigned task.",
                }.items()
            )
        )


class WorkflowPolicy(Strict):
    max_agent_runs: int = Field(default=12, ge=1, le=32)
    max_collaboration_rounds: int = Field(default=8, ge=1, le=32)
    max_concurrency: int = Field(default=3, ge=1, le=16)
    max_handoffs: int = Field(default=6, ge=0, le=31)
    max_feedback_rounds: int = Field(default=2, ge=0, le=31)
    workflow_timeout_seconds: float = Field(default=300, gt=0, le=3600)
    max_artifact_chars: int = Field(default=3000, ge=1, le=16000)
    max_message_chars: int = Field(default=4000, ge=1, le=16000)
    repair_decision: bool = True


class WorkflowStep(Spec):
    role: Role
    task: Text
    optional: bool = False
    workspace: Role | None = None


class Parallel(Spec):
    workers: tuple[WorkflowStep, ...] = Field(min_length=1, max_length=31)
    aggregator: WorkflowStep
    integrate: bool = False
    rework: bool = False

    @model_validator(mode="after")
    def required(self):
        if self.rework and not self.integrate:
            raise ValueError("Rework requires integration.")
        if self.integrate and (
            self.aggregator.workspace
            or any(not w.workspace or w.optional for w in self.workers)
        ):
            raise ValueError(
                "Integration requires mandatory workspace workers and a read-only aggregator."
            )
        if self.aggregator.optional:
            raise ValueError("Aggregator is required")
        return self

    @property
    def roles(self):
        return {s.role for s in (*self.workers, self.aggregator)}


class Pipeline(Spec):
    steps: tuple[WorkflowStep | Parallel, ...] = Field(min_length=1, max_length=32)

    @property
    def roles(self):
        return set().union(
            *({s.role} if isinstance(s, WorkflowStep) else s.roles for s in self.steps)
        )


class Supervisor(Spec):
    workers: tuple[Role, ...] = Field(min_length=1, max_length=15)
    workspaces: tuple[Role, ...] = Field(default=(), max_length=32)
    required: tuple[Role, ...] = Field(default=(), max_length=15)

    @model_validator(mode="after")
    def roster(self):
        if (
            "supervisor" in self.workers
            or not set(self.required) <= set(self.workers)
            or len(set(self.workers)) != len(self.workers)
        ):
            raise ValueError("Invalid worker roster")
        return self

    @property
    def roles(self):
        return {"supervisor", *self.workers}


class Handoff(Spec):
    start: Role
    edges: tuple[Edge, ...] = Field(max_length=256)
    finishers: tuple[Role, ...] = Field(min_length=1, max_length=16)
    feedback_edges: tuple[Edge, ...] = Field(default=(), max_length=256)

    @model_validator(mode="after")
    def routes(self):
        if (
            any(
                (b, a) not in self.edges or (b, a) in self.feedback_edges
                for a, b in self.feedback_edges
            )
            or not set(self.feedback_edges) <= set(self.edges)
            or any(a == b for a, b in self.edges)
        ):
            raise ValueError("Invalid route")
        return self

    @property
    def roles(self):
        return {self.start, *self.finishers, *(r for edge in self.edges for r in edge)}


WorkflowSpec = Pipeline | Parallel | Supervisor | Handoff


class Assignment(Strict):
    workspace: Role | None = None
    role: Role
    task: Text
    artifact_ids: IDs = ()


class Delegate(Strict):
    action: Literal["delegate"]
    tasks: tuple[Assignment, ...] = Field(min_length=1, max_length=32)


class Finish(Strict):
    action: Literal["finish"]
    answer: Text
    artifact_ids: IDs = ()


class Fail(Strict):
    action: Literal["fail"]
    reason: Text


class Transfer(Strict):
    action: Literal["handoff"]
    next_role: Role
    task: Text
    artifact_ids: IDs = ()
    message: Text
    artifact: Text | None = None


SupervisorDecision = Annotated[Delegate | Finish | Fail, Field(discriminator="action")]
HandoffDecision = Annotated[Transfer | Finish | Fail, Field(discriminator="action")]
_DECODERS = {
    Supervisor: TypeAdapter(SupervisorDecision),
    Handoff: TypeAdapter(HandoffDecision),
}


def parse_decision(spec, answer):
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return data

    # JSON mode permits arrays for immutable tuples. Reject duplicate keys first.
    json.loads(answer, object_pairs_hook=unique)
    return _DECODERS[type(spec)].validate_json(answer)
