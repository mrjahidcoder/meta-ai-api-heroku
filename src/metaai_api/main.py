"""
MetaAI — Main entry point for the Meta AI SDK.

Provides image generation, multi-turn chat with conversation switching,
conversation management, and media fetching. Uses browser automation
(Playwright or agent-browser) as the primary method.
"""
from __future__ import annotations

import os
import threading
from typing import Any, Dict, Generator, List, Optional, Union

from .browser import BrowserBackend
from .client import MetaAIClient
from .exceptions import (
    AuthenticationError,
    BrowserNotInstalledError,
    GenerationError,
    MetaAIError,
    TimeoutError,
)
from .generation import GenerationAPI
from .utils import (
    DEFAULT_UA,
    conversation_url,
    extract_conversation_id,
    get_cookie_records_from_env,
    logger,
    normalize_playwright_cookie,
    parse_cookie_records,
)

__version__ = "5.5.0"


class MetaAI:
    """Meta AI SDK client."""

    def __init__(
        self,
        cookies: Optional[Union[Dict[str, str], List[Dict[str, Any]], str]] = None,
        access_token: Optional[str] = None,
        headed: bool = False,
        session_name: str = "metaai",
        user_agent: str = DEFAULT_UA,
        fb_email: Optional[str] = None,
        fb_password: Optional[str] = None,
        backend: str = "auto",
        cookie_records: Optional[List[Dict[str, Any]]] = None,
        origins: Optional[List[Dict[str, Any]]] = None,
        allow_empty_cookies: bool = False,
    ):
        if cookies is None and not allow_empty_cookies:
            cookies_map, parsed_records = get_cookie_records_from_env()
        else:
            cookies_map, parsed_records = parse_cookie_records(cookies)

        if cookie_records:
            clean_recs = [r for r in (normalize_playwright_cookie(c) for c in cookie_records) if r]
            if clean_recs:
                parsed_records = clean_recs
                for rec in clean_recs:
                    cookies_map[rec["name"]] = rec["value"]

        if not allow_empty_cookies and (not cookies_map.get("datr") or not cookies_map.get("ecto_1_sess")):
            raise MetaAIError(
                "cookies with 'datr' and 'ecto_1_sess' are required.\n\n"
                "You can pass a Cookie-Editor JSON array, a Cookie header string, a dict, "
                "or set META_AI_COOKIES_JSON / META_AI_DATR + META_AI_ECTO_1_SESS."
            )

        self.cookies = cookies_map
        self.cookie_records = parsed_records
        self.origins: List[Dict[str, Any]] = list(origins) if isinstance(origins, list) else []
        self.access_token = access_token or os.getenv("META_AI_ACCESS_TOKEN")
        self.headed = headed
        self.session_name = session_name
        self.user_agent = user_agent
        self.fb_email = fb_email
        self.fb_password = fb_password
        self.backend_preference = (backend or "auto").strip().lower()

        self.client = MetaAIClient(
            cookies=self.cookies,
            access_token=self.access_token,
            user_agent=user_agent,
        )

        self._browser: Optional[Any] = None
        self.backend_name: Optional[str] = None

        self.generation_api = GenerationAPI(
            session=self.client.session,
            cookies=self.cookies,
            access_token=self.access_token,
        )

    def is_browser_ready(self) -> bool:
        """Return True if the browser backend is currently alive."""
        if self._browser is None:
            return False
        if hasattr(self._browser, "is_alive"):
            return bool(self._browser.is_alive())
        return bool(getattr(self._browser, "_ready", False))

    def _get_browser(self, **kwargs):
        """Get or create the browser backend.

        Prefers Playwright (pure Python, faster, lower RAM in Docker/Heroku)
        when available, falling back to agent-browser if Playwright is not installed.
        """
        if self._browser is not None and self.is_browser_ready():
            return self._browser

        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None

        use_playwright = self.backend_preference in ("auto", "playwright")
        if use_playwright:
            try:
                from .playwright_backend import PlaywrightBackend, sync_playwright
                if sync_playwright is not None:
                    self._browser = PlaywrightBackend(
                        cookies=self.cookies,
                        cookie_records=self.cookie_records,
                        origins=self.origins,
                        headed=self.headed,
                        session_name=self.session_name,
                        user_agent=self.user_agent,
                    )
                    self.backend_name = "playwright"
                    logger.info("Using Playwright backend")
                elif self.backend_preference == "playwright":
                    raise BrowserNotInstalledError("Playwright is not installed.")
            except ImportError:
                if self.backend_preference == "playwright":
                    raise BrowserNotInstalledError("Playwright is not installed.")

        if self._browser is None:
            self._browser = BrowserBackend(
                cookies=self.cookies,
                headed=self.headed,
                session_name=self.session_name,
                user_agent=self.user_agent,
            )
            self.backend_name = "agent-browser"
            logger.info("Using agent-browser backend")

        setup_kwargs: Dict[str, Any] = {}
        if kwargs.get("on_progress") and hasattr(self._browser, "capture_debug_state"):
            setup_kwargs["on_progress"] = kwargs.get("on_progress")
        if kwargs.get("allow_logged_out") and hasattr(self._browser, "login_capture_frame"):
            setup_kwargs["allow_logged_out"] = True
        self._browser.setup(**setup_kwargs)
        self.generation_api.browser = self._browser
        return self._browser

    # ================================================================
    # Image Generation
    # ================================================================

    def generate_image_new(
        self,
        prompt: str,
        orientation: str = "VERTICAL",
        num_images: int = 1,
        new_conversation: bool = False,
        conversation_id: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Generate images using the browser method."""
        timeout = kwargs.get("timeout", 120)
        self._get_browser()
        return self.generation_api.generate_image(
            prompt,
            timeout=timeout,
            new_conversation=new_conversation,
            conversation_id=conversation_id,
            cancel_event=cancel_event,
        )

    def generate_image(self, prompt: str, **kwargs) -> Dict[str, Any]:
        """Alias for generate_image_new (backward compatibility)."""
        return self.generate_image_new(prompt, **kwargs)

    # ================================================================
    # Video Generation (NOT AVAILABLE on Meta AI)
    # ================================================================

    def generate_video_new(
        self,
        prompt: str,
        auto_poll: bool = True,
        max_poll_attempts: int = 15,
        poll_wait_seconds: int = 3,
        **kwargs,
    ) -> Dict[str, Any]:
        timeout = kwargs.get("timeout", 180)
        return self.generation_api.generate_video(prompt, timeout=timeout)

    def generate_video(self, prompt: str, **kwargs) -> Dict[str, Any]:
        return self.generate_video_new(prompt, **kwargs)

    def extend_video(
        self,
        media_id: str,
        source_media_url: Optional[str] = None,
        conversation_id: Optional[str] = None,
        auto_poll: bool = True,
        max_poll_attempts: int = 15,
        poll_wait_seconds: int = 3,
        **kwargs,
    ) -> Dict[str, Any]:
        raise GenerationError(
            "Video generation (extend) is not available on Meta AI. "
            "Meta AI does not currently support video generation."
        )

    # ================================================================
    # Chat
    # ================================================================

    def prompt(
        self,
        message: str,
        stream: bool = False,
        attempts: int = 0,
        new_conversation: bool = True,
        conversation_id: Optional[str] = None,
        images: Optional[list] = None,
        media_ids: Optional[list] = None,
        attachment_metadata: Optional[Dict[str, Any]] = None,
        is_image_generation: bool = False,
        orientation: Optional[str] = None,
        timeout: int = 120,
        thinking_mode: bool = False,
        cancel_event: Optional[threading.Event] = None,
        on_progress: Optional[Any] = None,
        **kwargs,
    ) -> Union[Dict, Generator[Dict, None, None]]:
        """Send a chat prompt to Meta AI with optional conversation resumption."""
        browser = self._get_browser(on_progress=on_progress)
        clean_cid = None if new_conversation else extract_conversation_id(conversation_id)

        send_kwargs: Dict[str, Any] = {
            "timeout": timeout,
            "thinking_mode": thinking_mode,
            "new_conversation": bool(new_conversation),
            "conversation_id": clean_cid,
            "cancel_event": cancel_event,
        }
        if on_progress is not None and hasattr(browser, "capture_debug_state"):
            send_kwargs["on_progress"] = on_progress

        result = browser.send_message(message, **send_kwargs)
        out_cid = result.get("conversation_id") or clean_cid or None
        urls = result.get("urls") or []
        text = result.get("text") or ""
        return {
            "message": text,
            "text": text,
            "urls": urls,
            "image_urls": urls,
            "conversation_id": out_cid,
            "url": result.get("url") or conversation_url(out_cid),
            "raw": result,
        }

    def retry(
        self,
        message: str,
        stream: bool = False,
        attempts: int = 0,
        new_conversation: bool = False,
        **kwargs,
    ) -> Dict[str, Any]:
        return self.prompt(message, stream=stream, new_conversation=new_conversation, **kwargs)

    # ================================================================
    # Conversation Management
    # ================================================================

    def list_conversations(self) -> List[Dict[str, str]]:
        self._get_browser()
        return self._browser.list_conversations()

    def new_conversation(self) -> None:
        self._get_browser()
        self._browser.new_chat()

    def open_conversation(self, conversation_id: str) -> None:
        self._get_browser()
        self._browser.open_conversation(conversation_id)

    # ================================================================
    # Media Fetching (HTTP)
    # ================================================================

    def fetch_card_media(self, card_id: str, card_type: str = "IMAGE_CARD") -> Dict[str, Any]:
        return self.generation_api.fetch_imagine_card_media(card_id, card_type)

    # ================================================================
    # DGW Frame Replay (Advanced)
    # ================================================================

    def replay_frame(self, frame_b64: str, timeout: int = 90) -> Dict[str, Any]:
        return self.client.replay_frame(frame_b64, timeout=timeout)

    # ================================================================
    # Warmup
    # ================================================================

    def warmup_conversation(self, conversation_id: str) -> bool:
        return self.client.warmup_conversation(conversation_id)

    # ================================================================
    # Cookie Management
    # ================================================================

    def get_cookies(self) -> dict:
        return self.cookies

    def get_cookies_dict(self) -> Dict[str, str]:
        return self.cookies

    def get_cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items())

    def get_access_token(self) -> Optional[str]:
        return self.access_token

    # ================================================================
    # Cleanup
    # ================================================================

    def capture_debug_state(self, *, take_screenshot: bool = False) -> Dict[str, Any]:
        """Return live browser debug info (and optional PNG bytes) if browser is running."""
        if self._browser is None or not hasattr(self._browser, "capture_debug_state"):
            return {"alive": False, "url": None, "title": None, "screenshot": None}
        return self._browser.capture_debug_state(take_screenshot=take_screenshot)

    def export_session_state(self):
        """Export live cookies and localStorage origins from the browser backend."""
        if self._browser is None or not hasattr(self._browser, "export_session_state"):
            return [], []
        return self._browser.export_session_state()

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
            self._browser = None

    def __enter__(self) -> "MetaAI":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
