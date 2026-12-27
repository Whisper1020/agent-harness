"""Pinned application defaults for exact official endpoint/model pairs only."""

from dataclasses import dataclass

from .types import ModelConfig, ProviderConfig


@dataclass(frozen=True)
class ModelSpec:
    window: int
    max_output: int
    max_input: int | None = None
    effective_percent: int | None = None
    compact_percent: int | None = None


# Sol follows the Codex working window. API input/output ceilings are independent.
_OPENAI = {
    "gpt-6.2-sol": ModelSpec(500_000, 128_000, 922_000, 95, 90),
    "gpt-5.4-mini": ModelSpec(400_000, 128_000),
}


def resolve_model(model: ModelConfig, provider: ProviderConfig | None) -> ModelConfig:
    if (
        not provider
        or provider.id != model.provider
        or provider.base_url.rstrip("/") != "https://api.openai.com/v1"
        or provider.api_protocol not in {"openai-completions", "openai-responses"}
    ):
        return model
    spec = _OPENAI.get(model.id)
    if not spec:
        return model
    defaults = dict(
        context_window=spec.window,
        max_input_tokens=spec.max_input,
        max_output_tokens=spec.max_output,
        supports_reasoning=True,
        supports_tools=not (
            model.id == "gpt-6.2-sol" and provider.api_protocol == "openai-completions"
        ),
    )
    if model.context_window in (None, spec.window):
        defaults.update(
            effective_context_percent=spec.effective_percent,
            auto_compact_percent=spec.compact_percent,
        )
    updates = {
        k: v for k, v in defaults.items() if getattr(model, k) is None and v is not None
    }
    return model.model_copy(update=updates) if updates else model
