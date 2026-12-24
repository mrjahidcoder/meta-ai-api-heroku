"""Pure-Python Chrome DevTools Protocol (CDP) client for Meta AI (https://www.meta.ai/).

Zero Playwright / zero Node.js overhead — talks directly to real Google Chrome on
127.0.0.1:9222 inside the noVNC container using verified 2026 Meta AI DOM selectors:
- Lexical composer: div[data-testid="composer-input"][role="textbox"] (real CDP mouse click + Input.insertText)
- Send button: button[data-testid="composer-send-button"]
- Stop button: button[data-testid="composer-stop-button"]
- Mode dropdown: button[data-testid="composer-mode-dropdown-button"]
    -> [data-testid="composer-mode-option-think_fast"] (instant)
    -> [data-testid="composer-mode-option-think_hard"] (thinking)
- New chat: a[data-testid="new-chat-button"]
- Assistant messages: [data-testid="assistant-message"] (.prose.ur-markdown),
  strictly skipping [data-testid="thinking-status"] ("Show thinking")
- O(1) long-context DOM read (skips full-feed cloneNode whenever assistant-message exists)
- CORS-safe generated image extraction with Pillow conversion (original / jpeg / webp / png)
"""
from __future__ import annotations

import base64
from collections import deque
from io import BytesIO
import json
import os
import re
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, urlparse

import httpx
from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import connect as ws_connect

from session_store import build_cdp_cookie_param, cookies_to_meta_ai_map, filter_meta_cookies

try:
    from PIL import Image as PILImage
except ImportError:
    PILImage = None


DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
PROMPT_URL_RE = re.compile(r"/(?:prompts?|c)/([A-Za-z0-9_-]{8,128})")
MEDIA_DOMAINS = ("scontent", "metaaiusercontent", "video")
STATIC_PATTERNS = ("rsrc.php", "static.xx.fbcdn", "/rsrc/", "/y_/")
ALLOWED_MEDIA_HOST_SUFFIXES = (
    ".fbcdn.net",
    ".fbsbx.com",
    ".metaaiusercontent.com",
    ".meta.ai",
    ".facebook.com",
)
MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_IMAGES_PER_TURN = 4


class RequestCancelledError(RuntimeError):
    """Raised when an active Meta AI request is cancelled via disconnect, /reset, or /api/chat/cancel."""


class MetaAIAuthError(RuntimeError):
    """Raised when Meta AI is logged out, expired, or region-blocked."""


class MetaAILimitError(RuntimeError):
    """Raised when Meta AI displays a rate/quota limit notice."""


def extract_conversation_id(value: Optional[str]) -> Optional[str]:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or raw.lower() in ("new_chat", "new", "null", "none"):
        return None
    if CONVERSATION_ID_RE.match(raw):
        return raw
    if raw.startswith(("http://", "https://")):
        try:
            parsed = urlparse(raw)
        except ValueError:
            return None
        host = (parsed.hostname or "").lower()
        if host not in ("meta.ai", "www.meta.ai") and not host.endswith(".meta.ai"):
            return None
        m = PROMPT_URL_RE.search(parsed.path or "")
        return m.group(1) if m else None
    m = PROMPT_URL_RE.search(raw)
    return m.group(1) if m else None


def conversation_url(conversation_id: Optional[str]) -> str:
    cid = extract_conversation_id(conversation_id)
    if cid:
        return f"https://www.meta.ai/prompt/{cid}"
    return "https://www.meta.ai/"


def normalize_mode(raw: Optional[str], default: str = "instant") -> str:
    if not isinstance(raw, str) or not raw.strip():
        return default
    v = raw.strip().lower()
    if v in ("thinking", "think", "think_hard", "reasoning", "deep", "hard"):
        return "thinking"
    if v in ("instant", "fast", "think_fast", "default", "quick", "normal"):
        return "instant"
    if "think" in v or "reason" in v:
        return "thinking"
    return default


def is_media_url(url: str) -> bool:
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    low = url.lower()
    if any(p in low for p in STATIC_PATTERNS):
        return False
    if "fbcdn" in low or any(d in low for d in MEDIA_DOMAINS):
        return True
    return False


def is_allowed_meta_media_url(url: str) -> bool:
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    return any(host == s.lstrip(".") or host.endswith(s) for s in ALLOWED_MEDIA_HOST_SUFFIXES)


def _sniff_image_mime(data: bytes, header_ct: str = "") -> str:
    base = (header_ct or "").split(";")[0].strip().lower()
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if base.startswith("image/") and base != "image/svg+xml":
        return base
    return "image/jpeg"


