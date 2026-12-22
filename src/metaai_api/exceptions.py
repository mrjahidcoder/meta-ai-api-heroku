"""Exception hierarchy for metaai_api."""
from __future__ import annotations


class MetaAIError(Exception):
    """Base exception for all metaai_api errors."""


class AuthenticationError(MetaAIError):
    """Raised when authentication fails (invalid/expired cookies)."""


class RateLimitError(MetaAIError):
    """Raised when Meta AI rate-limits your account."""


class GenerationError(MetaAIError):
    """Raised when image/video generation fails."""
    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


class TimeoutError(MetaAIError):
    """Raised when a request times out."""


class CancelledError(MetaAIError):
    """Raised when an in-flight request or job is cancelled."""


class ConnectionError(MetaAIError):
    """Raised when the WebSocket or browser connection fails."""


class BrowserNotInstalledError(MetaAIError):
    """Raised when browser automation is needed but no browser backend is installed."""


class InvalidResponseError(MetaAIError):
    """Raised when the server returns an unexpected response."""
