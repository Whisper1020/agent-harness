"""Opt-in host-managed grants for independent subagent workspaces."""

from .types import (
    ChangeSet,
    ConflictReport,
    FileChangeRecord,
    IntegrationResult,
    TestReport,
    WorkspaceHandle,
    WorkspaceMode,
    WorkspacePolicy,
    WorkspaceSpec,
    WorkspaceStatus,
)

__all__ = [
    "ChangeSet",
    "ConflictReport",
    "FileChangeRecord",
    "IntegrationResult",
    "TestReport",
    "WorkspaceHandle",
    "WorkspaceMode",
    "WorkspacePolicy",
    "WorkspaceSpec",
    "WorkspaceStatus",
    "WorkspaceManager",
    "IntegrationManager",
]


def __getattr__(name):
    if name == "WorkspaceManager":
        from .manager import WorkspaceManager

        return WorkspaceManager
    if name == "IntegrationManager":
        from .integration import IntegrationManager

        return IntegrationManager
    raise AttributeError(name)
