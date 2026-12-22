"""Playwright browser backend — pure Python, no Node.js needed.

Drives headless Chromium directly via Playwright for reliable chat, image
generation, multi-conversation switching, auth expiry detection, and instant
multi-line prompt submission.
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from .exceptions import (
    AuthenticationError,
    BrowserNotInstalledError,
    CancelledError,
    ConnectionError,
    TimeoutError as MetaAITimeoutError,
)
from .utils import (
    DEFAULT_UA,
    build_default_cookie_records,
    conversation_url,
    extract_conversation_id,
    is_media_url,
    logger,
    normalize_playwright_cookie,
    parse_cookie_records,
)

try:
    from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright
except ImportError:
    sync_playwright = None
    Browser = None
    BrowserContext = None
    Page = None


COMPOSER_SELECTORS = (
    'textarea[data-testid="composer-input"]',
    'div[data-testid="composer-input"] [contenteditable="true"]',
    'textarea[placeholder*="Ask Meta"]',
    'textarea[placeholder*="Message"]',
    '[role="textbox"][contenteditable="true"]',
    '[role="textbox"]',
    'textarea',
)

SEND_BUTTON_SELECTORS = (
    'button[aria-label*="Send" i]',
    'button[data-testid*="send" i]',
    'button[type="submit"]',
)

SNAPSHOT_JS = """
() => {
    const mediaUrls = [];
    const seen = new Set();
    for (const el of document.querySelectorAll('img[src], video[src], source[src], a[href]')) {
        const src = el.getAttribute('src') || el.getAttribute('href') || '';
        if (src && (src.includes('fbcdn') || src.includes('scontent') || src.includes('metaaiusercontent')) && !seen.has(src)) {
            seen.add(src);
            mediaUrls.push(src);
        }
    }

    const msgSelectors = [
        '[class*="assistant-message"]',
        '[data-testid*="assistant-message"]',
        '[data-testid*="bot-message"]',
        'article[data-author="assistant"]',
    ];
    let msgs = [];
    for (const sel of msgSelectors) {
        const found = document.querySelectorAll(sel);
        if (found.length > 0) {
            msgs = Array.from(found);
            break;
        }
    }
    const lastText = msgs.length > 0 ? (msgs[msgs.length - 1].textContent || '').trim() : '';

    const stopBtn = document.querySelector(
        'button[aria-label*="Stop" i], button[data-testid*="stop" i]'
    );
    const isGenerating = Boolean(stopBtn && stopBtn.offsetParent !== null);

    return {
        mediaUrls,
        assistantCount: msgs.length,
        lastText,
        isGenerating,
    };
}
"""

AUTH_CHECK_JS = """
() => {
    const href = (window.location && window.location.href) || '';
    const hasComposer = Boolean(
        document.querySelector(
            'textarea[data-testid="composer-input"], ' +
            'div[data-testid="composer-input"] [contenteditable="true"], ' +
            'textarea[placeholder*="Ask Meta"], ' +
            '[role="textbox"], textarea'
        )
    );
    const bodyText = (document.body && document.body.innerText || '').slice(0, 2000).toLowerCase();
    const loginSignals = [
        'log in with facebook',
        'log in with instagram',
        'continue with facebook',
        'continue with instagram',
        'sign in to continue',
        'log in to continue',
        'your session has expired',
    ];
    const hasLoginWall = !hasComposer && loginSignals.some((s) => bodyText.includes(s));
    return { href, hasComposer, hasLoginWall };
}
"""


class PlaywrightBackend:
    """Browser automation backend using Playwright (pure Python)."""

    def __init__(
        self,
        cookies: Any,
        headed: bool = False,
        session_name: str = "metaai",
        user_agent: str = DEFAULT_UA,
        cookie_records: Optional[List[Dict[str, Any]]] = None,
    ):
        parsed_map, parsed_records = parse_cookie_records(cookies)
        self.cookies = parsed_map
        if cookie_records:
            clean_recs = [r for r in (normalize_playwright_cookie(c) for c in cookie_records) if r]
            self.cookie_records = clean_recs or parsed_records or build_default_cookie_records(self.cookies)
        else:
            self.cookie_records = parsed_records or build_default_cookie_records(self.cookies)
        self.headed = headed
        self.session_name = session_name
        self.user_agent = user_agent
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._ready = False
        self._current_mode: Optional[str] = None

    def _check_installed(self) -> None:
        if sync_playwright is None:
            raise BrowserNotInstalledError(
                "Playwright is not installed. Install it with:\n"
                "  pip install metaai-sdk[playwright]\n"
                "  playwright install chromium\n"
                "  playwright install-deps  # Linux only"
            )

    def build_playwright_cookies(self) -> List[Dict[str, Any]]:
        """Return strictly normalized Playwright cookie dicts (preserving httpOnly/secure/sameSite/expires)."""
        source = self.cookie_records or build_default_cookie_records(self.cookies)
        out: List[Dict[str, Any]] = []
        for raw in source:
            rec = normalize_playwright_cookie(raw)
            if rec:
                out.append(rec)
        return out

    def is_alive(self) -> bool:
        """Return True if the Playwright browser & page are still open and healthy."""
        if not self._ready or self._browser is None or self._page is None:
            return False
        try:
            return bool(self._browser.is_connected()) and not self._page.is_closed()
        except Exception:
            return False

    def setup(self) -> None:
        """Start Chromium, inject cookies, and load https://www.meta.ai/."""
        self._check_installed()
        self.close()

        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(
            headless=not self.headed,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-default-apps",
                "--disable-sync",
                "--mute-audio",
                "--no-first-run",
                "--renderer-process-limit=1",
                "--js-flags=--max-old-space-size=256",
            ],
        )

        self._context = self._browser.new_context(
            user_agent=self.user_agent,
            viewport={"width": 1280, "height": 720},
        )

        cookie_list = self.build_playwright_cookies()
        if cookie_list:
            self._context.add_cookies(cookie_list)

        self._page = self._context.new_page()
        self._page.goto("https://www.meta.ai/", wait_until="domcontentloaded", timeout=60000)
        self._wait_for_composer(timeout_ms=10000)
        self._dismiss_overlays()

        # Reload once so Meta AI hydrates fully with injected cookies
        self._page.reload(wait_until="domcontentloaded", timeout=60000)
        self._wait_for_composer(timeout_ms=12000)
        self._dismiss_overlays()
        self._check_auth()

        self._ready = True
        self._current_mode = None
        logger.info("Playwright backend ready")

    def _ensure_ready(self) -> None:
        if not self.is_alive():
            self.setup()

    def _wait_for_composer(self, timeout_ms: int = 12000) -> bool:
        """Wait briefly until any chat composer selector is present."""
        if not self._page:
            return False
        deadline = time.time() + (timeout_ms / 1000.0)
        while time.time() < deadline:
            for selector in COMPOSER_SELECTORS:
                try:
                    el = self._page.query_selector(selector)
                    if el and el.is_visible():
                        return True
                except Exception:
                    continue
            time.sleep(0.4)
        return False

    def _check_auth(self) -> None:
        """Raise AuthenticationError if Meta AI redirected to login or cookies expired."""
        if not self._page:
            return
        try:
            url = (self._page.url or "").lower()
            if any(token in url for token in ("facebook.com/login", "auth.meta.com", "/login", "checkpoint")):
                raise AuthenticationError(
                    "Meta AI redirected to login. Your datr / ecto_1_sess cookies are invalid or expired."
                )
            info = self._page.evaluate(AUTH_CHECK_JS)
            if isinstance(info, dict) and info.get("hasLoginWall"):
                raise AuthenticationError(
                    "Meta AI session expired (login wall detected). Update datr and ecto_1_sess cookies."
                )
        except AuthenticationError:
            raise
        except Exception as exc:
            logger.debug("Auth check skipped due to transient DOM state: %s", exc)

    def _dismiss_overlays(self) -> None:
        """Dismiss cookie consent, dialogs, and overlays that might block the input."""
        if not self._page:
            return
        try:
            for text in ("Dismiss", "Accept all", "Accept", "Got it", "Close", "Not now"):
                try:
                    btn = self._page.query_selector(f'button:has-text("{text}")')
                    if btn and btn.is_visible():
                        btn.click(timeout=2000)
                        time.sleep(0.5)
                        logger.info("Dismissed overlay: %s", text)
                except Exception:
                    pass
        except Exception:
            pass

    def _snapshot_dom(self) -> Dict[str, Any]:
        """Capture current media URLs and assistant message state before/during generation."""
        if not self._page:
            return {"mediaUrls": [], "assistantCount": 0, "lastText": "", "isGenerating": False}
        try:
            data = self._page.evaluate(SNAPSHOT_JS)
            if isinstance(data, dict):
                return data
        except Exception as exc:
            logger.debug("DOM snapshot error: %s", exc)
        return {"mediaUrls": [], "assistantCount": 0, "lastText": "", "isGenerating": False}

    def _get_conversation_id(self) -> str:
        if not self._page:
            return ""
        try:
            cid = extract_conversation_id(self._page.url)
            if cid:
                return cid
            m = re.search(r"/prompt/([A-Za-z0-9_-]+)", self._page.url or "")
            if m:
                return m.group(1)
        except Exception:
            pass
        return ""

    def open_conversation(self, conversation_id: str) -> None:
        """Navigate directly to a specific Meta AI conversation thread."""
        cid = extract_conversation_id(conversation_id)
        if not cid:
            raise ConnectionError("Invalid Meta AI conversation_id.")
        self._ensure_ready()

        if self._get_conversation_id() == cid:
            return

        target_url = conversation_url(cid)
        logger.info("Navigating to Meta AI conversation %s", cid)
        self._page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
        self._wait_for_composer(timeout_ms=12000)
        self._dismiss_overlays()
        self._check_auth()
        # Allow existing thread messages to hydrate before taking baseline snapshot
        time.sleep(1.5)

    def new_chat(self) -> None:
        """Start a fresh Meta AI conversation and guarantee isolation from prior thread."""
        self._ensure_ready()
        clicked = False
        for sel in ('a:has-text("New chat")', 'button:has-text("New chat")', 'a[href="/"]'):
            try:
                el = self._page.query_selector(sel)
                if el and el.is_visible():
                    el.click(timeout=3000)
                    clicked = True
                    time.sleep(1.2)
                    break
            except Exception:
                continue

        # Guarantee we are NOT still on a previous /prompt/{id} thread
        if not clicked or self._get_conversation_id():
            self._page.goto("https://www.meta.ai/", wait_until="domcontentloaded", timeout=60000)
            self._wait_for_composer(timeout_ms=12000)

        self._dismiss_overlays()
        self._check_auth()

    def _switch_mode(self, mode_name: str) -> None:
        """Switch between Instant and Thinking modes when changed."""
        if not self._page or self._current_mode == mode_name:
            return
        try:
            mode_button = self._page.query_selector('button:has-text("Instant"), button:has-text("Thinking")')
            if not mode_button or not mode_button.is_visible():
                return
            label = (mode_button.inner_text() or "").strip()
            if mode_name.lower() in label.lower():
                self._current_mode = mode_name
                return
            mode_button.click(timeout=3000)
            time.sleep(0.6)
            mode_item = self._page.query_selector(f'[role="menuitemcheckbox"]:has-text("{mode_name}")')
            if not mode_item:
                mode_item = self._page.query_selector(f'[role="menuitem"]:has-text("{mode_name}")')
            if mode_item:
                mode_item.click(timeout=3000)
                time.sleep(0.6)
                self._current_mode = mode_name
        except Exception as exc:
            logger.debug("Mode switch to %s skipped: %s", mode_name, exc)

    def _fill_and_submit(self, prompt: str) -> None:
        """Insert a single- or multi-line prompt instantaneously without premature Enter submit."""
        if not self._page:
            raise ConnectionError("Browser page is not initialized.")

        clean_prompt = str(prompt or "").replace("\r\n", "\n").replace("\r", "\n")
        filled = False

        for selector in COMPOSER_SELECTORS:
            try:
                el = self._page.query_selector(selector)
                if not el or not el.is_visible():
                    continue
                el.scroll_into_view_if_needed(timeout=4000)
                el.click(timeout=4000)
                time.sleep(0.15)

                tag = (el.evaluate("e => (e.tagName || '').toLowerCase()") or "").lower()
                if tag in ("textarea", "input"):
                    el.fill(clean_prompt, timeout=5000)
                else:
                    # contenteditable div: select all + delete, then insert_text per line with Shift+Enter
                    self._page.keyboard.press("Control+A")
                    self._page.keyboard.press("Backspace")
                    lines = clean_prompt.split("\n")
                    for idx, line in enumerate(lines):
                        if line:
                            self._page.keyboard.insert_text(line)
                        if idx < len(lines) - 1:
                            self._page.keyboard.press("Shift+Enter")
                filled = True
                logger.info("Filled prompt using selector: %s", selector)
                break
            except Exception as exc:
                logger.debug("Composer selector %s failed: %s", selector, exc)
                continue

        if not filled:
            # React-compatible native textarea setter fallback
            ok = self._page.evaluate(
                """
                (text) => {
                    const ta = document.querySelector('textarea[data-testid="composer-input"], textarea');
                    if (!ta) return false;
                    ta.focus();
                    const proto = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value');
                    if (proto && proto.set) {
                        proto.set.call(ta, text);
                    } else {
                        ta.value = text;
                    }
                    ta.dispatchEvent(new Event('input', { bubbles: true }));
                    ta.dispatchEvent(new Event('change', { bubbles: true }));
                    return true;
                }
                """,
                clean_prompt,
            )
            if not ok:
                self._check_auth()
                raise ConnectionError("Could not locate Meta AI chat input box.")
            filled = True

        time.sleep(0.25)

        # Prefer explicit Send button if enabled, else press Enter
        submitted = False
        for btn_sel in SEND_BUTTON_SELECTORS:
            try:
                btn = self._page.query_selector(btn_sel)
                if btn and btn.is_visible() and btn.is_enabled():
                    btn.click(timeout=2500)
                    submitted = True
                    break
            except Exception:
                continue

        if not submitted:
            self._page.keyboard.press("Enter")

    def send_message(
        self,
        prompt: str,
        timeout: int = 120,
        thinking_mode: bool = False,
        new_conversation: bool = False,
        conversation_id: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """Send a prompt and return NEW media URLs + NEW text response + conversation_id."""
        if cancel_event and cancel_event.is_set():
            raise CancelledError("Request cancelled before starting.")

        self._ensure_ready()

        if new_conversation:
            self.new_chat()
        elif conversation_id:
            self.open_conversation(conversation_id)

        self._dismiss_overlays()
        self._check_auth()
        self._switch_mode("Thinking" if thinking_mode else "Instant")

        if cancel_event and cancel_event.is_set():
            raise CancelledError("Request cancelled before sending prompt.")

        # Capture DOM baseline BEFORE submitting so Turn 2+ never returns Turn 1's reply/media
        baseline = self._snapshot_dom()
        existing_urls: Set[str] = set(baseline.get("mediaUrls") or [])
        prev_count = int(baseline.get("assistantCount") or 0)
        prev_text = str(baseline.get("lastText") or "")

        self._fill_and_submit(prompt)

        urls, text = self._wait_for_response(
            timeout=timeout,
            existing_urls=existing_urls,
            prev_count=prev_count,
            prev_text=prev_text,
            cancel_event=cancel_event,
        )

        # Give URL a moment to update on Turn 1 if still on root /
        conv_id = self._get_conversation_id()
        if not conv_id:
            time.sleep(0.8)
            conv_id = self._get_conversation_id()

        return {
            "urls": urls,
            "text": text,
            "conversation_id": conv_id,
            "url": conversation_url(conv_id),
        }

    def _wait_for_response(
        self,
        timeout: int,
        existing_urls: Optional[Set[str]] = None,
        prev_count: int = 0,
        prev_text: str = "",
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[List[str], str]:
        """Wait strictly for NEW media URLs or a NEW assistant text message."""
        urls: Set[str] = set()
        last_text = ""
        text_stable_count = 0
        start = time.time()
        existing = existing_urls or set()
        poll_idx = 0

        while time.time() - start < timeout:
            if cancel_event and cancel_event.is_set():
                raise CancelledError("Request cancelled while waiting for Meta AI response.")

            time.sleep(1.0)
            poll_idx += 1

            if poll_idx % 5 == 0:
                self._check_auth()

            snap = self._snapshot_dom()
            is_generating = bool(snap.get("isGenerating"))

            # 1. Collect strictly NEW generated media URLs
            for src in snap.get("mediaUrls") or []:
                if isinstance(src, str) and src not in existing and is_media_url(src):
                    urls.add(src)

            if urls:
                # Wait briefly for remaining images in a 2-4 image grid to appear
                grace_end = min(start + timeout, time.time() + 3.0)
                while time.time() < grace_end:
                    if cancel_event and cancel_event.is_set():
                        raise CancelledError("Request cancelled while collecting generated images.")
                    time.sleep(0.75)
                    snap2 = self._snapshot_dom()
                    for src in snap2.get("mediaUrls") or []:
                        if isinstance(src, str) and src not in existing and is_media_url(src):
                            urls.add(src)
                final_snap = self._snapshot_dom()
                new_text = self._extract_new_text(final_snap, prev_count, prev_text)
                return sorted(urls), new_text

            # 2. Check strictly NEW assistant text response
            candidate_text = self._extract_new_text(snap, prev_count, prev_text)
            if candidate_text:
                if candidate_text == last_text and not is_generating:
                    text_stable_count += 1
                    if text_stable_count >= 2:
                        return [], candidate_text
                else:
                    text_stable_count = 0
                    last_text = candidate_text

        if urls or last_text:
            return sorted(urls), last_text

        self._check_auth()
        raise MetaAITimeoutError(f"Meta AI did not produce a response within {timeout}s.")

    @staticmethod
    def _extract_new_text(snap: Dict[str, Any], prev_count: int, prev_text: str) -> str:
        count = int(snap.get("assistantCount") or 0)
        text = str(snap.get("lastText") or "").strip()
        if not text:
            return ""
        if count > prev_count:
            return text
        if text != prev_text:
            return text
        return ""

    def list_conversations(self) -> List[dict]:
        """Get all conversations from the sidebar."""
        self._ensure_ready()
        try:
            convs = self._page.evaluate(
                """
                () => {
                    const links = Array.from(document.querySelectorAll('a[href*="/prompt/"]'));
                    const seen = new Set();
                    const out = [];
                    for (const a of links) {
                        const title = (a.textContent || '').trim();
                        const url = a.href || '';
                        if (!title || !url || seen.has(url)) continue;
                        seen.add(url);
                        out.push({ title, url });
                    }
                    return out;
                }
                """
            )
            result = []
            for c in convs or []:
                if isinstance(c, dict):
                    url = c.get("url", "")
                    cid = extract_conversation_id(url) or (
                        url.split("/prompt/")[-1] if "/prompt/" in url else ""
                    )
                    result.append({
                        "id": cid,
                        "title": c.get("title", ""),
                        "url": url,
                    })
            return result
        except Exception:
            return []

    def use_as_reference(self, image_url: str, prompt: str, timeout: int = 120) -> Dict[str, Any]:
        """Use an existing image as a reference for a new generation."""
        self._ensure_ready()
        try:
            ref_button = self._page.query_selector('button[aria-label="Use as reference"]')
            if ref_button and ref_button.is_visible():
                ref_button.click(timeout=3000)
                time.sleep(1.5)

            self._dismiss_overlays()
            baseline = self._snapshot_dom()
            self._fill_and_submit(prompt)
            urls, text = self._wait_for_response(
                timeout=timeout,
                existing_urls=set(baseline.get("mediaUrls") or []),
                prev_count=int(baseline.get("assistantCount") or 0),
                prev_text=str(baseline.get("lastText") or ""),
            )
            conv_id = self._get_conversation_id()
            return {"urls": urls, "text": text, "conversation_id": conv_id, "url": conversation_url(conv_id)}
        except Exception as exc:
            return {"urls": [], "text": "", "conversation_id": "", "error": str(exc)}

    def close(self) -> None:
        try:
            if self._page:
                self._page.close()
        except Exception:
            pass
        try:
            if self._context:
                self._context.close()
        except Exception:
            pass
        try:
            if self._browser:
                self._browser.close()
        except Exception:
            pass
        try:
            if self._playwright:
                self._playwright.stop()
        except Exception:
            pass
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._ready = False
        self._current_mode = None
