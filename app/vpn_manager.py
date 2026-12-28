"""Dynamic any-country sticky Urban VPN manager over Chrome DevTools Protocol (CDP).

Features:
- Tracks whichever country the user connects in Urban VPN inside noVNC (India, Singapore,
  UK, USA, Canada, Germany, or ANY supported country) and persists it encrypted in Heroku
  Postgres (or Upstash / HTTP store / local /tmp fallback).
- Survives daily Heroku dyno restarts and Chrome RAM-watchdog restarts: automatically
  waits for Urban VPN (force-installed via Chrome managed policy), opens its popup over CDP,
  dismisses any consent/interstitial screen, selects the saved country, clicks Connect,
  verifies the exit IP via the extension service worker (zero tab flicker during monitoring),
  closes the popup tab, and hands Chrome back to Meta AI.
- Automatically updates the sticky country whenever the user switches to a different country
  in noVNC or via POST /api/vpn/country.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx
from cryptography.fernet import Fernet, InvalidToken
from websockets.sync.client import connect as ws_connect

from profile_sync import list_installed_extensions
from session_store import normalize_postgres_url

URBAN_VPN_EXT_ID = "eppiocemhmnlbhjplcgkofciiegomcon"
URBAN_VPN_DEFAULT_POPUP = "popup/index.html"
LOCAL_STATE_FILE = Path("/tmp/.vpn_state.json")

# Comprehensive ISO-2 <-> canonical country names matching Urban VPN location names.
COUNTRY_CODE_TO_NAME: Dict[str, str] = {
    "AE": "United Arab Emirates",
    "AL": "Albania",
    "AM": "Armenia",
    "AR": "Argentina",
    "AT": "Austria",
    "AU": "Australia",
    "AZ": "Azerbaijan",
    "BA": "Bosnia and Herzegovina",
    "BD": "Bangladesh",
    "BE": "Belgium",
    "BG": "Bulgaria",
    "BH": "Bahrain",
    "BO": "Bolivia",
    "BR": "Brazil",
    "BY": "Belarus",
    "CA": "Canada",
    "CH": "Switzerland",
    "CL": "Chile",
    "CN": "China",
    "CO": "Colombia",
    "CR": "Costa Rica",
    "CY": "Cyprus",
    "CZ": "Czech Republic",
    "DE": "Germany",
    "DK": "Denmark",
    "DO": "Dominican Republic",
    "DZ": "Algeria",
    "EC": "Ecuador",
    "EE": "Estonia",
    "EG": "Egypt",
    "ES": "Spain",
    "FI": "Finland",
    "FR": "France",
    "GB": "United Kingdom",
    "GE": "Georgia",
    "GH": "Ghana",
    "GR": "Greece",
    "GT": "Guatemala",
    "HK": "Hong Kong",
    "HR": "Croatia",
    "HU": "Hungary",
    "ID": "Indonesia",
    "IE": "Ireland",
    "IL": "Israel",
    "IN": "India",
    "IQ": "Iraq",
    "IS": "Iceland",
    "IT": "Italy",
    "JO": "Jordan",
    "JP": "Japan",
    "KE": "Kenya",
    "KH": "Cambodia",
    "KR": "South Korea",
    "KW": "Kuwait",
    "KZ": "Kazakhstan",
    "LB": "Lebanon",
    "LK": "Sri Lanka",
    "LT": "Lithuania",
    "LU": "Luxembourg",
    "LV": "Latvia",
    "MA": "Morocco",
    "MD": "Moldova",
    "ME": "Montenegro",
    "MK": "North Macedonia",
    "MM": "Myanmar",
    "MT": "Malta",
    "MX": "Mexico",
    "MY": "Malaysia",
    "NG": "Nigeria",
    "NL": "Netherlands",
    "NO": "Norway",
    "NP": "Nepal",
    "NZ": "New Zealand",
    "OM": "Oman",
    "PA": "Panama",
    "PE": "Peru",
    "PH": "Philippines",
    "PK": "Pakistan",
    "PL": "Poland",
    "PR": "Puerto Rico",
    "PT": "Portugal",
    "PY": "Paraguay",
    "QA": "Qatar",
    "RO": "Romania",
    "RS": "Serbia",
    "RU": "Russia",
    "SA": "Saudi Arabia",
    "SE": "Sweden",
    "SG": "Singapore",
    "SI": "Slovenia",
    "SK": "Slovakia",
    "TH": "Thailand",
    "TN": "Tunisia",
    "TR": "Turkey",
    "TW": "Taiwan",
    "UA": "Ukraine",
    "US": "United States",
    "UY": "Uruguay",
    "UZ": "Uzbekistan",
    "VE": "Venezuela",
    "VN": "Vietnam",
    "ZA": "South Africa",
}

COUNTRY_ALIASES: Dict[str, str] = {
    "uk": "GB",
    "great britain": "GB",
    "britain": "GB",
    "england": "GB",
    "united kingdom": "GB",
    "usa": "US",
    "u.s.a": "US",
    "u.s.a.": "US",
    "u.s.": "US",
    "united states": "US",
    "united states of america": "US",
    "america": "US",
    "uae": "AE",
    "united arab emirates": "AE",
    "dubai": "AE",
    "czechia": "CZ",
    "czech republic": "CZ",
    "korea": "KR",
    "south korea": "KR",
    "republic of korea": "KR",
    "holland": "NL",
    "netherlands": "NL",
    "the netherlands": "NL",
    "turkiye": "TR",
    "türkiye": "TR",
    "turkey": "TR",
    "viet nam": "VN",
    "vietnam": "VN",
    "russian federation": "RU",
    "russia": "RU",
    "hong kong sar": "HK",
    "taiwan, province of china": "TW",
    "bharat": "IN",
    "india": "IN",
}

COUNTRY_SEARCH_ALTERNATIVES: Dict[str, List[str]] = {
    "US": ["United States", "USA"],
    "GB": ["United Kingdom", "UK"],
    "AE": ["United Arab Emirates", "UAE"],
    "CZ": ["Czech Republic", "Czechia"],
    "KR": ["South Korea", "Korea"],
    "NL": ["Netherlands", "Holland"],
    "TR": ["Turkey", "Turkiye"],
    "VN": ["Vietnam", "Viet Nam"],
    "MK": ["North Macedonia", "Macedonia"],
    "BA": ["Bosnia and Herzegovina", "Bosnia"],
}

_NAME_TO_CODE: Dict[str, str] = {v.lower(): k for k, v in COUNTRY_CODE_TO_NAME.items()}
_NAME_TO_CODE.update(COUNTRY_ALIASES)


def normalize_country(raw_name: str = "", raw_code: str = "") -> Tuple[str, str]:
    """Return (canonical_name, iso2_code) for any country name, alias, or ISO-2 code."""
    code = (raw_code or "").strip().upper()
    name = (raw_name or "").strip()

    if code in COUNTRY_CODE_TO_NAME:
        canonical = name if (name and len(name) > 2 and name.upper() != code) else COUNTRY_CODE_TO_NAME[code]
        return canonical, code
    if code == "UK":
        return "United Kingdom", "GB"

    low = name.lower()
    if low in _NAME_TO_CODE:
        resolved_code = _NAME_TO_CODE[low]
        return COUNTRY_CODE_TO_NAME.get(resolved_code, name), resolved_code

    upper = name.upper()
    if len(upper) == 2 and upper in COUNTRY_CODE_TO_NAME:
        return COUNTRY_CODE_TO_NAME[upper], upper
    if upper == "UK":
        return "United Kingdom", "GB"
    if upper == "USA":
        return "United States", "US"

    # Substring match against known country names (e.g. "India - Mumbai" -> ("India", "IN"))
    for known_lower, known_code in _NAME_TO_CODE.items():
        if len(known_lower) >= 4 and (low.startswith(known_lower) or known_lower in low):
            return COUNTRY_CODE_TO_NAME.get(known_code, name), known_code

    return name, code


def search_candidates_for_country(name: str, code: str = "") -> List[str]:
    """Build ordered search queries for Urban VPN's prefix-based country search input."""
    c_name, c_code = normalize_country(name, code)
    out: List[str] = []

    def add(v: str) -> None:
        v = (v or "").strip()
        if v and v.lower() not in {x.lower() for x in out}:
            out.append(v)

    add(name)
    add(c_name)
    if c_code and c_code in COUNTRY_CODE_TO_NAME:
        add(COUNTRY_CODE_TO_NAME[c_code])
    if c_code and c_code in COUNTRY_SEARCH_ALTERNATIVES:
        for alt in COUNTRY_SEARCH_ALTERNATIVES[c_code]:
            add(alt)
    return out


def _countries_match(name_a: str, code_a: str, name_b: str, code_b: str) -> bool:
    na, ca = normalize_country(name_a, code_a)
    nb, cb = normalize_country(name_b, code_b)
    if ca and cb:
        return ca.upper() == cb.upper()
    if na and nb:
        la, lb = na.lower().strip(), nb.lower().strip()
        return la == lb or la in lb or lb in la
    return False


class _SyncCDP:
    """Lightweight synchronous CDP WebSocket client (supports both page & browser-attached sessions)."""

    def __init__(self, ws_url: str, timeout: float = 12.0) -> None:
        self._ws = ws_connect(ws_url, open_timeout=timeout, close_timeout=3.0, max_size=8 * 1024 * 1024)
        self._seq = 0

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass

    def call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = 12.0,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._seq += 1
        req_id = self._seq
        payload: Dict[str, Any] = {"id": req_id, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        self._ws.send(json.dumps(payload))
        deadline = time.monotonic() + max(1.0, timeout)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"CDP {method} timed out after {timeout}s")
            raw = self._ws.recv(timeout=rem)
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    err = msg["error"]
                    raise RuntimeError(f"CDP {method} error: {err.get('message') or err}")
                return msg.get("result") or {}

    def eval_js(
        self,
        expression: str,
        *,
        timeout: float = 15.0,
        await_promise: bool = True,
        user_gesture: bool = False,
        session_id: Optional[str] = None,
    ) -> Any:
        params: Dict[str, Any] = {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
        }
        if user_gesture:
            params["userGesture"] = True
        res = self.call("Runtime.evaluate", params, timeout=timeout, session_id=session_id)
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            desc = ((details.get("exception") or {}).get("description")) or details.get("text") or "JS error"
            raise RuntimeError(f"JS exception: {desc}")
        return (res.get("result") or {}).get("value")


