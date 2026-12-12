from collections.abc import AsyncGenerator
from typing import Protocol

from ..events import ModelStreamEvent
from ..types import ModelConfig, ModelContext, ProviderConfig, RequestOptions


class BaseAdapter(Protocol):
    def stream(
        self,
        model: ModelConfig,
        provider: ProviderConfig,
        context: ModelContext,
        options: RequestOptions,
        *,
        api_key: str,
    ) -> AsyncGenerator[ModelStreamEvent, None]: ...
