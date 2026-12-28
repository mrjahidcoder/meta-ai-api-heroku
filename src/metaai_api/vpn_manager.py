"""Headless Urban VPN Proxy extension manager for Playwright Chromium (--headless=new).

Features:
- Downloads and unpacks the official Urban VPN Proxy Chrome extension
  (eppiocemhmnlbhjplcgkofciiegomcon) from the Chrome Web Store CRX3 endpoint,
  extracting its exact RSA public key into manifest.json so Chromium always
  loads it under its canonical extension ID.
- Persists ANY user-chosen VPN country (India, Singapore, United Kingdom,
  United States, Germany, Japan, etc.) in PostgreSQL (Heroku DATABASE_URL)
  with local file fallback (DATA_DIR/vpn.json), surviving every Heroku dyno restart.
- Connects Urban VPN directly inside Playwright's Chromium --headless=new
  persistent context using Urban VPN's official internal MarioPort protocol
  (Port.Greeting retry -> LocationProcessor.GetState -> Abort -> App.InitPopup ->
  Policy.SetAgree -> LocationProcessor.Connect), with single-click Popup UI
  fallback and 3-second live chrome.proxy.settings stability verification.
- Verifies live exit IP & country inside the browser context (through the VPN).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import requests

from .storage import _PostgresKv
from .utils import logger

URBAN_VPN_EXT_ID = "eppiocemhmnlbhjplcgkofciiegomcon"
URBAN_VPN_POPUP_PATH = "popup/index.html"
URBAN_VPN_BOOT_PATH = "manifest.json"
URBAN_VPN_REGISTER_URL = (
    "https://api-pro.urban-vpn.com/rest/v1/registrations/clientApps/"
    "URBAN_VPN_BROWSER_EXTENSION/users/anonymous"
)
SEED_AUTH_FILENAME = ".seed_auth.json"
URBAN_VPN_CRX_URL = (
    "https://clients2.google.com/service/update2/crx"
    "?response=redirect&prodversion=131.0.6778.204&acceptformat=crx2,crx3"
    f"&x=id%3D{URBAN_VPN_EXT_ID}%26uc"
)
VPN_KV_KEY = "metaai_vpn_config"
VPN_AUTH_KV_KEY = "metaai_vpn_auth"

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
    "u.k.": "GB",
    "great britain": "GB",
    "britain": "GB",
    "england": "GB",
    "united kingdom (uk)": "GB",
    "us": "US",
    "usa": "US",
    "u.s.": "US",
    "u.s.a.": "US",
    "united states (usa)": "US",
    "united states of america": "US",
    "america": "US",
    "uae": "AE",
    "u.a.e.": "AE",
    "emirates": "AE",
    "ind": "IN",
    "bharat": "IN",
    "sgp": "SG",
    "korea": "KR",
    "republic of korea": "KR",
    "czechia": "CZ",
    "holland": "NL",
    "deutschland": "DE",
    "viet nam": "VN",
    "turkiye": "TR",
    "türkiye": "TR",
}

_NAME_TO_CODE: Dict[str, str] = {name.lower(): code for code, name in COUNTRY_CODE_TO_NAME.items()}
_DISABLE_TOKENS = frozenset({"0", "off", "false", "no", "none", "disable", "disabled"})


def normalize_country(raw_name: str = "", raw_code: str = "") -> Tuple[str, str]:
    """Normalize any country name or ISO-2 code into (canonical_name, ISO2_code)."""
    code = re.sub(r"[^A-Za-z]", "", (raw_code or "").strip()).upper()
    name_clean = re.sub(r"\s+", " ", (raw_name or "").strip())
    low = name_clean.lower()

    if low in _DISABLE_TOKENS and not code:
        return "", ""

    if len(code) == 2 and code in COUNTRY_CODE_TO_NAME:
        return COUNTRY_CODE_TO_NAME[code], code

    if len(name_clean) == 2 and name_clean.upper() in COUNTRY_CODE_TO_NAME:
        c = name_clean.upper()
        return COUNTRY_CODE_TO_NAME[c], c

    if low in COUNTRY_ALIASES:
        c = COUNTRY_ALIASES[low]
        return COUNTRY_CODE_TO_NAME[c], c

    if low in _NAME_TO_CODE:
        c = _NAME_TO_CODE[low]
        return COUNTRY_CODE_TO_NAME[c], c

    # Strip parenthetical suffix like "United States (USA)" -> "United States"
    base = re.sub(r"\s*\([^)]*\)\s*", " ", low).strip()
    if base in COUNTRY_ALIASES:
        c = COUNTRY_ALIASES[base]
        return COUNTRY_CODE_TO_NAME[c], c
    if base in _NAME_TO_CODE:
        c = _NAME_TO_CODE[base]
        return COUNTRY_CODE_TO_NAME[c], c

    # Prefix match for partial inputs (e.g. "Singap" -> Singapore)
    if len(low) >= 4:
        for kname, kcode in _NAME_TO_CODE.items():
            if kname.startswith(low):
                return COUNTRY_CODE_TO_NAME[kcode], kcode

    return name_clean, (code if len(code) == 2 else "")


def search_candidates_for_country(country_name: str, country_code: str = "") -> List[str]:
    """Return ordered search terms for Urban VPN's location picker."""
    cname, ccode = normalize_country(country_name, country_code)
    out: List[str] = []
    for item in (cname, country_name):
        s = (item or "").strip()
        if s and s not in out:
            out.append(s)
    if ccode == "US":
        for alias in ("United States (USA)", "United States", "USA"):
            if alias not in out:
                out.append(alias)
    elif ccode == "GB":
        for alias in ("United Kingdom (UK)", "United Kingdom", "UK"):
            if alias not in out:
                out.append(alias)
    elif ccode == "AE":
        for alias in ("United Arab Emirates", "UAE"):
            if alias not in out:
                out.append(alias)
    elif ccode == "KR":
        for alias in ("South Korea", "Korea"):
            if alias not in out:
                out.append(alias)
    return out or [country_name or country_code]


def _countries_match(name_a: str, code_a: str, name_b: str, code_b: str) -> bool:
    na, ca = normalize_country(name_a, code_a)
    nb, cb = normalize_country(name_b, code_b)
    if ca and cb:
        return ca == cb
    if na and nb:
        la, lb = na.lower(), nb.lower()
        return la == lb or la.startswith(lb) or lb.startswith(la)
    return False


# ================================================================
# CRX3 Unpacker (Extracts Official RSA Key -> Canonical Extension ID)
# ================================================================

def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    shift = 0
    val = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("Truncated varint in CRX3 protobuf header.")