class _VPNStateStore:
    """Persists sticky VPN country state in Heroku Postgres (with Upstash/HTTP/local fallbacks)."""

    def __init__(self) -> None:
        raw_db = os.getenv("DATABASE_URL", "").strip() or os.getenv("POSTGRES_URL", "").strip()
        self.database_url = normalize_postgres_url(raw_db)
        self.session_key = (
            os.getenv("SESSION_KEY", "").strip()
            or os.getenv("UPSTASH_REDIS_KEY", "").strip()
            or "metaai:session:v1"
        )
        self.state_key = f"{self.session_key}:vpn_state"
        self.upstash_url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
        self.upstash_token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
        secret = os.getenv("SESSION_SECRET", "").strip() or os.getenv("API_KEY", "").strip()
        self._fernet: Optional[Fernet] = None
        if secret:
            key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
            self._fernet = Fernet(key)

    @property
    def backend(self) -> str:
        if self.database_url and self._fernet is not None:
            return "postgres"
        if self.upstash_url and self.upstash_token and self._fernet is not None:
            return "upstash"
        return "local"

    def _pg_connect(self):
        import psycopg
        return psycopg.connect(self.database_url, connect_timeout=6)

    @staticmethod
    def _pg_ensure_table(conn) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metaai_sessions (
                session_key TEXT PRIMARY KEY,
                blob TEXT NOT NULL,
                cookie_count INTEGER NOT NULL DEFAULT 0,
                updated_at DOUBLE PRECISION NOT NULL
            )
            """
        )

    def _encode(self, state: Dict[str, Any]) -> str:
        raw = json.dumps(state, separators=(",", ":")).encode("utf-8")
        if self._fernet is not None:
            return self._fernet.encrypt(raw).decode("ascii")
        return raw.decode("utf-8")

    def _decode(self, blob: str) -> Optional[Dict[str, Any]]:
        text = (blob or "").strip()
        if not text:
            return None
        if text.startswith("{"):
            data = json.loads(text)
            return data if isinstance(data, dict) else None
        if self._fernet is None:
            return None
        try:
            raw = self._fernet.decrypt(text.encode("ascii"))
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else None
        except (InvalidToken, ValueError):
            return None

    def load(self) -> Optional[Dict[str, Any]]:
        if self.backend == "postgres":
            try:
                with self._pg_connect() as conn:
                    self._pg_ensure_table(conn)
                    row = conn.execute(
                        "SELECT blob FROM metaai_sessions WHERE session_key = %s",
                        (self.state_key,),
                    ).fetchone()
                if row and isinstance(row[0], str):
                    parsed = self._decode(row[0])
                    if parsed:
                        self._write_local(parsed)
                        return parsed
            except Exception as exc:
                print(f"[vpn] Failed to load sticky VPN state from postgres: {exc}", file=sys.stderr, flush=True)
        elif self.backend == "upstash":
            try:
                resp = httpx.post(
                    self.upstash_url,
                    headers={"Authorization": f"Bearer {self.upstash_token}"},
                    json=["GET", self.state_key],
                    timeout=6.0,
                )
                resp.raise_for_status()
                val = resp.json().get("result")
                if isinstance(val, str):
                    parsed = self._decode(val)
                    if parsed:
                        self._write_local(parsed)
                        return parsed
            except Exception as exc:
                print(f"[vpn] Failed to load sticky VPN state from upstash: {exc}", file=sys.stderr, flush=True)
        return self._read_local()

    def save(self, state: Dict[str, Any]) -> None:
        self._write_local(state)
        if self.backend == "postgres":
            blob = self._encode(state)
            with self._pg_connect() as conn:
                self._pg_ensure_table(conn)
                conn.execute(
                    """
                    INSERT INTO metaai_sessions (session_key, blob, cookie_count, updated_at)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (session_key) DO UPDATE SET
                        blob = EXCLUDED.blob,
                        cookie_count = EXCLUDED.cookie_count,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (self.state_key, blob, 1 if state.get("sticky_enabled") else 0, time.time()),
                )
        elif self.backend == "upstash":
            blob = self._encode(state)
            resp = httpx.post(
                self.upstash_url,
                headers={"Authorization": f"Bearer {self.upstash_token}"},
                json=["SET", self.state_key, blob],
                timeout=6.0,
            )
            resp.raise_for_status()

    @staticmethod
    def _write_local(state: Dict[str, Any]) -> None:
        try:
            tmp = LOCAL_STATE_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, LOCAL_STATE_FILE)
        except Exception:
            pass

    @staticmethod
    def _read_local() -> Optional[Dict[str, Any]]:
        try:
            if LOCAL_STATE_FILE.is_file():
                data = json.loads(LOCAL_STATE_FILE.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else None
        except Exception:
            pass
        return None


_SW_INSPECT_JS = r"""
(async () => {
    const out = {
        proxy_active: false,
        proxy_mode: "unknown",
        proxy_control: "",
        proxy_signature: "",
        urban_connection: "",
        urban_location_name: "",
        urban_location_code: "",
        urban_ip: "",
        urban_ip_country: "",
        exit_ip: "",
        exit_country_code: "",
        exit_country_name: "",
        raw_storage_keys: [],
    };

    try {
        if (chrome && chrome.proxy && chrome.proxy.settings) {
            const p = await new Promise((resolve) => chrome.proxy.settings.get({}, resolve));
            out.proxy_control = String((p && p.levelOfControl) || "");
            const val = (p && p.value) || {};
            out.proxy_mode = String(val.mode || "");
            try { out.proxy_signature = JSON.stringify(val); } catch (e) {}
            out.proxy_active = (
                (out.proxy_mode === "fixed_servers" || out.proxy_mode === "pac_script") &&
                (out.proxy_control === "controlled_by_this_extension" || out.proxy_control === "controlled_by_other_extensions")
            );
        }
    } catch (e) {}

    const tryParse = (v) => {
        if (typeof v === "string") {
            const s = v.trim();
            if (s.startsWith("{") || s.startsWith("[")) {
                try { return JSON.parse(s); } catch (e) { return v; }
            }
        }
        return v;
    };

    const unwrapStr = (v) => {
        if (typeof v === "string") return v.trim();
        if (v && typeof v === "object") {
            for (const k of ["value", "_value", "name", "_name", "title", "code", "_code", "iso2"]) {
                if (typeof v[k] === "string" && v[k].trim()) return v[k].trim();
            }
        }
        return "";
    };

    const extractLoc = (obj, depth = 0) => {
        if (!obj || typeof obj !== "object" || depth > 4) return;
        const conn = unwrapStr(obj.connection || obj.state || obj.status);
        if (conn && /^(CONNECTED|CONNECTING|DISCONNECTED|DISCONNECTING|INITIAL)$/i.test(conn) && !out.urban_connection) {
            out.urban_connection = conn.toUpperCase();
        }
        const loc = obj.location || obj.currentLocation || obj.selectedLocation || obj;
        if (loc && typeof loc === "object") {
            const name = unwrapStr(loc.name || loc._name || loc.title || loc.countryName || loc.country);
            const code = unwrapStr(loc.code || loc._code || loc.countryCode || loc.isoCode || loc.iso || loc.iso2);
            if (name && name.toUpperCase() !== "ROOT" && name.toUpperCase() !== "AUTO SERVER" && !out.urban_location_name) {
                out.urban_location_name = name;
            }
            if (code && code.length <= 4 && code.toUpperCase() !== "ROOT" && code.toUpperCase() !== "AUTO" && !out.urban_location_code) {
                out.urban_location_code = code.toUpperCase();
            }
        }
        for (const sub of Object.values(obj)) {
            if (sub && typeof sub === "object" && !Array.isArray(sub)) {
                extractLoc(sub, depth + 1);
            }
        }
    };

    try {
        if (chrome && chrome.storage && chrome.storage.local) {
            const all = await chrome.storage.local.get(null);
            out.raw_storage_keys = Object.keys(all || {}).slice(0, 60);
            // Check LOCATION_PROCESSOR_STATE FIRST (authoritative live connection + selected location)
            for (const key of [
                "LOCATION_PROCESSOR_STATE",
                "CURRENT_PROXY_LOCATION",
                "LOCATION_STORAGE_ACTIVE",
                "LOCATION_STORAGE_CURRENT",
                "location_storage_current",
            ]) {
                if (all && all[key] !== undefined) {
                    const parsed = tryParse(all[key]);
                    if (parsed && typeof parsed === "object") {
                        extractLoc(parsed);
                    }
                }
            }
        }
    } catch (e) {}

    try {
        if (chrome && chrome.storage && chrome.storage.session) {
            const sess = await chrome.storage.session.get(["PROXY_IP_INFO"]);
            const info = tryParse(sess && sess.PROXY_IP_INFO);
            if (info && typeof info === "object") {
                out.urban_ip = String(info.ip || info.query || info.address || "");
                out.urban_ip_country = String(info.country_code || info.countryCode || info.country || "");
            }
        }
    } catch (e) {}

    if (__CHECK_IP__) {
        const endpoints = [
            "https://api.country.is/",
            "https://get.geojs.io/v1/ip/country.json",
            "https://ipwho.is/",
        ];
        for (const ep of endpoints) {
            try {
                const ctrl = new AbortController();
                const timer = setTimeout(() => ctrl.abort(), 5000);
                const r = await fetch(ep, { signal: ctrl.signal, cache: "no-store" });
                clearTimeout(timer);
                if (!r.ok) continue;
                const j = await r.json();
                if (j && j.ip && (j.country_code || j.country)) {
                    out.exit_ip = String(j.ip);
                    const cc = String(j.country_code || (String(j.country || "").length === 2 ? j.country : "")).toUpperCase();
                    out.exit_country_code = cc;
                    if (j.country && String(j.country).length > 2) {
                        out.exit_country_name = String(j.country);
                    } else if (j.name && String(j.name).length > 2) {
                        out.exit_country_name = String(j.name);
                    }
                    break;
                }
            } catch (e) {}
        }
    }
    return out;
})()
"""

_POPUP_INSPECT_JS = r"""
(async () => {
    const isVis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
    };
    const playBtn = document.querySelector('button.play-button, .play-button');
    const locNameEl = document.querySelector('.location-view__name');
    const locView = document.querySelector('.location-view, .location-view__content');
    const searchInput = document.querySelector('input.location-selector-input__native, input[placeholder*="Search" i]');
    const connCircle = document.querySelector('.connection-state__status-circle--connected');
    const consentBtns = Array.from(document.querySelectorAll('.consent-layout__action, button, [role="button"]'))
        .filter(isVis)
        .map(el => (el.innerText || el.textContent || el.getAttribute('title') || '').trim())
        .filter(Boolean)
        .slice(0, 20);

    let proxy_active = false;
    let proxy_mode = "";
    let urban_connection = "";
    let storage_loc_name = "";
    let storage_loc_code = "";
    try {
        if (typeof chrome !== 'undefined' && chrome.proxy && chrome.proxy.settings) {
            const p = await new Promise((resolve) => chrome.proxy.settings.get({}, resolve));
            const ctrl = String((p && p.levelOfControl) || "");
            proxy_mode = String((p && p.value && p.value.mode) || "");
            proxy_active = (
                (proxy_mode === "fixed_servers" || proxy_mode === "pac_script") &&
                (ctrl === "controlled_by_this_extension" || ctrl === "controlled_by_other_extensions")
            );
        }
    } catch (e) {}
    try {
        if (typeof chrome !== 'undefined' && chrome.storage && chrome.storage.local) {
            const st = await chrome.storage.local.get(["LOCATION_PROCESSOR_STATE"]);
            let raw = st && st.LOCATION_PROCESSOR_STATE;
            if (typeof raw === "string" && raw.trim().startsWith("{")) {
                raw = JSON.parse(raw);
            }
            if (raw && typeof raw === "object") {
                if (typeof raw.connection === "string") urban_connection = raw.connection.toUpperCase();
                const loc = raw.location;
                if (loc && typeof loc === "object") {
                    const n = loc.name || loc._name || loc.title;
                    const c = loc.code || loc._code;
                    if (typeof n === "string") storage_loc_name = n.trim();
                    else if (n && typeof n.name === "string") storage_loc_name = n.name.trim();
                    if (typeof c === "string") storage_loc_code = c.trim().toUpperCase();
                    else if (c && typeof c.code === "string") storage_loc_code = c.code.trim().toUpperCase();
                }
            }
        }
    } catch (e) {}

    let play_rect = null;
    if (playBtn && isVis(playBtn)) {
        const r = playBtn.getBoundingClientRect();
        play_rect = { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
    }

    const hasChromeProxy = Boolean(typeof chrome !== 'undefined' && chrome.proxy && chrome.proxy.settings);
    const is_playing = Boolean(
        (playBtn && playBtn.classList.contains('play-button--playing')) ||
        (connCircle && isVis(connCircle))
    );
    return {
        ready: Boolean(playBtn || locView || consentBtns.length > 0),
        has_play_button: Boolean(playBtn && isVis(playBtn)),
        play_rect,
        is_playing,
        is_loading: Boolean(playBtn && playBtn.classList.contains('play-button--loading')),
        proxy_active,
        proxy_mode,
        urban_connection,
        // Never trust stale LOCATION_PROCESSOR_STATE === "CONNECTED" on disk right after Chrome restart:
        // when chrome.proxy API is present, ONLY actual active proxy_active counts as connected!
        connected_any: hasChromeProxy ? Boolean(proxy_active) : Boolean(is_playing),
        has_location_view: Boolean(locView && isVis(locView)),
        has_search_input: Boolean(searchInput && isVis(searchInput)),
        location_name: (locNameEl ? (locNameEl.innerText || locNameEl.textContent || '').trim() : '') || storage_loc_name,
        storage_loc_code,
        buttons: consentBtns,
        body_preview: ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').trim().slice(0, 260),
    };
})()
"""

_POPUP_DISMISS_CONSENT_JS = r"""
(() => {
    const isVis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
    };
    // Already on main VPN screen
    const playBtn = document.querySelector('button.play-button, .play-button');
    if (playBtn && isVis(playBtn)) return { action: "main_ready" };

    // 1. Explicit Urban VPN consent accept or retry button (strictly avoid Decline / Reject)
    const consentActions = Array.from(document.querySelectorAll('.consent-layout__action, button, [role="button"]')).filter(isVis);
    for (const el of consentActions) {
        const txt = (el.innerText || el.textContent || el.getAttribute('title') || '').trim().toLowerCase();
        if (!txt) continue;
        if (txt.includes('decline') || txt.includes('reject') || txt.includes('disable')) continue;
        if (/^(accept|agree|agree\s*&\s*continue|continue|i agree|retry|ok|got it|start|next)$/.test(txt)) {
            el.click();
            return { action: "clicked", label: txt };
        }
    }
    // 2. Interstitial / rate-us / reminder dismissal buttons
    for (const el of consentActions) {
        const txt = (el.innerText || el.textContent || el.getAttribute('title') || '').trim().toLowerCase();
        if (!txt) continue;
        if (/^(no thanks|not now|later|skip|close|dismiss|maybe later)$/.test(txt)) {
            el.click();
            return { action: "dismissed", label: txt };
        }
    }
    // 3. Fallback close icon button on overlay dialogs
    const closeBtn = document.querySelector('[class*="close" i] button, button[class*="close" i], [aria-label*="close" i]');
    if (closeBtn && isVis(closeBtn)) {
        closeBtn.click();
        return { action: "clicked_close" };
    }
    return { action: "none" };
})()
"""

_POPUP_OPEN_SELECTOR_JS = r"""
(() => {
    const isVis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
    };
    const existing = document.querySelector('input.location-selector-input__native, input[placeholder*="Search" i]');
    if (existing && isVis(existing)) return { opened: true, already: true };
    const triggers = [
        '.location-view__content',
        '.location-view',
        '.location-view__content-dropdown',
        '[class*="location-view"]',
    ];
    for (const sel of triggers) {
        const el = document.querySelector(sel);
        if (el && isVis(el)) {
            el.click();
            return { opened: true, selector: sel };
        }
    }
    return { opened: false };
})()
"""

_POPUP_SEARCH_AND_SELECT_JS = r"""
(query, candidates) => {
    const isVis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
    };
    const input = document.querySelector('input.location-selector-input__native, input[placeholder*="Search" i], input[type="text"]');
    if (input && isVis(input)) {
        input.focus();
        const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
        if (proto && proto.set) {
            proto.set.call(input, query);
        } else {
            input.value = query;
        }
        input.dispatchEvent(new Event('input', { bubbles: true }));
        input.dispatchEvent(new Event('change', { bubbles: true }));
        return { typed: true, value: input.value };
    }
    return { typed: false };
}
"""

_POPUP_PICK_OPTION_JS = r"""
(candidates) => {
    const isVis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
    };
    const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const wants = (candidates || []).map(norm).filter(Boolean);
    const options = Array.from(document.querySelectorAll('.selector-option, [class*="selector-option"], [role="option"]'))
        .filter(el => isVis(el) && !el.classList.contains('selector-option--not-available'));

    const rows = options.map(el => {
        const nameEl = el.querySelector('.selector-option__name') || el;
        const label = (nameEl.innerText || nameEl.textContent || '').replace(/\s+/g, ' ').trim();
        return { el, label, low: norm(label) };
    }).filter(r => r.label);

    // 1. Exact match
    for (const w of wants) {
        const hit = rows.find(r => r.low === w);
        if (hit) {
            hit.el.scrollIntoView({ block: 'center' });
            hit.el.click();
            return { picked: true, match: 'exact', label: hit.label, total_options: rows.length };
        }
    }
    // 2. Prefix match
    for (const w of wants) {
        const hit = rows.find(r => r.low.startsWith(w));
        if (hit) {
            hit.el.scrollIntoView({ block: 'center' });
            hit.el.click();
            return { picked: true, match: 'prefix', label: hit.label, total_options: rows.length };
        }
    }
    // 3. Contains match
    for (const w of wants) {
        const hit = rows.find(r => r.low.includes(w));
        if (hit) {
            hit.el.scrollIntoView({ block: 'center' });
            hit.el.click();
            return { picked: true, match: 'contains', label: hit.label, total_options: rows.length };
        }
    }
    return { picked: false, total_options: rows.length, sample: rows.slice(0, 8).map(r => r.label) };
}
"""

_POPUP_DIRECT_CONNECT_JS = r"""
(async (targetName, targetCode) => {
    if (typeof chrome === 'undefined' || !chrome.runtime || !chrome.runtime.connect) {
        return { ok: false, active: false, error: 'no_chrome_runtime' };
    }

    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

    // Mirror Urban VPN's own LuigiPort.establish(): retry chrome.runtime.connect
    // until the service worker responds with Port.Greeting (handles slow SW wake-up on Heroku).
    const establishPort = async (maxAttempts = 22) => {
        for (let i = 0; i < maxAttempts; i++) {
            const portName = 'autoconnect-' + Date.now() + '-' + i;
            let port;
            try {
                port = chrome.runtime.connect({ name: portName });
            } catch (e) {
                await sleep(150);
                continue;
            }
            const greeted = await new Promise((resolve) => {
                let settled = false;
                const done = (v) => {
                    if (settled) return;
                    settled = true;
                    clearTimeout(t);
                    try { port.onMessage.removeListener(onMsg); } catch (e) {}
                    try { port.onDisconnect.removeListener(onDisc); } catch (e) {}
                    resolve(v);
                };
                const onMsg = (msg) => {
                    if (msg && msg.message && msg.message.type && String(msg.message.type).toLowerCase().includes('greet')) {
                        done(true);
                    }
                };
                const onDisc = () => done(false);
                port.onMessage.addListener(onMsg);
                port.onDisconnect.addListener(onDisc);
                const t = setTimeout(() => done(false), 160);
            });
            if (greeted) return { port, portName };
            try { port.disconnect(); } catch (e) {}
            await sleep(80);
        }
        return null;
    };

    const established = await establishPort(22);
    if (!established) {
        return { ok: false, active: false, error: 'sw_port_no_greeting' };
    }

    const { port, portName } = established;
    const waiters = new Map();
    let portAlive = true;

    port.onMessage.addListener((msg) => {
        if (msg && msg.id && waiters.has(msg.id) && msg.message && msg.message.type === 'PortResponse') {
            const w = waiters.get(msg.id);
            waiters.delete(msg.id);
            w({ ok: true, payload: msg.message.payload });
        }
    });
    port.onDisconnect.addListener(() => {
        portAlive = false;
        for (const [, w] of waiters.entries()) {
            w({ ok: false, error: 'port_disconnected' });
        }
        waiters.clear();
    });

    const sendPortMsg = (message, timeoutMs = 22000) => new Promise((resolve) => {
        if (!portAlive) {
            resolve({ ok: false, error: 'port_closed' });
            return;
        }
        const reqId = 'req-' + Date.now() + '-' + Math.random().toString(36).slice(2, 7);
        let done = false;
        const finish = (val) => {
            if (done) return;
            done = true;
            clearTimeout(timer);
            waiters.delete(reqId);
            resolve(val);
        };
        const timer = setTimeout(() => finish({ ok: false, error: 'port_timeout' }), timeoutMs);
        waiters.set(reqId, finish);
        try {
            port.postMessage({ id: reqId, port: portName, sender: 'Port', message });
        } catch (e) {
            finish({ ok: false, error: String(e) });
        }
    });

    const getProxyActive = async () => {
        try {
            if (typeof chrome !== 'undefined' && chrome.proxy && chrome.proxy.settings) {
                const p = await new Promise((r) => chrome.proxy.settings.get({}, r));
                const mode = String((p && p.value && p.value.mode) || '');
                const ctrl = String((p && p.levelOfControl) || '');
                return (
                    (mode === 'fixed_servers' || mode === 'pac_script') &&
                    (ctrl === 'controlled_by_this_extension' || ctrl === 'controlled_by_other_extensions')
                );
            }
        } catch (e) {}
        return false;
    };

    try {
        const st0 = await sendPortMsg({ type: 'LocationProcessor.GetState' }, 5000);
        const curConn = String((st0 && st0.payload && st0.payload.connection) || '').toUpperCase();
        if (curConn === 'CONNECTING' || curConn === 'DISCONNECTING') {
            await sendPortMsg({ type: 'LocationProcessor.Abort' }, 4000);
            await sleep(600);
        }

        // Call App.InitPopup to (1) check consent policy & (2) obtain exact {code, provider, type}
        // Urban VPN finalizeRequired() returns { process, status, fields: { locations: { value: [...] }, hasPolicyAnswer: { value: bool } } }.
        const wantCode = String(targetCode || '').trim().toUpperCase();
        const wantName = String(targetName || '').trim().toLowerCase();
        let matchedLoc = null;
        let locsCount = 0;
        let policyAgreed = false;

        try {
            const initResp = await sendPortMsg({ type: 'App.InitPopup' }, 10000);
            const p = (initResp && initResp.payload) || {};
            const fields = (p && p.fields) || {};
            if (fields.hasPolicyAnswer && fields.hasPolicyAnswer.value === false) {
                await sendPortMsg({ type: 'Policy.SetAgree' }, 3000);
                policyAgreed = true;
                await sleep(300);
            }
            const rawLocs =
                (fields.locations && Array.isArray(fields.locations.value) && fields.locations.value) ||
                (Array.isArray(p.locations) && p.locations) ||
                (Array.isArray(fields.locations) && fields.locations) ||
                [];
            locsCount = rawLocs.length;
            for (const loc of rawLocs) {
                if (!loc || typeof loc !== 'object') continue;
                const lc = String(loc.code || '').trim();
                const ln = String(loc.name || '').trim().toLowerCase();
                if (
                    (wantCode && lc.toUpperCase() === wantCode) ||
                    (wantName && (ln === wantName || ln.startsWith(wantName)))
                ) {
                    matchedLoc = {
                        code: lc || wantCode,
                        provider: loc.provider || 'GENERIC',
                        type: loc.type || 'ACCESSIBLE',
                    };
                    break;
                }
            }
        } catch (e) {}

        const candidates = [];
        if (matchedLoc) {
            candidates.push({
                code: matchedLoc.code,
                provider: matchedLoc.provider || 'GENERIC',
                type: 'ACCESSIBLE',
            });
            if (matchedLoc.type && matchedLoc.type !== 'ACCESSIBLE') {
                candidates.push(matchedLoc);
            }
        } else if (wantCode) {
            candidates.push({ code: wantCode, provider: 'GENERIC', type: 'ACCESSIBLE' });
        }

        if (candidates.length === 0) {
            return {
                ok: false,
                active: false,
                error: 'no_country_code',
                st0_conn: curConn,
                locs_count: locsCount,
            };
        }

        const attempts = [];
        for (const locObj of candidates) {
            const resp = await sendPortMsg({
                type: 'LocationProcessor.Connect',
                payload: {
                    location: locObj,
                    excludedProviders: ['NETWORK_CONNECTION_PROVIDER', 'INTERNET_CONNECTION_PROVIDER'],
                },
            }, 22000);
            const active = await getProxyActive();
            attempts.push({ loc: locObj, ok: resp.ok, payload: resp.payload, error: resp.error || '', active });
            if (active || (resp && resp.ok && resp.payload === true)) {
                return {
                    ok: true,
                    active,
                    loc: locObj,
                    st0_conn: curConn,
                    locs_count: locsCount,
                    matched: matchedLoc ? matchedLoc.code : '',
                    policy_agreed: policyAgreed,
                    resp_payload: resp.payload,
                    attempts,
                };
            }
            await sleep(600);
        }

        const lastAtt = attempts[attempts.length - 1] || {};
        return {
            ok: false,
            active: await getProxyActive(),
            error: lastAtt.error || (lastAtt.payload === false ? 'connect_returned_false' : 'proxy_not_active'),
            st0_conn: curConn,
            locs_count: locsCount,
            matched: matchedLoc ? matchedLoc.code : '',
            policy_agreed: policyAgreed,
            attempts,
        };
    } finally {
        try { port.disconnect(); } catch (e) {}
    }
})
"""

_POPUP_CLICK_PLAY_JS = r"""
(() => {
    const isVis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
    };
    const btn = document.querySelector('button.play-button, .play-button');
    if (!btn || !isVis(btn)) return { clicked: false, reason: 'play_button_not_found' };
    if (btn.classList.contains('play-button--playing')) return { clicked: false, already_playing: true };
    if (btn.classList.contains('play-button--loading')) return { clicked: false, already_loading: true };
    const r = btn.getBoundingClientRect();
    btn.click();
    return { clicked: true, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
})()
"""


class UrbanVPNManager:
    """Dynamic any-country sticky manager for Urban VPN Chrome extension."""

    def __init__(
        self,
        cdp_url: str = "http://127.0.0.1:9222",
        profile_dir: Path = Path("/tmp/chrome-profile"),
        extension_id: str = URBAN_VPN_EXT_ID,
    ) -> None:
        self.cdp_url = cdp_url.rstrip("/")
        self.profile_dir = Path(profile_dir)
        self.extension_id = (os.getenv("VPN_EXTENSION_ID", "").strip() or extension_id)
        self.auto_reconnect = os.getenv("VPN_AUTO_RECONNECT", "1").strip().lower() not in ("0", "false", "no", "off")
        self.env_country = os.getenv("VPN_COUNTRY", "").strip()
        self._store = _VPNStateStore()
        self._lock = threading.Lock()

        self._host_ip: str = ""
        self._host_country_code: str = ""
        self._host_country_name: str = ""
        self._host_probed: bool = False

        self._state: Dict[str, Any] = self._load_initial_state()
        self._live: Dict[str, Any] = {
            "extension_installed": False,
            "connected": False,
            "proxy_active": False,
            "current_country": "",
            "current_country_code": "",
            "current_ip": "",
            "checked_at": 0.0,
        }
        self._last_proxy_sig: str = ""
        self._last_ip_check_at: float = 0.0
        self._disconnected_streak: int = 0
        self._last_reconnect_at: float = 0.0
        self._last_reconnect_result: Dict[str, Any] = {}
        self._consecutive_failures: int = 0

    def _default_state(self) -> Dict[str, Any]:
        return {
            "sticky_enabled": False,
            "target_country": "",
            "target_country_code": "",
            "extension_id": self.extension_id,
            "last_vpn_ip": "",
            "last_country": "",
            "last_country_code": "",
            "source": "none",
            "updated_at": 0.0,
        }

    def _load_initial_state(self) -> Dict[str, Any]:
        state = self._default_state()
        saved = self._store.load()
        if isinstance(saved, dict):
            state.update(saved)
        if self.env_country:
            cname, ccode = normalize_country(self.env_country)
            state["sticky_enabled"] = True
            state["target_country"] = cname or self.env_country
            state["target_country_code"] = ccode
            state["source"] = "env"
        return state

    def has_sticky_target(self) -> bool:
        if os.getenv("CHROME_DISABLE_EXTENSIONS", "0").strip() == "1":
            return False
        with self._lock:
            return bool(self.auto_reconnect and self._state.get("sticky_enabled") and self._state.get("target_country"))

    def _probe_host_ip(self) -> None:
        if self._host_probed:
            return
        self._host_probed = True
        for ep in ("https://api.country.is/", "https://ipwho.is/"):
            try:
                with httpx.Client(timeout=6.0, trust_env=False) as hc:
                    r = hc.get(ep)
                if r.status_code != 200:
                    continue
                j = r.json()
                ip = str(j.get("ip") or "").strip()
                cc = str(j.get("country_code") or (j.get("country") if len(str(j.get("country") or "")) == 2 else "") or "").strip().upper()
                if ip:
                    cname, ccode = normalize_country(str(j.get("country") or ""), cc)
                    self._host_ip = ip
                    self._host_country_code = ccode
                    self._host_country_name = cname
                    return
            except Exception:
                continue

    def _browser_ws_url(self) -> str:
        try:
            r = httpx.get(f"{self.cdp_url}/json/version", timeout=3.0)
            if r.status_code == 200:
                return str(r.json().get("webSocketDebuggerUrl") or "")
        except Exception:
            pass
        return ""

    def _find_extension_meta(self) -> Optional[Dict[str, Any]]:
        exts = list_installed_extensions(self.profile_dir)
        for e in exts:
            if e["id"] == self.extension_id:
                return e
        return None

    def _get_popup_url(self) -> str:
        meta = self._find_extension_meta()
        popup = (meta or {}).get("default_popup") or URBAN_VPN_DEFAULT_POPUP
        return f"chrome-extension://{self.extension_id}/{popup.lstrip('/')}"

    def _read_preferences_proxy_mode(self) -> Tuple[bool, str]:
        """Lightweight disk read of Chrome Default/Preferences proxy block (checks both top-level and extension prefs)."""
        pref_path = self.profile_dir / "Default" / "Preferences"
        if not pref_path.is_file():
            return False, ""
        try:
            data = json.loads(pref_path.read_text(encoding="utf-8", errors="ignore"))
            candidates: List[Dict[str, Any]] = []
            top_proxy = data.get("proxy")
            if isinstance(top_proxy, dict):
                candidates.append(top_proxy)
            ext_settings = (data.get("extensions") or {}).get("settings") or {}
            if isinstance(ext_settings, dict):
                ext_entry = ext_settings.get(self.extension_id)
                if isinstance(ext_entry, dict):
                    ep = (ext_entry.get("preferences") or {}).get("proxy")
                    if isinstance(ep, dict):
                        candidates.insert(0, ep)
            for proxy in candidates:
                mode = str(proxy.get("mode") or "")
                if mode in ("fixed_servers", "pac_script"):
                    sig = json.dumps(proxy, sort_keys=True, separators=(",", ":"))
                    return True, sig
            if candidates:
                sig = json.dumps(candidates[0], sort_keys=True, separators=(",", ":"))
                return False, sig
        except Exception:
            pass
        return False, ""

    def inspect_live_state(self, check_ip: bool = False) -> Dict[str, Any]:
        """Inspect Urban VPN connection & exit IP silently via extension service worker."""
        self._probe_host_ip()
        ext_meta = self._find_extension_meta()
        result: Dict[str, Any] = {
            "extension_installed": ext_meta is not None,
            "extension_version": (ext_meta or {}).get("version", ""),
            "service_worker_awake": False,
            "connected": False,
            "proxy_active": False,
            "proxy_mode": "",
            "urban_connection": "",
            "current_country": "",
            "current_country_code": "",
            "current_ip": "",
            "checked_at": time.time(),
        }
        if ext_meta is None:
            with self._lock:
                self._live = result
            return result

        bws = self._browser_ws_url()
        if not bws:
            return result

        sw_data: Optional[Dict[str, Any]] = None
        cdp: Optional[_SyncCDP] = None
        direct_sw_cdp: Optional[_SyncCDP] = None
        try:
            cdp = _SyncCDP(bws, timeout=8.0)
            targets = (cdp.call("Target.getTargets", timeout=5.0) or {}).get("targetInfos") or []
            sw_target = None
            ext_prefix = f"chrome-extension://{self.extension_id}/"
            for t in targets:
                if t.get("type") in ("service_worker", "background_page") and str(t.get("url") or "").startswith(ext_prefix):
                    sw_target = t
                    break
            if sw_target:
                result["service_worker_awake"] = True
                att = cdp.call(
                    "Target.attachToTarget",
                    {"targetId": sw_target["targetId"], "flatten": True},
                    timeout=5.0,
                )
                sid = att.get("sessionId")
                if sid:
                    try:
                        cdp.call("Runtime.enable", {}, timeout=4.0, session_id=sid)
                    except Exception:
                        pass
                    js = _SW_INSPECT_JS.replace("__CHECK_IP__", "true" if check_ip else "false")
                    val = cdp.eval_js(js, timeout=12.0 if check_ip else 6.0, await_promise=True, session_id=sid)
                    if isinstance(val, dict):
                        sw_data = val
                    try:
                        cdp.call("Target.detachFromTarget", {"sessionId": sid}, timeout=3.0)
                    except Exception:
                        pass
            else:
                # Secondary discovery via HTTP /json/list in case service worker wasn't in browser target list
                try:
                    lr = httpx.get(f"{self.cdp_url}/json/list", timeout=3.0)
                    if lr.status_code == 200:
                        for item in lr.json():
                            if (
                                item.get("type") in ("service_worker", "background_page")
                                and str(item.get("url") or "").startswith(ext_prefix)
                                and item.get("webSocketDebuggerUrl")
                            ):
                                result["service_worker_awake"] = True
                                direct_sw_cdp = _SyncCDP(str(item["webSocketDebuggerUrl"]), timeout=6.0)
                                try:
                                    direct_sw_cdp.call("Runtime.enable", {}, timeout=4.0)
                                except Exception:
                                    pass
                                js = _SW_INSPECT_JS.replace("__CHECK_IP__", "true" if check_ip else "false")
                                val = direct_sw_cdp.eval_js(js, timeout=12.0 if check_ip else 6.0, await_promise=True)
                                if isinstance(val, dict):
                                    sw_data = val
                                break
                except Exception:
                    pass
        except Exception as exc:
            result["inspect_error"] = str(exc)
            now_err = time.monotonic()
            if now_err - getattr(self, "_last_inspect_err_log", 0.0) >= 30.0:
                self._last_inspect_err_log = now_err
                print(f"[vpn] inspect_live_state error: {exc}", file=sys.stderr, flush=True)
        finally:
            if direct_sw_cdp is not None:
                direct_sw_cdp.close()
            if cdp is not None:
                cdp.close()

        if sw_data:
            proxy_active = bool(sw_data.get("proxy_active"))
            urban_conn = str(sw_data.get("urban_connection") or "").upper()
            result["proxy_active"] = proxy_active
            result["proxy_mode"] = str(sw_data.get("proxy_mode") or "")
            result["proxy_signature"] = str(sw_data.get("proxy_signature") or "")
            result["urban_connection"] = urban_conn
            exit_ip = str(sw_data.get("exit_ip") or sw_data.get("urban_ip") or "").strip()
            exit_cc = str(sw_data.get("exit_country_code") or "").strip().upper()
            exit_cn = str(sw_data.get("exit_country_name") or "").strip()
            urb_name = str(sw_data.get("urban_location_name") or "").strip()
            urb_code = str(sw_data.get("urban_location_code") or "").strip().upper()
            urb_ip_cc = str(sw_data.get("urban_ip_country") or "").strip()

            cname, ccode = normalize_country(urb_name or exit_cn or urb_ip_cc, exit_cc or urb_code)
            if exit_cc and ccode and exit_cc != ccode:
                # Trust the live verified exit IP country if storage still held a stale country.
                cname, ccode = normalize_country(exit_cn, exit_cc)

            result["current_ip"] = exit_ip
            result["current_country"] = cname
            result["current_country_code"] = ccode
            # Strictly require live chrome.proxy active; stale LOCATION_PROCESSOR_STATE on disk
            # can still say "CONNECTED" for 1-3s after Chrome restarts even though proxy is "direct".
            result["connected"] = bool(proxy_active)
        else:
            # Service worker asleep — fall back to Chrome Preferences proxy indicator.
            pref_active, _ = self._read_preferences_proxy_mode()
            result["proxy_active"] = pref_active
            result["connected"] = pref_active

        with self._lock:
            self._live = result
        return result

    def _save_sticky_state(
        self,
        *,
        sticky_enabled: bool,
        country: str = "",
        country_code: str = "",
        vpn_ip: str = "",
        source: str = "novnc",
    ) -> Dict[str, Any]:
        cname, ccode = normalize_country(country, country_code) if (country or country_code) else ("", "")
        with self._lock:
            self._state.update({
                "sticky_enabled": bool(sticky_enabled and bool(cname)),
                "target_country": cname if sticky_enabled else "",
                "target_country_code": ccode if sticky_enabled else "",
                "extension_id": self.extension_id,
                "last_vpn_ip": vpn_ip or self._state.get("last_vpn_ip", ""),
                "last_country": cname or self._state.get("last_country", ""),
                "last_country_code": ccode or self._state.get("last_country_code", ""),
                "source": source,
                "updated_at": time.time(),
            })
            snap = dict(self._state)
        try:
            self._store.save(snap)
        except Exception as exc:
            print(f"[vpn] Failed to persist sticky VPN state: {exc}", file=sys.stderr, flush=True)
        return snap

    def set_sticky_country(self, country: str, connect_now: bool = True) -> Dict[str, Any]:
        """Explicitly pin ANY country as sticky (persists across Heroku restarts until changed)."""
        raw = (country or "").strip()
        if not raw:
            raise ValueError("Provide a country name or ISO code (e.g. 'India', 'Singapore', 'United Kingdom', 'USA').")
        cname, ccode = normalize_country(raw)
        snap = self._save_sticky_state(
            sticky_enabled=True,
            country=cname or raw,
            country_code=ccode,
            source="api",
        )
        print(f"[vpn] Pinned sticky Urban VPN country via API: {snap['target_country']} ({snap['target_country_code'] or '?'}).", file=sys.stderr, flush=True)
        res: Dict[str, Any] = {"ok": True, "state": snap}
        if connect_now:
            res["reconnect"] = self.connect_to_country(snap["target_country"], snap["target_country_code"])
        return res

    def clear_sticky(self) -> Dict[str, Any]:
        """Disable sticky VPN auto-reconnect until the user connects a country again."""
        snap = self._save_sticky_state(sticky_enabled=False, source="api_clear")
        print("[vpn] Cleared sticky Urban VPN country.", file=sys.stderr, flush=True)
        return {"ok": True, "state": snap}

    def wait_for_extension_installed(self, timeout: float = 35.0) -> bool:
        deadline = time.monotonic() + max(5.0, timeout)
        while time.monotonic() < deadline:
            if self._find_extension_meta() is not None:
                return True
            time.sleep(1.0)
        return self._find_extension_meta() is not None

    def _close_urban_onboarding_tabs(self, browser_cdp: _SyncCDP) -> None:
        """Close stray urban-vpn.com/thank-you-ext tabs opened automatically on fresh install."""
        try:
            targets = (browser_cdp.call("Target.getTargets", timeout=4.0) or {}).get("targetInfos") or []
            for t in targets:
                u = str(t.get("url") or "").lower()
                if t.get("type") == "page" and ("urban-vpn.com/thank-you" in u or "falais.com/rest/v1/redirect" in u):
                    try:
                        browser_cdp.call("Target.closeTarget", {"targetId": t["targetId"]}, timeout=3.0)
                    except Exception:
                        pass
        except Exception:
            pass

    @staticmethod
    def _cdp_mouse_click(cdp: _SyncCDP, session_id: str, x: int, y: int) -> None:
        for ev_type, clicks in (("mouseMoved", 0), ("mousePressed", 1), ("mouseReleased", 1)):
            params: Dict[str, Any] = {"type": ev_type, "x": int(x), "y": int(y)}
            if clicks:
                params["button"] = "left"
                params["clickCount"] = clicks
            cdp.call("Input.dispatchMouseEvent", params, timeout=4.0, session_id=session_id)

    def connect_to_country(
        self,
        country_name: str,
        country_code: str = "",
        *,
        timeout: float = 65.0,
        force_reconnect: bool = False,
    ) -> Dict[str, Any]:
        """Open Urban VPN popup via CDP, select ANY target country, connect, verify proxy + IP, and close popup."""
        cname, ccode = normalize_country(country_name, country_code)
        target_label = cname or country_name
        candidates = search_candidates_for_country(target_label, ccode)
        steps: List[str] = []
        started = time.monotonic()
        self._last_reconnect_at = started

        if not self.wait_for_extension_installed(timeout=min(45.0, timeout)):
            res = {
                "ok": False,
                "connected": False,
                "target_country": target_label,
                "target_country_code": ccode,
                "error": f"Urban VPN extension ({self.extension_id}) is not installed in Chrome yet.",
                "steps": steps,
            }
            self._last_reconnect_result = res
            self._consecutive_failures += 1
            return res

        # Fast check: already genuinely connected (live proxy_active + verified non-host IP).
        # Skipped on boot/restart (force_reconnect=True) so stale storage can never bypass reconnecting.
        if not force_reconnect:
            pre = self.inspect_live_state(check_ip=True)
            if (
                pre.get("proxy_active")
                and bool(pre.get("current_ip"))
                and _countries_match(pre.get("current_country", ""), pre.get("current_country_code", ""), target_label, ccode)
                and (not self._host_ip or pre.get("current_ip") != self._host_ip)
            ):
                steps.append("already_connected_to_target")
                res = {
                    "ok": True,
                    "connected": True,
                    "already_connected": True,
                    "country": pre.get("current_country") or target_label,
                    "country_code": pre.get("current_country_code") or ccode,
                    "ip": pre.get("current_ip", ""),
                    "steps": steps,
                }
                self._last_reconnect_result = res
                self._consecutive_failures = 0
                return res

        bws = self._browser_ws_url()
        if not bws:
            res = {"ok": False, "connected": False, "error": "Chrome CDP browser endpoint unavailable.", "steps": steps}
            self._last_reconnect_result = res
            self._consecutive_failures += 1
            return res

        popup_url = self._get_popup_url()
        browser_cdp: Optional[_SyncCDP] = None
        direct_popup_cdp: Optional[_SyncCDP] = None
        target_id: Optional[str] = None
        popup_sid: Optional[str] = None
        last_ui: Dict[str, Any] = {}

        try:
            browser_cdp = _SyncCDP(bws, timeout=10.0)
            self._close_urban_onboarding_tabs(browser_cdp)

            # Open Urban VPN popup tab and attach directly on the browser CDP session
            # (guarantees target_id is always tracked and closed in finally, with zero /json/list race).
            created = browser_cdp.call("Target.createTarget", {"url": popup_url}, timeout=8.0)
            target_id = str(created.get("targetId") or "")
            if not target_id:
                raise RuntimeError("CDP Target.createTarget returned empty targetId.")
            steps.append(f"opened_popup:{popup_url}")

            attach_err: Optional[Exception] = None
            for att_try in range(3):
                try:
                    att = browser_cdp.call(
                        "Target.attachToTarget",
                        {"targetId": target_id, "flatten": True},
                        timeout=8.0,
                    )
                    popup_sid = str(att.get("sessionId") or "")
                    if popup_sid:
                        attach_err = None
                        break
                except Exception as exc:
                    attach_err = exc
                    time.sleep(0.4)

            if popup_sid:
                try:
                    browser_cdp.call("Runtime.enable", {}, timeout=4.0, session_id=popup_sid)
                    browser_cdp.call("Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=4.0, session_id=popup_sid)
                except Exception:
                    pass
            else:
                # Defensive fallback: try direct page WebSocket from /json/list if browser-level attach failed.
                page_ws = ""
                try:
                    lr = httpx.get(f"{self.cdp_url}/json/list", timeout=4.0)
                    if lr.status_code == 200:
                        for item in lr.json():
                            if str(item.get("id") or "") == target_id and item.get("webSocketDebuggerUrl"):
                                page_ws = str(item["webSocketDebuggerUrl"])
                                break
                except Exception:
                    pass
                if page_ws:
                    direct_popup_cdp = _SyncCDP(page_ws, timeout=10.0)
                    try:
                        direct_popup_cdp.call("Runtime.enable", {}, timeout=4.0)
                        direct_popup_cdp.call("Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=4.0)
                    except Exception:
                        pass
                    steps.append("attached_via_page_ws")
                else:
                    raise attach_err or RuntimeError("CDP Target.attachToTarget returned empty sessionId.")

            def eval_popup(expr: str, *, await_promise: bool = False, user_gesture: bool = False, timeout_s: float = 10.0) -> Any:
                if direct_popup_cdp is not None:
                    return direct_popup_cdp.eval_js(
                        expr,
                        timeout=timeout_s,
                        await_promise=await_promise,
                        user_gesture=user_gesture,
                    )
                return browser_cdp.eval_js(
                    expr,
                    timeout=timeout_s,
                    await_promise=await_promise,
                    user_gesture=user_gesture,
                    session_id=popup_sid,
                )

            # Give the newly created chrome-extension:// tab a moment to commit and let Urban VPN's
            # chrome.runtime.onStartup finish resetting stale state after Chrome restarts.
            time.sleep(2.5 if force_reconnect else 1.2)

            connected_ok = False

            # Strategy 1 (Primary): Direct official MarioPort LocationProcessor.Connect call.
            # Talks straight to Urban VPN's service worker — does NOT wait for slow Vue DOM mount,
            # auto-accepts Policy.SetAgree if needed, resolves exact {code, provider, type} from
            # App.InitPopup, and connects ANY country with zero UI clicking or double-click bugs.
            if ccode or target_label:
                for p_try in range(1, 3):
                    if p_try > 1 and time.monotonic() > started + timeout - 10.0:
                        break
                    try:
                        port_res = eval_popup(
                            f"({_POPUP_DIRECT_CONNECT_JS})({json.dumps(target_label)}, {json.dumps(ccode)})",
                            await_promise=True,
                            user_gesture=True,
                            timeout_s=36.0,
                        ) or {}
                    except Exception as pe:
                        steps.append(f"m{p_try}:port_err:{str(pe)[:80]}")
                        time.sleep(1.2)
                        continue
                    steps.append(
                        f"m{p_try}:port(ok={port_res.get('ok')},active={port_res.get('active')},"
                        f"st0={port_res.get('st0_conn', '')},locs={port_res.get('locs_count', 0)},"
                        f"match={port_res.get('matched', '')},err={port_res.get('error', '')})"
                    )
                    if port_res.get("active") or port_res.get("ok"):
                        # Confirm proxy stays active for 3.0s (not reset by onStartup or node bounce)
                        time.sleep(3.0)
                        try:
                            st_chk = eval_popup(_POPUP_INSPECT_JS, await_promise=True) or {}
                        except Exception:
                            st_chk = {}
                        last_ui = st_chk
                        if st_chk.get("connected_any"):
                            connected_ok = True
                            steps.append(f"m{p_try}:port_connected_stable")
                            break
                        steps.append(f"m{p_try}:port_bounced")
                    time.sleep(1.2)

            # Strategy 2 (Fallback): Wait for Vue popup UI mount, dismiss consent, and perform
            # strictly ONE Play click per attempt (ONLY if MarioPort did not already connect).
            if not connected_ok:
                mount_deadline = min(started + timeout - 8.0, time.monotonic() + 14.0)
                while time.monotonic() < mount_deadline:
                    try:
                        last_ui = eval_popup(_POPUP_INSPECT_JS, await_promise=True) or {}
                    except Exception as eval_err:
                        steps.append(f"mount_retry:{str(eval_err)[:60]}")
                        time.sleep(0.7)
                        continue
                    if last_ui.get("has_play_button") or last_ui.get("has_location_view"):
                        steps.append(f"main_ui_visible:loc={last_ui.get('location_name', '')}")
                        break
                    if last_ui.get("ready"):
                        try:
                            dis = eval_popup(_POPUP_DISMISS_CONSENT_JS, user_gesture=True) or {}
                        except Exception:
                            time.sleep(0.7)
                            continue
                        act = dis.get("action")
                        if act == "main_ready":
                            steps.append("main_ui_visible")
                            break
                        if act in ("clicked", "dismissed", "clicked_close"):
                            steps.append(f"consent:{act}:{dis.get('label', '')}")
                            time.sleep(1.0)
                            continue
                    time.sleep(0.5)

            for attempt in range(1, 3):
                if connected_ok:
                    break
                try:
                    last_ui = eval_popup(_POPUP_INSPECT_JS, await_promise=True) or {}
                except Exception as ue:
                    steps.append(f"a{attempt}:inspect_err:{str(ue)[:60]}")
                    time.sleep(1.0)
                    continue
                cur_loc_name = str(last_ui.get("location_name") or "").strip()
                cur_loc_code = str(last_ui.get("storage_loc_code") or "").strip()

                # Already connected to the right country?
                if last_ui.get("connected_any") and _countries_match(cur_loc_name, cur_loc_code, target_label, ccode):
                    time.sleep(2.5)
                    st_chk = eval_popup(_POPUP_INSPECT_JS, await_promise=True) or {}
                    last_ui = st_chk
                    if st_chk.get("connected_any"):
                        connected_ok = True
                        steps.append(f"a{attempt}:already_connected_stable")
                        break

                # Select target country if not already selected in Urban VPN UI
                already_selected = bool(cur_loc_name and _countries_match(cur_loc_name, cur_loc_code, target_label, ccode))
                if not already_selected:
                    opened = eval_popup(_POPUP_OPEN_SELECTOR_JS, user_gesture=True) or {}
                    steps.append(f"a{attempt}:open_selector:{opened.get('opened')}")
                    time.sleep(0.6)

                    picked = False
                    for q in candidates:
                        eval_popup(
                            f"({_POPUP_SEARCH_AND_SELECT_JS})({json.dumps(q)}, {json.dumps(candidates)})",
                            user_gesture=True,
                        )
                        time.sleep(0.5)
                        pick_res = eval_popup(
                            f"({_POPUP_PICK_OPTION_JS})({json.dumps(candidates)})",
                            user_gesture=True,
                        ) or {}
                        if pick_res.get("picked"):
                            picked = True
                            steps.append(f"a{attempt}:picked:{pick_res.get('label')}:{pick_res.get('match')}")
                            break
                    if not picked:
                        eval_popup(
                            f"({_POPUP_SEARCH_AND_SELECT_JS})('', {json.dumps(candidates)})",
                            user_gesture=True,
                        )
                        time.sleep(0.5)
                        pick_res = eval_popup(
                            f"({_POPUP_PICK_OPTION_JS})({json.dumps(candidates)})",
                            user_gesture=True,
                        ) or {}
                        if pick_res.get("picked"):
                            picked = True
                            steps.append(f"a{attempt}:picked_full:{pick_res.get('label')}:{pick_res.get('match')}")
                        else:
                            steps.append(f"a{attempt}:country_not_found:sample={pick_res.get('sample')}")
                    if not picked:
                        if attempt < 2:
                            time.sleep(1.5)
                            continue
                        raise RuntimeError(f"Country '{target_label}' not found or unavailable in Urban VPN location list.")

                    time.sleep(2.5)
                else:
                    steps.append(f"a{attempt}:location_already_selected:{cur_loc_name}")

                # Single Play click per attempt (attempt 1: JS click; attempt 2: real CDP mouse click)
                st_before = eval_popup(_POPUP_INSPECT_JS, await_promise=True) or {}
                if not st_before.get("connected_any") and not st_before.get("is_loading"):
                    if attempt == 1:
                        play_res = eval_popup(_POPUP_CLICK_PLAY_JS, user_gesture=True) or {}
                        steps.append(f"a{attempt}:play_js:{play_res}")
                    elif isinstance(st_before.get("play_rect"), dict):
                        px, py = st_before["play_rect"]["x"], st_before["play_rect"]["y"]
                        if direct_popup_cdp is not None:
                            for ev_type, clicks in (("mouseMoved", 0), ("mousePressed", 1), ("mouseReleased", 1)):
                                params: Dict[str, Any] = {"type": ev_type, "x": int(px), "y": int(py)}
                                if clicks:
                                    params["button"] = "left"
                                    params["clickCount"] = clicks
                                direct_popup_cdp.call("Input.dispatchMouseEvent", params, timeout=4.0)
                        else:
                            self._cdp_mouse_click(browser_cdp, popup_sid, px, py)
                        steps.append(f"a{attempt}:play_mouse:{px},{py}")
                    else:
                        play_res = eval_popup(_POPUP_CLICK_PLAY_JS, user_gesture=True) or {}
                        steps.append(f"a{attempt}:play_js_fallback:{play_res}")

                # Wait up to 16s for live chrome.proxy.settings active + 3.0s stability check
                conn_deadline = min(started + timeout, time.monotonic() + 16.0)
                attempt_connected = False
                while time.monotonic() < conn_deadline:
                    try:
                        st = eval_popup(_POPUP_INSPECT_JS, await_promise=True) or {}
                    except Exception:
                        time.sleep(1.0)
                        continue
                    last_ui = st
                    if st.get("connected_any"):
                        time.sleep(3.0)
                        st2 = eval_popup(_POPUP_INSPECT_JS, await_promise=True) or {}
                        last_ui = st2
                        if st2.get("connected_any"):
                            attempt_connected = True
                            steps.append(
                                f"a{attempt}:connected_stable(ui={st2.get('is_playing')},proxy={st2.get('proxy_active')},sw={st2.get('urban_connection')})"
                            )
                            break
                        steps.append(f"a{attempt}:bounced_disconnected")
                        break
                    if not st.get("has_play_button") and st.get("ready"):
                        dis = eval_popup(_POPUP_DISMISS_CONSENT_JS, user_gesture=True) or {}
                        if dis.get("action") in ("clicked", "dismissed", "clicked_close"):
                            steps.append(f"a{attempt}:post_play_consent:{dis.get('action')}")
                            time.sleep(1.0)
                            eval_popup(_POPUP_CLICK_PLAY_JS, user_gesture=True)
                    time.sleep(1.0)

                if attempt_connected:
                    connected_ok = True
                    break
                if attempt < 2 and time.monotonic() < started + timeout - 5.0:
                    time.sleep(1.5)

            # 5. Verify live proxy + exit IP via extension service worker
            live = self.inspect_live_state(check_ip=True)
            is_connected = bool(connected_ok or live.get("connected"))
            final_country = live.get("current_country") or str(last_ui.get("location_name") or "").strip() or target_label
            final_code = live.get("current_country_code") or ccode
            final_ip = live.get("current_ip", "")

            if is_connected:
                self._consecutive_failures = 0
                self._disconnected_streak = 0
                with self._lock:
                    self._state["last_vpn_ip"] = final_ip or self._state.get("last_vpn_ip", "")
                    self._state["last_country"] = final_country
                    self._state["last_country_code"] = final_code
                    self._live.update({
                        "connected": True,
                        "proxy_active": True,
                        "current_country": final_country,
                        "current_country_code": final_code,
                        "current_ip": final_ip,
                        "checked_at": time.time(),
                    })
                print(
                    f"[vpn] Urban VPN connected to {final_country} ({final_code or '?'}) IP={final_ip or 'verifying'} steps={steps}.",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                self._consecutive_failures += 1
                print(
                    f"[vpn] Urban VPN failed to connect to {target_label} within timeout (steps={steps}).",
                    file=sys.stderr,
                    flush=True,
                )

            res = {
                "ok": is_connected,
                "connected": is_connected,
                "target_country": target_label,
                "target_country_code": ccode,
                "country": final_country,
                "country_code": final_code,
                "ip": final_ip,
                "host_ip": self._host_ip,
                "steps": steps,
                "ui": last_ui,
            }
            self._last_reconnect_result = res
            return res
        except Exception as exc:
            self._consecutive_failures += 1
            res = {
                "ok": False,
                "connected": False,
                "target_country": target_label,
                "target_country_code": ccode,
                "error": str(exc),
                "steps": steps,
                "ui": last_ui,
            }
            self._last_reconnect_result = res
            print(f"[vpn] Reconnect error for {target_label}: {exc} steps={steps}", file=sys.stderr, flush=True)
            return res
        finally:
            if direct_popup_cdp is not None:
                direct_popup_cdp.close()
            if browser_cdp is not None:
                if popup_sid:
                    try:
                        browser_cdp.call("Target.detachFromTarget", {"sessionId": popup_sid}, timeout=3.0)
                    except Exception:
                        pass
                if target_id:
                    try:
                        browser_cdp.call("Target.closeTarget", {"targetId": target_id}, timeout=4.0)
                    except Exception:
                        pass
                self._close_urban_onboarding_tabs(browser_cdp)
                browser_cdp.close()

    def needs_reconnect(self) -> bool:
        if not self.has_sticky_target():
            return False
        with self._lock:
            return not bool(self._live.get("proxy_active"))

    def ensure_connected_on_boot(self) -> Dict[str, Any]:
        """Run on dyno startup / Chrome restart: immediately reconnect to saved sticky country."""
        if not self.has_sticky_target():
            return {"skipped": True, "reason": "no_sticky_country"}
        with self._lock:
            target_country = str(self._state.get("target_country") or "")
            target_code = str(self._state.get("target_country_code") or "")
            self._live["connected"] = False
            self._live["proxy_active"] = False
        print(
            f"[vpn] Boot/restart detected — reconnecting Urban VPN to sticky country: {target_country} ({target_code or '?'}).",
            file=sys.stderr,
            flush=True,
        )
        return self.connect_to_country(target_country, target_code, timeout=65.0, force_reconnect=True)

    def periodic_tick(
        self,
        *,
        chrome_restarted: bool = False,
        on_state_saved: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """Monitor Urban VPN state silently:
        1. Learn ANY new country the user connects in noVNC and persist it to Postgres.
        2. Auto-reconnect to the saved sticky country if Chrome restarted or VPN stayed dropped.
        """
        if chrome_restarted and self.has_sticky_target():
            return self.ensure_connected_on_boot()

        pref_active, pref_sig = self._read_preferences_proxy_mode()
        now = time.monotonic()
        need_periodic_ip = (now - self._last_ip_check_at >= 60.0)

        # Fast ~15ms inspection FIRST (no external HTTP wait) so even if the user closes Chrome
        # 2 seconds after clicking Connect in Urban VPN, we detect & persist the country immediately!
        live = self.inspect_live_state(check_ip=False)
        sw_sig = str(live.get("proxy_signature") or "")
        effective_sig = sw_sig or pref_sig
        sig_changed = bool(effective_sig and effective_sig != self._last_proxy_sig)
        if effective_sig:
            self._last_proxy_sig = effective_sig

        if not live.get("extension_installed"):
            return {"action": "extension_not_installed"}

        if live.get("connected"):
            self._disconnected_streak = 0
            cur_country = str(live.get("current_country") or "").strip()
            cur_code = str(live.get("current_country_code") or "").strip().upper()
            cur_ip = str(live.get("current_ip") or "").strip()

            # Only block on live GeoIP fetch if Urban VPN storage didn't already give us the country,
            # OR if the proxy changed / periodic 60s refresh is due AFTER fast-saving known country.
            if not cur_country:
                live = self.inspect_live_state(check_ip=True)
                self._last_ip_check_at = time.monotonic()
                cur_country = str(live.get("current_country") or "").strip()
                cur_code = str(live.get("current_country_code") or "").strip().upper()
                cur_ip = str(live.get("current_ip") or "").strip()

            # Ignore if exit IP is identical to Heroku host IP and no Urban proxy is active
            if cur_ip and self._host_ip and cur_ip == self._host_ip and not live.get("proxy_active"):
                return {"action": "direct_host_ip"}

            saved_now = None
            if cur_country and not self.env_country:
                with self._lock:
                    prev_enabled = bool(self._state.get("sticky_enabled"))
                    prev_country = str(self._state.get("target_country") or "")
                    prev_code = str(self._state.get("target_country_code") or "")
                changed = (not prev_enabled) or (not _countries_match(prev_country, prev_code, cur_country, cur_code))
                if changed:
                    saved_now = self._save_sticky_state(
                        sticky_enabled=True,
                        country=cur_country,
                        country_code=cur_code,
                        vpn_ip=cur_ip,
                        source="novnc",
                    )
                    print(
                        f"[vpn] Learned & saved new sticky Urban VPN country from noVNC: "
                        f"{saved_now['target_country']} ({saved_now['target_country_code'] or '?'}) IP={cur_ip or '?'}.",
                        file=sys.stderr,
                        flush=True,
                    )
                    if on_state_saved is not None:
                        try:
                            on_state_saved()
                        except Exception:
                            pass

            # Refresh verified exit IP in the background when proxy changed or every 60s
            # (does not delay saving the sticky country above).
            if (sig_changed or need_periodic_ip or not cur_ip) and cur_country:
                ip_live = self.inspect_live_state(check_ip=True)
                self._last_ip_check_at = time.monotonic()
                verified_ip = str(ip_live.get("current_ip") or "").strip()
                verified_cc = str(ip_live.get("current_country_code") or "").strip().upper()
                verified_cn = str(ip_live.get("current_country") or "").strip()
                if verified_ip and verified_ip != cur_ip:
                    cur_ip = verified_ip
                    with self._lock:
                        self._state["last_vpn_ip"] = verified_ip
                if verified_cn and not self.env_country and not _countries_match(cur_country, cur_code, verified_cn, verified_cc):
                    saved_now = self._save_sticky_state(
                        sticky_enabled=True,
                        country=verified_cn,
                        country_code=verified_cc,
                        vpn_ip=cur_ip,
                        source="novnc",
                    )

            if saved_now is not None:
                return {"action": "learned_country", "state": saved_now}
            return {"action": "connected_ok", "country": cur_country, "country_code": cur_code, "ip": cur_ip}

        # Disconnected right now — require ~25 seconds of continuous disconnection before
        # reconnecting during live browsing so we never fight the user while they switch countries.
        self._disconnected_streak += 1
        if not self.has_sticky_target():
            return {"action": "disconnected_no_sticky"}

        if self._disconnected_streak == 1:
            self._disconnected_since = now
            return {"action": "disconnected_waiting_grace", "elapsed_sec": 0.0}

        elapsed_disc = now - getattr(self, "_disconnected_since", now)
        if elapsed_disc < 25.0:
            return {"action": "disconnected_waiting_grace", "elapsed_sec": round(elapsed_disc, 1)}

        cooldown = 45.0 if self._consecutive_failures < 3 else 150.0
        if (now - self._last_reconnect_at) < cooldown:
            return {"action": "reconnect_cooldown", "retry_in_sec": round(cooldown - (now - self._last_reconnect_at), 1)}

        with self._lock:
            target_country = str(self._state.get("target_country") or "")
            target_code = str(self._state.get("target_country_code") or "")
        print(
            f"[vpn] Urban VPN disconnected — auto-reconnecting to sticky country: {target_country} ({target_code or '?'}).",
            file=sys.stderr,
            flush=True,
        )
        return self.connect_to_country(target_country, target_code, timeout=45.0)

    def status_payload(self, refresh_live: bool = False) -> Dict[str, Any]:
        if refresh_live:
            self.inspect_live_state(check_ip=True)
        with self._lock:
            st = dict(self._state)
            lv = dict(self._live)
            last_rec = dict(self._last_reconnect_result) if self._last_reconnect_result else None
        exts = list_installed_extensions(self.profile_dir)
        return {
            "ok": True,
            "auto_reconnect": self.auto_reconnect,
            "storage_backend": self._store.backend,
            "extension_id": self.extension_id,
            "installed_extensions": exts,
            "host": {
                "ip": self._host_ip,
                "country": self._host_country_name,
                "country_code": self._host_country_code,
            },
            "sticky": st,
            "live": lv,
            "last_reconnect": last_rec,
        }

    def health_summary(self) -> Dict[str, Any]:
        with self._lock:
            last_rec = self._last_reconnect_result or {}
            steps_list = last_rec.get("steps") or []
            return {
                "extensions_enabled": os.getenv("CHROME_DISABLE_EXTENSIONS", "0").strip() != "1",
                "vpn_auto_reconnect": self.auto_reconnect,
                "vpn_connected": bool(self._live.get("connected")),
                "vpn_country": self._live.get("current_country") or "",
                "vpn_country_code": self._live.get("current_country_code") or "",
                "vpn_sticky_country": self._state.get("target_country") if self._state.get("sticky_enabled") else "",
                "vpn_sticky_country_code": self._state.get("target_country_code") if self._state.get("sticky_enabled") else "",
                "vpn_last_step": str(steps_list[-1]) if steps_list else "",
                "vpn_last_error": str(last_rec.get("error") or ""),
                "vpn_steps": [str(s) for s in steps_list[-6:]],
                "vpn_sw_awake": bool(self._live.get("service_worker_awake")),
                "vpn_inspect_error": str(self._live.get("inspect_error") or ""),
            }


def clear_stale_proxy_prefs(profile_dir: Path, extension_id: str = URBAN_VPN_EXT_ID) -> bool:
    """Remove stale fixed_servers/pac_script proxy left behind from a previous Chrome process.

    Urban VPN intentionally resets chrome.proxy on startup (chrome.runtime.onStartup),
    but Chrome can fire early page/background requests BEFORE onStartup runs, causing a
    blocking 'The proxy http://... requires a username and password' Sign-In popup.
    Clearing stale proxy prefs right before launching Chrome eliminates that popup completely.
    """
    changed = False
    for rel in ("Default/Preferences",):
        pref_path = profile_dir / rel
        if not pref_path.is_file():
            continue
        try:
            data = json.loads(pref_path.read_text(encoding="utf-8", errors="ignore"))
            if not isinstance(data, dict):
                continue
            modified = False
            if isinstance(data.get("proxy"), dict) and data["proxy"].get("mode") in ("fixed_servers", "pac_script"):
                data["proxy"] = {"mode": "direct"}
                modified = True
            ext_settings = (data.get("extensions") or {}).get("settings")
            if isinstance(ext_settings, dict):
                ext_entry = ext_settings.get(extension_id)
                if isinstance(ext_entry, dict):
                    eprefs = ext_entry.get("preferences")
                    if isinstance(eprefs, dict) and isinstance(eprefs.get("proxy"), dict):
                        if eprefs["proxy"].get("mode") in ("fixed_servers", "pac_script"):
                            eprefs["proxy"] = {"mode": "direct"}
                            modified = True
            if modified:
                tmp = pref_path.with_name(pref_path.name + ".vpn_tmp")
                tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
                os.replace(tmp, pref_path)
                changed = True
        except Exception as exc:
            print(f"[vpn] Warning: could not clear stale proxy in {rel}: {exc}", file=sys.stderr, flush=True)
    return changed


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Urban VPN sticky country helper for Heroku Chrome noVNC.")
    parser.add_argument("action", choices=("has-sticky", "status", "clear-stale-proxy"))
    parser.add_argument("--profile", default=os.getenv("CHROME_PROFILE_DIR", "/tmp/chrome-profile"))
    args = parser.parse_args(argv)
    if args.action == "clear-stale-proxy":
        cleared = clear_stale_proxy_prefs(
            Path(args.profile),
            extension_id=os.getenv("VPN_EXTENSION_ID", "").strip() or URBAN_VPN_EXT_ID,
        )
        if cleared:
            print("[vpn] Cleared stale proxy entry from Chrome Preferences before browser start.", file=sys.stderr, flush=True)
        return 0
    if args.action == "has-sticky":
        if os.getenv("CHROME_DISABLE_EXTENSIONS", "0").strip() == "1":
            return 1
        if os.getenv("VPN_AUTO_RECONNECT", "1").strip().lower() in ("0", "false", "no", "off"):
            return 1
        if os.getenv("VPN_COUNTRY", "").strip():
            return 0
        # Check fast local cache first (survives in-dyno tab closes / Chrome restarts with 0ms DB latency)
        local = _VPNStateStore._read_local()
        if isinstance(local, dict) and local.get("sticky_enabled") and local.get("target_country"):
            return 0
        store = _VPNStateStore()
        saved = store.load()
        if isinstance(saved, dict) and saved.get("sticky_enabled") and saved.get("target_country"):
            return 0
        return 1
    mgr = UrbanVPNManager(
        cdp_url=os.getenv("CDP_URL", "http://127.0.0.1:9222"),
        profile_dir=Path(args.profile),
    )
    print(json.dumps(mgr.status_payload(refresh_live=True), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
