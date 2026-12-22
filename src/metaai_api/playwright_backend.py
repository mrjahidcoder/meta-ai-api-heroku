"""Playwright browser backend — pure Python, no Node.js needed.

Drives headless Chromium directly via Playwright using verified 2026 Meta AI
DOM selectors:
- Lexical composer: div[data-testid="composer-input"][contenteditable="true"]
- Send button: button[data-testid="composer-send-button"]
- Mode switcher: button[data-testid="composer-mode-dropdown-button"]
  -> [data-testid="composer-mode-option-think_fast" | "composer-mode-option-think_hard"]
- New chat: a[data-testid="new-chat-button"]
- Assistant replies: [data-testid="assistant-message"] (.markdown-content)
  with native completion attributes data-streaming-complete="true" / data-streaming-state="DONE"
"""
from __future__ import annotations

import os
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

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
    filter_meta_browser_cookies,
    is_allowed_login_url,
    is_media_url,
    is_meta_ai_domain,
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


# Logged-in composer selectors (Lexical contenteditable div FIRST — Meta AI keeps a hidden
# dummy <textarea data-testid="composer-input"> in the DOM that must NOT be filled!)
COMPOSER_SELECTORS = (
    'div[data-testid="composer-input"][role="textbox"]',
    'div[data-testid="composer-input"][contenteditable="true"]',
    '[data-testid="composer-input"][contenteditable="true"]',
    '[data-lexical-editor="true"][contenteditable="true"]',
    'div[contenteditable="true"][role="textbox"]',
    '[data-slot="composer-input"] [contenteditable="true"]',
    '[data-slot="composer-input"] textarea',
    'textarea[placeholder*="Ask Meta" i]',
    'textarea[placeholder*="Message" i]',
    'div[contenteditable="true"]',
)

SEND_BUTTON_SELECTORS = (
    'button[data-testid="composer-send-button"]',
    'button[aria-label="Send"]',
    'button[aria-label*="Send" i]',
    'button[data-testid*="send" i]',
    '[role="button"][aria-label*="Send" i]',
)

NEW_CHAT_SELECTORS = (
    'a[data-testid="new-chat-button"]',
    'button[data-testid="new-chat-button"]',
    'a:has-text("New chat")',
    'button:has-text("New chat")',
)

