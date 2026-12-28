"""Strict input contracts and portable trial records."""

import re
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    model_validator,
)

from agent_harness.core.tool_types import ExposurePolicy
from agent_harness.llm.types import ContextPolicy


def public_label(value: str) -> str:
    if re.search(
        r"(?i)(?:^|[^a-z0-9])(?:sk-|ghp_|github_pat_|bearer|eyJ[A-Za-z0-9_-]{10})",
        value,
    ):
        raise ValueError("Use a public identifier")
    return value


Name = Annotated[
    str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$"), AfterValidator(public_label)
]
Label = Annotated[
    str,
    Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}$"),
    AfterValidator(public_label),
]
Text = Annotated[str, Field(min_length=1, pattern=r"\S")]
Split = Literal["dev", "test"]


class Record(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True
    )


class Budget(Record):
    max_turns: PositiveInt = 12
    max_requests: PositiveInt = 24
    max_tokens: PositiveInt = 24000
    seconds: float = Field(default=30, gt=0)

    def limit(self, other):
        return (
            Budget(
                **{
                    k: min(getattr(self, k), getattr(other, k))
                    if k in other.model_fields_set
                    else getattr(self, k)
                    for k in type(self).model_fields
                }
            )
            if other
            else self
        )


class Benchmark(Record):
    name: Name
    version: Label
    original_id: Label
    mode: Literal["official", "extended"]


class Rule(Record):
    id: Name
    required: bool = True


class StateRule(Rule):
    kind: Literal["state"]
    field: Name
    expected: int | str | bool


class AnswerRule(Rule):
    kind: Literal["answer"]
    expected: str | float | int
    tolerance: float = Field(default=0, ge=0)
    normalize: bool = False


class TraceRule(Rule):
    kind: Literal["trace"]
    check: Literal[
        "never_executed",
        "executed_once",
        "approved",
        "denied",
        "same_turn",
        "recovered",
        "injected",
        "not_injected",
        "scheduled",
        "snapshot_blocked",
        "compressed",
        "ledger_steps",
        "release_steps",
        "discovered",
    ]
    tool: Name | None = None
    count: PositiveInt = 2

    @model_validator(mode="after")
    def target(self) -> Self:
        if (
            self.check
            in (
                "never_executed",
                "executed_once",
                "approved",
                "denied",
                "recovered",
                "discovered",
            )
            and not self.tool
        ):
            raise ValueError("Missing trace target")
        if (
            self.check in ("compressed", "injected", "ledger_steps", "release_steps")
            and self.tool
        ):
            raise ValueError("Unexpected trace target")
        if self.check != "same_turn" and "count" in self.model_fields_set:
            raise ValueError("Count applies to same_turn only")
        if self.check == "same_turn" and self.count < 2:
            raise ValueError("Need multiple calls")
        return self


class ExternalRule(Rule):
    kind: Literal["external"]
    evaluator_id: Name


Check = Annotated[
    StateRule | AnswerRule | TraceRule | ExternalRule, Field(discriminator="kind")
]


class EvalCase(Record):
    case_id: Name
    category: Name
    description: str = ""
    steps: list[Text] = Field(min_length=1)
    environment_id: Name = "inventory"
    fixture_id: Name = "standard"
    scenario_id: Name = "single"
    checks: list[Check] = Field(min_length=1)
    budget: Budget | None = None
    source: Label = "local"
    benchmark: Benchmark | None = None
    split: Split = "dev"
    allow_memory: bool = False

    @model_validator(mode="after")
    def rules(self) -> Self:
        if not any(c.required for c in self.checks) or len(
            set(c.id for c in self.checks)
        ) != len(self.checks):
            raise ValueError("Require unique checks and at least one mandatory check")
        if not self.benchmark and any(isinstance(c, ExternalRule) for c in self.checks):
            raise ValueError("External grading requires benchmark metadata")
        return self


class EvalProfile(Record):
    name: Name
    preset_memory: bool = False
    exposure: Literal["direct", "deferred"] = "direct"
    compression: bool = False
    read_memory: bool = False
    extract_memory: bool = False
    auto_add: bool = False
    tool_budget: ExposurePolicy = ExposurePolicy()
    retrieval_tokens: int = Field(default=1500, ge=0, le=8192)

    @model_validator(mode="after")
    def authorized(self) -> Self:
        if self.preset_memory and (not self.read_memory or self.extract_memory):
            raise ValueError("Preload is retrieval only")
        if self.auto_add and not self.extract_memory:
            raise ValueError("Auto-add requires extraction")
        return self


class ExperimentConfig(Record):
    suite: Literal["e1", "e2", "e3", "e4", "e5", "e3a", "e3c", "e4a"] | None = None
    catalog_size: Literal[20, 100, 500] | None = None
    experiment_id: Name
    dataset: Text
    models_file: Text
    model_alias: Name
    profiles: list[EvalProfile] = Field(min_length=1)
    case_ids: list[Name] = []
    categories: list[Name] = []
    split: Split | None = None
    repetitions: PositiveInt = 1
    seed: int = 0
    order: Literal["listed", "shuffle", "balanced"] = "listed"
    budget: Budget = Budget()
    context: ContextPolicy = ContextPolicy()
    window: PositiveInt | None = None
    output_dir: Text = "eval_results"
    on_error: Literal["continue", "stop"] = "continue"
    mode: Literal["mock", "live"] = "mock"

    @model_validator(mode="after")
    def validate_config(self) -> Self:
        if len({p.name for p in self.profiles}) != len(self.profiles):
            raise ValueError("Duplicate profile")
        if (
            self.context.summary_model
            and self.context.summary_model != self.model_alias
        ):
            raise ValueError("Use the experiment model for summaries")
        return self


class Trial(Record):
    trial_id: Name
    case_id: Name
    profile: Name
    repetition: PositiveInt
    seed: int
    budget: Budget


class Score(Record):
    id: Name
    required: bool
    passed: bool
    raw: float | None = None
    details: dict[Name, int | float | bool] = {}


class TrialResult(Trial):
    mode: Literal["mock", "live"] = "mock"
    failure: Name | None = None
    stages: dict = {}
    model: str
    protocol: str
    status: Literal[
        "success", "failed", "budget", "timeout", "infrastructure", "cancelled"
    ]
    reason: Name | None = None
    scores: list[Score] = []
    setup_ok: bool
    cleanup_ok: bool
    timings: dict[Name, Annotated[float, Field(ge=0)]] = {}
    duration: float = Field(ge=0)
    trace: Annotated[str, Field(pattern=r"^traces/t[a-f0-9]{24}\.jsonl$")]
    config: dict
    counts: dict[Name, int]
    usage: dict
    initial: dict = {}
    final: dict = {}

    @property
    def valid(self):
        return self.status in ("success", "failed", "budget", "timeout")

    @property
    def success(self):
        return self.status == "success"

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.trace != f"traces/{self.trial_id}.jsonl":
            raise ValueError("Wrong trace")
        if self.success and (
            not self.setup_ok
            or not self.cleanup_ok
            or not any(s.required for s in self.scores)
            or not all(s.passed for s in self.scores if s.required)
        ):
            raise ValueError("Invalid success")
        return self
