"""MetaAI API - Python SDK for Meta AI.

A modern, feature-rich Python SDK providing seamless access to Meta AI's capabilities:
- Chat with Llama (Instant & Thinking modes, multi-conversation switching)
- Generate AI images
- Async job REST API server (Heroku-ready & WhatsApp AI Agent compatible)
- No official API key required (cookie-based authentication)

Uses browser automation (Playwright / agent-browser) as the primary method,
which works for ANY prompt. Also supports legacy HTTP/WebSocket methods for advanced users.
"""

__version__ = "5.4.1"
__author__ = "Ashiq Hussain Mir"
__license__ = "MIT"
__url__ = "https://github.com/mir-ashiq/metaai-api"

from .main import MetaAI  # noqa
from .generation import GenerationAPI  # noqa
from .exceptions import (
    MetaAIError,
    AuthenticationError,
    GenerationError,
    TimeoutError,
    CancelledError,
    RateLimitError,
    ConnectionError,
    BrowserNotInstalledError,
    InvalidResponseError,
)

__all__ = [
    "MetaAI",
    "GenerationAPI",
    "MetaAIError",
    "AuthenticationError",
    "GenerationError",
    "TimeoutError",
    "CancelledError",
    "RateLimitError",
    "ConnectionError",
    "BrowserNotInstalledError",
    "InvalidResponseError",
]
