"""Persistent runtime cookie and configuration storage for MetaAI API server.

Supports:
- Environment variables (META_AI_DATR, META_AI_ECTO_1_SESS, META_AI_ABRA_SESS, META_AI_ACCESS_TOKEN)
- Runtime updates via API/dashboard persisted to PostgreSQL (Heroku DATABASE_URL)
  or local JSON file fallback (DATA_DIR/cookies.json)
- Raw Cookie header string and browser extension JSON cookie parsing
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from .utils import (
    logger,
    mask_secret,
    parse_cookie_string,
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

    def _env_cookies(self) -> Dict[str, str]:
        raw: Dict[str, str] = {}
        for env_key, cookie_name in (
            ("META_AI_DATR", "datr"),
            ("META_AI_ECTO_1_SESS", "ecto_1_sess"),
            ("META_AI_ABRA_SESS", "abra_sess"),
        ):
            val = (self._env.get(env_key) or "").strip()
            if val:
                raw[cookie_name] = val
        return sanitize_cookies(raw)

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
                self._saved_record = {
                    "from_api": True,
                    "cookies": sanitize_cookies(record.get("cookies")),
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
        """Return effective cookies, access_token, source, and updated_at."""
        with self._lock:
            env_cookies = self._env_cookies()
            env_token = self._env_access_token()

            if self._saved_record and self._saved_record.get("from_api"):
                merged = dict(env_cookies)
                merged.update(self._saved_record.get("cookies") or {})
                merged = sanitize_cookies(merged)
                token = self._saved_record.get("access_token") or env_token
                return {
                    "cookies": merged,
                    "access_token": token or None,
                    "source": "api",
                    "updated_at": self._saved_record.get("updated_at") or 0,
                }

            if env_cookies:
                return {
                    "cookies": env_cookies,
                    "access_token": env_token or None,
                    "source": "env",
                    "updated_at": 0,
                }

            return {
                "cookies": {},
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
        datr: Optional[str] = None,
        ecto_1_sess: Optional[str] = None,
        abra_sess: Optional[str] = None,
        access_token: Optional[str] = None,
        cookie_string: Optional[str] = None,
        extra_cookies: Optional[Dict[str, str]] = None,
        replace: bool = False,
    ) -> Dict[str, Any]:
        """Update and persist Meta AI cookies at runtime."""
        with self._lock:
            current = {} if replace else dict(self.get_active()["cookies"])
            current_token = "" if replace else str(self.get_active().get("access_token") or "")

            if cookie_string and cookie_string.strip():
                current.update(parse_cookie_string(cookie_string))
            if extra_cookies:
                current.update(sanitize_cookies(extra_cookies))
            if datr is not None and datr.strip():
                current["datr"] = datr.strip()
            if ecto_1_sess is not None and ecto_1_sess.strip():
                current["ecto_1_sess"] = ecto_1_sess.strip()
            if abra_sess is not None:
                if abra_sess.strip():
                    current["abra_sess"] = abra_sess.strip()
                else:
                    current.pop("abra_sess", None)

            cleaned = sanitize_cookies(current)
            if not cleaned.get("datr") or not cleaned.get("ecto_1_sess"):
                raise ValueError(
                    "Both 'datr' and 'ecto_1_sess' cookies are required (either as fields or inside cookie_string)."
                )

            next_token = current_token
            if access_token is not None:
                next_token = access_token.strip()

            record = {
                "from_api": True,
                "cookies": cleaned,
                "access_token": next_token,
                "updated_at": int(time.time() * 1000),
            }
            self._persist(record)
            self._saved_record = record
            return self.get_public_status()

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
        token = active.get("access_token") or ""
        return {
            "configured": bool(cookies.get("datr") and cookies.get("ecto_1_sess")),
            "source": active["source"],
            "storage_backend": self._backend_name,
            "has_datr": bool(cookies.get("datr")),
            "datr_hint": mask_secret(cookies.get("datr")),
            "has_ecto_1_sess": bool(cookies.get("ecto_1_sess")),
            "ecto_1_sess_hint": mask_secret(cookies.get("ecto_1_sess")),
            "has_abra_sess": bool(cookies.get("abra_sess")),
            "abra_sess_hint": mask_secret(cookies.get("abra_sess")),
            "has_access_token": bool(token),
            "access_token_hint": mask_secret(token),
            "cookie_names": sorted(cookies.keys()),
            "updated_at": active["updated_at"],
        }
