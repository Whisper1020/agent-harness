"""One-level, explicitly authorized delegation."""

from .manager import SubagentManager
from .types import (
    Status,
    SubagentConfig,
    SubagentEvent,
    SubagentPolicy,
    SubagentResult,
    TaskTree,
)

__all__ = [
    "SubagentManager",
    "Status",
    "SubagentConfig",
    "SubagentPolicy",
    "SubagentResult",
    "TaskTree",
    "SubagentEvent",
]
