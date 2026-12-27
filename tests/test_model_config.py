import pytest
from pydantic import TypeAdapter, ValidationError

from agent_harness.config import load_config
from agent_harness.core.messages import AssistantMessage
from agent_harness.core.tool_types import ToolDefinition
from agent_harness.llm.auth import resolve_api_key
from agent_harness.llm.errors import CredentialError
from agent_harness.llm.events import (
    ModelStreamEvent,
    StreamDoneEvent,
    StreamStartEvent,
    TextDeltaEvent,
    ToolCallDeltaEvent,
)
from agent_harness.llm.types import (
    ModelConfig,
    ModelContext,
    ProviderConfig,
    RequestOptions,
)

TOML = """
[defaults]
model="alias"
[providers.one]
base_url="https://one.invalid/v1"
api_protocol="openai-completions"
api_key_env="HARNESS_TEST_KEY"
[models.alias]
id="real-model"
provider="one"
[models.second]
id="another-model"
provider="one"
"""


def test_config_and_auth(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(TOML)
    config = load_config(path)
    assert config.select_model().id == "real-model"
    assert config.select_model("second").provider == "one"
    provider = config.providers["one"]
    monkeypatch.delenv(provider.api_key_env, raising=False)
    with pytest.raises(CredentialError):
        resolve_api_key(provider)
    env = tmp_path / ".env"
    env.write_text("HARNESS_TEST_KEY=file-placeholder")
    assert resolve_api_key(provider, env) == "file-placeholder"
    monkeypatch.setenv(provider.api_key_env, "system-placeholder")
    assert resolve_api_key(provider, env) == "system-placeholder"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('provider="one"', 'provider="missing"'),
        ('model="alias"', 'model="missing"'),
        ("openai-completions", "anthropic-messages-typo"),
        ("openai-completions", "other"),
        ("api_key_env=", "typo="),
        ("[defaults]", "[unknown]"),
        ('id="real-model"', 'provider_typo="sensitive-test-marker"'),
        ("https://one.invalid/v1", "https://user:sensitive-test-marker@one.invalid/v1"),
    ],
)
def test_config_errors(tmp_path, old, new):
    path = tmp_path / "config.toml"
    path.write_text(TOML.replace(old, new))
    with pytest.raises(ValueError) as err:
        load_config(path)
    assert "sensitive-test-marker" not in str(err.value)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://host/v1",
        "https://host/v1?key=secret",
        "https://host/v1#secret",
        "http://remote.invalid",
    ],
)
def test_bad_provider_url(url):
    with pytest.raises(ValidationError):
        ProviderConfig(
            id="one",
            base_url=url,
            api_protocol="openai-completions",
            api_key_env="TEST_KEY",
        )


def test_model_capabilities():
    assert ModelConfig(id="m", provider="p").supports_tools is None
    assert (
        ModelConfig(id="m", provider="p", supports_tools=False).supports_tools is False
    )
    with pytest.raises(ValidationError):
        ModelConfig(id="m", provider="p", context_window=0)


@pytest.mark.parametrize(
    "options",
    [
        {"temperature": float("nan")},
        {"temperature": 3},
        {"timeout": float("inf")},
        {"timeout": 0},
        {"max_retries": -1},
        {"max_tokens": False},
        {"tool_choice": "required"},
    ],
)
def test_invalid_options(options):
    with pytest.raises(ValidationError):
        RequestOptions(**options)


def test_tool_schema_context():
    tool = ToolDefinition(
        name="lookup",
        description="lookup",
        parameters={
            "type": "object",
            "properties": {"a": {"type": "array", "items": {"type": "number"}}},
        },
    )
    assert ModelContext(messages=[], tools=[tool]).tools == [tool]
    with pytest.raises(ValidationError):
        ModelContext(messages=[], tools=[tool, tool])


@pytest.mark.parametrize(
    ("name", "schema"),
    [
        ("", {"type": "object"}),
        ("has space", {}),
        ("x", []),
        ("x", {"type": "array"}),
        ("x", {"type": "object", "required": "a"}),
        ("x", {"type": "object", "properties": []}),
    ],
)
def test_bad_tool_schema(name, schema):
    with pytest.raises(ValidationError):
        ToolDefinition(name=name, description="", parameters=schema)


@pytest.mark.parametrize(
    "event",
    [
        StreamStartEvent(message_id="a"),
        TextDeltaEvent(content_index=0, delta="x"),
        ToolCallDeltaEvent(content_index=1),
        StreamDoneEvent(message=AssistantMessage(content=[])),
    ],
)
def test_event_roundtrip(event):
    adapter = TypeAdapter(ModelStreamEvent)
    restored = adapter.validate_json(adapter.dump_json(event))
    assert type(restored) is type(event)
    assert restored == event
