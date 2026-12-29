from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .approval import Approval


@dataclass(frozen=True, slots=True)
class ToolContext:
    cwd: Path
    on_output: Callable[[str], None] | None = None
    on_approval: Callable[[Approval, str], None] | None = None
    on_handler_start: Callable[[], None] | None = None
    approved_state: tuple | None = None
    required_approval: str | None = None
    external_source: str | None = None
    call_id: str | None = None
    internal_search: bool = False
    memory_review: str | None = None
    memory_search: bool = False
    memory_confirmed: bool = False
    delegation: bool = False
    subagent: bool = False
