"""Utility functions and constants for metaai_api."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple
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
ALLOWED_COOKIE_DOMAIN_SUFFIXES = (
    ".meta.ai",
    "meta.ai",
    ".facebook.com",
    "facebook.com",
    ".meta.com",
    "meta.com",
    ".instagram.com",
    "instagram.com",
)
ALLOWED_LOGIN_HOST_SUFFIXES = (
    "meta.ai",
    "meta.com",
    "facebook.com",
    "instagram.com",
)

CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
PROMPT_URL_RE = re.compile(r"/(?:prompts?|c)/([A-Za-z0-9_-]{8,128})")
HTTP_ONLY_DEFAULTS = frozenset({"datr", "ecto_1_sess", "abra_sess", "rd_challenge", "xs", "sb"})

logger = logging.getLogger(__name__)


def _is_safe_cookie_name(name: str) -> bool:
    return bool(
        name
        and len(name) <= 128
        and not any(ch in name for ch in ("\r", "\n", ";", "=", " ", "\t"))
    )


def _is_safe_cookie_value(value: str) -> bool:
    return bool(value and len(value) <= 4096 and not any(ch in value for ch in ("\r", "\n")))


def is_allowed_cookie_domain(raw: Optional[str]) -> bool:
    """Return True if cookie domain belongs to Meta AI / Meta / Facebook / Instagram."""
    if not isinstance(raw, str) or not raw.strip():
        return False
    dom = raw.strip().lower()
    if any(ch in dom for ch in ("/", " ", "\r", "\n", ":")):
        return False
    bare = dom.lstrip(".")
    return any(bare == s.lstrip(".") or bare.endswith("." + s.lstrip(".")) for s in ALLOWED_COOKIE_DOMAIN_SUFFIXES)


def is_allowed_login_url(url: Optional[str]) -> bool:
    """SSRF-safe check for URLs allowed inside the interactive login browser."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return any(host == s or host.endswith("." + s) for s in ALLOWED_LOGIN_HOST_SUFFIXES)


def is_meta_ai_domain(raw: Optional[str]) -> bool:
    if not isinstance(raw, str):
        return False
    bare = raw.strip().lower().lstrip(".")
    return bare == "meta.ai" or bare.endswith(".meta.ai")


def filter_meta_browser_cookies(raw_cookies: Any) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    """Filter live browser context.cookies() strictly to Meta/Facebook/Instagram domains.

    Always prioritizes .meta.ai cookie values in the flat {name: value} map so Facebook's
    'datr' never shadows Meta AI's 'datr'.
    """
    if not isinstance(raw_cookies, list):
        return {}, []
    records_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for item in raw_cookies:
        if not isinstance(item, Mapping):
            continue
        if not is_allowed_cookie_domain(item.get("domain")):
            continue
        rec = normalize_playwright_cookie(item)
        if rec:
            records_by_key[(rec["domain"], rec["name"])] = rec

    records = list(records_by_key.values())
    cookies_map: Dict[str, str] = {}
    # Non-meta.ai first, then meta.ai overwrites so .meta.ai values always win
    for rec in records:
        if not is_meta_ai_domain(rec.get("domain")):
            cookies_map[rec["name"]] = rec["value"]
    for rec in records:
        if is_meta_ai_domain(rec.get("domain")):
            cookies_map[rec["name"]] = rec["value"]
    return cookies_map, records


def _normalize_cookie_domain(raw: Optional[str]) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ".meta.ai"
    dom = raw.strip().lower()
    if any(ch in dom for ch in ("/", " ", "\r", "\n", ":")):
        return ".meta.ai"
    if is_allowed_cookie_domain(dom):
        return dom
    return ".meta.ai"


