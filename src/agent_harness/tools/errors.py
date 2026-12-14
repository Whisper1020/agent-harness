class ToolError(Exception):
    """Base tool system error."""


class ToolDefinitionError(ToolError):
    """A tool cannot be constructed from the supplied declaration."""


class ToolRegistrationError(ToolError):
    """A tool name is duplicated."""


class ToolNotFoundError(ToolError):
    """No tool with this name exists in the collection."""


class ToolValidationError(ToolError):
    """Model-supplied arguments cannot be passed to the handler."""


class ToolExecutionError(ToolError):
    """A trusted runtime component violated its contract."""


class ToolUncertainError(ToolExecutionError):
    """Dispatch started, but the external operation cannot be accounted for."""


class ToolTimeoutError(ToolExecutionError):
    """The executor's handler deadline expired."""
