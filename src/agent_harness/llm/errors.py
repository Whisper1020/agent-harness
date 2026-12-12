class ModelError(Exception):
    """Base model interaction error."""


class CredentialError(ModelError):
    """The selected provider has no usable credential."""


class ModelRequestError(ModelError):
    """The SDK could not open the model response."""


class ContextOverflow(ModelRequestError):
    """Provider refused the input before opening a stream."""


class ModelAccessError(ModelRequestError):
    """The configured provider rejected authentication or access."""


class ModelStreamError(ModelError):
    """The response was interrupted or incomplete."""


class ModelProtocolError(ModelError):
    """The context or response is incompatible with the protocol."""


class ModelCompatibilityError(ModelProtocolError, ValueError):
    """A local request incompatibility with a safe, actionable diagnostic."""