def _iter_protobuf_fields(buf: bytes):
    pos = 0
    end = len(buf)
    while pos < end:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            yield field_num, wire_type, buf[pos : pos + length]
            pos += length
        elif wire_type == 1:
            yield field_num, wire_type, buf[pos : pos + 8]
            pos += 8
        elif wire_type == 5:
            yield field_num, wire_type, buf[pos : pos + 4]
            pos += 4
        else:
            break


def compute_chrome_ext_id(pub_key_der: bytes) -> str:
    """Compute Chrome's 32-char a-p extension ID from its DER RSA public key."""
    digest = hashlib.sha256(pub_key_der).digest()[:16]
    chars = []
    for byte in digest:
        chars.append(chr(ord("a") + ((byte >> 4) & 0x0F)))
        chars.append(chr(ord("a") + (byte & 0x0F)))
    return "".join(chars)


def extract_crx3_pubkey_and_zip(crx_bytes: bytes, expected_ext_id: str = URBAN_VPN_EXT_ID) -> Tuple[Optional[str], bytes]:
    """Parse CRX3 (or CRX2) binary and return (base64_manifest_key, zip_bytes)."""
    if len(crx_bytes) < 16 or crx_bytes[:4] != b"Cr24":
        if crx_bytes[:2] == b"PK":
            return None, crx_bytes
        raise ValueError("Downloaded Urban VPN archive is not a valid CRX/ZIP file.")

    version = struct.unpack("<I", crx_bytes[4:8])[0]
    if version == 3:
        header_len = struct.unpack("<I", crx_bytes[8:12])[0]
        header_bytes = crx_bytes[12 : 12 + header_len]
        zip_bytes = crx_bytes[12 + header_len :]
        pub_key_b64: Optional[str] = None
        fallback_b64: Optional[str] = None
        # CrxFileHeader: field 2 = sha256_with_rsa (AsymmetricKeyProof), field 3 = sha256_with_ecdsa
        # AsymmetricKeyProof: field 1 = public_key (DER bytes)
        for fnum, wtype, val in _iter_protobuf_fields(header_bytes):
            if fnum in (2, 3) and wtype == 2 and isinstance(val, bytes):
                for sfnum, swtype, sval in _iter_protobuf_fields(val):
                    if sfnum == 1 and swtype == 2 and isinstance(sval, bytes) and len(sval) >= 64:
                        cand_b64 = base64.b64encode(sval).decode("ascii")
                        if fallback_b64 is None:
                            fallback_b64 = cand_b64
                        if expected_ext_id and compute_chrome_ext_id(sval) == expected_ext_id:
                            pub_key_b64 = cand_b64
                            break
                if pub_key_b64:
                    break
        return (pub_key_b64 or fallback_b64), zip_bytes
    elif version == 2:
        pub_len, sig_len = struct.unpack("<II", crx_bytes[8:16])
        pub_key = crx_bytes[16 : 16 + pub_len]
        zip_bytes = crx_bytes[16 + pub_len + sig_len :]
        return base64.b64encode(pub_key).decode("ascii"), zip_bytes
    raise ValueError(f"Unsupported CRX version: {version}")


def is_valid_unpacked_extension(ext_dir: Path) -> bool:
    return (
        ext_dir.is_dir()
        and (ext_dir / "manifest.json").is_file()
        and (ext_dir / "popup" / "index.html").is_file()
    )


def normalize_auth_token_json(raw: Any) -> Optional[str]:
    """Normalize a raw token string or Urban VPN anonymous auth dict into a JSON string."""
    if raw is None:
        return None
    if isinstance(raw, dict):
        if raw.get("value"):
            obj = dict(raw)
            obj.setdefault("type", "anonm")
            obj.setdefault("expired", False)
            return json.dumps(obj, separators=(",", ":"))
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and parsed.get("value"):
                parsed.setdefault("type", "anonm")
                parsed.setdefault("expired", False)
                return json.dumps(parsed, separators=(",", ":"))
        except ValueError:
            return None
        return None
    return json.dumps({"type": "anonm", "value": text, "expired": False}, separators=(",", ":"))


