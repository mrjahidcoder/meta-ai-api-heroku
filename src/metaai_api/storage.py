"""Persistent runtime cookie and configuration storage for MetaAI API server.

Supports:
- Cookie-Editor / EditThisCookie JSON arrays (preserving domain, path, httpOnly,
  secure, sameSite, expires for Playwright)
- Environment variables: META_AI_COOKIES_JSON, META_AI_COOKIES_B64, META_AI_COOKIES,
  or individual META_AI_DATR, META_AI_ECTO_1_SESS, META_AI_ABRA_SESS, META_AI_ACCESS_TOKEN
- Runtime updates via API/dashboard persisted to PostgreSQL (Heroku DATABASE_URL)
  or local JSON file fallback (DATA_DIR/cookies.json)
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from .utils import (
    HTTP_ONLY_DEFAULTS,
    build_default_cookie_records,
    filter_meta_browser_cookies,
    get_cookie_records_from_env,
    is_meta_ai_domain,
    logger,
    mask_secret,
    normalize_playwright_cookie,
    parse_cookie_records,
    sanitize_cookies,
)

try:
    import psycopg2
except ImportError:
    psycopg2 = None

KV_KEY = "metaai_cookies"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS metaai_kv (
    key TEXT PRIMARY KEY,
    data_json TEXT NOT NULL,
    updated_at BIGINT NOT NULL
);
"""