SNAPSHOT_JS = r"""
() => {
    const MEDIA_SEL =
        'img[src*="fbcdn"], img[src*="scontent"], img[src*="metaaiusercontent"], ' +
        'video[src*="fbcdn"], video[src*="scontent"], ' +
        'source[src*="fbcdn"], source[src*="scontent"], ' +
        'a[href*="fbcdn"], a[href*="scontent"], a[href*="metaaiusercontent"]';

    const collectUrls = (root, requireLarge) => {
        const out = [];
        const seen = new Set();
        if (!root) return out;
        for (const el of root.querySelectorAll(MEDIA_SEL)) {
            if (el.closest('nav, [data-slot="sidebar"]')) continue;
            const src = el.getAttribute('src') || el.getAttribute('href') || '';
            if (!src) continue;
            if (requireLarge && el.tagName === 'IMG') {
                const w = el.naturalWidth || el.clientWidth || 0;
                const h = el.naturalHeight || el.clientHeight || 0;
                if ((w > 0 && w < 80) && (h > 0 && h < 80)) continue;
            }
            if (!seen.has(src)) {
                seen.add(src);
                out.push(src);
            }
        }
        return out;
    };
    const mediaUrls = collectUrls(document, true);

    const extractReplyText = (el) => {
        if (!el) return '';
        const proseNodes = Array.from(el.querySelectorAll('.prose.ur-markdown, .prose, .ur-markdown'))
            .filter(n => !n.closest('[data-testid="thinking-status"], [data-testid="subagent-cot-list"]'));
        if (proseNodes.length > 0) {
            const txt = proseNodes
                .map(n => (n.innerText || n.textContent || '').trim())
                .filter(Boolean)
                .join('\n\n')
                .trim();
            if (txt && !/^(show thinking|hide thinking|thinking\.{0,3})$/i.test(txt)) return txt;
        }
        const mdNodes = Array.from(el.querySelectorAll('.markdown-content, [data-slot="markdown"]'))
            .filter(n =>
                !n.querySelector('[data-testid="thinking-status"], [data-testid="subagent-cot-list"]') &&
                !n.closest('[data-testid="thinking-status"], [data-testid="subagent-cot-list"]')
            );
        if (mdNodes.length > 0) {
            const txt = mdNodes
                .map(n => (n.innerText || n.textContent || '').trim())
                .filter(Boolean)
                .join('\n\n')
                .trim();
            if (txt && !/^(show thinking|hide thinking|thinking\.{0,3})$/i.test(txt)) return txt;
        }
        const clone = el.cloneNode(true);
        for (const rm of clone.querySelectorAll('[data-testid="thinking-status"], [data-testid="subagent-cot-list"], [data-testid="sources-pill"], button, [role="button"]')) {
            rm.remove();
        }
        const fallback = (clone.innerText || clone.textContent || '').trim();
        if (!fallback || /^(show thinking|hide thinking|thinking\.{0,3})$/i.test(fallback)) return '';
        return fallback;
    };

    const primaryMsgs = Array.from(document.querySelectorAll('[data-testid="assistant-message"]'));
    let msgs = [];
    let matchedSelector = null;
    let streamingComplete = null;
    let streamingState = null;

    if (primaryMsgs.length > 0) {
        msgs = primaryMsgs;
        matchedSelector = '[data-testid="assistant-message"]';
        const lastEl = msgs[msgs.length - 1];
        streamingComplete = lastEl.getAttribute('data-streaming-complete');
        streamingState = lastEl.getAttribute('data-streaming-state');
    } else {
        const fallbackSelectors = [
            '[role="article"][aria-label="Meta AI response"]',
            '[class*="assistant-message"]',
            '[data-testid*="assistant-message"]',
            '[data-message-author-role="assistant"]',
            'article[data-author="assistant"]',
        ];
        for (const sel of fallbackSelectors) {
            const found = Array.from(document.querySelectorAll(sel)).filter(el => {
                if (!el || el.closest('nav, [data-slot="sidebar"], [data-slot="composer-input"]')) return false;
                return extractReplyText(el).length > 0;
            });
            if (found.length > 0) {
                msgs = found;
                matchedSelector = sel;
                const inner = msgs[msgs.length - 1].querySelector('[data-testid="assistant-message"]');
                if (inner) {
                    streamingComplete = inner.getAttribute('data-streaming-complete');
                    streamingState = inner.getAttribute('data-streaming-state');
                }
                break;
            }
        }
    }

    const lastEl = msgs.length > 0 ? msgs[msgs.length - 1] : null;
    const lastText = lastEl ? extractReplyText(lastEl) : '';
    const lastMediaUrls = lastEl ? collectUrls(lastEl, true) : [];
    const isMediaImg = (img) => {
        const src = img.getAttribute('src') || '';
        if (src.startsWith('blob:') || src.startsWith('data:image/')) return true;
        if (src.includes('fbcdn') || src.includes('scontent') || src.includes('metaaiusercontent')) {
            const w = img.naturalWidth || img.clientWidth || 0;
            const h = img.naturalHeight || img.clientHeight || 0;
            return !((w > 0 && w < 80) && (h > 0 && h < 80));
        }
        return false;
    };
    const hasPendingImage = Boolean(
        lastEl && (
            lastEl.querySelector('[role="progressbar"], [data-testid*="image-loading"], [data-testid*="imagine-loading"]') ||
            Array.from(lastEl.querySelectorAll('img')).some(img => {
                const src = img.getAttribute('src') || '';
                if (src.startsWith('blob:') || src.startsWith('data:image/')) return true;
                return isMediaImg(img) && (!img.complete || img.naturalWidth === 0);
            })
        )
    );

    // O(1) optimization: ONLY clone the full conversation feed as a fallback when no
    // explicit assistant-message nodes exist (avoids memory/CPU spikes on long 1M-context threads).
    let mainText = '';
    if (msgs.length === 0) {
        const mainRoot = document.querySelector('[role="feed"][aria-label="Conversation messages"], main, [role="main"]') || document.body;
        if (mainRoot) {
            const clone = mainRoot.cloneNode(true);
            for (const rm of clone.querySelectorAll('nav, [data-slot="sidebar"], [data-slot="composer-input"], [data-slot="logged-out-composer-input"], [data-slot="logged-out-composer-controls"], [data-message-role="user"], textarea, input, script, style, svg')) {
                rm.remove();
            }
            mainText = (clone.innerText || clone.textContent || '').trim();
        }
    }

    const feed = document.querySelector('div[role="feed"][aria-label="Conversation messages"]');
    const feedBusy = feed ? feed.getAttribute('aria-busy') === 'true' : false;
    const stopBtn = document.querySelector(
        'button[data-testid="composer-stop-button"], button[aria-label*="Stop" i], button[data-testid*="stop" i]'
    );
    const stopVisible = Boolean(stopBtn && stopBtn.offsetParent !== null);
    const attrStreaming = streamingComplete === 'false' || (streamingState !== null && streamingState !== 'DONE' && streamingState !== '');
    const isGenerating = feedBusy || stopVisible || attrStreaming;
    const isComplete = streamingComplete === 'true' || streamingState === 'DONE';

    return {
        url: window.location ? window.location.href : '',
        title: document.title || '',
        mediaUrls,
        lastMediaUrls,
        hasPendingImage,
        assistantCount: msgs.length,
        matchedSelector,
        lastText,
        mainText: mainText.slice(-8000),
        isGenerating,
        isComplete,
        streamingState,
        feedBusy,
    };
}
"""

