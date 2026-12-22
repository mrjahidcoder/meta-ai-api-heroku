"""Utility functions and constants for metaai_api."""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Dict, Optional
from urllib.parse import urlparse

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# GraphQL doc_ids (discovered in Meta's web JS)
WARMUP_MUTATION_DOC_ID = "e7f802582dbfed8e181b012e010993eb"
FETCH_CARD_MEDIA_DOC_ID = "344570a4b8110dd9848829731d35c74a"

# DGW connection constants
DGW_APP_ID = "1522763855472543"
DGW_APP_VERSION = "1.0.0"
DGW_AUTH_TYPE = "15:0"
DGW_VERSION = "5"
DGW_UUID = "0"
DGW_TIER = "prod"
DGW_APP_ORIGIN = "meta.ai"

# Media URL filtering
MEDIA_DOMAINS = ("scontent", "metaaiusercontent", "video")
STATIC_PATTERNS = ("rsrc.php", "static.xx.fbcdn", "/rsrc/", "/y_/")
ALLOWED_MEDIA_HOST_SUFFIXES = (
    ".fbcdn.net",
    ".fbsbx.com",
    ".metaaiusercontent.com",
    ".meta.ai",
    ".facebook.com",
)

CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
PROMPT_URL_RE = re.compile(r"/(?:prompts?|c)/([A-Za-z0-9_-]{8,128})")
KNOWN_COOKIE_NAMES = ("datr", "ecto_1_sess", "abra_sess", "c_user", "xs", "wd", "dpr", "ps_l", "ps_n")

logger = logging.getLogger(__name__)


def get_cookies_from_env(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Load cookies from environment variables."""
    source = env if env is not None else os.environ
    datr = (source.get("META_AI_DATR") or "").strip()
    ecto = (source.get("META_AI_ECTO_1_SESS") or "").strip()
    if not datr or not ecto:
        return {}
    cookies: Dict[str, str] = {"datr": datr, "ecto_1_sess": ecto}
    abra = (source.get("META_AI_ABRA_SESS") or "").strip()
    if abra:
        cookies["abra_sess"] = abra
    return cookies


def parse_cookie_string(raw: str) -> Dict[str, str]:
    """Parse cookies from a Cookie header string or browser-extension JSON export.

    Supports:
    - Header format: ``datr=abc; ecto_1_sess=xyz; abra_sess=123``
    - JSON dict: ``{"datr": "abc", "ecto_1_sess": "xyz"}``
    - JSON array (Cookie-Editor / EditThisCookie): ``[{"name": "datr", "value": "abc"}, ...]``
    """
    if not isinstance(raw, str):
        return {}
    text = raw.strip()
    if not text:
        return {}

    if text.lower().startswith("cookie:"):
        text = text[7:].strip()

    parsed: Dict[str, str] = {}

    if text.startswith("{") or text.startswith("["):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                        parsed[k.strip()] = v.strip()
                return parsed
            if isinstance(obj, list):
                for item in obj:
                    if not isinstance(item, dict):
                        continue
                    name = item.get("name")
                    val = item.get("value")
                    if isinstance(name, str) and isinstance(val, str) and name.strip() and val.strip():
                        parsed[name.strip()] = val.strip()
                return parsed
        except (ValueError, TypeError):
            pass

    for part in text.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k and v:
            parsed[k] = v
    return parsed


def sanitize_cookies(cookies: Optional[Dict[str, str]]) -> Dict[str, str]:
    """Return a clean dict of non-empty string cookie pairs."""
    if not isinstance(cookies, dict):
        return {}
    out: Dict[str, str] = {}
    for k, v in cookies.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        ck = k.strip()
        cv = v.strip()
        if not ck or not cv:
            continue
        if len(ck) > 128 or len(cv) > 4096:
            continue
        if any(ch in ck for ch in ("\r", "\n", ";", "=", " ")):
            continue
        if any(ch in cv for ch in ("\r", "\n")):
            continue
        out[ck] = cv
    return out


def extract_conversation_id(raw: Optional[str]) -> Optional[str]:
    """Extract and validate a Meta AI conversation ID from an ID string or meta.ai URL."""
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or val.lower() == "new_chat":
        return None

    if "://" in val or val.startswith("/"):
        if "://" in val:
            try:
                parsed = urlparse(val)
            except ValueError:
                return None
            host = (parsed.hostname or "").lower()
            if parsed.scheme not in ("http", "https"):
                return None
            if host and host != "meta.ai" and not host.endswith(".meta.ai"):
                return None
            path = parsed.path or ""
        else:
            path = val
        match = PROMPT_URL_RE.search(path)
        if match:
            cid = match.group(1)
            if cid.lower() != "new_chat" and CONVERSATION_ID_RE.match(cid):
                return cid
        return None

    if CONVERSATION_ID_RE.match(val):
        return val
    return None


def conversation_url(conversation_id: Optional[str]) -> Optional[str]:
    """Build canonical Meta AI conversation URL from a validated conversation_id."""
    cid = extract_conversation_id(conversation_id)
    if not cid:
        return None
    return f"https://www.meta.ai/prompt/{cid}"


def mask_secret(value: Optional[str]) -> str:
    """Mask a secret string for safe display in API responses and UI."""
    if not isinstance(value, str):
        return ""
    s = value.strip()
    if not s:
        return ""
    if len(s) <= 4:
        return "••••"
    return f"••••{s[-4:]}"


def is_media_url(url: str) -> bool:
    """Check if a URL is a generated media URL (not a static asset)."""
    if not url or not isinstance(url, str):
        return False
    if any(p in url for p in STATIC_PATTERNS):
        return False
    return any(d in url for d in MEDIA_DOMAINS)


def is_allowed_meta_media_url(url: str) -> bool:
    """Strictly verify that a media URL belongs to an allowed Meta/FB CDN host over HTTPS."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    return any(host == s.lstrip(".") or host.endswith(s) for s in ALLOWED_MEDIA_HOST_SUFFIXES)


def normalize_mode(raw: Optional[str], default: str = "instant") -> str:
    """Normalize a requested mode/model name to 'instant' or 'thinking'."""
    if not isinstance(raw, str) or not raw.strip():
        return "thinking" if default == "thinking" else "instant"
    v = raw.strip().lower()
    if "think" in v or "reason" in v or v in ("deep", "pro", "high"):
        return "thinking"
    return "instant"
