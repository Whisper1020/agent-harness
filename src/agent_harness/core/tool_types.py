"""Tool descriptions shared by models and future tool implementations."""

import json
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

ToolName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]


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
