"""Immutable values for explicit local memory operations."""

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)


class MemoryErrorBase(Exception):
    """Only fixed, public diagnostics. Never include private data."""


class MemoryAccessError(MemoryErrorBase):
    pass


class MemoryNotFound(MemoryErrorBase):
    pass


class RevisionConflict(MemoryErrorBase):
    pass


class MemoryStoreError(MemoryErrorBase):
    pass


class MemoryBusy(MemoryStoreError):
    pass


class MemoryValidationError(MemoryErrorBase):
    pass


class MemoryType(StrEnum):
    SEMANTIC = "semantic"
    EPISODIC = "episodic"
    PROCEDURAL = "procedural"


class MemoryScope(StrEnum):
    USER = "user"
    PROJECT = "project"


class MemoryStatus(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"
    SUPERSEDED = "superseded"


def now():
    return datetime.now(UTC)


class Snapshot(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


Identifier = Annotated[
    str, StringConstraints(strict=True, min_length=1, max_length=256, pattern=r"\S")
]
Timestamp = Annotated[AwareDatetime, Field(strict=True)]
Revision = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class MemorySource(Snapshot):
    kind: Literal["sdk", "user", "session", "confirmed"] = "sdk"
    session_id: Identifier | None = None
    entry_id: Identifier | None = None
    message_id: Identifier | None = None
    run_id: Identifier | None = None
    tool_call_id: Identifier | None = None
    created_at: Timestamp = Field(default_factory=now)

    @field_validator("session_id", "entry_id", "message_id", "run_id", "tool_call_id")
    @classmethod
    def single_line(cls, value):
        if value is not None and not value.isprintable():
            raise ValueError("Expected a printable identifier.")
        return value

    @field_validator("created_at")
    @classmethod
    def utc(cls, value):
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def reference(self) -> Self:
        ids = (self.session_id, self.entry_id, self.message_id)
        if self.kind == "session":
            if not all(ids):
                raise ValueError("Incomplete session reference.")
        elif self.kind == "confirmed":
            if any(ids) or not self.run_id or not self.tool_call_id:
                raise ValueError("Expected a confirmed tool operation.")
        elif any(ids) or self.run_id is not None or self.tool_call_id is not None:
            raise ValueError("Unexpected session reference.")
        return self

    @property
    def identity(self):
        return (
            self.kind,
            self.session_id,
            self.entry_id,
            self.message_id,
            self.run_id,
            self.tool_call_id,
        )


def distinct(sources):
    unique = {}
    for source in sources:
        unique.setdefault(source.identity, source)
    return tuple(unique.values())


def nonempty(value, *, inline=False):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("Expected nonempty text.")
    if inline and not value.isprintable():
        raise ValueError("Expected a single printable line.")
    value.encode("utf8")
    return value


class MemoryCandidate(Snapshot):
    memory_type: MemoryType
    subject: str = Field(strict=True, max_length=256, repr=False)
    content: str = Field(strict=True, repr=False)
    tags: tuple[Annotated[str, StringConstraints(strict=True, max_length=64)], ...] = (
        Field(default=(), max_length=16, repr=False)
    )
    sources: tuple[MemorySource, ...] = Field(
        default_factory=lambda: (MemorySource(),),
        min_length=1,
        max_length=32,
        repr=False,
    )

    @field_validator("tags", "sources", mode="before")
    @classmethod
    def sequence(cls, value):
        if not isinstance(value, (tuple, list)):
            raise ValueError("Expected a list or tuple.")
        return value

    @field_validator("memory_type", mode="before")
    @classmethod
    def type_name(cls, value):
        if not isinstance(value, str):
            raise ValueError("Expected a memory type.")
        return value

    @field_validator("content")
    @classmethod
    def body(cls, value):
        if len(nonempty(value).encode()) > 16384:
            raise ValueError("Memory exceeds 16 KiB.")
        return value

    @field_validator("subject")
    @classmethod
    def title(cls, value):
        return nonempty(value, inline=True).strip()

    @field_validator("tags")
    @classmethod
    def labels(cls, values):
        labels = tuple(nonempty(t, inline=True).strip() for t in values)
        if len({t.casefold() for t in labels}) != len(labels):
            raise ValueError("Duplicate tag.")
        return labels

    @field_validator("sources")
    @classmethod
    def unique(cls, values):
        return distinct(values)


class MemoryRecord(MemoryCandidate):
    id: UUID
    scope: MemoryScope
    scope_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    pinned: bool = Field(strict=True)
    status: MemoryStatus
    created_at: Timestamp
    updated_at: Timestamp
    revision: Revision

    @field_validator("created_at", "updated_at")
    @classmethod
    def utc(cls, value):
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def order(self) -> Self:
        if self.updated_at < self.created_at:
            raise ValueError("Update precedes creation.")
        return self


class MemoryResult(Snapshot):
    action: Literal[
        "added",
        "merged",
        "unchanged",
        "conflict",
        "updated",
        "archived",
        "superseded",
        "forgotten",
        "blocked",
    ]
    record: MemoryRecord | None = None


_SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
    r"|\b(?:sk[-_]|gh[pousr]_|github_pat_|glpat-|xox[baprs]-|AIza|hf_|rk-)[a-z0-9_-]{12,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"
    r"|\bbearer\s+[\w./+=~-]{8,}"
    r"|(?:api[_-]?key|password|access[_-]?token|client[_-]?secret|token)['\"]?\s*[:=]\s*['\"]?[^\s'\"]{8,}",
    re.I | re.ASCII,
)


def check_sensitive(candidate):
    fields = [candidate.subject, candidate.content, *candidate.tags]
    for source in candidate.sources:
        fields.extend(v for v in source.identity if v)
    if any(_SECRET.search(v) for v in fields):
        raise MemoryValidationError(
            "Possible credential in memory. Remove it before writing."
        )
