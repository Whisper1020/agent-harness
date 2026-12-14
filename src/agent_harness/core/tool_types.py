"""Tool descriptions shared by models and future tool implementations."""

import json
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

ToolName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]


ExposureMode = Literal["direct", "deferred", "hidden"]


class ExposurePolicy(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    search_default_limit: int = Field(default=5, ge=1, le=10)
    search_max_limit: int = Field(default=10, ge=1, le=10)
    max_deferred_tools_per_run: int = Field(default=20, ge=0)
    max_deferred_schema_tokens: int = Field(default=8192, ge=0)

    @model_validator(mode="after")
    def check_limits(self):
        if self.search_default_limit > self.search_max_limit:
            raise ValueError("search_default_limit exceeds search_max_limit")
        return self


class ToolDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ToolName
    description: str
    parameters: dict[str, JsonValue]

    @field_validator("parameters")
    @classmethod
    def object_schema(cls, value):
        if value.get("type") != "object":
            raise ValueError("tool parameters require an object schema")
        if not isinstance(value.get("properties", {}), dict):
            raise ValueError("properties must be an object")
        required = value.get("required", [])
        if not isinstance(required, list) or not all(
            isinstance(k, str) for k in required
        ):
            raise ValueError("required must be an array of strings")
        json.dumps(value, allow_nan=False)
        return value