AUTH_CHECK_JS = r"""
() => {
    const href = (window.location && window.location.href) || '';
    const loggedOutComposer = Boolean(
        document.querySelector('[data-slot="logged-out-composer-input"], [data-slot="logged-out-composer-controls"]')
    );
    const loginBtn = document.querySelector('button[data-testid="login-button"], a[data-testid="login-button"]');
    const loginBtnVisible = Boolean(loginBtn && loginBtn.offsetParent !== null);

    const loggedInComposer = Boolean(
        Array.from(document.querySelectorAll(
            'div[data-testid="composer-input"][contenteditable="true"], ' +
            '[data-testid="composer-input"][role="textbox"], ' +
            '[data-lexical-editor="true"][contenteditable="true"], ' +
            'div[contenteditable="true"][role="textbox"]'
        )).find(el => el && el.offsetParent !== null && !el.closest('[data-slot="logged-out-composer-input"]'))
    );

    const bodyText = (document.body && document.body.innerText || '').slice(0, 2500).toLowerCase();
    const loginSignals = [
        'log in with facebook',
        'log in with instagram',
        'continue with facebook',
        'continue with instagram',
        'sign in to continue',
        'log in to continue',
        'your session has expired',
    ];
    const hasLoginTextWall = !loggedInComposer && loginSignals.some((s) => bodyText.includes(s));
    const hasRegionBlock = !loggedInComposer && (
        bodyText.includes("isn't available in your country") ||
        bodyText.includes("not available in your country") ||
        bodyText.includes("not yet available in your region")
    );

    const isLoggedOut = loggedOutComposer || (loginBtnVisible && !loggedInComposer) || hasLoginTextWall;
    return {
        href,
        title: document.title || '',
        loggedInComposer,
        loggedOutComposer,
        loginBtnVisible,
        hasLoginTextWall,
        hasRegionBlock,
        isLoggedOut,
        bodyPreview: (document.body && document.body.innerText || '').trim().slice(0, 600),
    };
}
"""

NOISE_LINES = frozenset({
    "instant", "thinking", "show thinking", "hide thinking", "thinking...", "sources",
    "copy", "good response", "bad response", "share",
    "regenerate", "retry", "like", "dislike", "more", "stop", "send",
    "new chat", "ask meta ai", "ask meta ai...", "ask meta ai anything...", "meta ai",
    "meta ai can make mistakes. check important info.",
})


def _extract_fallback_diff(prev_main: str, curr_main: str, prompt: str) -> str:
    """Extract newly added assistant reply text by diffing main pane text when explicit selectors fail."""
    if not curr_main or curr_main == prev_main:
        return ""
    prev_lines = [ln.strip() for ln in (prev_main or "").splitlines() if ln.strip()]
    curr_lines = [ln.strip() for ln in (curr_main or "").splitlines() if ln.strip()]
    if not curr_lines:
        return ""

    idx = 0
    while idx < len(prev_lines) and idx < len(curr_lines) and prev_lines[idx] == curr_lines[idx]:
        idx += 1
    added = curr_lines[idx:]
    if not added:
        return ""

    prompt_clean = (prompt or "").strip()
    prompt_lines = {ln.strip() for ln in prompt_clean.splitlines() if ln.strip()}
    filtered: List[str] = []
    for ln in added:
        low = ln.lower()
        if low in NOISE_LINES:
            continue
        if ln == prompt_clean or ln in prompt_lines:
            continue
        if low.startswith("meta ai can make mistakes"):
            continue
        filtered.append(ln)
    return "\n".join(filtered).strip()


ALLOWED_LOGIN_KEYS = frozenset({
    "Enter", "Backspace", "Tab", "Shift+Tab", "Escape", "Delete", "Space",
    "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight",
    "Home", "End", "PageUp", "PageDown",
    "Control+a", "Control+c", "Control+v", "Control+x",
})

VIEWPORT_WIDTH = 1024
VIEWPORT_HEIGHT = 680


