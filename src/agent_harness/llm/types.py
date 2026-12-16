from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, PositiveInt, field_validator

from agent_harness.core.messages import Message
from agent_harness.core.tool_types import ToolDefinition, ToolName

ApiProtocol = Literal["openai-completions", "openai-responses", "anthropic-messages"]
Identifier = Annotated[str, Field(min_length=1, pattern=r"^\S+$")]


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    id: Identifier
    base_url: str
    api_protocol: ApiProtocol
    api_key_env: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
    stream_usage: bool = False

    @field_validator("base_url")
    @classmethod
    def validate_endpoint(cls, value):
        url = HttpUrl(value)
        if (
            url.username
            or url.password
            or "@" in urlsplit(value).netloc
            or url.query is not None
            or url.fragment is not None
            or "\\" in value
        ):
            raise ValueError("base_url must contain only scheme, host, port and path")
        if url.scheme != "https" and url.host not in {
            "localhost",
            "127.0.0.1",
            "[::1]",
        }:
            raise ValueError("remote services require HTTPS")
        return str(url)


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: Identifier
    provider: Identifier
    context_window: PositiveInt | None = None
    max_output_tokens: PositiveInt | None = None
    supports_reasoning: bool | None = None
    supports_tools: bool | None = None
    supports_vision: bool | None = None
    disable_thinking: bool = False
    output_token_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"


class ModelContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[Message]
    memory_reference: str = Field(default="", repr=False)
    tools: list[ToolDefinition] = Field(default_factory=list)

    @field_validator("tools")
    @classmethod
    def unique_names(cls, tools):
        if len({tool.name for tool in tools}) != len(tools):
            raise ValueError("duplicate tool name")
        return tools


class NamedFunction(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    type: Literal["function"] = "function"
    name: ToolName


class RequiredChoice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    type: Literal["required"]


class RequestOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    max_tokens: PositiveInt | None = None
    timeout: Annotated[float, Field(gt=0)] | None = None
    max_retries: Annotated[int, Field(ge=0)] | None = None
    tool_choice: Literal["auto", "none"] | NamedFunction | RequiredChoice | None = None


class ContextPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    auto: bool = True
    output_reserve: PositiveInt | None = None
    safety_margin: Annotated[int, Field(ge=0)] | None = None
    keep_recent_tokens: PositiveInt | None = None
    max_attempts_per_turn: Annotated[int, Field(ge=1, le=2)] = 2
    summary_tokens: PositiveInt = 1024
    summary_timeout: Annotated[float, Field(gt=0)] = 60
