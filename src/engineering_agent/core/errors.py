"""Shared error types. Domain and adapters raise these; delivery maps them."""

from __future__ import annotations


class EngineeringAgentError(Exception):
    """Base error for expected failures."""


class ConfigError(EngineeringAgentError):
    """Configuration is missing or violates a safety constraint."""


class WorkspaceNotFound(EngineeringAgentError):
    """The workspace id or slug does not exist."""


class WorkspaceInactive(EngineeringAgentError):
    """The workspace exists and cannot start tasks or tool calls."""


class SecretNotFound(EngineeringAgentError):
    """No secret is stored for the requested purpose."""


class PermissionDenied(EngineeringAgentError):
    """The action is outside the workspace policy, role, or allowlist."""


class InvalidPlan(EngineeringAgentError):
    """The model proposed a tool or step the role cannot run."""


class ApprovalRequired(EngineeringAgentError):
    """A write was attempted without a recorded approval."""


class PolicyError(EngineeringAgentError):
    """A report, command, or payload violated a product rule."""


class NotFound(EngineeringAgentError):
    """The vendor resource does not exist. This is data, not a runner crash."""


class IntegrationAuthError(EngineeringAgentError):
    """The vendor rejected the credential. The token is not included."""


class OtpRequired(EngineeringAgentError):
    """The password was accepted and the vendor is waiting for a second code."""


class IntegrationError(EngineeringAgentError):
    """A vendor call failed after retries or with a non-retryable status."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RateLimited(EngineeringAgentError):
    """The provider asked us to slow down."""

    def __init__(self, message: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class ProviderTimeout(EngineeringAgentError):
    """The provider did not answer before the deadline."""


class ContextOverflow(EngineeringAgentError):
    """The prompt does not fit the model context window."""


class ModelUnavailable(EngineeringAgentError):
    """The provider returned a retryable availability error."""


class InvalidRequest(EngineeringAgentError):
    """The provider rejected the request. Retrying will not help."""


class ProviderStorageForbidden(EngineeringAgentError):
    """This model requires server-side conversation storage and the workspace forbids it."""
