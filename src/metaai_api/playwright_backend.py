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
import tempfile
import threading
import time
from pathlib import Path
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
    is_media_url,
    logger,
    normalize_playwright_cookie,
    parse_cookie_records,
)
from .vpn_manager import (
    URBAN_VPN_EXT_ID,
    clear_stale_proxy_prefs,
    connect_urban_vpn_on_context,
    inspect_urban_vpn_on_context,
    normalize_country,
    resolve_extension_dir,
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

ATTACHMENT_INPUT_SELECTORS = (
    'div:has(> div > button[data-testid="composer-add-attachment-button"]) > input[type="file"]',
    'div:has(button[data-testid="composer-add-attachment-button"]) input[type="file"]',
    'div:has(button[aria-label="Add attachment"]) input[type="file"]',
    'input[type="file"][accept*="video/mp4"]',
    'input[type="file"][accept*="image/jpeg"]',
    'input[type="file"]',
)

ATTACHMENT_BUTTON_SELECTORS = (
    'button[data-testid="composer-add-attachment-button"]',
    'button[aria-label="Add attachment"]',
    'button[aria-label*="attachment" i]',
)

NEW_CHAT_SELECTORS = (
    'a[data-testid="new-chat-button"]',
    'button[data-testid="new-chat-button"]',
    'a:has-text("New chat")',
    'button:has-text("New chat")',
)

SNAPSHOT_JS = r"""
() => {
    const collectUrls = (root, requireLarge) => {
        const out = [];
        const seen = new Set();
        if (!root) return out;
        for (const el of root.querySelectorAll('img[src], video[src], source[src], a[href]')) {
            if (el.closest('nav, [data-slot="sidebar"], [data-message-role="user"], [data-testid="user-message"], [data-slot="composer-input"], form')) continue;
            const src = el.getAttribute('src') || el.getAttribute('href') || '';
            if (!src || !(src.includes('fbcdn') || src.includes('scontent') || src.includes('metaaiusercontent'))) continue;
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

    // Fallback main-pane text diff if Meta AI ever renames assistant attributes
    let mainText = '';
    const mainRoot = document.querySelector('[role="feed"][aria-label="Conversation messages"], main, [role="main"]') || document.body;
    if (mainRoot) {
        const clone = mainRoot.cloneNode(true);
        for (const rm of clone.querySelectorAll('nav, [data-slot="sidebar"], [data-slot="composer-input"], [data-slot="logged-out-composer-input"], [data-slot="logged-out-composer-controls"], [data-message-role="user"], textarea, input, script, style, svg')) {
            rm.remove();
        }
        mainText = (clone.innerText || clone.textContent || '').trim();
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


class PlaywrightBackend:
    """Browser automation backend using Playwright (pure Python)."""

    def __init__(
        self,
        cookies: Any,
        headed: bool = False,
        session_name: str = "metaai",
        user_agent: str = DEFAULT_UA,
        cookie_records: Optional[List[Dict[str, Any]]] = None,
        vpn_config: Optional[Dict[str, Any]] = None,
        vpn_extension_dir: Optional[str] = None,
        vpn_profile_dir: Optional[str] = None,
        vpn_store: Optional[Any] = None,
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
        self.vpn_config: Dict[str, Any] = dict(vpn_config or {})
        self.vpn_extension_dir = vpn_extension_dir
        self.vpn_profile_dir = vpn_profile_dir
        self.vpn_store = vpn_store
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._ready = False
        self._vpn_context_alive = False
        self._vpn_status: Dict[str, Any] = {}
        self._current_mode: Optional[str] = None
        self._just_opened_home = False

    def _vpn_enabled(self) -> bool:
        return bool(self.vpn_config.get("enabled") and str(self.vpn_config.get("country") or "").strip())

    def get_vpn_status(self) -> Dict[str, Any]:
        return dict(self._vpn_status)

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

    def is_context_alive(self) -> bool:
        """Return True if the Playwright browser context & page are alive (even before Meta AI loads)."""
        if self._context is None or self._page is None:
            return False
        try:
            if self._browser is not None and not self._browser.is_connected():
                return False
            return not self._page.is_closed()
        except Exception:
            return False

    def is_alive(self) -> bool:
        """Return True if the Playwright browser & Meta AI page are open and healthy."""
        if not self._ready:
            return False
        return self.is_context_alive()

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

    def _launch_context(self) -> None:
        self._playwright = sync_playwright().start()
        base_args = [
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-default-apps",
            "--disable-sync",
            "--disable-blink-features=AutomationControlled",
            "--mute-audio",
            "--no-first-run",
            "--renderer-process-limit=1",
            "--js-flags=--max-old-space-size=256",
        ]

        if self._vpn_enabled():
            ext_dir = (
                Path(self.vpn_extension_dir)
                if self.vpn_extension_dir
                else resolve_extension_dir()
            )
            profile_dir = Path(
                self.vpn_profile_dir
                or os.getenv("VPN_PROFILE_DIR")
                or os.path.join(
                    os.getenv("DATA_DIR") or tempfile.gettempdir(),
                    "chrome-vpn-profile",
                )
            )
            profile_dir.mkdir(parents=True, exist_ok=True)
            clear_stale_proxy_prefs(profile_dir)

            ext_args = base_args + [
                f"--user-agent={self.user_agent}",
                f"--disable-extensions-except={ext_dir}",
                f"--load-extension={ext_dir}",
            ]
            # Playwright >= 1.49 requires channel="chromium" so Chromium runs full --headless=new
            # (chromium_headless_shell cannot load MV3 extensions).
            launch_kwargs: Dict[str, Any] = {
                "user_data_dir": str(profile_dir),
                "headless": not self.headed,
                "user_agent": self.user_agent,
                "viewport": {"width": 1280, "height": 720},
                "args": ext_args,
            }
            try:
                self._context = self._playwright.chromium.launch_persistent_context(
                    channel="chromium",
                    **launch_kwargs,
                )
            except Exception as exc:
                if "channel" in str(exc).lower() and not self.headed:
                    # Fallback for older Playwright builds using explicit --headless=new
                    fallback_args = list(ext_args) + ["--headless=new"]
                    launch_kwargs["args"] = fallback_args
                    launch_kwargs["headless"] = False
                    self._context = self._playwright.chromium.launch_persistent_context(**launch_kwargs)
                else:
                    raise
            self._browser = self._context.browser
            self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
            self._vpn_context_alive = True
            return

        self._browser = self._playwright.chromium.launch(
            headless=not self.headed,
            args=base_args + [
                "--disable-extensions",
                "--disable-background-networking",
            ],
        )
        self._context = self._browser.new_context(
            user_agent=self.user_agent,
            viewport={"width": 1280, "height": 720},
        )
        self._page = self._context.new_page()
        self._vpn_context_alive = False

    def connect_vpn(
        self,
        country: Optional[str] = None,
        country_code: str = "",
        *,
        on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None,
    ) -> Dict[str, Any]:
        """Connect (or switch) Urban VPN on the active persistent Chromium context."""
        target = str(country or self.vpn_config.get("country") or "").strip()
        code = str(country_code or self.vpn_config.get("country_code") or "").strip().upper()
        cname, ccode = normalize_country(target, code)
        if not cname and not ccode:
            res = {"ok": False, "connected": False, "error": "No VPN country configured."}
            self._vpn_status = res
            return res

        self.vpn_config["enabled"] = True
        self.vpn_config["country"] = cname or target
        self.vpn_config["country_code"] = ccode

        if not self.is_context_alive() or not self._vpn_context_alive:
            self.setup(on_progress=on_progress, navigate_to_meta=False)

        if on_progress:
            on_progress(f"connecting_vpn:{cname or target}", None)

        res = connect_urban_vpn_on_context(
            self._context,
            cname or target,
            ccode,
            ext_id=URBAN_VPN_EXT_ID,
            keep_page=self._page,
            vpn_store=self.vpn_store,
        )
        self._vpn_status = res
        return res

    def inspect_vpn(self, *, check_ip: bool = False) -> Dict[str, Any]:
        """Inspect live Urban VPN proxy & country status on the active context."""
        if not self.is_context_alive() or not self._vpn_context_alive:
            return dict(self._vpn_status) if self._vpn_status else {
                "connected": False,
                "proxy_active": False,
                "country": "",
                "country_code": "",
                "ip": "",
            }
        live = inspect_urban_vpn_on_context(self._context, ext_id=URBAN_VPN_EXT_ID, check_ip=check_ip)
        merged = dict(self._vpn_status)
        merged.update(live)
        self._vpn_status = merged
        return merged

    def ensure_vpn_connected(self, on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None) -> Dict[str, Any]:
        """Fast check that Urban VPN proxy is still active; auto-reconnect if dropped."""
        if not self._vpn_enabled():
            return {"skipped": True, "connected": False}
        live = self.inspect_vpn(check_ip=False)
        if live.get("connected"):
            return live
        logger.info("[vpn] Headless Urban VPN disconnected; auto-reconnecting to %s.", self.vpn_config.get("country"))
        return self.connect_vpn(on_progress=on_progress)

    def load_meta_ai_with_cookies(
        self,
        cookies: Any = None,
        cookie_records: Optional[List[Dict[str, Any]]] = None,
        *,
        on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None,
    ) -> None:
        """Apply cookies and load https://www.meta.ai/ on an already-launched (VPN-connected) context."""
        if cookies is not None:
            parsed_map, parsed_records = parse_cookie_records(cookies)
            self.cookies = parsed_map
            if cookie_records:
                clean_recs = [r for r in (normalize_playwright_cookie(c) for c in cookie_records) if r]
                self.cookie_records = clean_recs or parsed_records or build_default_cookie_records(self.cookies)
            else:
                self.cookie_records = parsed_records or build_default_cookie_records(self.cookies)
        elif cookie_records:
            clean_recs = [r for r in (normalize_playwright_cookie(c) for c in cookie_records) if r]
            if clean_recs:
                self.cookie_records = clean_recs

        if not self.is_context_alive():
            self.setup(on_progress=on_progress, navigate_to_meta=True)
            return

        if self._vpn_enabled():
            self.ensure_vpn_connected(on_progress=on_progress)

        cookie_list = self.build_playwright_cookies()
        if cookie_list and self._context is not None:
            try:
                self._context.clear_cookies()
            except Exception:
                pass
            self._context.add_cookies(cookie_list)

        if on_progress:
            on_progress("loading_meta_ai", None)

        self._page.goto("https://www.meta.ai/", wait_until="domcontentloaded", timeout=45000)
        self._wait_for_composer(timeout_ms=12000)
        self._dismiss_overlays()
        self._check_auth()

        self._ready = True
        self._current_mode = None
        self._just_opened_home = True
        if on_progress:
            on_progress("browser_ready", self.capture_debug_state(take_screenshot=False))
        logger.info("Playwright backend ready")

    def setup(
        self,
        on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None,
        *,
        navigate_to_meta: bool = True,
    ) -> None:
        """Start Chromium, connect Urban VPN (if enabled), inject cookies, and load https://www.meta.ai/."""
        self._check_installed()
        self.close()

        if on_progress:
            on_progress("launching_chromium", None)

        self._launch_context()

        # Connect Urban VPN BEFORE touching https://www.meta.ai/ so Meta AI never sees Heroku's raw US/EU IP!
        if self._vpn_enabled():
            target_country = str(self.vpn_config.get("country") or "").strip()
            target_code = str(self.vpn_config.get("country_code") or "").strip().upper()
            if on_progress:
                on_progress(f"connecting_vpn:{target_country}", None)
            vpn_res = connect_urban_vpn_on_context(
                self._context,
                target_country,
                target_code,
                ext_id=URBAN_VPN_EXT_ID,
                keep_page=self._page,
                vpn_store=self.vpn_store,
            )
            self._vpn_status = vpn_res

        if not navigate_to_meta:
            return

        cookie_list = self.build_playwright_cookies()
        if cookie_list:
            self._context.add_cookies(cookie_list)

        if on_progress:
            on_progress("loading_meta_ai", None)

        self._page.goto("https://www.meta.ai/", wait_until="domcontentloaded", timeout=45000)
        self._wait_for_composer(timeout_ms=12000)
        self._dismiss_overlays()

        self._check_auth()

        self._ready = True
        self._current_mode = None
        self._just_opened_home = True
        if on_progress:
            on_progress("browser_ready", self.capture_debug_state(take_screenshot=False))
        logger.info("Playwright backend ready")

    def _ensure_ready(self, on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None) -> None:
        if not self.is_alive():
            if self.is_context_alive() and self._vpn_context_alive:
                self.load_meta_ai_with_cookies(on_progress=on_progress)
            else:
                self.setup(on_progress=on_progress)
        elif self._vpn_enabled():
            self.ensure_vpn_connected(on_progress=on_progress)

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

    def _find_attachment_input(self):
        if not self._page:
            return None, None
        for selector in ATTACHMENT_INPUT_SELECTORS:
            try:
                candidates = self._page.query_selector_all(selector)
                for el in candidates:
                    if not el:
                        continue
                    in_logged_out = el.evaluate(
                        "e => Boolean(e.closest('[data-slot=\"logged-out-composer-input\"], [data-slot=\"logged-out-composer-controls\"]'))"
                    )
                    if in_logged_out:
                        continue
                    return el, selector
            except Exception:
                continue
        return None, None

    def _composer_upload_state(self) -> Dict[str, Any]:
        """Inspect Meta AI composer area for active upload spinners, previews, or error notices."""
        if not self._page:
            return {"uploading": False, "previewCount": 0, "sendEnabled": False, "errorText": ""}
        try:
            data = self._page.evaluate(
                """
                () => {
                    const composer =
                        document.querySelector('[data-testid="composer-add-attachment-button"]')?.closest('form') ||
                        document.querySelector('[data-testid="composer-input"]')?.closest('form') ||
                        document.querySelector('[data-testid="composer-add-attachment-button"]')?.parentElement?.parentElement?.parentElement?.parentElement ||
                        document.body;
                    const busySpinners = Array.from(composer.querySelectorAll(
                        '[role="progressbar"], [aria-busy="true"], [data-testid*="upload" i][data-testid*="loading" i], [data-testid*="spinner" i], [class*="animate-spin"]'
                    )).filter(el => el && el.offsetParent !== null && !el.closest('[role="feed"]'));
                    const previews = Array.from(composer.querySelectorAll(
                        'img[src^="blob:"], img[src^="data:"], video[src^="blob:"], button[aria-label*="Remove" i], button[aria-label*="Delete" i], [data-testid*="attachment" i]:not([data-testid="composer-add-attachment-button"])'
                    )).filter(el => el && el.offsetParent !== null && !el.closest('[role="feed"]'));
                    const sendBtn = document.querySelector('button[data-testid="composer-send-button"], button[aria-label="Send"]');
                    const sendEnabled = Boolean(sendBtn && sendBtn.offsetParent !== null && !sendBtn.disabled);
                    const alertEl = Array.from(document.querySelectorAll('[role="alert"]'))
                        .find(el => el && el.offsetParent !== null && /upload|file|format|size|attach|unsupported|failed/i.test(el.innerText || ''));
                    return {
                        uploading: busySpinners.length > 0,
                        previewCount: previews.length,
                        sendEnabled,
                        errorText: alertEl ? (alertEl.innerText || '').trim().slice(0, 300) : '',
                    };
                }
                """
            )
            if isinstance(data, dict):
                return data
        except Exception as exc:
            logger.debug("Composer upload state check skipped: %s", exc)
        return {"uploading": False, "previewCount": 0, "sendEnabled": False, "errorText": ""}

    def _attach_files(
        self,
        file_paths: List[str],
        cancel_event: Optional[threading.Event] = None,
        timeout: int = 60,
        on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None,
    ) -> None:
        """Attach one or more local files to Meta AI's composer via its <input type='file'>."""
        if not file_paths:
            return
        if not self._page:
            raise ConnectionError("Browser page is not initialized.")

        if on_progress:
            on_progress(f"uploading_media ({len(file_paths)} file{'s' if len(file_paths) != 1 else ''})", None)

        pre_state = self._composer_upload_state()
        pre_previews = int(pre_state.get("previewCount") or 0)

        input_el, matched_sel = self._find_attachment_input()
        attached = False
        if input_el is not None:
            try:
                input_el.set_input_files(file_paths)
                attached = True
                logger.info("Attached %d file(s) via %s", len(file_paths), matched_sel)
            except Exception as exc:
                logger.debug("Direct set_input_files via %s failed: %s", matched_sel, exc)

        if not attached:
            # Fallback: click the Add attachment button and intercept the file chooser
            for btn_sel in ATTACHMENT_BUTTON_SELECTORS:
                try:
                    btn = self._page.query_selector(btn_sel)
                    if not btn or not btn.is_visible():
                        continue
                    with self._page.expect_file_chooser(timeout=5000) as fc_info:
                        btn.click(timeout=3000)
                    fc_info.value.set_files(file_paths)
                    attached = True
                    logger.info("Attached %d file(s) via file chooser (%s)", len(file_paths), btn_sel)
                    break
                except Exception as exc:
                    logger.debug("File chooser fallback via %s failed: %s", btn_sel, exc)

        if not attached:
            self._check_auth()
            raise ConnectionError(
                "Could not locate Meta AI attachment file input (`composer-add-attachment-button` / `input[type=file]`). "
                "Check /api/debug/page or /api/debug/screenshot."
            )

        # Wait for Meta AI to finish ingesting/uploading the attached media
        deadline = time.time() + max(10, min(120, int(timeout or 60)))
        saw_activity = False
        settled_polls = 0
        min_wait_until = time.time() + 1.0
        while time.time() < deadline:
            if cancel_event and cancel_event.is_set():
                raise CancelledError("Request cancelled while uploading media attachment.")
            time.sleep(0.4)
            st = self._composer_upload_state()
            err_txt = str(st.get("errorText") or "").strip()
            if err_txt:
                raise ConnectionError(f"Meta AI rejected media attachment: {err_txt}")
            uploading = bool(st.get("uploading"))
            previews = int(st.get("previewCount") or 0)
            send_enabled = bool(st.get("sendEnabled"))
            if uploading or previews > pre_previews or send_enabled:
                saw_activity = True
            if not uploading and time.time() >= min_wait_until:
                if saw_activity and (previews > pre_previews or send_enabled):
                    settled_polls += 1
                    if settled_polls >= 2:
                        break
                elif not saw_activity and time.time() >= min_wait_until + 2.5:
                    # Attachment preview selectors may vary; proceed to submit where Send wait guards completion
                    break
            else:
                settled_polls = 0

    def _fill_and_submit(
        self,
        prompt: str,
        *,
        has_attachments: bool = False,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        """Insert a single- or multi-line prompt into Meta AI's Lexical composer and click Send.

        Meta AI renders a sibling placeholder overlay over the empty Lexical editor div
        (`div[data-testid="composer-input"][contenteditable="true"]`), so `click(force=True)`
        is required to reliably focus it before filling/typing.
        """
        if not self._page:
            raise ConnectionError("Browser page is not initialized.")

        clean_prompt = str(prompt or "").replace("\r\n", "\n").replace("\r", "\n")
        filled = False

        if clean_prompt.strip():
            el, selector = self._find_visible_composer()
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

        # Wait for Send button to become enabled (longer when large video/audio attachments finish uploading)
        send_btn = None
        wait_deadline = time.time() + (25.0 if has_attachments else 2.0)
        while time.time() < wait_deadline:
            if cancel_event and cancel_event.is_set():
                raise CancelledError("Request cancelled while waiting for Send button.")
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
            time.sleep(0.2 if has_attachments else 0.15)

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
        attachments: Optional[List[str]] = None,
        cancel_event: Optional[threading.Event] = None,
        on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None,
    ) -> Dict[str, Any]:
        """Send a prompt (with optional local file attachments) and return NEW media URLs + NEW text + conversation_id."""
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

        clean_attachments = [str(p) for p in (attachments or []) if p]
        if clean_attachments:
            self._attach_files(
                clean_attachments,
                cancel_event=cancel_event,
                timeout=min(90, max(30, int(timeout or 60))),
                on_progress=on_progress,
            )

        baseline = self._snapshot_dom()
        existing_urls: Set[str] = set(baseline.get("mediaUrls") or [])
        prev_count = int(baseline.get("assistantCount") or 0)
        prev_text = str(baseline.get("lastText") or "")
        prev_main = str(baseline.get("mainText") or "")

        if on_progress:
            on_progress("submitting_prompt", None)
        self._fill_and_submit(prompt, has_attachments=bool(clean_attachments), cancel_event=cancel_event)

        if on_progress:
            on_progress("waiting_for_response", self.capture_debug_state(take_screenshot=False))

        urls, text = self._wait_for_response(
            timeout=timeout,
            existing_urls=existing_urls,
            prev_count=prev_count,
            prev_text=prev_text,
            prev_main=prev_main,
            prompt=prompt,
            strict_assistant_media=bool(clean_attachments),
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
        strict_assistant_media: bool = False,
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
            ] if (not strict_assistant_media or curr_count > prev_count) else []
            new_page_urls = [] if strict_assistant_media else [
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
                    ] if (not strict_assistant_media or int(snap2.get("assistantCount") or 0) > prev_count) else []
                    p2 = [] if strict_assistant_media else [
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
                        src for src in (
                            (recheck.get("lastMediaUrls") or [])
                            if strict_assistant_media
                            else ((recheck.get("lastMediaUrls") or []) or (recheck.get("mediaUrls") or []))
                        )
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
        self._vpn_context_alive = False
        self._current_mode = None
        self._just_opened_home = False
