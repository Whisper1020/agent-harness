from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path

from agent_harness.config import AppConfig
from agent_harness.core.messages import (
    AssistantMessage,
    ToolCallBlock,
    ToolResultMessage,
)

from .adapters.base import BaseAdapter
from .adapters.openai_completions import OpenAICompletionsAdapter
from .adapters.openai_responses import OpenAIResponsesAdapter, official_sol
from .auth import resolve_api_key
from .errors import ModelCompatibilityError, ModelStreamError
from .events import ModelStreamEvent, StreamDoneEvent
from .types import ModelConfig, ModelContext, RequestOptions


def validate_options(model, options, *, has_tools, messages=(), provider=None):
    options = options or RequestOptions()
    if options.max_tokens is not None:
        if (
            model.max_output_tokens is not None
            and options.max_tokens > model.max_output_tokens
        ):
            raise ModelCompatibilityError(
                f"max_tokens ({options.max_tokens}) exceeds max_output_tokens ({model.max_output_tokens}). Reduce max_tokens."
            )
        if (
            model.context_window is not None
            and options.max_tokens >= model.context_window
        ):
            raise ModelCompatibilityError(
                "Reduce max_tokens below context_window to leave room for input."
            )
    if options.tool_choice is not None and not has_tools:
        raise ModelCompatibilityError(
            "tool_choice requires tool definitions. Enable tools or remove tool_choice."
        )
    sol = provider is not None and official_sol(model, provider)
    if (
        sol
        and options.temperature is not None
        and provider.api_protocol == "openai-responses"
    ):
        raise ModelCompatibilityError("Remove temperature for GPT-6.2 Sol.")
    if model.supports_tools is False or (
        sol and provider.api_protocol == "openai-completions"
    ):
        history = any(
            isinstance(m, ToolResultMessage)
            or any(isinstance(b, ToolCallBlock) for b in m.content)
            for m in messages
        )
        if history or has_tools:
            if sol and provider.api_protocol == "openai-completions":
                raise ModelCompatibilityError(
                    "Function calling requires openai-responses for this model. Switch protocol or use --no-tools with a tool-free history."
                )
            raise ModelCompatibilityError(
                "Selected model does not support tools. Choose another model or use --no-tools with a tool-free history."
            )


class ModelClient:
    reports_submission = True

    def __init__(self, config: AppConfig, *, env_file: Path | None = None):
        self.config = config
        self.env_file = env_file
        self._adapters: dict[str, BaseAdapter] = {
            "openai-completions": OpenAICompletionsAdapter(),
            "openai-responses": OpenAIResponsesAdapter(),
        }

    def preflight(self, model, options, *, has_tools, messages=()):
        provider = self.config.providers.get(model.provider)
        if provider is None or provider.api_protocol not in self._adapters:
            raise ModelCompatibilityError(
                "Unknown provider or unsupported API protocol. Check the selected model."
            )
        validate_options(
            model, options, has_tools=has_tools, messages=messages, provider=provider
        )
        return provider

    async def stream(
        self,
        model: ModelConfig,
        context: ModelContext,
        options: RequestOptions | None = None,
    ) -> AsyncGenerator[ModelStreamEvent, None]:
        options = options or RequestOptions()
        provider = self.preflight(
            model, options, has_tools=bool(context.tools), messages=context.messages
        )
        key = resolve_api_key(provider, self.env_file)
        adapter = self._adapters[provider.api_protocol]
        async with aclosing(
            adapter.stream(model, provider, context, options, api_key=key)
        ) as events:
            async for event in events:
                yield event

    async def complete(
        self,
        model: ModelConfig,
        context: ModelContext,
        options: RequestOptions | None = None,
    ) -> AssistantMessage:
        result = None
        async with aclosing(self.stream(model, context, options)) as events:
            async for event in events:
                if result is not None:
                    raise ModelStreamError("unexpected event after final message")
                if isinstance(event, StreamDoneEvent):
                    result = event.message
        if result is None:
            raise ModelStreamError("missing final message")
        return result