def _normalize_same_site(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    v = raw.strip().lower()
    if v == "strict":
        return "Strict"
    if v == "lax":
        return "Lax"
    if v in ("none", "no_restriction"):
        return "None"
    return None


def normalize_playwright_cookie(item: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Convert a Cookie-Editor / EditThisCookie / DevTools dict into a strict Playwright cookie."""
    if not isinstance(item, Mapping):
        return None
    name = item.get("name")
    value = item.get("value")
    if not isinstance(name, str) or not isinstance(value, str):
        return None
    name = name.strip()
    value = value.strip()
    if not _is_safe_cookie_name(name) or not _is_safe_cookie_value(value):
        return None

    domain = _normalize_cookie_domain(item.get("domain"))
    path = item.get("path")
    if not isinstance(path, str) or not path.strip().startswith("/"):
        path = "/"
    else:
        path = path.strip()

    secure = bool(item.get("secure", True))
    http_only = bool(item.get("httpOnly", name in HTTP_ONLY_DEFAULTS))
    same_site = _normalize_same_site(item.get("sameSite"))
    if same_site == "None":
        # Chromium rejects SameSite=None unless Secure=true
        secure = True

    record: Dict[str, Any] = {
        "name": name,
        "value": value,
        "domain": domain,
        "path": path,
        "httpOnly": http_only,
        "secure": secure,
    }
    if same_site is not None:
        record["sameSite"] = same_site

    is_session = bool(item.get("session", False))
    exp_raw = item.get("expires", item.get("expirationDate"))
    if not is_session and exp_raw is not None:
        try:
            exp_val = float(exp_raw)
            if exp_val > 0:
                record["expires"] = exp_val
        except (TypeError, ValueError):
            pass

    return record


def build_default_cookie_records(cookies: Mapping[str, str]) -> List[Dict[str, Any]]:
    """Synthesize clean Playwright cookie records from a simple {name: value} map."""
    out: List[Dict[str, Any]] = []
    for name, value in sanitize_cookies(cookies).items():
        rec: Dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": ".meta.ai",
            "path": "/",
            "httpOnly": name in HTTP_ONLY_DEFAULTS,
            "secure": True,
            "sameSite": "Lax",
        }
        out.append(rec)
    return out


def parse_cookie_records(raw: Any) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    """Parse cookies from any supported format into (name->value map, Playwright cookie records).

    Supported inputs:
    - Cookie-Editor / EditThisCookie JSON array (list or JSON string)
    - Base64-encoded JSON array or dict
    - JSON dict or Python dict ({"datr": "...", "ecto_1_sess": "..."})
    - Raw browser Cookie header ("datr=...; ecto_1_sess=...; ...")
    """
    if raw is None:
        return {}, []

    # Direct Python list of Cookie-Editor objects
    if isinstance(raw, list):
        records_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for item in raw:
            rec = normalize_playwright_cookie(item)
            if rec:
                records_by_key[(rec["domain"], rec["name"])] = rec
        records = list(records_by_key.values())
        cookies_map: Dict[str, str] = {}
        for rec in records:
            if not is_meta_ai_domain(rec.get("domain")):
                cookies_map[rec["name"]] = rec["value"]
        for rec in records:
            if is_meta_ai_domain(rec.get("domain")):
                cookies_map[rec["name"]] = rec["value"]
        return cookies_map, records

    # Direct Python dict (either {name: value} OR single cookie object with "name"+"value")
    if isinstance(raw, Mapping):
        if isinstance(raw.get("name"), str) and isinstance(raw.get("value"), str) and len(raw) <= 15 and "datr" not in raw:
            rec = normalize_playwright_cookie(raw)
            if rec:
                return {rec["name"]: rec["value"]}, [rec]
        cleaned = sanitize_cookies(raw)
        return cleaned, build_default_cookie_records(cleaned)

    if not isinstance(raw, str):
        return {}, []

    text = raw.strip()
    if not text:
        return {}, []

    if text.lower().startswith("cookie:"):
        text = text[7:].strip()

    # Try direct JSON first
    if text.startswith("[") or text.startswith("{"):
        try:
            obj = json.loads(text)
            return parse_cookie_records(obj)
        except (ValueError, TypeError):
            pass

    # Try base64-encoded JSON if there is no '=' cookie pair structure
    if ";" not in text and "=" not in text[:24]:
        try:
            decoded = base64.b64decode(text, validate=True).decode("utf-8").strip()
            if decoded.startswith("[") or decoded.startswith("{"):
                return parse_cookie_records(json.loads(decoded))
        except Exception:
            pass

    # Fallback: Cookie header string ("datr=...; ecto_1_sess=...")
    parsed: Dict[str, str] = {}
    for part in text.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if _is_safe_cookie_name(k) and _is_safe_cookie_value(v):
            parsed[k] = v
    return parsed, build_default_cookie_records(parsed)


def parse_cookie_string(raw: str) -> Dict[str, str]:
    """Parse cookies from a Cookie header string or JSON export into a {name: value} dict."""
    cookies_map, _ = parse_cookie_records(raw)
    return cookies_map


def get_cookie_records_from_env(env: Optional[Mapping[str, str]] = None) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    """Load cookies and full Playwright records from environment variables.

    Supports:
    - META_AI_COOKIES_JSON (Cookie-Editor JSON array or dict)
    - META_AI_COOKIES_B64 (Base64-encoded Cookie-Editor JSON)
    - META_AI_COOKIES (JSON or Cookie header string)
    - META_AI_DATR / META_AI_ECTO_1_SESS / META_AI_ABRA_SESS
    """
    source = env if env is not None else os.environ
    records_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    cookies_map: Dict[str, str] = {}

    for env_name in ("META_AI_COOKIES_JSON", "META_AI_COOKIES_B64", "META_AI_COOKIES"):
        val = (source.get(env_name) or "").strip()
        if not val:
            continue
        if env_name == "META_AI_COOKIES_B64":
            try:
                val = base64.b64decode(val).decode("utf-8")
            except Exception:
                continue
        c_map, c_recs = parse_cookie_records(val)
        for rec in c_recs:
            records_by_key[(rec["domain"], rec["name"])] = rec
            cookies_map[rec["name"]] = rec["value"]

    for env_key, cookie_name in (
        ("META_AI_DATR", "datr"),
        ("META_AI_ECTO_1_SESS", "ecto_1_sess"),
        ("META_AI_ABRA_SESS", "abra_sess"),
    ):
        val = (source.get(env_key) or "").strip()
        if val and _is_safe_cookie_value(val):
            cookies_map[cookie_name] = val
            key = (".meta.ai", cookie_name)
            if key in records_by_key:
                records_by_key[key]["value"] = val
            else:
                records_by_key[key] = {
                    "name": cookie_name,
                    "value": val,
                    "domain": ".meta.ai",
                    "path": "/",
                    "httpOnly": cookie_name in HTTP_ONLY_DEFAULTS,
                    "secure": True,
                    "sameSite": "Lax",
                }

    return cookies_map, list(records_by_key.values())


def get_cookies_from_env(env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Load cookies from environment variables into a {name: value} dict."""
    cookies_map, _ = get_cookie_records_from_env(env)
    if not cookies_map.get("datr") or not cookies_map.get("ecto_1_sess"):
        return {}
    return cookies_map


def sanitize_cookies(cookies: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """Return a clean dict of non-empty string cookie pairs."""
    if not isinstance(cookies, Mapping):
        return {}
    out: Dict[str, str] = {}
    for k, v in cookies.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        ck = k.strip()
        cv = v.strip()
        if not _is_safe_cookie_name(ck) or not _is_safe_cookie_value(cv):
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