def register_anonymous_token_http(*, timeout: float = 12.0) -> Optional[Dict[str, Any]]:
    """Best-effort single call to Urban VPN's official anonymous registration API."""
    try:
        resp = requests.post(
            URBAN_VPN_REGISTER_URL,
            json={"clientApp": {"name": "URBAN_VPN_BROWSER_EXTENSION", "browser": "CHROME"}},
            headers={
                "Content-Type": "application/json",
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            },
            timeout=timeout,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data.get("value"):
                return data
        else:
            logger.info("[vpn] Best-effort build/seed registration returned HTTP %d.", resp.status_code)
    except Exception as exc:
        logger.debug("[vpn] Best-effort seed registration skipped: %s", exc)
    return None


def download_and_unpack_urban_vpn(
    target_dir: Path,
    *,
    timeout: float = 45.0,
    force: bool = False,
    seed_token: bool = True,
) -> Path:
    """Download & unpack official Urban VPN Proxy extension with canonical manifest key."""
    target_dir = Path(target_dir)
    if not force and is_valid_unpacked_extension(target_dir):
        return target_dir

    last_err: Optional[Exception] = None
    crx_bytes: Optional[bytes] = None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    for attempt in range(1, 4):
        try:
            resp = requests.get(URBAN_VPN_CRX_URL, headers=headers, timeout=timeout, allow_redirects=True)
            resp.raise_for_status()
            if len(resp.content) < 50_000:
                raise RuntimeError(f"Unexpectedly small CRX response ({len(resp.content)} bytes).")
            crx_bytes = resp.content
            break
        except Exception as exc:
            last_err = exc
            logger.warning("[vpn] Urban VPN CRX download attempt %d/3 failed: %s", attempt, exc)
            if attempt < 3:
                time.sleep(1.5 * attempt)

    if crx_bytes is None:
        raise RuntimeError(f"Failed downloading Urban VPN extension: {last_err}")

    pub_key_b64, zip_bytes = extract_crx3_pubkey_and_zip(crx_bytes, expected_ext_id=URBAN_VPN_EXT_ID)

    target_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="urban-vpn-unpack-", dir=str(target_dir.parent)))
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            for member in zf.infolist():
                name = member.filename.replace("\\", "/")
                if not name or name.endswith("/") or name.startswith("/") or ".." in name.split("/"):
                    continue
                # Skip large JS sourcemaps & CRX metadata to keep container image tiny
                if name.endswith(".map") or name.startswith("_metadata/"):
                    continue
                out_path = tmp_dir / name
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, out_path.open("wb") as dst:
                    shutil.copyfileobj(src, dst)

        manifest_path = tmp_dir / "manifest.json"
        if not manifest_path.is_file():
            raise RuntimeError("Unpacked Urban VPN archive is missing manifest.json.")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if pub_key_b64 and not manifest.get("key"):
            manifest["key"] = pub_key_b64
            manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        if seed_token:
            tok = register_anonymous_token_http(timeout=10.0)
            if tok:
                (tmp_dir / SEED_AUTH_FILENAME).write_text(
                    json.dumps({"AUTH_ANONYMOUS_AUTH_TOKEN": json.dumps(tok, separators=(",", ":"))}),
                    encoding="utf-8",
                )

        if target_dir.exists():
            shutil.rmtree(target_dir, ignore_errors=True)
        shutil.move(str(tmp_dir), str(target_dir))
        logger.info(
            "[vpn] Installed Urban VPN v%s into %s (canonical_key=%s, seeded_token=%s).",
            manifest.get("version", "?"),
            target_dir,
            bool(manifest.get("key")),
            (target_dir / SEED_AUTH_FILENAME).is_file(),
        )
        return target_dir
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def resolve_extension_dir(env: Optional[Mapping[str, str]] = None, data_dir: Optional[str] = None) -> Path:
    """Locate pre-baked /opt/urban-vpn extension or download into DATA_DIR/urban-vpn."""
    src_env = env if env is not None else os.environ
    explicit = (src_env.get("VPN_EXTENSION_DIR") or "").strip()
    candidates: List[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    candidates.append(Path("/opt/urban-vpn"))
    base_data = data_dir or src_env.get("DATA_DIR") or os.path.join(tempfile.gettempdir(), "metaai-data")
    runtime_dir = Path(base_data) / "urban-vpn"
    candidates.append(runtime_dir)

    for cand in candidates:
        if is_valid_unpacked_extension(cand):
            return cand

    return download_and_unpack_urban_vpn(runtime_dir)


def clear_stale_proxy_prefs(profile_dir: Path, extension_id: str = URBAN_VPN_EXT_ID) -> bool:
    """Strip stale fixed_servers proxy from Chrome Preferences before relaunching."""
    pref_path = Path(profile_dir) / "Default" / "Preferences"
    if not pref_path.is_file():
        return False
    try:
        data = json.loads(pref_path.read_text(encoding="utf-8", errors="ignore"))
        if not isinstance(data, dict):
            return False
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
            return True
    except Exception as exc:
        logger.debug("[vpn] Could not clear stale proxy prefs: %s", exc)
    return False


# ================================================================
# Persistent VPN Country Store (PostgreSQL + Local File Fallback)
# ================================================================

class VPNConfigStore:
    """Persists sticky Urban VPN country across Heroku dyno restarts (Postgres / file / env)."""

    def __init__(
        self,
        env: Optional[Mapping[str, str]] = None,
        data_dir: Optional[str] = None,
        pg_kv: Optional[Any] = None,
    ):
        self._env = dict(env if env is not None else os.environ)
        self._lock = threading.RLock()
        raw_dir = data_dir or self._env.get("DATA_DIR") or os.path.join(tempfile.gettempdir(), "metaai-data")
        self._data_dir = Path(raw_dir)
        self._file_path = self._data_dir / "vpn.json"
        self._auth_file_path = self._data_dir / "vpn_auth.json"
        self._pg = pg_kv
        self._backend_name = "postgres" if pg_kv is not None else "file"

        if self._pg is None:
            database_url = (self._env.get("DATABASE_URL") or "").strip()
            if database_url:
                try:
                    self._pg = _PostgresKv(database_url, self._env)
                    self._backend_name = "postgres"
                except Exception as exc:
                    logger.warning("[vpn-store] PostgreSQL unavailable (%s); using file fallback.", exc)
                    self._pg = None
                    self._backend_name = "file"

        self._saved_record: Optional[Dict[str, Any]] = None
        self._load_persisted()

    @property
    def backend_name(self) -> str:
        return self._backend_name

    def _env_default(self) -> Dict[str, Any]:
        vpn_enabled_env = str(self._env.get("VPN_ENABLED", "")).strip().lower()
        auto_rec_env = str(self._env.get("VPN_AUTO_RECONNECT", "1")).strip().lower()
        raw_country = str(self._env.get("VPN_COUNTRY", "")).strip()

        if vpn_enabled_env in _DISABLE_TOKENS or auto_rec_env in _DISABLE_TOKENS:
            return {"enabled": False, "country": "", "country_code": "", "source": "env_disabled", "updated_at": 0}
        if not raw_country or raw_country.lower() in _DISABLE_TOKENS:
            return {"enabled": False, "country": "", "country_code": "", "source": "none", "updated_at": 0}

        cname, ccode = normalize_country(raw_country)
        if not cname and not ccode:
            return {"enabled": False, "country": "", "country_code": "", "source": "none", "updated_at": 0}
        return {
            "enabled": True,
            "country": cname or raw_country,
            "country_code": ccode,
            "source": "env",
            "updated_at": 0,
        }

    def _load_persisted(self) -> None:
        with self._lock:
            rec = None
            if self._pg is not None:
                try:
                    rec = self._pg.get(VPN_KV_KEY)
                except Exception as exc:
                    logger.warning("[vpn-store] Failed reading Postgres VPN config: %s", exc)
            if rec is None and self._file_path.exists():
                try:
                    raw = json.loads(self._file_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        rec = raw
                except Exception as exc:
                    logger.warning("[vpn-store] Failed reading %s: %s", self._file_path, exc)
            if isinstance(rec, dict) and rec.get("from_api"):
                self._saved_record = {
                    "from_api": True,
                    "enabled": bool(rec.get("enabled")),
                    "country": str(rec.get("country") or ""),
                    "country_code": str(rec.get("country_code") or "").upper(),
                    "updated_at": int(rec.get("updated_at") or 0),
                }
            else:
                self._saved_record = None

    def _persist(self, rec: Optional[Dict[str, Any]]) -> None:
        if rec is None:
            if self._pg is not None:
                try:
                    self._pg.delete(VPN_KV_KEY)
                except Exception as exc:
                    logger.warning("[vpn-store] Failed deleting Postgres VPN config: %s", exc)
            try:
                if self._file_path.exists():
                    self._file_path.unlink()
            except Exception:
                pass
            return

        if self._pg is not None:
            self._pg.set(VPN_KV_KEY, rec)

        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._file_path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(rec, indent=2), encoding="utf-8")
            os.replace(tmp, self._file_path)
        except Exception as exc:
            if self._pg is None:
                raise RuntimeError(f"Failed saving VPN config to disk: {exc}") from exc
            logger.warning("[vpn-store] Could not mirror VPN config locally: %s", exc)

    def get_active(self) -> Dict[str, Any]:
        with self._lock:
            if self._saved_record and self._saved_record.get("from_api"):
                enabled = bool(self._saved_record.get("enabled") and self._saved_record.get("country"))
                return {
                    "enabled": enabled,
                    "country": self._saved_record["country"] if enabled else "",
                    "country_code": self._saved_record["country_code"] if enabled else "",
                    "source": "api" if enabled else "api_disabled",
                    "updated_at": self._saved_record.get("updated_at") or 0,
                    "storage_backend": self._backend_name,
                }
            env_cfg = self._env_default()
            env_cfg["storage_backend"] = self._backend_name
            return env_cfg

    def is_enabled(self) -> bool:
        cfg = self.get_active()
        return bool(cfg.get("enabled") and cfg.get("country"))

    def set_country(self, country: str) -> Dict[str, Any]:
        raw = (country or "").strip()
        if not raw or raw.lower() in _DISABLE_TOKENS:
            raise ValueError("Provide a valid country name or ISO-2 code (e.g. 'India', 'Singapore', 'United Kingdom', 'USA').")
        cname, ccode = normalize_country(raw)
        if not cname and not ccode:
            raise ValueError(f"Unrecognized country '{raw}'.")
        rec = {
            "from_api": True,
            "enabled": True,
            "country": cname or raw,
            "country_code": ccode,
            "updated_at": int(time.time()),
        }
        with self._lock:
            self._persist(rec)
            self._saved_record = rec
        return self.get_active()

    def disable(self) -> Dict[str, Any]:
        rec = {
            "from_api": True,
            "enabled": False,
            "country": "",
            "country_code": "",
            "updated_at": int(time.time()),
        }
        with self._lock:
            self._persist(rec)
            self._saved_record = rec
        return self.get_active()

    def clear_override(self) -> Dict[str, Any]:
        with self._lock:
            self._persist(None)
            self._saved_record = None
        return self.get_active()

    def load_auth_tokens(self) -> Dict[str, str]:
        """Load persisted Urban VPN anonymous auth/security tokens (Postgres -> file -> VPN_AUTH_TOKEN env -> build seed)."""
        with self._lock:
            rec = None
            if self._pg is not None:
                try:
                    rec = self._pg.get(VPN_AUTH_KV_KEY)
                except Exception as exc:
                    logger.debug("[vpn-store] Failed loading VPN auth tokens from Postgres: %s", exc)
            if rec is None and self._auth_file_path.exists():
                try:
                    raw = json.loads(self._auth_file_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        rec = raw
                except Exception:
                    pass
            out: Dict[str, str] = {}
            if isinstance(rec, dict):
                for k in ("AUTH_ANONYMOUS_AUTH_TOKEN", "AUTH_ANONYMOUS_SECURITY_TOKEN"):
                    v = rec.get(k)
                    if isinstance(v, str) and v.strip():
                        out[k] = v
            if out.get("AUTH_ANONYMOUS_AUTH_TOKEN"):
                return out

            # Fallback 1: explicit VPN_AUTH_TOKEN env var (raw token or JSON)
            env_tok = normalize_auth_token_json(self._env.get("VPN_AUTH_TOKEN"))
            if env_tok:
                return {"AUTH_ANONYMOUS_AUTH_TOKEN": env_tok}

            # Fallback 2: build-time seed file inside unpacked extension dir
            seed_candidates: List[Path] = []
            explicit_ext = (self._env.get("VPN_EXTENSION_DIR") or "").strip()
            if explicit_ext:
                seed_candidates.append(Path(explicit_ext) / SEED_AUTH_FILENAME)
            seed_candidates.append(Path("/opt/urban-vpn") / SEED_AUTH_FILENAME)
            seed_candidates.append(self._data_dir / "urban-vpn" / SEED_AUTH_FILENAME)
            for sf in seed_candidates:
                if sf.is_file():
                    try:
                        sraw = json.loads(sf.read_text(encoding="utf-8"))
                        if isinstance(sraw, dict) and sraw.get("AUTH_ANONYMOUS_AUTH_TOKEN"):
                            return {"AUTH_ANONYMOUS_AUTH_TOKEN": str(sraw["AUTH_ANONYMOUS_AUTH_TOKEN"])}
                    except Exception:
                        pass
            return {}

    def save_raw_auth_token(self, raw_token: Any) -> bool:
        """Validate & save a user/browser-supplied Urban VPN anonymous auth token to Postgres + disk."""
        norm = normalize_auth_token_json(raw_token)
        if not norm:
            raise ValueError("Invalid Urban VPN auth token (expected token string or JSON object with 'value').")
        return self.save_auth_tokens({"AUTH_ANONYMOUS_AUTH_TOKEN": norm})

    def save_auth_tokens(self, tokens: Mapping[str, Any]) -> bool:
        """Persist Urban VPN anonymous auth/security tokens in Postgres + local file (never exposed publicly)."""
        clean: Dict[str, Any] = {}
        for k in ("AUTH_ANONYMOUS_AUTH_TOKEN", "AUTH_ANONYMOUS_SECURITY_TOKEN"):
            v = tokens.get(k) if isinstance(tokens, Mapping) else None
            if isinstance(v, str) and v.strip():
                clean[k] = v
            elif isinstance(v, dict) and v:
                clean[k] = json.dumps(v)
        if not clean.get("AUTH_ANONYMOUS_AUTH_TOKEN"):
            return False
        clean["updated_at"] = int(time.time())
        with self._lock:
            if self._pg is not None:
                try:
                    self._pg.set(VPN_AUTH_KV_KEY, clean)
                except Exception as exc:
                    logger.warning("[vpn-store] Failed saving VPN auth tokens to Postgres: %s", exc)
            try:
                self._data_dir.mkdir(parents=True, exist_ok=True)
                tmp = self._auth_file_path.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(clean), encoding="utf-8")
                os.replace(tmp, self._auth_file_path)
            except Exception:
                pass
        return True


# ================================================================
# Urban VPN Headless Automation Scripts (Verified on Urban VPN v5.16.0)
# ================================================================

DIRECT_CONNECT_JS = r"""
async ([targetName, targetCode, seedTokens]) => {
    if (typeof chrome === 'undefined' || !chrome.runtime || !chrome.runtime.connect) {
        return { ok: false, active: false, error: 'no_chrome_runtime' };
    }

    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

    // Restore persisted Urban VPN anonymous auth/security tokens before booting AuthSetupManager
    // so Heroku dyno restarts reuse the existing account instead of hitting 429 rate limits!
    try {
        if (seedTokens && typeof seedTokens === 'object' && chrome.storage && chrome.storage.local) {
            const existing = await new Promise((r) =>
                chrome.storage.local.get(['AUTH_ANONYMOUS_AUTH_TOKEN', 'AUTH_ANONYMOUS_SECURITY_TOKEN'], r)
            );
            const toSet = {};
            if (!existing.AUTH_ANONYMOUS_AUTH_TOKEN && seedTokens.AUTH_ANONYMOUS_AUTH_TOKEN) {
                toSet.AUTH_ANONYMOUS_AUTH_TOKEN = String(seedTokens.AUTH_ANONYMOUS_AUTH_TOKEN);
            }
            if (!existing.AUTH_ANONYMOUS_SECURITY_TOKEN && seedTokens.AUTH_ANONYMOUS_SECURITY_TOKEN) {
                toSet.AUTH_ANONYMOUS_SECURITY_TOKEN = String(seedTokens.AUTH_ANONYMOUS_SECURITY_TOKEN);
            }
            if (Object.keys(toSet).length > 0) {
                await new Promise((r) => chrome.storage.local.set(toSet, r));
            }
        }
    } catch (e) {}

    // Mirror Urban VPN's own LuigiPort.establish(): retry chrome.runtime.connect
    // until the service worker responds with Port.Greeting (handles slow SW wake-up on Heroku).
    const establishPort = async (maxAttempts = 24) => {
        for (let i = 0; i < maxAttempts; i++) {
            const portName = 'hl-autoconnect-' + Date.now() + '-' + i;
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
                const t = setTimeout(() => done(false), 180);
            });
            if (greeted) return { port, portName };
            try { port.disconnect(); } catch (e) {}
            await sleep(90);
        }
        return null;
    };

    const established = await establishPort(24);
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

    const readSavedTokens = async () => {
        try {
            if (chrome.storage && chrome.storage.local) {
                const st = await new Promise((r) =>
                    chrome.storage.local.get(['AUTH_ANONYMOUS_AUTH_TOKEN', 'AUTH_ANONYMOUS_SECURITY_TOKEN'], r)
                );
                const out = {};
                if (typeof st.AUTH_ANONYMOUS_AUTH_TOKEN === 'string' && st.AUTH_ANONYMOUS_AUTH_TOKEN) {
                    out.AUTH_ANONYMOUS_AUTH_TOKEN = st.AUTH_ANONYMOUS_AUTH_TOKEN;
                }
                if (typeof st.AUTH_ANONYMOUS_SECURITY_TOKEN === 'string' && st.AUTH_ANONYMOUS_SECURITY_TOKEN) {
                    out.AUTH_ANONYMOUS_SECURITY_TOKEN = st.AUTH_ANONYMOUS_SECURITY_TOKEN;
                }
                return out;
            }
        } catch (e) {}
        return {};
    };

    try {
        // STEP 1 (CRUCIAL): Call App.SetupTokens FIRST so BootManager runs setupAuthToken() +
        // setupSecurityToken() + httpInterceptor.setup() (required before App.InitPopup & Connect!).
        let tokResp = await sendPortMsg({ type: 'App.SetupTokens' }, 15000);
        let tokOk = Boolean(tokResp && tokResp.ok && tokResp.payload && tokResp.payload.success);
        let tokHttp = (tokResp && tokResp.payload && tokResp.payload.httpInfo && tokResp.payload.httpInfo.httpStatus) || 0;
        let directRegStatus = 0;

        if (!tokOk) {
            // Urban VPN's fallback domain (api-pro.falais.com) frequently returns HTTP 429 on shared
            // datacenter/Heroku IPs while its primary endpoint (api-pro.urban-vpn.com) returns HTTP 200!
            try {
                const regUrl = 'https://api-pro.urban-vpn.com/rest/v1/registrations/clientApps/URBAN_VPN_BROWSER_EXTENSION/users/anonymous';
                const rr = await fetch(regUrl, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        clientApp: { name: 'URBAN_VPN_BROWSER_EXTENSION', browser: 'CHROME' },
                    }),
                });
                directRegStatus = rr.status;
                if (rr.ok) {
                    const authObj = await rr.json();
                    if (authObj && authObj.value && chrome.storage && chrome.storage.local) {
                        await new Promise((r) =>
                            chrome.storage.local.set({ AUTH_ANONYMOUS_AUTH_TOKEN: JSON.stringify(authObj) }, r)
                        );
                        tokResp = await sendPortMsg({ type: 'App.SetupTokens' }, 15000);
                        tokOk = Boolean(tokResp && tokResp.ok && tokResp.payload && tokResp.payload.success);
                        tokHttp = (tokResp && tokResp.payload && tokResp.payload.httpInfo && tokResp.payload.httpInfo.httpStatus) || 0;
                    }
                }
            } catch (e) {}
        }

        // If Urban VPN rate-limited anonymous registration (HTTP 429) on this Heroku AWS IP,
        // stop immediately instead of hammering 429 again so the dashboard can auto-seed a token from the user's browser!
        if (!tokOk && (tokHttp === 429 || directRegStatus === 429)) {
            return {
                ok: false,
                active: false,
                error: 'registration_rate_limited_429',
                tok_ok: false,
                tok_http: tokHttp,
                reg_http: directRegStatus,
                st0_conn: '',
                locs_count: 0,
                matched: '',
                tokens: await readSavedTokens(),
            };
        }

        const st0 = await sendPortMsg({ type: 'LocationProcessor.GetState' }, 5000);
        const curConn = String((st0 && st0.payload && st0.payload.connection) || '').toUpperCase();
        if (curConn === 'CONNECTING' || curConn === 'DISCONNECTING') {
            await sendPortMsg({ type: 'LocationProcessor.Abort' }, 4000);
            await sleep(600);
        }

        const wantCode = String(targetCode || '').trim().toUpperCase();
        const wantName = String(targetName || '').trim().toLowerCase();
        let matchedLoc = null;
        let locsCount = 0;
        let policyAgreed = false;

        try {
            const initResp = await sendPortMsg({ type: 'App.InitPopup' }, 15000);
            const p = (initResp && initResp.payload) || {};
            const fields = (p && p.fields) || {};
            if (fields.hasPolicyAnswer && fields.hasPolicyAnswer.value === false) {
                await sendPortMsg({ type: 'Policy.SetAgree' }, 4000);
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

        const freshTokens = await readSavedTokens();

        if (candidates.length === 0) {
            return {
                ok: false,
                active: false,
                error: 'no_country_code',
                tok_ok: tokOk,
                tok_http: tokHttp,
                reg_http: directRegStatus,
                st0_conn: curConn,
                locs_count: locsCount,
                tokens: freshTokens,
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
            }, 24000);
            const active = await getProxyActive();
            attempts.push({ loc: locObj, ok: resp.ok, payload: resp.payload, error: resp.error || '', active });
            if (active || (resp && resp.ok && resp.payload === true)) {
                return {
                    ok: true,
                    active,
                    loc: locObj,
                    tok_ok: tokOk,
                    tok_http: tokHttp,
                    reg_http: directRegStatus,
                    st0_conn: curConn,
                    locs_count: locsCount,
                    matched: matchedLoc ? matchedLoc.code : '',
                    policy_agreed: policyAgreed,
                    resp_payload: resp.payload,
                    tokens: await readSavedTokens(),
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
            tok_ok: tokOk,
            tok_http: tokHttp,
            reg_http: directRegStatus,
            st0_conn: curConn,
            locs_count: locsCount,
            matched: matchedLoc ? matchedLoc.code : '',
            policy_agreed: policyAgreed,
            tokens: await readSavedTokens(),
            attempts,
        };
    } finally {
        try { port.disconnect(); } catch (e) {}
    }
}
"""

POPUP_INSPECT_JS = r"""
async (checkIp) => {
    let proxy_active = false;
    let proxy_mode = '';
    let proxy_control = '';
    let urban_connection = '';
    let loc_name = '';
    let loc_code = '';
    let exit_ip = '';
    let exit_cc = '';
    let exit_cn = '';

    try {
        if (typeof chrome !== 'undefined' && chrome.proxy && chrome.proxy.settings) {
            const p = await new Promise((r) => chrome.proxy.settings.get({}, r));
            proxy_mode = String((p && p.value && p.value.mode) || '');
            proxy_control = String((p && p.levelOfControl) || '');
            proxy_active = (
                (proxy_mode === 'fixed_servers' || proxy_mode === 'pac_script') &&
                (proxy_control === 'controlled_by_this_extension' || proxy_control === 'controlled_by_other_extensions')
            );
        }
    } catch (e) {}

    try {
        if (typeof chrome !== 'undefined' && chrome.storage && chrome.storage.local) {
            const st = await new Promise((r) => chrome.storage.local.get(['LOCATION_PROCESSOR_STATE'], r));
            let raw = st && st.LOCATION_PROCESSOR_STATE;
            if (typeof raw === 'string') {
                try { raw = JSON.parse(raw); } catch (e) {}
            }
            if (raw && typeof raw === 'object') {
                urban_connection = String(raw.connection || '').toUpperCase();
                if (raw.location && typeof raw.location === 'object') {
                    loc_name = String(raw.location.name || '');
                    loc_code = String(raw.location.code || '').toUpperCase();
                }
            }
        }
    } catch (e) {}

    if (checkIp && proxy_active) {
        const endpoints = ['https://api.country.is/', 'https://ipwho.is/'];
        for (const ep of endpoints) {
            try {
                const ctrl = new AbortController();
                const t = setTimeout(() => ctrl.abort(), 7000);
                const r = await fetch(ep, { cache: 'no-store', signal: ctrl.signal });
                clearTimeout(t);
                if (!r.ok) continue;
                const j = await r.json();
                const ip = String(j.ip || '').trim();
                const cc = String(j.country_code || (String(j.country || '').length === 2 ? j.country : '') || '').trim().toUpperCase();
                const cn = String(j.country || '').trim();
                if (ip) {
                    exit_ip = ip;
                    exit_cc = cc;
                    exit_cn = cn.length === 2 ? '' : cn;
                    break;
                }
            } catch (e) {}
        }
    }

    const isVis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
    };
    const playBtn = document.querySelector('button.play-button, .play-button');
    const locView = document.querySelector('.location-view__content, .location-view');
    const locNameEl = document.querySelector('.location-view__name');

    return {
        proxy_active,
        proxy_mode,
        proxy_control,
        urban_connection,
        location_name: (locNameEl ? (locNameEl.innerText || locNameEl.textContent || '').trim() : '') || loc_name,
        location_code: loc_code,
        exit_ip,
        exit_cc,
        exit_cn,
        has_play_button: Boolean(playBtn && isVis(playBtn)),
        has_location_view: Boolean(locView && isVis(locView)),
        is_playing: Boolean(playBtn && playBtn.classList.contains('play-button--playing')),
        is_loading: Boolean(playBtn && playBtn.classList.contains('play-button--loading')),
    };
}
"""

POPUP_UI_FALLBACK_JS = r"""
async ([candidates]) => {
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const isVis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
    };

    // 1. Dismiss consent if visible (never click Decline/Reject)
    for (let i = 0; i < 6; i++) {
        const playBtn = document.querySelector('button.play-button, .play-button');
        if (playBtn && isVis(playBtn)) break;
        const btns = Array.from(document.querySelectorAll('.consent-layout__action, button, [role="button"]')).filter(isVis);
        let clicked = false;
        for (const el of btns) {
            const txt = (el.innerText || el.textContent || '').trim().toLowerCase();
            if (!txt || txt.includes('decline') || txt.includes('reject')) continue;
            if (/^(accept|agree|agree\s*&\s*continue|continue|i agree|retry|ok|got it|start|next)$/.test(txt)) {
                el.click();
                clicked = true;
                break;
            }
        }
        await sleep(clicked ? 900 : 500);
    }

    const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const wants = (candidates || []).map(norm).filter(Boolean);

    // 2. Open country selector if current location doesn't match
    const locNameEl = document.querySelector('.location-view__name');
    const curName = norm(locNameEl ? (locNameEl.innerText || locNameEl.textContent) : '');
    const already = wants.some((w) => curName && (curName === w || curName.startsWith(w)));

    if (!already) {
        const trigger = document.querySelector('.location-view__content, .location-view, .location-view__content-dropdown');
        if (trigger && isVis(trigger)) {
            trigger.click();
            await sleep(600);
        }
        const input = document.querySelector('input.location-selector-input__native, input[placeholder*="Search" i]');
        if (input && isVis(input) && wants.length > 0) {
            input.focus();
            const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
            if (proto && proto.set) proto.set.call(input, candidates[0]);
            else input.value = candidates[0];
            input.dispatchEvent(new Event('input', { bubbles: true }));
            input.dispatchEvent(new Event('change', { bubbles: true }));
            await sleep(500);
        }
        const opts = Array.from(document.querySelectorAll('.selector-option, [class*="selector-option"], [role="option"]'))
            .filter((el) => isVis(el) && !el.classList.contains('selector-option--not-available'));
        const rows = opts.map((el) => {
            const n = el.querySelector('.selector-option__name') || el;
            const label = (n.innerText || n.textContent || '').replace(/\s+/g, ' ').trim();
            return { el, label, low: norm(label) };
        });
        const hit =
            rows.find((r) => wants.some((w) => r.low === w)) ||
            rows.find((r) => wants.some((w) => r.low.startsWith(w))) ||
            rows.find((r) => wants.some((w) => r.low.includes(w)));
        if (hit) {
            hit.el.scrollIntoView({ block: 'center' });
            hit.el.click();
            await sleep(1500);
        }
    }

    // 3. Strictly ONE click on Play button if not already playing/loading
    const playBtn = document.querySelector('button.play-button, .play-button');
    if (playBtn && isVis(playBtn) && !playBtn.classList.contains('play-button--playing') && !playBtn.classList.contains('play-button--loading')) {
        playBtn.click();
        return { clicked_play: true };
    }
    return { clicked_play: false, found_play: Boolean(playBtn && isVis(playBtn)) };
}
"""

SW_QUICK_CHECK_JS = r"""
async () => {
    let proxy_active = false;
    let proxy_mode = '';
    let loc_name = '';
    let loc_code = '';
    try {
        if (typeof chrome !== 'undefined' && chrome.proxy && chrome.proxy.settings) {
            const p = await new Promise((r) => chrome.proxy.settings.get({}, r));
            proxy_mode = String((p && p.value && p.value.mode) || '');
            const ctrl = String((p && p.levelOfControl) || '');
            proxy_active = (
                (proxy_mode === 'fixed_servers' || proxy_mode === 'pac_script') &&
                (ctrl === 'controlled_by_this_extension' || ctrl === 'controlled_by_other_extensions')
            );
        }
    } catch (e) {}
    try {
        if (typeof chrome !== 'undefined' && chrome.storage && chrome.storage.local) {
            const st = await new Promise((r) => chrome.storage.local.get(['LOCATION_PROCESSOR_STATE'], r));
            let raw = st && st.LOCATION_PROCESSOR_STATE;
            if (typeof raw === 'string') {
                try { raw = JSON.parse(raw); } catch (e) {}
            }
            if (raw && raw.location && typeof raw.location === 'object') {
                loc_name = String(raw.location.name || '');
                loc_code = String(raw.location.code || '').toUpperCase();
            }
        }
    } catch (e) {}
    return { proxy_active, proxy_mode, loc_name, loc_code };
}
"""


def _detect_extension_id(context: Any, fallback_id: str = URBAN_VPN_EXT_ID) -> str:
    """Detect Urban VPN extension ID from Playwright service workers (or canonical fallback)."""
    try:
        for sw in getattr(context, "service_workers", []) or []:
            m = re.match(r"^chrome-extension://([a-p]{32})/", str(getattr(sw, "url", "") or ""))
            if m:
                return m.group(1)
    except Exception:
        pass
    return fallback_id


def _close_stray_urban_tabs(context: Any, keep_page: Optional[Any] = None) -> None:
    """Close any urban-vpn.com thank-you/onboarding tabs opened on first load."""
    try:
        for pg in list(getattr(context, "pages", []) or []):
            if pg is keep_page:
                continue
            try:
                u = str(pg.url or "").lower()
                if "urban-vpn.com/thank-you" in u or "falais.com/rest/v1/redirect" in u:
                    pg.close()
            except Exception:
                pass
    except Exception:
        pass


def inspect_urban_vpn_on_context(
    context: Any,
    *,
    ext_id: str = URBAN_VPN_EXT_ID,
    check_ip: bool = False,
) -> Dict[str, Any]:
    """Quickly inspect live Urban VPN connection state via service worker (or popup fallback)."""
    resolved_id = _detect_extension_id(context, ext_id)
    # Fast ~15ms check via service worker if awake and no IP fetch needed
    if not check_ip:
        try:
            for sw in getattr(context, "service_workers", []) or []:
                if f"chrome-extension://{resolved_id}/" in str(getattr(sw, "url", "") or ""):
                    data = sw.evaluate(SW_QUICK_CHECK_JS)
                    if isinstance(data, dict):
                        cname, ccode = normalize_country(data.get("loc_name", ""), data.get("loc_code", ""))
                        return {
                            "connected": bool(data.get("proxy_active")),
                            "proxy_active": bool(data.get("proxy_active")),
                            "proxy_mode": str(data.get("proxy_mode") or ""),
                            "country": cname,
                            "country_code": ccode,
                            "ip": "",
                            "extension_id": resolved_id,
                            "checked_at": time.time(),
                        }
        except Exception:
            pass

    popup_page = None
    try:
        popup_page = context.new_page()
        popup_page.goto(f"chrome-extension://{resolved_id}/{URBAN_VPN_POPUP_PATH}", wait_until="domcontentloaded", timeout=15000)
        data = popup_page.evaluate(POPUP_INSPECT_JS, bool(check_ip)) or {}
        cname, ccode = normalize_country(
            data.get("exit_cn") or data.get("location_name", ""),
            data.get("exit_cc") or data.get("location_code", ""),
        )
        return {
            "connected": bool(data.get("proxy_active")),
            "proxy_active": bool(data.get("proxy_active")),
            "proxy_mode": str(data.get("proxy_mode") or ""),
            "country": cname,
            "country_code": ccode,
            "ip": str(data.get("exit_ip") or ""),
            "extension_id": resolved_id,
            "checked_at": time.time(),
        }
    except Exception as exc:
        return {
            "connected": False,
            "proxy_active": False,
            "country": "",
            "country_code": "",
            "ip": "",
            "extension_id": resolved_id,
            "error": str(exc),
            "checked_at": time.time(),
        }
    finally:
        if popup_page is not None:
            try:
                popup_page.close()
            except Exception:
                pass


def connect_urban_vpn_on_context(
    context: Any,
    country_name: str,
    country_code: str = "",
    *,
    ext_id: str = URBAN_VPN_EXT_ID,
    keep_page: Optional[Any] = None,
    timeout: float = 65.0,
    vpn_store: Optional[VPNConfigStore] = None,
) -> Dict[str, Any]:
    """Connect Urban VPN inside a Playwright persistent BrowserContext to ANY country."""
    cname, ccode = normalize_country(country_name, country_code)
    target_label = cname or country_name
    candidates = search_candidates_for_country(target_label, ccode)
    started = time.monotonic()
    steps: List[str] = []

    seed_tokens: Dict[str, str] = {}
    if vpn_store is not None:
        try:
            seed_tokens = vpn_store.load_auth_tokens()
        except Exception:
            seed_tokens = {}

    # Wait briefly for Urban VPN's MV3 service worker to register on fresh boot
    resolved_id = _detect_extension_id(context, ext_id)
    sw_wait_end = time.monotonic() + 5.0
    while time.monotonic() < sw_wait_end:
        sws = getattr(context, "service_workers", []) or []
        if any("chrome-extension://" in str(getattr(sw, "url", "")) for sw in sws):
            resolved_id = _detect_extension_id(context, resolved_id)
            break
        time.sleep(0.25)

    boot_url = f"chrome-extension://{resolved_id}/{URBAN_VPN_BOOT_PATH}"
    popup_url = f"chrome-extension://{resolved_id}/{URBAN_VPN_POPUP_PATH}"
    popup_page = None
    last_error = ""
    rate_limited_429 = False

    try:
        _close_stray_urban_tabs(context, keep_page=keep_page)
        # Open manifest.json first (has full chrome.runtime/storage/proxy APIs without Vue auto-firing
        # duplicate App.SetupTokens calls before our persisted tokens are injected!).
        popup_page = context.new_page()
        popup_page.goto(boot_url, wait_until="domcontentloaded", timeout=20000)
        steps.append(f"opened_ext:{resolved_id}")
        time.sleep(1.0)

        connected_ok = False

        # Strategy 1 (Primary): Direct official MarioPort App.SetupTokens + LocationProcessor.Connect
        for p_try in range(1, 3):
            if p_try > 1 and time.monotonic() > started + timeout - 12.0:
                break
            try:
                port_res = popup_page.evaluate(DIRECT_CONNECT_JS, [target_label, ccode, seed_tokens]) or {}
            except Exception as exc:
                last_error = str(exc)
                steps.append(f"m{p_try}:port_err:{last_error[:70]}")
                time.sleep(1.2)
                continue

            # Persist fresh anonymous auth/security tokens to Postgres immediately (never exposed publicly)
            fresh_tokens = port_res.get("tokens")
            if vpn_store is not None and isinstance(fresh_tokens, dict) and fresh_tokens.get("AUTH_ANONYMOUS_AUTH_TOKEN"):
                try:
                    vpn_store.save_auth_tokens(fresh_tokens)
                    seed_tokens = dict(fresh_tokens)
                except Exception:
                    pass

            err_str = str(port_res.get("error") or "")
            if err_str:
                last_error = err_str
            steps.append(
                f"m{p_try}:port(ok={port_res.get('ok')},active={port_res.get('active')},"
                f"tok={port_res.get('tok_ok')}/{port_res.get('tok_http', 0)}/{port_res.get('reg_http', 0)},"
                f"st0={port_res.get('st0_conn', '')},locs={port_res.get('locs_count', 0)},"
                f"match={port_res.get('matched', '')},err={err_str})"
            )
            if err_str == "registration_rate_limited_429":
                rate_limited_429 = True
                break
            if port_res.get("active") or port_res.get("ok"):
                # Confirm chrome.proxy stays active for 3.0s
                time.sleep(3.0)
                chk = popup_page.evaluate(POPUP_INSPECT_JS, False) or {}
                if chk.get("proxy_active"):
                    connected_ok = True
                    last_error = ""
                    steps.append(f"m{p_try}:port_connected_stable")
                    break
                steps.append(f"m{p_try}:port_bounced")
            time.sleep(1.2)

        # Strategy 2 (Fallback): Single-click Popup UI automation (skip when registration returned 429)
        if not connected_ok and not rate_limited_429 and time.monotonic() < started + timeout - 10.0:
            try:
                popup_page.goto(popup_url, wait_until="domcontentloaded", timeout=20000)
                time.sleep(1.5)
                ui_res = popup_page.evaluate(POPUP_UI_FALLBACK_JS, [candidates]) or {}
                steps.append(f"ui_fallback:{ui_res}")
                deadline = min(started + timeout, time.monotonic() + 16.0)
                while time.monotonic() < deadline:
                    chk = popup_page.evaluate(POPUP_INSPECT_JS, False) or {}
                    if chk.get("proxy_active"):
                        time.sleep(3.0)
                        chk2 = popup_page.evaluate(POPUP_INSPECT_JS, False) or {}
                        if chk2.get("proxy_active"):
                            connected_ok = True
                            last_error = ""
                            steps.append("ui_connected_stable")
                            break
                    time.sleep(1.0)
            except Exception as exc:
                last_error = str(exc)
                steps.append(f"ui_err:{last_error[:70]}")

        # Final live verification (including exit IP through the VPN tunnel)
        final_chk = popup_page.evaluate(POPUP_INSPECT_JS, True) or {}
        is_connected = bool(connected_ok or final_chk.get("proxy_active"))
        final_cn, final_cc = normalize_country(
            final_chk.get("exit_cn") or final_chk.get("location_name") or target_label,
            final_chk.get("exit_cc") or final_chk.get("location_code") or ccode,
        )
        final_ip = str(final_chk.get("exit_ip") or "")

        if is_connected:
            logger.info(
                "[vpn] Headless Urban VPN connected to %s (%s) IP=%s steps=%s",
                final_cn or target_label,
                final_cc or ccode or "?",
                final_ip or "verifying",
                steps,
            )
        else:
            if not last_error:
                last_error = f"Urban VPN failed to connect to {target_label} within timeout."
            logger.warning("[vpn] Headless Urban VPN failed for %s: %s steps=%s", target_label, last_error, steps)

        return {
            "ok": is_connected,
            "connected": is_connected,
            "proxy_active": bool(final_chk.get("proxy_active")),
            "target_country": target_label,
            "target_country_code": ccode,
            "country": (final_cn or target_label) if is_connected else "",
            "country_code": (final_cc or ccode) if is_connected else "",
            "ip": final_ip,
            "extension_id": resolved_id,
            "steps": steps,
            "last_step": steps[-1] if steps else "",
            "error": "" if is_connected else last_error,
            "checked_at": time.time(),
        }
    except Exception as exc:
        err = str(exc)
        logger.warning("[vpn] Headless Urban VPN exception for %s: %s steps=%s", target_label, err, steps)
        return {
            "ok": False,
            "connected": False,
            "proxy_active": False,
            "target_country": target_label,
            "target_country_code": ccode,
            "country": "",
            "country_code": "",
            "ip": "",
            "extension_id": resolved_id,
            "steps": steps,
            "last_step": steps[-1] if steps else "",
            "error": err,
            "checked_at": time.time(),
        }
    finally:
        if popup_page is not None:
            try:
                popup_page.close()
            except Exception:
                pass
        _close_stray_urban_tabs(context, keep_page=keep_page)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Urban VPN headless extension installer for metaai-api.")
    parser.add_argument("action", choices=("install",))
    parser.add_argument("--dir", default=os.getenv("VPN_EXTENSION_DIR", "/opt/urban-vpn"))
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "install":
        dest = download_and_unpack_urban_vpn(Path(args.dir), force=args.force)
        print(f"[vpn] Urban VPN ready at {dest}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
