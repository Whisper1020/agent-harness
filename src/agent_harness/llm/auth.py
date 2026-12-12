import os
from pathlib import Path

from dotenv import dotenv_values

from .errors import CredentialError
from .types import ProviderConfig


def resolve_api_key(provider: ProviderConfig, env_file: Path | None = None) -> str:
    name = provider.api_key_env
    key = os.environ.get(name)
    if key is None and env_file is not None:
        key = dotenv_values(env_file, interpolate=False).get(name)
    if not key or not key.strip():
        raise CredentialError(f"Set {name} for the selected provider")
    return key.strip()
