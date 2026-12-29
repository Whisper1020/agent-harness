import re
import tomllib
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .core.tool_types import ExposurePolicy
from .llm.catalog import resolve_model
from .llm.types import ContextPolicy, ModelConfig, ProviderConfig, RequestOptions
from .mcp.config import ServerConfig, ServerName
from .memory.config import MemoryConfig
from .subagents import SubagentPolicy


class SkillConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    global_directory: bool = False
    directories: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    catalog_token_budget: int = Field(default=2000, ge=0)


class ExtensionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    global_directory: bool = False
    files: list[str] = Field(default_factory=list)
    enable_tools: list[str] = Field(default_factory=list)


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subagents: SubagentPolicy = SubagentPolicy()
    memory: MemoryConfig = MemoryConfig()
    tool_exposure: ExposurePolicy = ExposurePolicy()
    mcp_servers: dict[ServerName, ServerConfig] = Field(default_factory=dict)
    skills: SkillConfig = SkillConfig()
    extensions: ExtensionConfig = ExtensionConfig()
    providers: dict[str, ProviderConfig]
    models: dict[str, ModelConfig]
    default_model: str | None = None
    permission_mode: Literal["read-only", "ask", "auto-approve"] = "ask"
    max_turns: Annotated[int, Field(strict=True, gt=0)] = 20
    context: ContextPolicy = ContextPolicy()
    request_options: RequestOptions = RequestOptions(timeout=60, max_retries=0)

    @model_validator(mode="after")
    def check_references(self) -> Self:
        for key, provider in self.providers.items():
            if key != provider.id:
                raise ValueError("provider ID mismatch or unsupported API protocol")
        if any(model.provider not in self.providers for model in self.models.values()):
            raise ValueError("model references an unknown provider")
        self.models = {
            alias: resolve_model(m, self.providers[m.provider])
            for alias, m in self.models.items()
        }
        if self.context.summary_model and self.context.summary_model not in self.models:
            raise ValueError("unknown context summary model alias")
        if (
            self.memory.extraction.model
            and self.memory.extraction.model not in self.models
        ):
            raise ValueError("unknown memory extraction model alias")
        if self.default_model is not None and self.default_model not in self.models:
            raise ValueError("unknown default model alias")
        return self

    def select_model(self, alias: str | None = None) -> ModelConfig:
        selected = self.default_model if alias is None else alias
        if selected not in self.models:
            raise ValueError("select a configured model alias")
        return self.models[selected]


def load_config(path: Path) -> AppConfig:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as exc:
        position = re.search(
            r"\(at (?:line \d+, column \d+|end of document)\)$", str(exc)
        )
        raise ValueError(
            "invalid TOML syntax " + (position[0] if position else "")
        ) from None
    except UnicodeError:
        raise ValueError("config.toml must be UTF-8") from None
    if data.keys() - {
        "defaults",
        "providers",
        "models",
        "extensions",
        "skills",
        "mcp_servers",
        "memory",
        "subagents",
        "tool_exposure",
    }:
        raise ValueError("unknown top-level configuration field")
    defaults = data.get("defaults", {})
    if not isinstance(defaults, dict) or defaults.keys() - {
        "model",
        "max_turns",
        "request_options",
        "permission_mode",
        "context",
    }:
        raise ValueError(
            "[defaults] accepts model, max_turns, permission_mode, context and request_options"
        )
    options = defaults.get("request_options", {})
    if not isinstance(options, dict):
        raise ValueError("expected [defaults.request_options] table")
    providers = data.get("providers")
    if not isinstance(providers, dict):
        raise ValueError("expected a providers table")
    for alias, fields in providers.items():
        if not isinstance(fields, dict) or "id" in fields:
            raise ValueError("provider ID must come from the table name")
        fields["id"] = alias
    try:
        return AppConfig(
            subagents=data.get("subagents", {}),
            memory=data.get("memory", {}),
            tool_exposure=data.get("tool_exposure", {}),
            mcp_servers=data.get("mcp_servers", {}),
            skills=data.get("skills", {}),
            extensions=data.get("extensions", {}),
            providers=providers,
            models=data.get("models"),
            default_model=defaults.get("model"),
            context=defaults.get("context", {}),
            permission_mode=defaults.get("permission_mode", "ask"),
            max_turns=defaults.get("max_turns", 20),
            request_options={"timeout": 60, "max_retries": 0, **options},
        )
    except ValidationError as exc:
        # Do not render raw config values, which may contain misplaced credentials.
        problem = exc.errors(include_input=False)[0]
        location = ".".join(map(str, problem["loc"])) or "config"
        raise ValueError(f"{location}: {problem['msg']}") from None
