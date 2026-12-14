"""Trusted settings only. Importing this module never imports the optional SDK."""

import os
import re
import shutil
import sys
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, model_validator

ServerName = Annotated[str, Field(strict=True, pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
EnvName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
ToolName = Annotated[str, Field(pattern=r"^[^\x00-\x20\x7f]+$", max_length=1024)]
Seconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class MCPError(Exception):
    """Safe to display. Never pass an exception or server-supplied text here."""


class UncertainRequest(MCPError):
    """The client cannot confirm the outcome of an external request."""


class ServerConfig(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )
    transport: Literal["stdio", "streamable_http"]
    enabled: bool = False
    exposure: Literal["direct", "deferred", "hidden"] = "direct"
    resources_enabled: bool = False
    prompts_enabled: bool = False
    watch_changes: bool = False
    required: bool = False
    startup_timeout_sec: Seconds = 10
    tool_timeout_sec: Seconds = 60
    enabled_tools: list[ToolName] | None = None
    disabled_tools: list[ToolName] = Field(default_factory=list)
    command: str | None = None
    args: list[str] = Field(default_factory=list, repr=False)
    cwd: str | None = None
    env: dict[EnvName, str] = Field(default_factory=dict, repr=False)
    inherit_env: list[EnvName] = Field(default_factory=list)
    url: str | None = Field(default=None, repr=False)
    bearer_token_env_var: EnvName | None = None

    @model_validator(mode="after")
    def validate_server(self):
        if self.required and not self.enabled:
            raise ValueError("required server must be enabled")
        for names in (self.enabled_tools or [], self.disabled_tools, self.inherit_env):
            if len(names) != len(set(names)):
                raise ValueError("duplicate name in MCP settings")
        if self.transport == "stdio":
            if (
                self.model_fields_set & {"url", "bearer_token_env_var"}
                or not self.command
                or not self.command.strip()
            ):
                raise ValueError("stdio requires command and excludes HTTP fields")
            if (
                any(
                    "\0" in arg
                    for arg in [
                        self.command,
                        *self.args,
                        *self.env.values(),
                        self.cwd or "",
                    ]
                )
                or self.cwd == ""
            ):
                raise ValueError("invalid stdio parameters")
            keys = [k.upper() for k in [*self.env, *self.inherit_env]]
            if len(keys) != len(set(keys)):
                raise ValueError("duplicate environment variable")
        else:
            if self.model_fields_set & {"command", "args", "env", "inherit_env", "cwd"}:
                raise ValueError("HTTP excludes stdio fields")
            try:
                HttpUrl(self.url or "")
                parts = urlsplit(self.url or "")
                if (
                    not parts.hostname
                    or parts.port == 0
                    or parts.username is not None
                    or parts.fragment
                    or parts.query
                    or re.search(r"[\s\\\x00-\x1f]", self.url)
                    or (
                        parts.scheme != "https"
                        and not (
                            parts.scheme == "http"
                            and parts.hostname in {"localhost", "127.0.0.1", "::1"}
                        )
                    )
                ):
                    raise ValueError
            except ValueError:
                raise ValueError(
                    "expected HTTPS or loopback HTTP URL without credentials, query or fragment"
                ) from None
        return self

    def includes(self, name):
        return (
            self.enabled_tools is None or name in self.enabled_tools
        ) and name not in self.disabled_tools

    def secrets(self):
        values = {**self.env, **{key: os.environ.get(key) for key in self.inherit_env}}
        protected = {
            value
            for name, value in values.items()
            if value
            and (
                len(value) >= 12
                or re.search("KEY|TOKEN|SECRET|AUTH|PASS|CREDENTIAL", name, re.I)
            )
        }
        if self.bearer_token_env_var and (
            token := os.getenv(self.bearer_token_env_var)
        ):
            protected.add(token)
        return protected

    def stdio_parameters(self, base: Path):
        from mcp.client.stdio import StdioServerParameters

        configured_cwd = Path(self.cwd or ".").expanduser()
        if not configured_cwd.is_absolute() and (
            configured_cwd.drive or configured_cwd.root
        ):
            raise MCPError("Ambiguous stdio working directory.")
        cwd = (base / configured_cwd).resolve(strict=True)
        command = self.command
        path = Path(command).expanduser()
        if path.name != command or path.drive:
            if not path.is_absolute() and (path.drive or path.root):
                raise MCPError("Ambiguous command path.")
            target = (base / path).resolve(strict=True)
        elif command.lower() in {"python", "python.exe"}:
            target = Path(sys.executable)
        else:
            # shutil.which on Windows can prepend the current directory. Search
            # absolute candidates only, never relative/empty PATH components.
            target = None
            for folder in os.get_exec_path():
                directory = Path(folder)
                if directory.is_absolute() and not directory.resolve().is_relative_to(
                    Path.cwd().resolve()
                ):
                    match = shutil.which(str(directory / command))
                    if match:
                        target = Path(match).resolve()
                        break
            if not target:
                raise MCPError("Executable not found on trusted PATH.")
        if os.name == "nt" and target.suffix.lower() != ".exe":
            raise MCPError("Use an .exe program and separate arguments on Windows.")
        try:
            env = {name: os.environ[name] for name in self.inherit_env}
        except KeyError:
            raise MCPError("Missing allowed environment variable.") from None
        return StdioServerParameters(
            command=str(target), args=self.args, cwd=str(cwd), env=env | self.env
        )


configs_adapter = TypeAdapter(
    dict[ServerName, ServerConfig],
    config=ConfigDict(strict=True, hide_input_in_errors=True),
)
