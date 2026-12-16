from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ExtractionConfig(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )
    enabled: bool = False
    auto_add: bool = False
    batch_size: int = Field(default=5, ge=1, le=5)
    max_input_tokens: int = Field(default=8000, ge=256, le=8000)
    max_candidates: int = Field(default=10, ge=1, le=10)
    model: str | None = Field(default=None, pattern=r"\S", max_length=256)
    max_output_tokens: int = Field(default=2048, ge=1, le=16384)
    timeout: float = Field(default=30, gt=0, le=300)
    exit_timeout: float = Field(default=5, ge=0, le=30)


class MemoryConfig(BaseModel):
    extraction: ExtractionConfig = ExtractionConfig()
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )
    enabled: bool = False
    use_memory: bool = True
    write_policy: Literal["disabled", "confirm"] = "confirm"
    core_token_budget: int = Field(default=500, ge=0, le=8192)
    retrieval_token_budget: int = Field(default=1500, ge=0, le=8192)
    retrieval_limit: int = Field(default=10, ge=1, le=32)
    search_max_limit: int = Field(default=10, ge=1, le=32)
    user_scope: bool = True
    project_scope: bool = True
    storage_path: Path | None = None
    busy_timeout_ms: int = Field(default=2000, ge=1, le=30000)

    @field_validator("storage_path", mode="before")
    @classmethod
    def trusted_path(cls, value):
        if value is None:
            return None
        if not isinstance(value, (str, Path)) or "\0" in str(value):
            raise ValueError("Invalid memory storage path.")
        path = Path(value)
        if (
            not path.is_absolute()
            or ".." in path.parts
            or path.is_reserved()
            or (path.drive and any(":" in part for part in path.parts[1:]))
            or path.suffix.lower() not in (".db", ".sqlite", ".sqlite3")
        ):
            raise ValueError(
                "Use an absolute memory database path (.db, .sqlite or .sqlite3)."
            )
        return path

    @model_validator(mode="after")
    def scopes(self):
        if self.enabled and not (self.user_scope or self.project_scope):
            raise ValueError("Enable at least one memory scope.")
        return self
