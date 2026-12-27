import os
from contextlib import asynccontextmanager

import httpx
import openai

from ..accounting import http_attempt
from ..errors import ModelRequestError


@asynccontextmanager
async def sdk_client(provider, options, api_key):
    if os.environ.get("OPENAI_CUSTOM_HEADERS"):
        raise ModelRequestError(
            "ambient SDK custom headers are incompatible with per-provider authentication"
        )
    async with httpx.AsyncClient(
        follow_redirects=False, trust_env=False, event_hooks={"request": [http_attempt]}
    ) as transport:
        async with openai.AsyncOpenAI(
            api_key=api_key,
            base_url=provider.base_url,
            organization="",
            project="",
            http_client=transport,
            timeout=120.0 if options.timeout is None else options.timeout,
            max_retries=2 if options.max_retries is None else options.max_retries,
        ) as sdk:
            yield sdk
