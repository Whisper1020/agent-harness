class AgentError(Exception):
    """Base runtime error."""


class AgentBusyError(AgentError):
    """Another run owns this agent."""


class AgentRecoveryRequiredError(AgentError):
    """An interrupted batch needs explicit recovery."""


class AgentRecoveryError(AgentError):
    """The interrupted history cannot be reconciled."""


class AgentContextError(AgentError):
    """Context projection failed."""


class HookContextError(AgentContextError):
    """A filtered projection must never fall back to an earlier candidate."""


class AgentProtocolError(AgentError):
    """The model response violates the runtime contract."""


class PersistenceError(AgentError):
    """A reliable runtime commit failed."""
