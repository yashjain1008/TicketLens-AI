"""
Domain Exceptions
=================
Concept: Separation of Concerns & Error Hygiene
Why we use custom exceptions:
  - Internal SDK errors (like `google.genai.errors.APIError`) should NEVER leak
    raw stack traces or provider internals directly to end users.
  - Mapping provider failures to clean domain exceptions lets FastAPI return
    consistent, machine-readable HTTP status codes (422, 429, 502, 503, 504).
"""


class AIServiceError(Exception):
    """Base exception for all AI pipeline errors."""

    status_code: int = 500
    error_code: str = "ai_service_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class UpstreamRateLimitError(AIServiceError):
    """Raised when Gemini returns HTTP 429 (quota/RPM exceeded)."""

    status_code = 429
    error_code = "upstream_rate_limited"


class UpstreamTimeoutError(AIServiceError):
    """Raised when an LLM call exceeds our configured SLA timeout."""

    status_code = 504
    error_code = "upstream_timeout"


class UpstreamUnavailableError(AIServiceError):
    """Raised when Gemini returns 5xx errors or network failures after retries."""

    status_code = 503
    error_code = "upstream_unavailable"


class ContentSafetyBlockedError(AIServiceError):
    """Raised when input or output is blocked by Gemini safety filters."""

    status_code = 422
    error_code = "content_blocked_by_safety_policy"


class MalformedModelOutputError(AIServiceError):
    """Raised when the model returns empty, truncated, or schema-invalid output."""

    status_code = 502
    error_code = "malformed_model_output"