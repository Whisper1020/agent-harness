from agent_harness.hooks import ExtensionContext

from .api import ExtensionAPI
from .loader import Candidate, ExtensionError, discover
from .manager import ExtensionManager

__all__ = [
    "Candidate",
    "ExtensionAPI",
    "ExtensionContext",
    "ExtensionError",
    "ExtensionManager",
    "discover",
]