class PlaywrightBackend:
    """Browser automation backend using Playwright (pure Python)."""

    def __init__(
        self,
        cookies: Any = None,
        headed: bool = False,
        session_name: str = "metaai",
        user_agent: str = DEFAULT_UA,
        cookie_records: Optional[List[Dict[str, Any]]] = None,
        origins: Optional[List[Dict[str, Any]]] = None,
    ):
        parsed_map, parsed_records = parse_cookie_records(cookies)
        self.cookies = parsed_map
        if cookie_records:
            clean_recs = [r for r in (normalize_playwright_cookie(c) for c in cookie_records) if r]
            self.cookie_records = clean_recs or parsed_records or build_default_cookie_records(self.cookies)
        else:
            self.cookie_records = parsed_records or build_default_cookie_records(self.cookies)
        self.origins: List[Dict[str, Any]] = list(origins) if isinstance(origins, list) else []
        self.headed = headed
        self.session_name = session_name
        self.user_agent = user_agent
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._ready = False
        self._current_mode: Optional[str] = None
        self._just_opened_home = False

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

    def capture_debug_state(self, *, take_screenshot: bool = False) -> Dict[str, Any]:
        """Inspect current page state (and optional PNG bytes) for diagnostics."""
        if not self._page or self._page.is_closed():
            return {"alive": False, "url": None, "title": None, "screenshot": None}
        info: Dict[str, Any] = {"alive": True, "url": None, "title": None, "screenshot": None}
        try:
            info["url"] = self._page.url
            auth = self._page.evaluate(AUTH_CHECK_JS)
            snap = self._snapshot_dom()
            info.update({
                "title": auth.get("title") or snap.get("title"),
                "logged_in_composer": bool(auth.get("loggedInComposer")),
                "logged_out_composer": bool(auth.get("loggedOutComposer")),
                "login_button_visible": bool(auth.get("loginBtnVisible")),
                "is_logged_out": bool(auth.get("isLoggedOut")),
                "has_region_block": bool(auth.get("hasRegionBlock")),
                "assistant_count": int(snap.get("assistantCount") or 0),
                "matched_selector": snap.get("matchedSelector"),
                "is_generating": bool(snap.get("isGenerating")),
                "is_complete": bool(snap.get("isComplete")),
                "streaming_state": snap.get("streamingState"),
                "last_text_preview": str(snap.get("lastText") or "")[:400],
                "body_preview": str(auth.get("bodyPreview") or "")[:600],
            })
        except Exception as exc:
            info["inspect_error"] = str(exc)

        if take_screenshot:
            try:
                info["screenshot"] = self._page.screenshot(type="png", full_page=False, timeout=8000)
            except Exception as exc:
                info["screenshot_error"] = str(exc)
        return info

    def setup(
        self,
        on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None,
        *,
        allow_logged_out: bool = False,
    ) -> None:
        """Start low-RAM Chromium, restore saved cookies/localStorage, and load https://www.meta.ai/."""
        self._check_installed()
        self.close()

        if on_progress:
            on_progress("launching_chromium", None)

        try:
            js_max_mb = max(128, min(1024, int(os.getenv("CHROME_JS_MAX_MB", "256") or "256")))
        except ValueError:
            js_max_mb = 256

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
                "--disable-component-update",
                "--disable-domain-reliability",
                "--disable-features=Translate,BackForwardCache,AcceptCHFrame,MediaRouter,OptimizationHints",
                "--disable-blink-features=AutomationControlled",
                "--disk-cache-size=10485760",
                "--mute-audio",
                "--no-first-run",
                "--renderer-process-limit=1",
                f"--js-flags=--max-old-space-size={js_max_mb}",
            ],
        )

        cookie_list = self.build_playwright_cookies()
        context_kwargs: Dict[str, Any] = {
            "user_agent": self.user_agent,
            "viewport": {"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
        }
        if self.origins:
            context_kwargs["storage_state"] = {
                "cookies": cookie_list,
                "origins": self.origins,
            }

        self._context = self._browser.new_context(**context_kwargs)
        self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
        )

        if cookie_list and not self.origins:
            self._context.add_cookies(cookie_list)

        if on_progress:
            on_progress("loading_meta_ai", None)

        self._page = self._context.new_page()
        self._page.goto("https://www.meta.ai/", wait_until="domcontentloaded", timeout=45000)
        if allow_logged_out:
            time.sleep(1.5)
            self._dismiss_overlays()
            self._ready = True
            self._current_mode = None
            self._just_opened_home = True
            logger.info("Playwright interactive login browser ready")
            return

        self._wait_for_composer(timeout_ms=12000)
        self._dismiss_overlays()

        self._check_auth()

        self._ready = True
        self._current_mode = None
        self._just_opened_home = True
        if on_progress:
            on_progress("browser_ready", self.capture_debug_state(take_screenshot=False))
        logger.info("Playwright backend ready")

    def export_session_state(self) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Export live cookies & Meta AI localStorage from the active browser context."""
        if self._context is None:
            return [], []
        try:
            state = self._context.storage_state()
            raw_cookies = state.get("cookies") if isinstance(state, dict) else []
            raw_origins = state.get("origins") if isinstance(state, dict) else []
            _, filtered_records = filter_meta_browser_cookies(raw_cookies or [])
            return filtered_records, list(raw_origins or [])
        except Exception as exc:
            logger.debug("storage_state export failed (%s); falling back to context.cookies()", exc)
            try:
                raw_cookies = self._context.cookies()
                _, filtered_records = filter_meta_browser_cookies(raw_cookies or [])
                return filtered_records, []
            except Exception:
                return [], []

    def _get_interactive_page(self) -> Optional[Page]:
        """Return the frontmost live page (follows Facebook/Meta OAuth login popups automatically)."""
        if self._context is not None:
            live_pages = [p for p in self._context.pages if not p.is_closed()]
            if live_pages:
                return live_pages[-1]
        if self._page is not None and not self._page.is_closed():
            return self._page
        return None

    def _get_meta_ai_page(self) -> Optional[Page]:
        """Return the main https://www.meta.ai tab if present."""
        if self._context is not None:
            live_pages = [p for p in self._context.pages if not p.is_closed()]
            for p in live_pages:
                if "meta.ai" in (p.url or "").lower():
                    return p
            if live_pages:
                return live_pages[0]
        if self._page is not None and not self._page.is_closed():
            return self._page
        return None

    def login_inspect(self) -> Dict[str, Any]:
        """Check whether the interactive browser session is logged into Meta AI."""
        active_page = self._get_interactive_page()
        meta_page = self._get_meta_ai_page()
        live_pages = [p for p in (self._context.pages if self._context else []) if not p.is_closed()]

        cookies_map: Dict[str, str] = {}
        cookie_records: List[Dict[str, Any]] = []
        if self._context is not None:
            try:
                raw_cookies = self._context.cookies()
                cookies_map, cookie_records = filter_meta_browser_cookies(raw_cookies)
            except Exception:
                pass

        meta_ai_cookies = {
            r["name"]: r["value"] for r in cookie_records if is_meta_ai_domain(r.get("domain"))
        }
        has_auth_cookies = bool(meta_ai_cookies.get("datr") and meta_ai_cookies.get("ecto_1_sess"))

        logged_in_composer = False
        is_logged_out = True
        auth_info: Dict[str, Any] = {}
        if meta_page is not None and "meta.ai" in (meta_page.url or "").lower():
            try:
                auth_info = meta_page.evaluate(AUTH_CHECK_JS) or {}
                logged_in_composer = bool(auth_info.get("loggedInComposer"))
                is_logged_out = bool(auth_info.get("isLoggedOut"))
            except Exception:
                pass

        is_logged_in = bool(has_auth_cookies and (logged_in_composer or (not is_logged_out and len(live_pages) == 1)))
        return {
            "url": active_page.url if active_page else "",
            "title": (active_page.title() if active_page else "") or "",
            "viewport": {"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
            "page_count": len(live_pages),
            "has_auth_cookies": has_auth_cookies,
            "logged_in_composer": logged_in_composer,
            "logged_in": is_logged_in,
            "cookie_count": len(cookie_records),
            "has_region_block": bool(auth_info.get("hasRegionBlock")),
        }

    def login_capture_frame(self, quality: int = 68) -> Dict[str, Any]:
        """Capture a live JPEG frame of the active interactive page + auth status."""
        page = self._get_interactive_page()
        if page is None:
            raise ConnectionError("Interactive login browser is not running.")
        q = max(35, min(90, int(quality or 68)))
        jpeg = page.screenshot(type="jpeg", quality=q, full_page=False, timeout=10000)
        info = self.login_inspect()
        info["jpeg"] = jpeg
        return info

    def login_action(self, action: Dict[str, Any]) -> Dict[str, Any]:
        """Dispatch a user click/type/key/scroll/navigation event to the interactive login browser."""
        page = self._get_interactive_page()
        if page is None:
            raise ConnectionError("Interactive login browser is not running.")
        kind = str(action.get("type") or "").strip().lower()

        if kind == "click":
            x = max(0.0, min(float(VIEWPORT_WIDTH), float(action.get("x", 0))))
            y = max(0.0, min(float(VIEWPORT_HEIGHT), float(action.get("y", 0))))
            button = str(action.get("button") or "left")
            if button not in ("left", "right", "middle"):
                button = "left"
            clicks = max(1, min(3, int(action.get("click_count") or 1)))
            page.mouse.click(x, y, button=button, click_count=clicks)
            time.sleep(0.25)
        elif kind == "type":
            text = str(action.get("text") or "")
            if text:
                page.keyboard.insert_text(text[:500])
                time.sleep(0.15)
        elif kind == "key":
            key = str(action.get("key") or "").strip()
            if key not in ALLOWED_LOGIN_KEYS:
                raise ValueError(f"Unsupported key: {key}")
            page.keyboard.press(key)
            time.sleep(0.2)
        elif kind == "scroll":
            dy = max(-2000, min(2000, int(action.get("delta_y") or 0)))
            dx = max(-2000, min(2000, int(action.get("delta_x") or 0)))
            page.mouse.wheel(dx, dy)
            time.sleep(0.15)
        elif kind == "nav":
            nav_act = str(action.get("action") or "").strip().lower()
            if nav_act == "home":
                page.goto("https://www.meta.ai/", wait_until="domcontentloaded", timeout=35000)
                time.sleep(0.6)
            elif nav_act == "reload":
                page.reload(wait_until="domcontentloaded", timeout=35000)
                time.sleep(0.6)
            elif nav_act == "back":
                try:
                    page.go_back(wait_until="domcontentloaded", timeout=15000)
                except Exception:
                    pass
                time.sleep(0.4)
            elif nav_act == "close_popup":
                if self._context is not None and len(self._context.pages) > 1:
                    page.close()
                    time.sleep(0.3)
            elif nav_act == "goto":
                url = str(action.get("url") or "").strip()
                if not is_allowed_login_url(url):
                    raise ValueError("URL must be an https:// meta.ai, meta.com, facebook.com, or instagram.com page.")
                page.goto(url, wait_until="domcontentloaded", timeout=35000)
                time.sleep(0.6)
            else:
                raise ValueError(f"Unknown nav action: {nav_act}")
        else:
            raise ValueError(f"Unknown login action type: {kind}")

        return self.login_inspect()

    def finalize_login_page(self) -> None:
        """Close any extra OAuth popup tabs and ensure self._page points at https://www.meta.ai/."""
        if self._context is None:
            return
        meta_page = self._get_meta_ai_page()
        for p in list(self._context.pages):
            if p is not meta_page and not p.is_closed():
                try:
                    p.close()
                except Exception:
                    pass
        if meta_page is not None and not meta_page.is_closed():
            self._page = meta_page
            if "meta.ai" not in (self._page.url or "").lower():
                self._page.goto("https://www.meta.ai/", wait_until="domcontentloaded", timeout=35000)
            self._just_opened_home = not bool(self._get_conversation_id())
            self._current_mode = None

    def _ensure_ready(self, on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None) -> None:
        if not self.is_alive():
            self.setup(on_progress=on_progress)

    def _find_visible_composer(self):
        if not self._page:
            return None, None
        for selector in COMPOSER_SELECTORS:
            try:
                candidates = self._page.query_selector_all(selector)
                for el in candidates:
                    if not el or not el.is_visible():
                        continue
                    in_logged_out = el.evaluate(
                        "e => Boolean(e.closest('[data-slot=\"logged-out-composer-input\"]'))"
                    )
                    if in_logged_out:
                        continue
                    return el, selector
            except Exception:
                continue
        return None, None

    def _wait_for_composer(self, timeout_ms: int = 12000) -> bool:
        """Wait until the logged-in Lexical composer appears (or exit early if logged-out page loaded)."""
        if not self._page:
            return False
        deadline = time.time() + (timeout_ms / 1000.0)
        logged_out_seen = 0
        while time.time() < deadline:
            el, _ = self._find_visible_composer()
            if el is not None:
                return True
            try:
                auth = self._page.evaluate(AUTH_CHECK_JS)
                if isinstance(auth, dict) and (auth.get("isLoggedOut") or auth.get("hasRegionBlock")):
                    logged_out_seen += 1
                    if logged_out_seen >= 3:
                        return False
            except Exception:
                pass
            time.sleep(0.4)
        return False

    def _check_auth(self) -> None:
        """Raise AuthenticationError immediately if Meta AI rejected/expired cookies or blocked region."""
        if not self._page:
            return
        try:
            url = (self._page.url or "").lower()
            if any(token in url for token in ("facebook.com/login", "auth.meta.com", "/login", "checkpoint")):
                raise AuthenticationError(
                    f"Meta AI redirected to login ({self._page.url}). Your cookies are invalid or expired."
                )
            info = self._page.evaluate(AUTH_CHECK_JS)
            if not isinstance(info, dict):
                return
            if info.get("hasRegionBlock"):
                raise AuthenticationError(
                    "Meta AI reports it is not available in this server's region/IP."
                )
            if info.get("isLoggedOut"):
                raise AuthenticationError(
                    "Meta AI loaded the logged-out landing page (cookies expired or rejected for this IP). "
                    "Export fresh cookies from https://www.meta.ai/ and update them via / or POST /cookies."
                )
        except AuthenticationError:
            raise
        except Exception as exc:
            logger.debug("Auth check skipped due to transient DOM state: %s", exc)

    def _dismiss_overlays(self) -> None:
        """Dismiss cookie consent or modal dialogs that might block the input."""
        if not self._page:
            return
        try:
            for text in ("Dismiss", "Accept all", "Accept", "Got it", "Not now"):
                try:
                    btn = self._page.query_selector(
                        f'div[role="dialog"] button:has-text("{text}"), [aria-modal="true"] button:has-text("{text}")'
                    )
                    if btn and btn.is_visible():
                        btn.click(timeout=1500)
                        time.sleep(0.4)
                        logger.info("Dismissed dialog overlay: %s", text)
                except Exception:
                    pass
        except Exception:
            pass

    def _snapshot_dom(self) -> Dict[str, Any]:
        """Capture current media URLs, assistant messages, streaming state, and main pane text."""
        if not self._page:
            return {
                "mediaUrls": [], "assistantCount": 0, "lastText": "", "mainText": "",
                "isGenerating": False, "isComplete": False,
            }
        try:
            data = self._page.evaluate(SNAPSHOT_JS)
            if isinstance(data, dict):
                return data
        except Exception as exc:
            logger.debug("DOM snapshot error: %s", exc)
        return {
            "mediaUrls": [], "assistantCount": 0, "lastText": "", "mainText": "",
            "isGenerating": False, "isComplete": False,
        }

    def _get_conversation_id(self) -> str:
        if not self._page:
            return ""
        try:
            cid = extract_conversation_id(self._page.url)
            if cid:
                return cid
            m = re.search(r"/(?:prompts?|c)/([A-Za-z0-9_-]+)", self._page.url or "")
            if m:
                return m.group(1)
        except Exception:
            pass
        return ""

    def open_conversation(self, conversation_id: str) -> None:
        """Navigate directly to a specific Meta AI conversation thread and wait for history to hydrate."""
        cid = extract_conversation_id(conversation_id)
        if not cid:
            raise ConnectionError("Invalid Meta AI conversation_id.")
        self._ensure_ready()
        self._just_opened_home = False

        if self._get_conversation_id() == cid:
            return

        target_url = conversation_url(cid)
        logger.info("Navigating to Meta AI conversation %s", cid)
        self._page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
        self._wait_for_composer(timeout_ms=10000)
        self._dismiss_overlays()
        self._check_auth()

        # Wait up to 6s for existing thread messages & media to hydrate so Turn 2+
        # baseline snapshot captures all previous messages/URLs accurately.
        hydrate_deadline = time.time() + 6.0
        saw_msgs = False
        while time.time() < hydrate_deadline:
            snap = self._snapshot_dom()
            if int(snap.get("assistantCount") or 0) > 0:
                saw_msgs = True
                break
            time.sleep(0.35)
        time.sleep(0.8 if saw_msgs else 1.0)

    def new_chat(self) -> None:
        """Start a fresh Meta AI conversation and guarantee isolation from prior thread."""
        self._ensure_ready()

        # Skip redundant reload if setup() JUST loaded fresh https://www.meta.ai/
        if self._just_opened_home and not self._get_conversation_id():
            self._just_opened_home = False
            return
        self._just_opened_home = False

        clicked = False
        for sel in NEW_CHAT_SELECTORS:
            try:
                el = self._page.query_selector(sel)
                if el and el.is_visible():
                    el.click(timeout=2500)
                    clicked = True
                    time.sleep(0.8)
                    break
            except Exception:
                continue

        if not clicked or self._get_conversation_id():
            self._page.goto("https://www.meta.ai/", wait_until="domcontentloaded", timeout=45000)
            self._wait_for_composer(timeout_ms=10000)

        self._dismiss_overlays()
        self._check_auth()

    def _switch_mode(self, mode_name: str) -> None:
        """Switch between Instant (think_fast) and Thinking (think_hard) modes."""
        if not self._page or self._current_mode == mode_name:
            return
        try:
            mode_button = self._page.query_selector(
                'button[data-testid="composer-mode-dropdown-button"], button:has-text("Instant"), button:has-text("Thinking")'
            )
            if not mode_button or not mode_button.is_visible():
                return
            label = (mode_button.inner_text() or "").strip()
            if mode_name.lower() in label.lower():
                self._current_mode = mode_name
                return
            mode_button.click(timeout=2500)
            time.sleep(0.4)
            option_testid = "composer-mode-option-think_hard" if mode_name == "Thinking" else "composer-mode-option-think_fast"
            mode_item = self._page.query_selector(
                f'[data-testid="{option_testid}"], [role="menuitemcheckbox"]:has-text("{mode_name}")'
            )
            if mode_item:
                mode_item.click(timeout=2500)
                time.sleep(0.4)
                self._current_mode = mode_name
        except Exception as exc:
            logger.debug("Mode switch to %s skipped: %s", mode_name, exc)

    def _fill_and_submit(self, prompt: str) -> None:
        """Insert a single- or multi-line prompt into Meta AI's Lexical composer and click Send.

        Meta AI renders a sibling placeholder overlay over the empty Lexical editor div
        (`div[data-testid="composer-input"][contenteditable="true"]`), so `click(force=True)`
        is required to reliably focus it before filling/typing.
        """
        if not self._page:
            raise ConnectionError("Browser page is not initialized.")

        clean_prompt = str(prompt or "").replace("\r\n", "\n").replace("\r", "\n")
        el, selector = self._find_visible_composer()
        filled = False

        if el is not None:
            try:
                el.scroll_into_view_if_needed(timeout=4000)
                el.click(force=True, timeout=4000)
                time.sleep(0.15)
                tag = (el.evaluate("e => (e.tagName || '').toLowerCase()") or "").lower()
                if tag in ("textarea", "input"):
                    el.fill(clean_prompt, timeout=5000)
                elif "\n" not in clean_prompt:
                    # Single-line Lexical input: el.fill() updates Lexical cleanly & enables Send button
                    el.fill(clean_prompt, timeout=5000)
                else:
                    # Multi-line Lexical input: insert_text per line + Shift+Enter avoids premature submit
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
            except Exception as exc:
                logger.debug("Composer fill via %s failed: %s", selector, exc)

        if not filled:
            self._check_auth()
            raise ConnectionError(
                f"Could not locate or fill Meta AI Lexical composer on {self._page.url}. "
                "Check /api/debug/page or /api/debug/screenshot."
            )

        # Wait briefly (up to 2s) for Send button to become enabled after Lexical updates state
        send_btn = None
        wait_deadline = time.time() + 2.0
        while time.time() < wait_deadline:
            for btn_sel in SEND_BUTTON_SELECTORS:
                try:
                    btn = self._page.query_selector(btn_sel)
                    if btn and btn.is_visible() and btn.is_enabled():
                        send_btn = btn
                        break
                except Exception:
                    continue
            if send_btn is not None:
                break
            time.sleep(0.15)

        if send_btn is not None:
            send_btn.click(timeout=3000)
        else:
            self._page.keyboard.press("Enter")

    def send_message(
        self,
        prompt: str,
        timeout: int = 120,
        thinking_mode: bool = False,
        new_conversation: bool = False,
        conversation_id: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
        on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None,
    ) -> Dict[str, Any]:
        """Send a prompt and return NEW media URLs + NEW text response + conversation_id."""
        if cancel_event and cancel_event.is_set():
            raise CancelledError("Request cancelled before starting.")

        self._ensure_ready(on_progress=on_progress)

        if new_conversation:
            if on_progress:
                on_progress("opening_new_chat", None)
            self.new_chat()
        elif conversation_id:
            if on_progress:
                on_progress("opening_conversation", None)
            self.open_conversation(conversation_id)
        else:
            self._just_opened_home = False

        self._dismiss_overlays()
        self._check_auth()
        self._switch_mode("Thinking" if thinking_mode else "Instant")

        if cancel_event and cancel_event.is_set():
            raise CancelledError("Request cancelled before sending prompt.")

        baseline = self._snapshot_dom()
        existing_urls: Set[str] = set(baseline.get("mediaUrls") or [])
        prev_count = int(baseline.get("assistantCount") or 0)
        prev_text = str(baseline.get("lastText") or "")
        prev_main = str(baseline.get("mainText") or "")

        if on_progress:
            on_progress("submitting_prompt", None)
        self._fill_and_submit(prompt)

        if on_progress:
            on_progress("waiting_for_response", self.capture_debug_state(take_screenshot=False))

        urls, text = self._wait_for_response(
            timeout=timeout,
            existing_urls=existing_urls,
            prev_count=prev_count,
            prev_text=prev_text,
            prev_main=prev_main,
            prompt=prompt,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )

        conv_id = self._get_conversation_id()
        if not conv_id:
            time.sleep(0.5)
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
        prev_main: str = "",
        prompt: str = "",
        cancel_event: Optional[threading.Event] = None,
        on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None,
    ) -> Tuple[List[str], str]:
        """Wait strictly for NEW media URLs or a NEW completed assistant text message."""
        urls: Set[str] = set()
        last_text = ""
        text_stable_count = 0
        pending_img_since: Optional[float] = None
        start = time.time()
        existing = existing_urls or set()
        poll_idx = 0

        while time.time() - start < timeout:
            if cancel_event and cancel_event.is_set():
                raise CancelledError("Request cancelled while waiting for Meta AI response.")

            time.sleep(0.8)
            poll_idx += 1

            if poll_idx % 5 == 0:
                self._check_auth()

            snap = self._snapshot_dom()
            is_generating = bool(snap.get("isGenerating"))
            is_complete = bool(snap.get("isComplete"))
            curr_count = int(snap.get("assistantCount") or 0)

            if on_progress and poll_idx % 3 == 0:
                on_progress(
                    f"waiting_for_response ({int(time.time() - start)}s, msgs={curr_count}, gen={is_generating})",
                    {
                        "alive": True,
                        "url": snap.get("url"),
                        "title": snap.get("title"),
                        "assistant_count": curr_count,
                        "matched_selector": snap.get("matchedSelector"),
                        "is_generating": is_generating,
                        "is_complete": is_complete,
                        "streaming_state": snap.get("streamingState"),
                        "last_text_preview": str(snap.get("lastText") or "")[:300],
                    },
                )

            # 1. Collect strictly NEW generated media URLs (prioritizing images inside the latest assistant bubble)
            new_bubble_urls = [
                src for src in (snap.get("lastMediaUrls") or [])
                if isinstance(src, str) and src not in existing and is_media_url(src)
            ]
            new_page_urls = [
                src for src in (snap.get("mediaUrls") or [])
                if isinstance(src, str) and src not in existing and is_media_url(src)
            ]
            for src in (new_bubble_urls or new_page_urls):
                urls.add(src)

            if urls:
                # Wait briefly for sibling images (e.g. 2-4 image grid) AND accompanying caption text to finish
                grace_end = min(start + timeout, time.time() + 6.0)
                min_wait = time.time() + 1.8
                while time.time() < grace_end:
                    if cancel_event and cancel_event.is_set():
                        raise CancelledError("Request cancelled while collecting generated images.")
                    time.sleep(0.7)
                    snap2 = self._snapshot_dom()
                    b2 = [
                        src for src in (snap2.get("lastMediaUrls") or [])
                        if isinstance(src, str) and src not in existing and is_media_url(src)
                    ]
                    p2 = [
                        src for src in (snap2.get("mediaUrls") or [])
                        if isinstance(src, str) and src not in existing and is_media_url(src)
                    ]
                    for src in (b2 or p2):
                        urls.add(src)
                    if time.time() >= min_wait and not bool(snap2.get("isGenerating")) and not bool(snap2.get("hasPendingImage")):
                        if bool(snap2.get("isComplete")) or self._extract_new_text(snap2, prev_count, prev_text, prev_main, prompt):
                            break
                final_snap = self._snapshot_dom()
                new_text = self._extract_new_text(final_snap, prev_count, prev_text, prev_main, prompt)
                return sorted(urls), new_text

            # 2. Check strictly NEW assistant text response (wait briefly if an image is still loading inside the bubble)
            has_pending_img = bool(snap.get("hasPendingImage"))
            candidate_text = self._extract_new_text(snap, prev_count, prev_text, prev_main, prompt)
            if has_pending_img and candidate_text and is_complete and not is_generating:
                if pending_img_since is None:
                    pending_img_since = time.time()
                elif time.time() - pending_img_since >= 8.0:
                    has_pending_img = False
            elif not has_pending_img:
                pending_img_since = None

            if candidate_text and not has_pending_img:
                # Native Meta AI completion signal: new assistant bubble + data-streaming-complete="true" + feed not busy
                if curr_count > prev_count and is_complete and not is_generating:
                    # Short final sweep (0.6s) in case an image finished painting right as DONE flipped
                    time.sleep(0.6)
                    recheck = self._snapshot_dom()
                    late_urls = [
                        src for src in ((recheck.get("lastMediaUrls") or []) or (recheck.get("mediaUrls") or []))
                        if isinstance(src, str) and src not in existing and is_media_url(src)
                    ]
                    if late_urls:
                        return sorted(set(late_urls)), (self._extract_new_text(recheck, prev_count, prev_text, prev_main, prompt) or candidate_text)
                    return [], candidate_text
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
        raise MetaAITimeoutError(
            f"Meta AI did not produce a response within {timeout}s (url={self._page.url if self._page else 'none'}). "
            "Check /api/debug/page or /api/debug/screenshot."
        )

    @staticmethod
    def _extract_new_text(
        snap: Dict[str, Any],
        prev_count: int,
        prev_text: str,
        prev_main: str = "",
        prompt: str = "",
    ) -> str:
        count = int(snap.get("assistantCount") or 0)
        text = str(snap.get("lastText") or "").strip()
        if text:
            if count > prev_count or text != prev_text:
                return text
        if count == 0 and prev_count == 0:
            curr_main = str(snap.get("mainText") or "")
            diff = _extract_fallback_diff(prev_main, curr_main, prompt)
            if diff:
                return diff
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
                prev_main=str(baseline.get("mainText") or ""),
                prompt=prompt,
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
        self._just_opened_home = False
