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


class ModelServiceError(ModelRequestError):
    """Only expose fixed, local descriptions, never provider error text."""

    def __init__(self, kind):
        self.kind = kind
        super().__init__(
            {
                "quota": "Model quota exhausted. Check billing or the free tier, or switch models.",
                "rate": "Model rate limit reached. Wait briefly or switch models.",
                "model": "Model unavailable. Check the model ID, region and access permissions.",
                "endpoint": "Endpoint not found. Check the provider base URL and API protocol.",
                "timeout": "Model request timed out. Retry or adjust the request timeout.",
                "upstream": "Model service unavailable. Retry later or switch providers.",
            }[kind]
        )


def service_error(exc):
    status = exc.status_code
    detail = f"{getattr(exc, 'code', '')} {getattr(exc, 'body', '')}".lower()
    if status == 401:
        return ModelAccessError()
    if status == 402 or any(
        marker in detail
        for marker in (
            "insufficient_quota",
            "quota exceeded",
            "quota_exceeded",
            "free tier",
            "freequota",
            "free quota",
            "insufficient_balance",
            "current quota",
            "insufficient balance",
            "arrearage",
            "billing_hard_limit",
        )
    ):
        return ModelServiceError("quota")
    if any(
        marker in detail
        for marker in (
            "model_not_found",
            "model_not_supported",
            "modelnotfound",
            "model does not exist",
            "model_unavailable",
            "model_access_denied",
        )
    ):
        return ModelServiceError("model")
    if status == 403:
        return ModelAccessError()
    if status == 429:
        return ModelServiceError("rate")
    if status == 404:
        return ModelServiceError("endpoint")
    if status in (408, 504):
        return ModelServiceError("timeout")
    if status >= 500:
        return ModelServiceError("upstream")
    return ModelRequestError(f"model request failed (HTTP {status})")