def _normalize_pg_dsn(database_url: str, env: Mapping[str, str]) -> str:
    """Normalize Heroku postgres:// URL and configure SSL mode safely."""
    raw = database_url.strip()
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://"):]

    parsed = urlparse(raw)
    if parsed.scheme != "postgresql" or not parsed.hostname:
        raise ValueError("DATABASE_URL must be a valid postgres:// or postgresql:// URL.")

    qs = parse_qs(parsed.query, keep_blank_values=True)
    host = parsed.hostname.lower()
    is_local = host in ("localhost", "127.0.0.1", "::1")
    db_ssl_env = str(env.get("DB_SSL", "")).strip().lower()

    if "sslmode" not in qs:
        if db_ssl_env in ("false", "0", "disable") or (is_local and db_ssl_env not in ("true", "1", "require")):
            qs["sslmode"] = ["disable"]
        else:
            qs["sslmode"] = ["require"]

    new_query = urlencode(qs, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


class _PostgresKv:
    """Lightweight PostgreSQL key-value store for Heroku persistence."""

    def __init__(self, database_url: str, env: Mapping[str, str]):
        if psycopg2 is None:
            raise RuntimeError("psycopg2 is not installed.")
        self._dsn = _normalize_pg_dsn(database_url, env)
        self._init_schema()

    def _connect(self):
        return psycopg2.connect(self._dsn, connect_timeout=10)

    def _init_schema(self) -> None:
        last_err: Optional[Exception] = None
        for attempt in range(1, 4):
            try:
                with self._connect() as conn:
                    with conn.cursor() as cur:
                        cur.execute(SCHEMA_SQL)
                return
            except Exception as exc:
                last_err = exc
                logger.warning("[pg] init schema attempt %d/3 failed: %s", attempt, exc)
                if attempt < 3:
                    time.sleep(1.0 * attempt)
        if last_err:
            raise last_err

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT data_json FROM metaai_kv WHERE key = %s", (key,))
                row = cur.fetchone()
                if not row or not isinstance(row[0], str):
                    return None
                try:
                    data = json.loads(row[0])
                    return data if isinstance(data, dict) else None
                except ValueError:
                    return None

    def set(self, key: str, value: Dict[str, Any]) -> None:
        payload = json.dumps(value)
        now_ms = int(time.time() * 1000)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO metaai_kv (key, data_json, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (key)
                    DO UPDATE SET data_json = EXCLUDED.data_json, updated_at = EXCLUDED.updated_at
                    """,
                    (key, payload, now_ms),
                )

    def delete(self, key: str) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM metaai_kv WHERE key = %s", (key,))


def _merge_cookie_records(
    base_records: List[Dict[str, Any]],
    override_records: List[Dict[str, Any]],
) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for raw in base_records:
        rec = normalize_playwright_cookie(raw)
        if rec:
            by_key[(rec["domain"], rec["name"])] = rec
    for raw in override_records:
        rec = normalize_playwright_cookie(raw)
        if rec:
            by_key[(rec["domain"], rec["name"])] = rec
    merged_records = list(by_key.values())
    cookies_map: Dict[str, str] = {}
    for rec in merged_records:
        if not is_meta_ai_domain(rec.get("domain")):
            cookies_map[rec["name"]] = rec["value"]
    for rec in merged_records:
        if is_meta_ai_domain(rec.get("domain")):
            cookies_map[rec["name"]] = rec["value"]
    return cookies_map, merged_records


def _sanitize_origins(origins: Any, max_bytes: int = 256 * 1024) -> List[Dict[str, Any]]:
    """Keep only Meta AI localStorage origins, bounded in size for fast Postgres persistence."""
    if not isinstance(origins, list):
        return []
    out: List[Dict[str, Any]] = []
    used = 0
    for item in origins:
        if not isinstance(item, dict):
            continue
        origin = str(item.get("origin") or "").strip()
        if not origin.startswith("https://") or not any(
            h in origin.lower() for h in ("meta.ai", "meta.com")
        ):
            continue
        ls_raw = item.get("localStorage")
        if not isinstance(ls_raw, list):
            continue
        clean_ls: List[Dict[str, str]] = []
        for entry in ls_raw:
            if not isinstance(entry, dict):
                continue
            k = entry.get("name")
            v = entry.get("value")
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            entry_size = len(k) + len(v)
            if entry_size > 32768 or used + entry_size > max_bytes:
                continue
            clean_ls.append({"name": k, "value": v})
            used += entry_size
        if clean_ls:
            out.append({"origin": origin, "localStorage": clean_ls})
    return out


def _cookie_records_fingerprint(records: List[Dict[str, Any]], origins: Optional[List[Dict[str, Any]]] = None) -> str:
    pairs = sorted(
        (str(r.get("domain", "")), str(r.get("name", "")), str(r.get("value", "")))
        for r in records
    )
    orig_count = sum(len(o.get("localStorage") or []) for o in (origins or []) if isinstance(o, dict))
    return json.dumps([pairs, orig_count], separators=(",", ":"))


class CookieStore:
    """Manages Meta AI cookies across env vars, local disk, and optional PostgreSQL."""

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
        self._file_path = self._data_dir / "cookies.json"
        self._pg = pg_kv
        self._backend_name = "postgres" if pg_kv is not None else "file"

        if self._pg is None:
            database_url = (self._env.get("DATABASE_URL") or "").strip()
            if database_url:
                try:
                    self._pg = _PostgresKv(database_url, self._env)
                    self._backend_name = "postgres"
                    logger.info("[storage] Using PostgreSQL persistence for cookies.")
                except Exception as exc:
                    logger.warning("[storage] PostgreSQL unavailable (%s); falling back to file storage.", exc)
                    self._pg = None
                    self._backend_name = "file"

        self._saved_record: Optional[Dict[str, Any]] = None
        self._load_persisted()

    @property
    def backend_name(self) -> str:
        return self._backend_name

    def _env_cookies_and_records(self) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
        return get_cookie_records_from_env(self._env)

    def _env_access_token(self) -> str:
        return (self._env.get("META_AI_ACCESS_TOKEN") or "").strip()

    def _load_persisted(self) -> None:
        with self._lock:
            record = None
            if self._pg is not None:
                try:
                    record = self._pg.get(KV_KEY)
                except Exception as exc:
                    logger.warning("[storage] Failed loading cookies from PostgreSQL: %s", exc)
            if record is None and self._file_path.exists():
                try:
                    raw = json.loads(self._file_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        record = raw
                except Exception as exc:
                    logger.warning("[storage] Failed loading cookies from %s: %s", self._file_path, exc)
            if isinstance(record, dict) and record.get("from_api"):
                raw_recs = record.get("cookie_records")
                if isinstance(raw_recs, list) and raw_recs:
                    c_map, c_recs = parse_cookie_records(raw_recs)
                else:
                    c_map = sanitize_cookies(record.get("cookies"))
                    c_recs = build_default_cookie_records(c_map)
                self._saved_record = {
                    "from_api": True,
                    "source": str(record.get("source") or "api"),
                    "cookies": c_map,
                    "cookie_records": c_recs,
                    "origins": _sanitize_origins(record.get("origins")),
                    "access_token": str(record.get("access_token") or "").strip(),
                    "updated_at": int(record.get("updated_at") or 0),
                }
            else:
                self._saved_record = None

    def _persist(self, record: Optional[Dict[str, Any]]) -> None:
        if record is None:
            if self._pg is not None:
                try:
                    self._pg.delete(KV_KEY)
                except Exception as exc:
                    logger.warning("[storage] Failed deleting cookies from PostgreSQL: %s", exc)
            try:
                if self._file_path.exists():
                    self._file_path.unlink()
            except Exception:
                pass
            return

        if self._pg is not None:
            self._pg.set(KV_KEY, record)

        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self._file_path.with_suffix(f".{os.getpid()}.tmp")
            tmp_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
            os.replace(tmp_path, self._file_path)
        except Exception as exc:
            if self._pg is None:
                raise RuntimeError(f"Failed to persist cookies to disk: {exc}") from exc
            logger.warning("[storage] Could not mirror cookies to local file: %s", exc)

    def get_active(self) -> Dict[str, Any]:
        """Return effective cookies map, Playwright cookie_records, access_token, source, and updated_at."""
        with self._lock:
            env_cookies, env_records = self._env_cookies_and_records()
            env_token = self._env_access_token()

            if self._saved_record and self._saved_record.get("from_api"):
                saved_recs = self._saved_record.get("cookie_records") or build_default_cookie_records(
                    self._saved_record.get("cookies") or {}
                )
                cookies_map, merged_records = _merge_cookie_records(env_records, saved_recs)
                token = self._saved_record.get("access_token") or env_token
                return {
                    "cookies": cookies_map,
                    "cookie_records": merged_records,
                    "origins": list(self._saved_record.get("origins") or []),
                    "access_token": token or None,
                    "source": str(self._saved_record.get("source") or "api"),
                    "updated_at": self._saved_record.get("updated_at") or 0,
                }

            if env_cookies:
                return {
                    "cookies": env_cookies,
                    "cookie_records": env_records,
                    "origins": [],
                    "access_token": env_token or None,
                    "source": "env",
                    "updated_at": 0,
                }

            return {
                "cookies": {},
                "cookie_records": [],
                "origins": [],
                "access_token": env_token or None,
                "source": "none",
                "updated_at": 0,
            }

    def is_configured(self) -> bool:
        cookies = self.get_active()["cookies"]
        return bool(cookies.get("datr") and cookies.get("ecto_1_sess"))

    def update(
        self,
        *,
        cookies: Any = None,
        datr: Optional[str] = None,
        ecto_1_sess: Optional[str] = None,
        abra_sess: Optional[str] = None,
        access_token: Optional[str] = None,
        cookie_string: Optional[str] = None,
        extra_cookies: Optional[Dict[str, str]] = None,
        replace: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Update and persist Meta AI cookies (supports full Cookie-Editor JSON arrays)."""
        with self._lock:
            # If caller passes a full cookie array, replace stale cookie metadata by default
            is_full_export = isinstance(cookies, list) or (
                isinstance(cookie_string, str) and cookie_string.strip().startswith("[")
            )
            should_replace = is_full_export if replace is None else bool(replace)

            active = self.get_active()
            base_records: List[Dict[str, Any]] = [] if should_replace else list(active.get("cookie_records") or [])
            current_token = "" if should_replace else str(active.get("access_token") or "")

            override_records: List[Dict[str, Any]] = []
            if cookies is not None:
                _, recs = parse_cookie_records(cookies)
                override_records.extend(recs)
            if cookie_string and cookie_string.strip():
                _, recs = parse_cookie_records(cookie_string)
                override_records.extend(recs)
            if extra_cookies:
                override_records.extend(build_default_cookie_records(extra_cookies))

            cookies_map, merged_records = _merge_cookie_records(base_records, override_records)

            def _set_single(name: str, val: Optional[str], allow_delete: bool = False):
                nonlocal cookies_map, merged_records
                if val is None:
                    return
                cleaned_val = val.strip()
                if not cleaned_val:
                    if allow_delete:
                        merged_records = [r for r in merged_records if r["name"] != name]
                        cookies_map.pop(name, None)
                    return
                updated_existing = False
                for r in merged_records:
                    if r["name"] == name:
                        r["value"] = cleaned_val
                        updated_existing = True
                if not updated_existing:
                    merged_records.append({
                        "name": name,
                        "value": cleaned_val,
                        "domain": ".meta.ai",
                        "path": "/",
                        "httpOnly": name in HTTP_ONLY_DEFAULTS,
                        "secure": True,
                        "sameSite": "Lax",
                    })
                cookies_map[name] = cleaned_val

            _set_single("datr", datr, allow_delete=False)
            _set_single("ecto_1_sess", ecto_1_sess, allow_delete=False)
            _set_single("abra_sess", abra_sess, allow_delete=True)

            if not cookies_map.get("datr") or not cookies_map.get("ecto_1_sess"):
                raise ValueError(
                    "Both 'datr' and 'ecto_1_sess' cookies are required (inside JSON array, cookie_string, or fields)."
                )

            next_token = current_token
            if access_token is not None:
                next_token = access_token.strip()

            record = {
                "from_api": True,
                "source": "api",
                "cookies": cookies_map,
                "cookie_records": merged_records,
                "origins": [] if should_replace else list((self._saved_record or {}).get("origins") or []),
                "access_token": next_token,
                "updated_at": int(time.time() * 1000),
            }
            self._persist(record)
            self._saved_record = record
            return self.get_public_status()

    def save_browser_session(
        self,
        raw_cookies: List[Dict[str, Any]],
        *,
        origins: Optional[List[Dict[str, Any]]] = None,
        source: str = "login",
        only_if_changed: bool = False,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Persist cookies & localStorage captured directly from the live Playwright browser.

        Returns (saved_now, public_status). Refuses to overwrite a valid saved session
        unless both Meta AI 'datr' and 'ecto_1_sess' cookies are present.
        """
        with self._lock:
            cookies_map, filtered_records = filter_meta_browser_cookies(raw_cookies)
            if not cookies_map.get("datr") or not cookies_map.get("ecto_1_sess"):
                return False, self.get_public_status()

            clean_origins = _sanitize_origins(origins)
            if only_if_changed and self._saved_record:
                prev_fp = _cookie_records_fingerprint(
                    self._saved_record.get("cookie_records") or [],
                    self._saved_record.get("origins") or [],
                )
                next_fp = _cookie_records_fingerprint(filtered_records, clean_origins)
                if prev_fp == next_fp:
                    return False, self.get_public_status()

            current_token = str((self._saved_record or {}).get("access_token") or self._env_access_token() or "")
            eff_source = source if source in ("login", "api") else "login"
            if only_if_changed and self._saved_record and self._saved_record.get("source"):
                eff_source = str(self._saved_record["source"])

            record = {
                "from_api": True,
                "source": eff_source,
                "cookies": cookies_map,
                "cookie_records": filtered_records,
                "origins": clean_origins or list((self._saved_record or {}).get("origins") or []),
                "access_token": current_token,
                "updated_at": int(time.time() * 1000),
            }
            self._persist(record)
            self._saved_record = record
            return True, self.get_public_status()

    def clear_saved(self) -> Dict[str, Any]:
        """Clear runtime API-saved cookies (reverts to env vars if set)."""
        with self._lock:
            self._persist(None)
            self._saved_record = None
            return self.get_public_status()

    def get_public_status(self) -> Dict[str, Any]:
        """Return safe masked status without leaking raw secret values."""
        active = self.get_active()
        cookies = active["cookies"]
        records = active.get("cookie_records") or []
        token = active.get("access_token") or ""

        ecto_expires = None
        for rec in records:
            if rec.get("name") == "ecto_1_sess" and rec.get("expires"):
                ecto_expires = int(float(rec["expires"]))
                break

        return {
            "configured": bool(cookies.get("datr") and cookies.get("ecto_1_sess")),
            "source": active["source"],
            "storage_backend": self._backend_name,
            "cookie_count": len(records) or len(cookies),
            "has_datr": bool(cookies.get("datr")),
            "datr_hint": mask_secret(cookies.get("datr")),
            "has_ecto_1_sess": bool(cookies.get("ecto_1_sess")),
            "ecto_1_sess_hint": mask_secret(cookies.get("ecto_1_sess")),
            "ecto_1_sess_expires_at": ecto_expires,
            "has_abra_sess": bool(cookies.get("abra_sess")),
            "abra_sess_hint": mask_secret(cookies.get("abra_sess")),
            "has_access_token": bool(token),
            "access_token_hint": mask_secret(token),
            "cookie_names": sorted(cookies.keys()),
            "updated_at": active["updated_at"],
        }
