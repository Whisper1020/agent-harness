"""Host grants are selected by name, never constructed from model output."""

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from time import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
Location = Annotated[str, Field(min_length=1, max_length=512)]
WorkspaceMode = Literal["readonly", "shared", "worktree"]


class Settings(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )

    @field_validator("*", mode="before")
    @classmethod
    def tuples(cls, v):
        return tuple(v) if isinstance(v, list) else v


class WorkspaceSpec(Settings):
    name: Name
    role: Name = "developer"
    mode: WorkspaceMode = "readonly"
    run_tests: bool = False
    files: tuple[Location, ...] = Field(default=(), max_length=64)
    directories: tuple[Location, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def valid(self):
        if (self.mode == "readonly") == bool(self.files or self.directories):
            raise ValueError(
                "Writable grants require explicit paths; read-only grants cannot write."
            )
        return self

    def instruction(self):
        return f"Workspace {self.mode}. Writable files {self.files!r}, directory trees {self.directories!r}. Read existing files before editing. No delegation or shell."


class WorkspacePolicy(Settings):
    enabled: bool = False
    grants: tuple[WorkspaceSpec, ...] = Field(default=(), max_length=32)
    max_workspaces: int = Field(default=6, ge=1, le=32)
    allow_integration: bool = False
    max_rework: int = Field(default=0, ge=0, le=1)
    test_command: str | None = Field(default=None, pattern=r"\S", max_length=4096)
    test_timeout: float = Field(default=30, gt=0, le=300)
    cleanup_success: bool = False

    @model_validator(mode="after")
    def valid(self):
        if len({g.name for g in self.grants}) != len(self.grants):
            raise ValueError("Duplicate workspace grant.")
        if self.allow_integration and not self.test_command:
            raise ValueError("Integration requires a trusted test command.")
        return self


class WorkspaceStatus(StrEnum):
    CREATING = "creating"
    ASSIGNED = "assigned"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"


@dataclass(frozen=True)
class FileChangeRecord:
    workspace_id: str
    agent_id: str
    run_id: str | None
    workflow_id: str | None
    path: str
    operation: str
    before: str | None
    after: str | None
    outcome: str
    reason: str | None
    seconds: float
    created_at: float = field(default_factory=time)


@dataclass(frozen=True)
class TestReport:
    status: str
    code: int | None
    seconds: float
    output: str = ""


@dataclass(frozen=True)
class ChangeSet:
    changeset_id: str
    workspace_id: str
    agent_id: str
    parent_run_id: str
    workflow_id: str | None
    repository: str
    base_commit: str
    result_commit: str | None
    branch: str
    changed_files: tuple[str, ...]
    fingerprint: str
    status: str
    test: TestReport | None = None


@dataclass(frozen=True)
class ConflictReport:
    changeset_id: str
    commit: str
    files: tuple[str, ...]
    applied: tuple[str, ...]
    kind: str = "text"


@dataclass(frozen=True)
class IntegrationResult:
    workspace_id: str
    status: str
    base_commit: str
    branch: str
    commit: str
    applied: tuple[str, ...]
    conflict: ConflictReport | None = None
    test: TestReport | None = None
    reason: str | None = None
    source_head: str | None = None
    git_seconds: float = 0

    @property
    def partial(self):
        return bool(self.applied) and self.status != "completed"


@dataclass(frozen=True)
class WorkspaceHandle:
    workspace_id: str
    parent_run_id: str
    workflow_id: str | None
    agent_id: str
    spec: WorkspaceSpec
    root: Path
    status: WorkspaceStatus = WorkspaceStatus.CREATING
    created_at: float = field(default_factory=time)
    ended_at: float | None = None
    child_run_id: str | None = None
    base_commit: str | None = None
    branch: str | None = None
    changes: tuple[FileChangeRecord, ...] = ()
    changeset: ChangeSet | None = None
    resource: str = "active"
    error: str | None = None
    git_seconds: float = 0
    test: TestReport | None = None

    @property
    def confirmed(self):
        return tuple(c for c in self.changes if c.outcome == "written")
