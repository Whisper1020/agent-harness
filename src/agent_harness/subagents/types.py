"""Trusted configuration and immutable public snapshots."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_harness.core.messages import Usage


class _Settings(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )


class SubagentConfig(_Settings):
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    prompt: str = Field(min_length=1, max_length=4096)
    tools: tuple[Annotated[str, Field(min_length=1, max_length=128)], ...] = Field(
        default=("read",), max_length=64
    )
    max_turns: int = Field(default=10, ge=1, le=100)
    max_tokens: int = Field(default=4096, ge=1, le=65536)

    @field_validator("tools", mode="before")
    @classmethod
    def sequence(cls, value):
        return tuple(value) if isinstance(value, list) else value


class SubagentPolicy(_Settings):
    enabled: bool = False
    max_subagents_per_run: int = Field(default=6, ge=1, le=32)
    max_concurrency: int = Field(default=3, ge=1, le=16)
    child_max_turns: int = Field(default=10, ge=1, le=100)
    child_timeout_seconds: float = Field(default=120, gt=0, le=1800)
    max_task_chars: int = Field(default=4000, ge=1, le=16000)
    max_context_chars: int = Field(default=4000, ge=0, le=16000)
    max_result_chars: int = Field(default=3000, ge=1, le=16000)
    roles: tuple[SubagentConfig, ...] = Field(
        default=(
            SubagentConfig(
                name="general",
                prompt="Solve the assigned task and report a concise result.",
            ),
            SubagentConfig(
                name="researcher",
                prompt="Inspect authorized sources. Summarize findings with evidence.",
            ),
            SubagentConfig(
                name="reviewer",
                prompt="Review the supplied material for concrete issues. Cite evidence.",
            ),
        ),
        min_length=1,
        max_length=16,
    )

    @field_validator("roles", mode="before")
    @classmethod
    def sequence(cls, value):
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def unique_roles(self):
        if len({role.name for role in self.roles}) != len(self.roles):
            raise ValueError("Duplicate subagent role.")
        return self


class Status(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"
    FAILED = "failed"


@dataclass(frozen=True)
class RequestCost:
    summary: bool
    seconds: float
    http: int | None
    usage: Usage | None


@dataclass(frozen=True)
class RunCost:
    calls: int = 0
    http: int | None = 0
    main: Usage | None = None
    summary: Usage | None = None
    summary_calls: int = 0
    missing: int = 0
    model_seconds: float = 0
    tools: int = 0
    turns: int = 0
    requests: tuple[RequestCost, ...] = ()


@dataclass(frozen=True)
class SubagentResult:
    agent_id: str
    parent_run_id: str
    role: str
    created: float
    tool_call_id: str | None = None
    child_run_id: str | None = None
    status: Status = Status.PENDING
    started: float | None = None
    ended: float | None = None
    reason: str | None = None
    answer: str = ""
    truncated: bool = False
    collected: bool = False
    cost: RunCost = RunCost()
    workspace_id: str | None = None
    changeset_id: str | None = None
    writes: int = 0

    @property
    def queue_seconds(self):
        return (self.started or self.ended or self.created) - self.created

    @property
    def execution_seconds(self):
        return (self.ended - self.started) if self.started and self.ended else 0.0


@dataclass(frozen=True)
class TaskTree:
    parent: RunCost
    children: tuple[SubagentResult, ...]
    total: Usage | None
    known: Usage | None
    calls: int
    http: int | None
    missing: int
    wall_seconds: float
    peak: int
    journal_error: bool

    @property
    def cumulative_seconds(self):
        return sum(child.execution_seconds for child in self.children)

    def describe(self):
        tokens = (
            f"{self.total.input_tokens}/{self.total.output_tokens}"
            if self.total
            else "?"
        )
        return f"Tree children={len(self.children)} peak={self.peak} calls={self.calls} HTTP={self.http} tokens(in/out)={tokens} missing={self.missing} wall={self.wall_seconds:.2f}s"


@dataclass(frozen=True)
class SubagentEvent:
    parent_run_id: str
    agent_id: str
    child_run_id: str | None
    role: str
    status: Status
    kind: str
    reason: str | None = None
    calls: int = 0
    phase: str | None = None
    turn: int | None = None

    def describe(self):
        detail = (
            f" ({self.reason})" if self.reason and self.reason != self.status else ""
        )
        return f"[Subagent {self.agent_id[:8]}] {self.role} {self.status}{detail} calls={self.calls}"