def convert_image_bytes(
    data: bytes,
    src_mime: str,
    target_format: str = "original",
) -> Tuple[bytes, str, int, int]:
    """Return (bytes, mime_type, width, height) converting WebP/PNG to JPEG/WebP/PNG via Pillow."""
    fmt = (target_format or "original").strip().lower()
    if fmt == "jpg":
        fmt = "jpeg"
    width, height = 0, 0
    if PILImage is None:
        return data, src_mime, width, height

    try:
        with PILImage.open(BytesIO(data)) as img:
            width, height = img.size
            if fmt in ("original", "") or f"image/{fmt}" == src_mime:
                return data, src_mime, width, height
            if fmt not in ("jpeg", "png", "webp"):
                return data, src_mime, width, height
            out_buf = BytesIO()
            if fmt == "jpeg":
                if img.mode in ("RGBA", "LA", "P"):
                    bg = PILImage.new("RGB", img.size, (255, 255, 255))
                    rgba = img.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[-1])
                    img_rgb = bg
                else:
                    img_rgb = img.convert("RGB")
                img_rgb.save(out_buf, format="JPEG", quality=90, optimize=True)
            elif fmt == "png":
                img.save(out_buf, format="PNG", optimize=True)
            else:
                img.save(out_buf, format="WEBP", quality=88)
            converted = out_buf.getvalue()
            if converted and len(converted) <= MAX_IMAGE_BYTES:
                return converted, f"image/{fmt}", width, height
    except Exception:
        pass
    return data, src_mime, width, height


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
            if (el.closest('nav, [data-slot="sidebar"], [data-message-role="user"], [data-testid="user-message"], [data-slot="composer-input"], form')) continue;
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

    const extractCodeBlocks = (el) => {
        if (!el) return [];
        const blocks = [];
        for (const pre of el.querySelectorAll('pre')) {
            if (pre.closest('[data-testid="thinking-status"], [data-testid="subagent-cot-list"]')) continue;
            const codeEl = pre.querySelector('code') || pre;
            const code = (codeEl.innerText || codeEl.textContent || '').replace(/\r\n/g, '\n').trimEnd();
            if (!code) continue;
            let lang = '';
            const cls = (codeEl.className || '') + ' ' + (pre.className || '');
            const m = cls.match(/language-([a-zA-Z0-9_+#.-]+)/);
            if (m) lang = m[1];
            blocks.push({ language: lang, code });
        }
        return blocks;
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
    const codeBlocks = lastEl ? extractCodeBlocks(lastEl) : [];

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

    // O(1) anti-hang optimization: ONLY clone feed text if zero assistant-message nodes matched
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

    const modeBtn = document.querySelector('button[data-testid="composer-mode-dropdown-button"]');
    const modeLabel = modeBtn ? (modeBtn.innerText || modeBtn.textContent || '').trim() : '';

    return {
        url: window.location ? window.location.href : '',
        title: document.title || '',
        mediaUrls,
        lastMediaUrls,
        hasPendingImage,
        assistantCount: msgs.length,
        matchedSelector,
        lastText,
        codeBlocks,
        mainText: mainText.slice(-8000),
        isGenerating,
        isComplete,
        streamingState,
        feedBusy,
        modeLabel,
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
    const hasRateLimit = bodyText.includes("you've reached your limit") || bodyText.includes("too many requests");

    const isLoggedOut = loggedOutComposer || (loginBtnVisible && !loggedInComposer) || hasLoginTextWall;
    return {
        href,
        title: document.title || '',
        loggedInComposer,
        loggedOutComposer,
        loginBtnVisible,
        hasLoginTextWall,
        hasRegionBlock,
        hasRateLimit,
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
        if low in NOISE_LINES or ln == prompt_clean or ln in prompt_lines or low.startswith("meta ai can make mistakes"):
            continue
        filtered.append(ln)
    return "\n".join(filtered).strip()


class _CDPConnection:
    """Minimal pure-Python Chrome DevTools Protocol client (no Node.js / Playwright driver)."""

    def __init__(self, ws_url: str, open_timeout: float = 10.0) -> None:
        self.ws_url = ws_url
        self._ws = ws_connect(
            ws_url,
            max_size=None,
            open_timeout=open_timeout,
            ping_interval=20,
            ping_timeout=20,
        )
        self._next_id = 0
        self._events: Deque[Dict[str, Any]] = deque(maxlen=512)
        self.crashed = False

    def call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 30.0,
    ) -> Dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        payload: Dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = params
        self._ws.send(json.dumps(payload))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"CDP command {method} timed out after {timeout}s")
            raw = self._ws.recv(timeout=remaining)
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    err = msg["error"]
                    raise RuntimeError(f"CDP error in {method}: {err.get('message', err)}")
                return msg.get("result") or {}
            if "method" in msg:
                if msg.get("method") == "Inspector.targetCrashed":
                    self.crashed = True
                self._events.append(msg)

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass


class MetaAICDPClient:
    BASE_URL = "https://www.meta.ai/"
    _BLANK_URLS = ("", "about:blank", "chrome://newtab/", "chrome://new-tab-page/")

    def __init__(
        self,
        cdp_url: Optional[str] = None,
        base_url: Optional[str] = None,
        default_mode: Optional[str] = None,
    ) -> None:
        self.cdp_url = (cdp_url or os.getenv("CDP_URL", "http://127.0.0.1:9222")).strip().rstrip("/")
        self.base_url = (
            base_url
            or os.getenv("METAAI_URL", "").strip()
            or os.getenv("CHROME_START_URL", "").strip()
            or self.BASE_URL
        )
        self.default_mode = normalize_mode(default_mode or os.getenv("META_AI_DEFAULT_MODE", "instant"), default="instant")
        self._cdp: Optional[_CDPConnection] = None
        self._target_id: Optional[str] = None
        self._active_mode: Optional[str] = None
        self._ready = False
        self.last_import_stats: Optional[Dict[str, Any]] = None

    @staticmethod
    def _is_target_closed_error(exc: Exception) -> bool:
        if isinstance(exc, (ConnectionClosed, WebSocketException, OSError)):
            return True
        msg = str(exc).lower()
        return any(
            tok in msg
            for tok in (
                "target closed",
                "target crashed",
                "targetcrashed",
                "sigtrap",
                "aw, snap",
                "no close frame",
                "connection closed",
                "has been closed",
                "cannot find context",
                "execution context was destroyed",
            )
        )

    def _is_meta_ai_url(self, url: str) -> bool:
        if not url:
            return False
        low = url.lower()
        return low.startswith("https://www.meta.ai") or low.startswith("https://meta.ai")

    def browser_ws_url(self) -> str:
        try:
            resp = httpx.get(f"{self.cdp_url}/json/version", timeout=3.0)
            if resp.status_code == 200:
                return str(resp.json().get("webSocketDebuggerUrl") or "")
        except Exception:
            pass
        return ""

    def _list_page_targets(self) -> List[Dict[str, Any]]:
        resp = httpx.get(f"{self.cdp_url}/json/list", timeout=5.0)
        resp.raise_for_status()
        items = resp.json()
        return [t for t in items if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]

    def _open_background_tab(self, url: str) -> Dict[str, Any]:
        try:
            bws = self.browser_ws_url()
            if bws:
                bcdp = _CDPConnection(bws, open_timeout=5.0)
                try:
                    res = bcdp.call("Target.createTarget", {"url": url, "background": True}, timeout=10.0)
                    tid = res.get("targetId")
                    if tid:
                        for _ in range(20):
                            for t in self._list_page_targets():
                                if t.get("id") == tid:
                                    return t
                            time.sleep(0.1)
                finally:
                    bcdp.close()
        except Exception:
            pass
        encoded = quote(url, safe=":/?&=#%+-._~")
        resp = httpx.put(f"{self.cdp_url}/json/new?{encoded}", timeout=10.0)
        if resp.status_code == 405:
            resp = httpx.get(f"{self.cdp_url}/json/new?{encoded}", timeout=10.0)
        resp.raise_for_status()
        return resp.json()

    def _select_target(self, targets: List[Dict[str, Any]]) -> Dict[str, Any]:
        for t in targets:
            u = str(t.get("url", ""))
            if u.startswith("https://www.meta.ai/prompt/") or u.startswith("https://meta.ai/prompt/"):
                return t
        for t in targets:
            if self._is_meta_ai_url(str(t.get("url", ""))):
                return t
        for t in targets:
            if str(t.get("url", "")) in self._BLANK_URLS:
                return t
        return self._open_background_tab(self.base_url)

    def _apply_keepalive(self, cdp: _CDPConnection) -> None:
        for method, params in (
            ("Emulation.setFocusEmulationEnabled", {"enabled": True}),
            ("Page.setWebLifecycleState", {"state": "active"}),
        ):
            try:
                cdp.call(method, params, timeout=5.0)
            except Exception:
                pass

    def _eval(self, expression: str, timeout: float = 15.0, user_gesture: bool = False) -> Any:
        cdp = self._cdp
        if cdp is None:
            raise ConnectionError("CDP connection is closed.")
        params: Dict[str, Any] = {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        }
        if user_gesture:
            params["userGesture"] = True
        res = cdp.call("Runtime.evaluate", params, timeout=timeout)
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            text = details.get("text") or ""
            exc_desc = ((details.get("exception") or {}).get("description")) or ""
            raise RuntimeError(f"JS evaluation error: {exc_desc or text}")
        return (res.get("result") or {}).get("value")

    def setup(self, navigate_if_blank: bool = True) -> None:
        self.close()
        targets = self._list_page_targets()
        target = self._select_target(targets)
        ws_url = str(target["webSocketDebuggerUrl"])
        self._target_id = str(target.get("id") or "")
        self._cdp = _CDPConnection(ws_url, open_timeout=10.0)
        for domain in ("Page.enable", "Runtime.enable", "DOM.enable", "Network.enable"):
            try:
                self._cdp.call(domain, timeout=10.0)
            except Exception:
                pass
        self._apply_keepalive(self._cdp)
        self._ready = True
        if navigate_if_blank:
            cur = self.current_url_safe()
            if cur in self._BLANK_URLS:
                self.navigate(self.base_url, timeout=35.0)

    def close(self) -> None:
        self._ready = False
        if self._cdp is not None:
            self._cdp.close()
            self._cdp = None

    def _ensure_connected(self) -> None:
        if self._cdp is None or self._cdp.crashed or not self._ready:
            self.setup(navigate_if_blank=True)

    def current_url_safe(self) -> str:
        try:
            val = self._eval("window.location.href", timeout=5.0)
            return str(val or "")
        except Exception:
            return ""

    def navigate(self, url: str, timeout: float = 35.0) -> None:
        self._ensure_connected()
        assert self._cdp is not None
        self._cdp.call("Page.navigate", {"url": url}, timeout=20.0)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.35)
            try:
                ready_state = self._eval("document.readyState", timeout=5.0)
                if ready_state in ("interactive", "complete"):
                    break
            except Exception:
                pass
        time.sleep(0.5)

    def ensure_page_loaded(self, timeout: float = 30.0) -> None:
        self._ensure_connected()
        cur = self.current_url_safe()
        if not self._is_meta_ai_url(cur):
            self.navigate(self.base_url, timeout=timeout)

    # ================================================================
    # Cookie Export / Import (Chrome DevTools Storage/Network Domains)
    # ================================================================

    def export_cookies(self) -> List[Dict[str, Any]]:
        self._ensure_connected()
        assert self._cdp is not None
        raw: List[Dict[str, Any]] = []
        try:
            res = self._cdp.call("Storage.getCookies", timeout=10.0)
            raw = list(res.get("cookies") or [])
        except Exception:
            res = self._cdp.call("Network.getAllCookies", timeout=10.0)
            raw = list(res.get("cookies") or [])
        return filter_meta_cookies(raw)

    def import_cookies(self, cookies: List[Dict[str, Any]], reload_meta_ai: bool = True) -> int:
        self._ensure_connected()
        assert self._cdp is not None
        filtered = filter_meta_cookies(cookies)
        ok = 0
        failed_names: List[str] = []
        for c in filtered:
            param = build_cdp_cookie_param(c)
            try:
                res = self._cdp.call("Network.setCookie", param, timeout=5.0)
                if res.get("success", True):
                    ok += 1
                else:
                    failed_names.append(str(c.get("name") or "?"))
            except Exception:
                failed_names.append(str(c.get("name") or "?"))
        self.last_import_stats = {
            "total": len(filtered),
            "imported": ok,
            "failed": len(failed_names),
            "failed_names": failed_names[:20],
        }
        if reload_meta_ai and ok > 0:
            self.navigate(self.base_url, timeout=35.0)
        return ok

    # ================================================================
    # Diagnostics & Screenshots
    # ================================================================

    def screenshot_png(self) -> bytes:
        self._ensure_connected()
        assert self._cdp is not None
        res = self._cdp.call("Page.captureScreenshot", {"format": "png"}, timeout=15.0)
        return base64.b64decode(res["data"])

    def _snapshot_dom(self) -> Dict[str, Any]:
        try:
            val = self._eval(f"({SNAPSHOT_JS})()", timeout=12.0)
            if isinstance(val, dict):
                return val
        except Exception:
            pass
        return {
            "url": self.current_url_safe(),
            "title": "",
            "mediaUrls": [],
            "lastMediaUrls": [],
            "hasPendingImage": False,
            "assistantCount": 0,
            "matchedSelector": None,
            "lastText": "",
            "codeBlocks": [],
            "mainText": "",
            "isGenerating": False,
            "isComplete": False,
            "streamingState": None,
            "feedBusy": False,
            "modeLabel": "",
        }

    def _inspect_auth(self) -> Dict[str, Any]:
        try:
            val = self._eval(f"({AUTH_CHECK_JS})()", timeout=8.0)
            if isinstance(val, dict):
                return val
        except Exception:
            pass
        return {"href": self.current_url_safe(), "isLoggedOut": False, "loggedInComposer": False}

    def debug_state(self) -> Dict[str, Any]:
        self._ensure_connected()
        auth = self._inspect_auth()
        snap = self._snapshot_dom()
        mode_raw = str(snap.get("modeLabel") or "")
        current_mode = normalize_mode(mode_raw, default=self._active_mode or self.default_mode)
        return {
            "ready": True,
            "cdp_url": self.cdp_url,
            "url": snap.get("url") or auth.get("href"),
            "title": snap.get("title") or auth.get("title"),
            "conversation_id": extract_conversation_id(snap.get("url") or ""),
            "current_model": current_mode,
            "mode_label": mode_raw,
            "logged_in_composer": bool(auth.get("loggedInComposer")),
            "logged_out_composer": bool(auth.get("loggedOutComposer")),
            "login_button_visible": bool(auth.get("loginBtnVisible")),
            "is_logged_out": bool(auth.get("isLoggedOut")),
            "has_region_block": bool(auth.get("hasRegionBlock")),
            "assistant_count": int(snap.get("assistantCount") or 0),
            "matched_selector": snap.get("matchedSelector"),
            "is_generating": bool(snap.get("isGenerating")),
            "is_complete": bool(snap.get("isComplete")),
            "last_text_preview": str(snap.get("lastText") or "")[:400],
        }

    def inspect_last_turn(self) -> Dict[str, Any]:
        snap = self._snapshot_dom()
        return {
            "assistant_count": int(snap.get("assistantCount") or 0),
            "text_length": len(str(snap.get("lastText") or "")),
            "text_preview": str(snap.get("lastText") or "")[:400],
            "code_block_count": len(snap.get("codeBlocks") or []),
            "last_media_urls": snap.get("lastMediaUrls") or [],
            "is_complete": bool(snap.get("isComplete")),
            "is_generating": bool(snap.get("isGenerating")),
        }

    # ================================================================
    # CDP Mouse / Keyboard Primitives
    # ================================================================

    def _cdp_click_point(self, x: float, y: float) -> None:
        assert self._cdp is not None
        self._cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=5.0)
        self._cdp.call(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
            timeout=5.0,
        )
        self._cdp.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
            timeout=5.0,
        )

    def _cdp_key(self, key: str, code: str, vk: int, modifiers: int = 0) -> None:
        assert self._cdp is not None
        self._cdp.call(
            "Input.dispatchKeyEvent",
            {
                "type": "rawKeyDown",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
                "modifiers": modifiers,
            },
            timeout=5.0,
        )
        if key == "Enter" and modifiers == 0:
            self._cdp.call(
                "Input.dispatchKeyEvent",
                {"type": "char", "text": "\r", "unmodifiedText": "\r", "key": "Enter", "modifiers": 0},
                timeout=5.0,
            )
        self._cdp.call(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
                "modifiers": modifiers,
            },
            timeout=5.0,
        )

    def _check_auth(self) -> None:
        url = (self.current_url_safe() or "").lower()
        if any(tok in url for tok in ("facebook.com/login", "auth.meta.com", "/checkpoint", "instagram.com/accounts/login")):
            raise MetaAIAuthError(
                f"Meta AI redirected to login ({url}). Open the noVNC desktop at / and log into https://www.meta.ai/."
            )
        info = self._inspect_auth()
        if info.get("hasRegionBlock"):
            raise MetaAIAuthError("Meta AI reports it is not available in this server's region/IP.")
        if info.get("hasRateLimit"):
            raise MetaAILimitError("Meta AI reported a rate or daily limit. Please wait and try again.")
        if info.get("isLoggedOut"):
            raise MetaAIAuthError(
                "Meta AI is on the logged-out page. Open the noVNC desktop at / and log into https://www.meta.ai/ "
                "(or import cookies via POST /cookies or POST /api/session/import)."
            )

    def _dismiss_overlays(self) -> None:
        js = r"""
        (() => {
            const labels = ['dismiss', 'accept all', 'accept', 'got it', 'not now'];
            const btns = Array.from(document.querySelectorAll('div[role="dialog"] button, [aria-modal="true"] button'));
            for (const btn of btns) {
                if (!btn || btn.offsetParent === null) continue;
                const txt = (btn.innerText || btn.textContent || '').trim().toLowerCase();
                if (labels.includes(txt)) {
                    btn.click();
                    return txt;
                }
            }
            return null;
        })()
        """
        try:
            self._eval(js, timeout=5.0, user_gesture=True)
        except Exception:
            pass

    def _wait_for_composer(self, timeout_sec: float = 12.0) -> bool:
        deadline = time.monotonic() + timeout_sec
        logged_out_seen = 0
        while time.monotonic() < deadline:
            info = self._inspect_auth()
            if info.get("loggedInComposer"):
                return True
            if info.get("isLoggedOut") or info.get("hasRegionBlock"):
                logged_out_seen += 1
                if logged_out_seen >= 3:
                    return False
            time.sleep(0.35)
        return False

    def _open_new_chat(self) -> None:
        cur_cid = extract_conversation_id(self.current_url_safe())
        snap = self._snapshot_dom()
        if self._is_meta_ai_url(self.current_url_safe()) and not cur_cid and int(snap.get("assistantCount") or 0) == 0:
            return
        clicked = self._eval(
            r"""
            (() => {
                const sels = [
                    'a[data-testid="new-chat-button"]',
                    'button[data-testid="new-chat-button"]',
                ];
                for (const sel of sels) {
                    const el = document.querySelector(sel);
                    if (el && el.offsetParent !== null) {
                        el.click();
                        return true;
                    }
                }
                return false;
            })()
            """,
            timeout=6.0,
            user_gesture=True,
        )
        if clicked:
            time.sleep(0.8)
        if not clicked or extract_conversation_id(self.current_url_safe()):
            self.navigate(self.base_url, timeout=35.0)
        self._wait_for_composer(timeout_sec=10.0)
        self._dismiss_overlays()

    def _open_conversation(self, conversation_id: str) -> None:
        cid = extract_conversation_id(conversation_id)
        if not cid:
            raise ValueError("Invalid Meta AI chat_url / conversation_id.")
        if extract_conversation_id(self.current_url_safe()) == cid:
            return
        self.navigate(conversation_url(cid), timeout=35.0)
        self._wait_for_composer(timeout_sec=10.0)
        self._dismiss_overlays()
        self._check_auth()
        # Wait up to 6s for existing conversation messages to hydrate so Turn 2+ baseline is accurate
        hydrate_deadline = time.monotonic() + 6.0
        saw_msgs = False
        while time.monotonic() < hydrate_deadline:
            snap = self._snapshot_dom()
            if int(snap.get("assistantCount") or 0) > 0:
                saw_msgs = True
                break
            time.sleep(0.35)
        time.sleep(0.7 if saw_msgs else 0.9)

    def _switch_mode_in_place(self, mode: str) -> str:
        target = normalize_mode(mode, default=self.default_mode)
        want_label = "Thinking" if target == "thinking" else "Instant"
        option_testid = "composer-mode-option-think_hard" if target == "thinking" else "composer-mode-option-think_fast"

        btn_info = self._eval(
            r"""
            (() => {
                const btn = document.querySelector('button[data-testid="composer-mode-dropdown-button"]');
                if (!btn || btn.offsetParent === null) return null;
                btn.scrollIntoView({ block: 'center', inline: 'nearest' });
                const r = btn.getBoundingClientRect();
                return {
                    label: (btn.innerText || btn.textContent || '').trim(),
                    x: r.left + r.width / 2,
                    y: r.top + r.height / 2,
                };
            })()
            """,
            timeout=6.0,
        )
        if not isinstance(btn_info, dict):
            self._active_mode = target
            return target
        if want_label.lower() in str(btn_info.get("label") or "").lower():
            self._active_mode = target
            return target

        self._cdp_click_point(float(btn_info["x"]), float(btn_info["y"]))
        time.sleep(0.35)
        opt_info = self._eval(
            f"""
            (() => {{
                const opt = document.querySelector('[data-testid="{option_testid}"]') ||
                    Array.from(document.querySelectorAll('[role="menuitemcheckbox"], [role="menuitem"], [role="option"]'))
                        .find(el => (el.innerText || '').toLowerCase().includes({json.dumps(want_label.lower())}));
                if (!opt || opt.offsetParent === null) return null;
                const r = opt.getBoundingClientRect();
                return {{ x: r.left + r.width / 2, y: r.top + r.height / 2 }};
            }})()
            """,
            timeout=6.0,
        )
        if isinstance(opt_info, dict):
            self._cdp_click_point(float(opt_info["x"]), float(opt_info["y"]))
            time.sleep(0.35)
            self._active_mode = target
        return self._active_mode or target

    def _composer_upload_state(self) -> Dict[str, Any]:
        """Inspect Meta AI composer for upload spinners, attachment previews, Send status, or error alerts."""
        try:
            val = self._eval(
                r"""
                (() => {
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
                    const sendEnabled = Boolean(sendBtn && sendBtn.offsetParent !== null && !sendBtn.disabled && sendBtn.getAttribute('aria-disabled') !== 'true');
                    const alertEl = Array.from(document.querySelectorAll('[role="alert"]'))
                        .find(el => el && el.offsetParent !== null && /upload|file|format|size|attach|unsupported|failed/i.test(el.innerText || ''));
                    return {
                        uploading: busySpinners.length > 0,
                        previewCount: previews.length,
                        sendEnabled,
                        errorText: alertEl ? (alertEl.innerText || '').trim().slice(0, 300) : '',
                    };
                })()
                """,
                timeout=6.0,
            )
            if isinstance(val, dict):
                return val
        except Exception:
            pass
        return {"uploading": False, "previewCount": 0, "sendEnabled": False, "errorText": ""}

    def _attach_files(
        self,
        file_paths: List[str],
        *,
        cancel_event: Optional[threading.Event] = None,
        timeout: float = 60.0,
    ) -> None:
        if not file_paths:
            return
        assert self._cdp is not None
        abs_paths = [os.path.abspath(p) for p in file_paths if os.path.isfile(p)]
        if not abs_paths:
            return

        pre_state = self._composer_upload_state()
        pre_previews = int(pre_state.get("previewCount") or 0)

        attachment_selectors = (
            'div:has(> div > button[data-testid="composer-add-attachment-button"]) > input[type="file"]',
            'div:has(button[data-testid="composer-add-attachment-button"]) input[type="file"]',
            'div:has(button[aria-label="Add attachment"]) input[type="file"]',
            'input[type="file"][accept*="video/mp4"]',
            'input[type="file"][accept*="image/jpeg"]',
            'input[type="file"]',
        )

        def _find_file_input_node() -> Optional[int]:
            doc = self._cdp.call("DOM.getDocument", {"depth": -1, "pierce": True}, timeout=10.0)
            root_id = (doc.get("root") or {}).get("nodeId")
            if not root_id:
                return None
            for sel in attachment_selectors:
                try:
                    res = self._cdp.call(
                        "DOM.querySelectorAll",
                        {"nodeId": root_id, "selector": sel},
                        timeout=8.0,
                    )
                    for nid in res.get("nodeIds") or []:
                        if int(nid or 0) <= 0:
                            continue
                        try:
                            resolved = self._cdp.call("DOM.resolveNode", {"nodeId": int(nid)}, timeout=5.0)
                            oid = (resolved.get("object") or {}).get("objectId")
                            if oid:
                                chk = self._cdp.call(
                                    "Runtime.callFunctionOn",
                                    {
                                        "objectId": oid,
                                        "functionDeclaration": 'function(){ return Boolean(this.closest(\'[data-slot="logged-out-composer-input"], [data-slot="logged-out-composer-controls"]\')); }',
                                        "returnByValue": True,
                                    },
                                    timeout=5.0,
                                )
                                if (chk.get("result") or {}).get("value") is True:
                                    continue
                        except Exception:
                            pass
                        return int(nid)
                except Exception:
                    continue
            return None

        node_id = _find_file_input_node()
        if node_id is None:
            # Click Meta AI's exact Add attachment button to mount the file input if lazy
            self._eval(
                r"""
                (() => {
                    const btn = document.querySelector(
                        'button[data-testid="composer-add-attachment-button"], ' +
                        'button[aria-label="Add attachment"], ' +
                        'button[aria-label*="Upload" i], button[aria-label*="Attach" i], ' +
                        'button[aria-label*="Add photo" i], button[data-testid*="attach" i], button[data-testid*="upload" i]'
                    );
                    if (btn && btn.offsetParent !== null) btn.click();
                })()
                """,
                timeout=5.0,
                user_gesture=True,
            )
            time.sleep(0.45)
            node_id = _find_file_input_node()

        if node_id is None:
            self._check_auth()
            raise RuntimeError(
                "Could not find Meta AI attachment input (`composer-add-attachment-button` / `input[type=file]`)."
            )

        self._cdp.call("DOM.setFileInputFiles", {"nodeId": node_id, "files": abs_paths}, timeout=15.0)

        # Wait for Meta AI to ingest/upload the attached media (especially larger videos/audio MP4)
        deadline = time.monotonic() + max(10.0, min(120.0, float(timeout or 60.0)))
        saw_activity = False
        settled_polls = 0
        min_wait_until = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if cancel_event and cancel_event.is_set():
                raise RequestCancelledError("Request cancelled while uploading media attachment.")
            time.sleep(0.4)
            st = self._composer_upload_state()
            err_txt = str(st.get("errorText") or "").strip()
            if err_txt:
                raise RuntimeError(f"Meta AI rejected media attachment: {err_txt}")
            uploading = bool(st.get("uploading"))
            previews = int(st.get("previewCount") or 0)
            send_enabled = bool(st.get("sendEnabled"))
            if uploading or previews > pre_previews or send_enabled:
                saw_activity = True
            if not uploading and time.monotonic() >= min_wait_until:
                if saw_activity and (previews > pre_previews or send_enabled):
                    settled_polls += 1
                    if settled_polls >= 2:
                        break
                elif not saw_activity and time.monotonic() >= min_wait_until + 2.5:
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
        assert self._cdp is not None
        clean_prompt = str(prompt or "").replace("\r\n", "\n").replace("\r", "\n")

        if clean_prompt.strip():
            box = self._eval(
                r"""
                (() => {
                    const sels = [
                        'div[data-testid="composer-input"][role="textbox"]',
                        'div[data-testid="composer-input"][contenteditable="true"]',
                        '[data-testid="composer-input"][contenteditable="true"]',
                        '[data-lexical-editor="true"][contenteditable="true"]',
                        'div[contenteditable="true"][role="textbox"]',
                        '[data-slot="composer-input"] [contenteditable="true"]',
                        '[data-slot="composer-input"] textarea',
                    ];
                    for (const sel of sels) {
                        for (const el of document.querySelectorAll(sel)) {
                            if (!el || el.offsetParent === null) continue;
                            if (el.closest('[data-slot="logged-out-composer-input"]')) continue;
                            el.scrollIntoView({ block: 'center', inline: 'nearest' });
                            const r = el.getBoundingClientRect();
                            if (r.width < 10 || r.height < 10) continue;
                            return {
                                selector: sel,
                                x: r.left + Math.min(r.width / 2, 120),
                                y: r.top + r.height / 2,
                                hasText: Boolean((el.innerText || el.value || '').trim()),
                            };
                        }
                    }
                    return null;
                })()
                """,
                timeout=8.0,
            )
            if not isinstance(box, dict):
                self._check_auth()
                raise RuntimeError(f"Could not locate visible Meta AI Lexical composer on {self.current_url_safe()}.")

            # Real CDP mouse click pierces Meta AI's placeholder overlay cleanly
            self._cdp_click_point(float(box["x"]), float(box["y"]))
            time.sleep(0.12)

            if box.get("hasText"):
                self._cdp_key("a", "KeyA", 65, modifiers=2)  # Ctrl+A
                self._cdp_key("Backspace", "Backspace", 8, modifiers=0)
                time.sleep(0.08)

            lines = clean_prompt.split("\n")
            for idx, line in enumerate(lines):
                if line:
                    self._cdp.call("Input.insertText", {"text": line}, timeout=10.0)
                if idx < len(lines) - 1:
                    self._cdp_key("Enter", "Enter", 13, modifiers=8)  # Shift+Enter

        # Wait for Send button to enable (longer when large video/audio attachments finish uploading)
        send_pt = None
        deadline = time.monotonic() + (25.0 if has_attachments else 2.5)
        while time.monotonic() < deadline:
            if cancel_event and cancel_event.is_set():
                raise RequestCancelledError("Request cancelled while waiting for Send button.")
            pt = self._eval(
                r"""
                (() => {
                    const sels = [
                        'button[data-testid="composer-send-button"]',
                        'button[aria-label="Send"]',
                        'button[aria-label*="Send" i]',
                    ];
                    for (const sel of sels) {
                        const btn = document.querySelector(sel);
                        if (!btn || btn.offsetParent === null || btn.disabled) continue;
                        if (btn.getAttribute('aria-disabled') === 'true') continue;
                        const r = btn.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) {
                            return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
                        }
                    }
                    return null;
                })()
                """,
                timeout=5.0,
            )
            if isinstance(pt, dict):
                send_pt = pt
                break
            time.sleep(0.2 if has_attachments else 0.15)

        if send_pt is not None:
            self._cdp_click_point(float(send_pt["x"]), float(send_pt["y"]))
        else:
            self._cdp_key("Enter", "Enter", 13, modifiers=0)

    def _click_stop_best_effort(self) -> None:
        try:
            self._eval(
                r"""
                (() => {
                    const btn = document.querySelector('button[data-testid="composer-stop-button"], button[aria-label*="Stop" i]');
                    if (btn && btn.offsetParent !== null) btn.click();
                })()
                """,
                timeout=3.0,
                user_gesture=True,
            )
        except Exception:
            pass

    @staticmethod
    def _extract_new_text(
        snap: Dict[str, Any],
        prev_count: int,
        prev_text: str,
        prev_main: str,
        prompt: str,
    ) -> str:
        count = int(snap.get("assistantCount") or 0)
        text = str(snap.get("lastText") or "").strip()
        if text and (count > prev_count or text != prev_text):
            return text
        if count == 0 and prev_count == 0:
            diff = _extract_fallback_diff(prev_main, str(snap.get("mainText") or ""), prompt)
            if diff:
                return diff
        return ""

    def _wait_for_response(
        self,
        *,
        timeout: Optional[int],
        existing_urls: Set[str],
        prev_count: int,
        prev_text: str,
        prev_main: str,
        prompt: str,
        strict_assistant_media: bool = False,
        cancel_event: Optional[threading.Event] = None,
        on_progress: Optional[Callable[[str, bool, int], None]] = None,
        on_phase: Optional[Callable[[str], None]] = None,
    ) -> Tuple[List[str], str, List[Dict[str, str]], bool]:
        """Wait for strictly NEW generated images and/or completed assistant text."""
        raw_cap = int(os.getenv("CHAT_MAX_WAIT_SEC", "600") or "600")
        eff_timeout = float(timeout) if (timeout and timeout > 0) else (float(raw_cap) if raw_cap > 0 else 1800.0)
        start = time.monotonic()
        urls: Set[str] = set()
        last_text = ""
        last_code_blocks: List[Dict[str, str]] = []
        text_stable_count = 0
        pending_img_since: Optional[float] = None
        poll_idx = 0

        if on_phase:
            on_phase("waiting_response")

        while time.monotonic() - start < eff_timeout:
            if cancel_event and cancel_event.is_set():
                self._click_stop_best_effort()
                raise RequestCancelledError("Request cancelled while waiting for Meta AI response.")

            time.sleep(0.7)
            poll_idx += 1

            if poll_idx % 5 == 0:
                self._check_auth()

            snap = self._snapshot_dom()
            is_generating = bool(snap.get("isGenerating"))
            is_complete = bool(snap.get("isComplete"))
            curr_count = int(snap.get("assistantCount") or 0)
            has_pending_img = bool(snap.get("hasPendingImage"))
            candidate_text = self._extract_new_text(snap, prev_count, prev_text, prev_main, prompt)
            if isinstance(snap.get("codeBlocks"), list) and (curr_count > prev_count or candidate_text):
                last_code_blocks = snap["codeBlocks"]

            new_bubble_urls = [
                s for s in (snap.get("lastMediaUrls") or [])
                if isinstance(s, str) and s not in existing_urls and is_media_url(s)
            ] if (not strict_assistant_media or curr_count > prev_count) else []
            new_page_urls = [] if strict_assistant_media else [
                s for s in (snap.get("mediaUrls") or [])
                if isinstance(s, str) and s not in existing_urls and is_media_url(s)
            ]
            for s in (new_bubble_urls or new_page_urls):
                urls.add(s)

            if is_generating and on_phase:
                on_phase("generating")
            if on_progress:
                on_progress(candidate_text or last_text, is_generating, len(urls))

            # 1. Generated image URL(s) appeared -> short grace window for sibling grid images & caption text
            if urls:
                grace_end = min(start + eff_timeout, time.monotonic() + 6.0)
                min_wait = time.monotonic() + 1.8
                while time.monotonic() < grace_end:
                    if cancel_event and cancel_event.is_set():
                        self._click_stop_best_effort()
                        raise RequestCancelledError("Request cancelled while collecting generated images.")
                    time.sleep(0.65)
                    snap2 = self._snapshot_dom()
                    b2 = [
                        s for s in (snap2.get("lastMediaUrls") or [])
                        if isinstance(s, str) and s not in existing_urls and is_media_url(s)
                    ] if (not strict_assistant_media or int(snap2.get("assistantCount") or 0) > prev_count) else []
                    p2 = [] if strict_assistant_media else [
                        s for s in (snap2.get("mediaUrls") or [])
                        if isinstance(s, str) and s not in existing_urls and is_media_url(s)
                    ]
                    for s in (b2 or p2):
                        urls.add(s)
                    t2 = self._extract_new_text(snap2, prev_count, prev_text, prev_main, prompt)
                    if on_progress:
                        on_progress(t2 or candidate_text, bool(snap2.get("isGenerating")), len(urls))
                    if time.monotonic() >= min_wait and not bool(snap2.get("isGenerating")) and not bool(snap2.get("hasPendingImage")):
                        if bool(snap2.get("isComplete")) or t2:
                            break
                final_snap = self._snapshot_dom()
                final_text = self._extract_new_text(final_snap, prev_count, prev_text, prev_main, prompt) or candidate_text
                final_cb = final_snap.get("codeBlocks") if isinstance(final_snap.get("codeBlocks"), list) else last_code_blocks
                return sorted(urls), final_text, final_cb, False

            # 2. Text reply completion (cap pending-image wait at 8s so broken icons never hang)
            if has_pending_img and candidate_text and is_complete and not is_generating:
                if pending_img_since is None:
                    pending_img_since = time.monotonic()
                elif time.monotonic() - pending_img_since >= 8.0:
                    has_pending_img = False
            elif not has_pending_img:
                pending_img_since = None

            if candidate_text and not has_pending_img:
                if curr_count > prev_count and is_complete and not is_generating:
                    # 0.6s sweep in case an image finished painting right as DONE flipped
                    time.sleep(0.6)
                    recheck = self._snapshot_dom()
                    late_urls = [
                        s for s in (
                            (recheck.get("lastMediaUrls") or [])
                            if strict_assistant_media
                            else ((recheck.get("lastMediaUrls") or []) or (recheck.get("mediaUrls") or []))
                        )
                        if isinstance(s, str) and s not in existing_urls and is_media_url(s)
                    ]
                    if late_urls:
                        rec_text = self._extract_new_text(recheck, prev_count, prev_text, prev_main, prompt) or candidate_text
                        rec_cb = recheck.get("codeBlocks") if isinstance(recheck.get("codeBlocks"), list) else last_code_blocks
                        return sorted(set(late_urls)), rec_text, rec_cb, False
                    return [], candidate_text, last_code_blocks, False

                if candidate_text == last_text and not is_generating:
                    text_stable_count += 1
                    if text_stable_count >= 2:
                        return [], candidate_text, last_code_blocks, False
                else:
                    text_stable_count = 0
                    last_text = candidate_text

        if urls or last_text:
            return sorted(urls), last_text, last_code_blocks, True
        self._check_auth()
        return [], "", [], True

    def _download_and_encode_images(
        self,
        urls: List[str],
        image_format: str = "original",
    ) -> List[Dict[str, Any]]:
        if not urls:
            return []
        fmt = (image_format or "original").strip().lower()
        if fmt not in ("original", "webp", "jpeg", "jpg", "png"):
            raise ValueError("Invalid image_format (use: original, webp, jpeg, or png).")

        cookie_map = cookies_to_meta_ai_map(self.export_cookies())
        headers = {
            "User-Agent": DEFAULT_UA,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Referer": "https://www.meta.ai/",
        }
        out: List[Dict[str, Any]] = []
        with httpx.Client(cookies=cookie_map, headers=headers, timeout=25.0, follow_redirects=False) as hc:
            for src in urls[:MAX_IMAGES_PER_TURN]:
                if not is_allowed_meta_media_url(src):
                    continue
                try:
                    resp = hc.get(src)
                    if resp.status_code != 200:
                        continue
                    raw = resp.content
                    if not raw or len(raw) > MAX_IMAGE_BYTES:
                        continue
                    src_mime = _sniff_image_mime(raw, resp.headers.get("content-type", ""))
                    conv_bytes, out_mime, width, height = convert_image_bytes(raw, src_mime, fmt)
                    out.append({
                        "mime_type": out_mime,
                        "data_base64": base64.b64encode(conv_bytes).decode("ascii"),
                        "width": width,
                        "height": height,
                        "alt": "Generated Meta AI image",
                        "source_url": src,
                        "size_bytes": len(conv_bytes),
                    })
                except Exception:
                    continue
        return out

    def send_prompt(
        self,
        *,
        prompt: str = "",
        model: Optional[str] = None,
        new_chat: bool = False,
        chat_url: Optional[str] = None,
        timeout: Optional[int] = None,
        files: Optional[List[str]] = None,
        extract_images: bool = True,
        image_format: str = "original",
        cancel_event: Optional[threading.Event] = None,
        on_progress: Optional[Callable[[str, bool, int], None]] = None,
        on_phase: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Send a prompt (+ optional files) to Meta AI and return text, code_blocks, images, conversation_id."""
        cleaned_fmt = (image_format or "original").strip().lower()
        if cleaned_fmt not in ("original", "webp", "jpeg", "jpg", "png"):
            raise ValueError("Invalid image_format (use: original, webp, jpeg, or png).")

        last_err: Optional[Exception] = None
        for attempt in range(2):
            try:
                if cancel_event and cancel_event.is_set():
                    raise RequestCancelledError("Request cancelled.")
                if on_phase:
                    on_phase("connecting" if attempt == 0 else "recovering")
                self._ensure_connected()
                self.ensure_page_loaded(timeout=35.0)

                if on_phase:
                    on_phase("navigating")
                if new_chat:
                    self._open_new_chat()
                elif chat_url:
                    self._open_conversation(chat_url)
                else:
                    self._wait_for_composer(timeout_sec=10.0)
                    self._dismiss_overlays()

                self._check_auth()

                active_mode = self._active_mode or self.default_mode
                if model and str(model).strip():
                    if on_phase:
                        on_phase("switching_model")
                    active_mode = self._switch_mode_in_place(model)
                else:
                    snap_m = self._snapshot_dom()
                    if snap_m.get("modeLabel"):
                        active_mode = normalize_mode(str(snap_m["modeLabel"]), default=active_mode)

                if files:
                    if on_phase:
                        on_phase("attaching_files")
                    self._attach_files(files, cancel_event=cancel_event, timeout=min(90.0, max(30.0, float(timeout or 60))))

                baseline = self._snapshot_dom()
                existing_urls: Set[str] = set(baseline.get("mediaUrls") or [])
                prev_count = int(baseline.get("assistantCount") or 0)
                prev_text = str(baseline.get("lastText") or "")
                prev_main = str(baseline.get("mainText") or "")

                if on_phase:
                    on_phase("submitting")
                self._fill_and_submit(prompt, has_attachments=bool(files), cancel_event=cancel_event)

                image_urls, text, code_blocks, timed_out = self._wait_for_response(
                    timeout=timeout,
                    existing_urls=existing_urls,
                    prev_count=prev_count,
                    prev_text=prev_text,
                    prev_main=prev_main,
                    prompt=prompt,
                    strict_assistant_media=bool(files),
                    cancel_event=cancel_event,
                    on_progress=on_progress,
                    on_phase=on_phase,
                )

                images: List[Dict[str, Any]] = []
                if extract_images and image_urls:
                    if on_phase:
                        on_phase("extracting_images")
                    images = self._download_and_encode_images(image_urls, image_format=cleaned_fmt)

                final_url = self.current_url_safe()
                conv_id = extract_conversation_id(final_url)
                if not conv_id:
                    time.sleep(0.4)
                    final_url = self.current_url_safe()
                    conv_id = extract_conversation_id(final_url)
                if not conv_id and not new_chat and chat_url:
                    conv_id = extract_conversation_id(chat_url)

                return {
                    "mode": "dom",
                    "url": conversation_url(conv_id) if conv_id else final_url,
                    "conversation_id": conv_id,
                    "model": active_mode,
                    "text": text,
                    "message": text,
                    "code_blocks": code_blocks,
                    "image_urls": image_urls,
                    "image_count": len(images) if extract_images else len(image_urls),
                    "images": images,
                    "done": not timed_out,
                    "generating": False,
                    "timed_out": timed_out,
                }
            except (RequestCancelledError, MetaAIAuthError, MetaAILimitError, ValueError):
                raise
            except Exception as exc:
                last_err = exc
                if attempt == 0 and self._is_target_closed_error(exc):
                    self.close()
                    time.sleep(1.0)
                    continue
                raise
        assert last_err is not None
        raise last_err
