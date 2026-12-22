import base64
import hashlib
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken

PRIMARY_AUTH_COOKIE_NAMES = frozenset({"ecto_1_sess", "abra_sess"})
SECONDARY_AUTH_COOKIE_NAMES = frozenset({"datr"})
AUTH_COOKIE_NAMES = PRIMARY_AUTH_COOKIE_NAMES | SECONDARY_AUTH_COOKIE_NAMES
ALLOWED_DOMAIN_SUFFIXES = ("meta.ai", "meta.com", "facebook.com", "instagram.com", "fbcdn.net")
ALLOWED_SAMESITE = frozenset({"Strict", "Lax", "None"})
_SIGNED_OUT_HOST_PATHS = (
    ("facebook.com", "/login"),
    ("facebook.com", "/checkpoint"),
    ("auth.meta.com", "/"),
    ("instagram.com", "/accounts/login"),
)


def is_meta_ai_domain(domain: str) -> bool:
    clean = str(domain or "").strip().lower().lstrip(".")
    return clean == "meta.ai" or clean.endswith(".meta.ai")


def _normalize_partition_key(raw_pk: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw_pk, dict):
        return None
    top_site = raw_pk.get("topLevelSite")
    if not isinstance(top_site, str):
        return None
    top_site = top_site.strip()
    if not top_site.startswith(("https://", "http://")):
        return None
    has_cross = raw_pk.get("hasCrossSiteAncestor")
    return {
        "topLevelSite": top_site,
        "hasCrossSiteAncestor": bool(has_cross) if isinstance(has_cross, bool) else False,
    }


def filter_meta_cookies(cookies: List[Dict[str, Any]], drop_expired: bool = True) -> List[Dict[str, Any]]:
    """Normalize and filter cookies strictly to Meta AI / Meta / Facebook / Instagram domains."""
    now = time.time()
    deduped: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for c in cookies:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        value = c.get("value")
        raw_domain = str(c.get("domain") or "").strip()
        domain_clean = raw_domain.lower().lstrip(".")
        if not name or value is None or not domain_clean:
            continue
        if not any(domain_clean == s or domain_clean.endswith("." + s) for s in ALLOWED_DOMAIN_SUFFIXES):
            continue
        path = str(c.get("path") or "/")
        if not path.startswith("/"):
            path = "/"
        secure = bool(c.get("secure", False))
        domain_out = raw_domain
        if name.startswith("__Host-"):
            if path != "/":
                continue
            domain_out = domain_clean
            secure = True
        elif name.startswith("__Secure-"):
            secure = True

        is_session = bool(c.get("session", False))
        exp = c.get("expires", c.get("expirationDate"))
        exp_val: Optional[float] = None
        if not is_session and isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0:
            if drop_expired and exp <= now:
                continue
            exp_val = float(exp)

        item: Dict[str, Any] = {
            "name": name,
            "value": str(value),
            "domain": domain_out,
            "path": path,
            "secure": secure,
            "httpOnly": bool(c.get("httpOnly", False)),
        }
        ss = c.get("sameSite")
        if isinstance(ss, str):
            ss_norm = ss.strip().lower()
            ss_map = {"strict": "Strict", "lax": "Lax", "none": "None", "no_restriction": "None"}
            mapped = ss_map.get(ss_norm)
            if mapped in ALLOWED_SAMESITE and not (mapped == "None" and not item["secure"]):
                item["sameSite"] = mapped
        if exp_val is not None:
            item["expires"] = exp_val
        pk = _normalize_partition_key(c.get("partitionKey"))
        if pk is not None:
            item["partitionKey"] = pk
        pk_key = pk["topLevelSite"] if pk is not None else ""
        deduped[(domain_out.lower(), path, name, pk_key)] = item
    return list(deduped.values())


def cookies_to_meta_ai_map(cookies: List[Dict[str, Any]]) -> Dict[str, str]:
    """Build a flat {name: value} cookie map prioritizing .meta.ai values over .facebook.com."""
    out: Dict[str, str] = {}
    for c in cookies:
        if isinstance(c, dict) and c.get("name") and c.get("value") is not None:
            if not is_meta_ai_domain(str(c.get("domain") or "")):
                out[str(c["name"])] = str(c["value"])
    for c in cookies:
        if isinstance(c, dict) and c.get("name") and c.get("value") is not None:
            if is_meta_ai_domain(str(c.get("domain") or "")):
                out[str(c["name"])] = str(c["value"])
    return out


def parse_cookie_header_string(raw: str) -> List[Dict[str, Any]]:
    """Parse a raw browser Cookie: header string into normalized .meta.ai cookie dicts."""
    text = (raw or "").strip()
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    out: List[Dict[str, Any]] = []
    http_only_defaults = {"datr", "ecto_1_sess", "abra_sess", "rd_challenge", "xs", "sb"}
    for part in text.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k and v:
            out.append({
                "name": k,
                "value": v,
                "domain": ".meta.ai",
                "path": "/",
                "secure": True,
                "httpOnly": k in http_only_defaults,
                "sameSite": "Lax",
            })
    return out


def build_cdp_cookie_param(cookie: Dict[str, Any]) -> Dict[str, Any]:
    param = dict(cookie)
    name = str(param.get("name") or "")
    pk = _normalize_partition_key(param.get("partitionKey"))
    if pk is not None:
        param["partitionKey"] = pk
    else:
        param.pop("partitionKey", None)
    if name.startswith("__Host-"):
        host = str(param.pop("domain", "") or "").strip().lower().lstrip(".")
        param["url"] = f"https://{host}/"
        param["path"] = "/"
        param["secure"] = True
    return param


def has_meta_auth_cookies(cookies: List[Dict[str, Any]]) -> bool:
    """Return True if .meta.ai has both a primary session cookie (ecto_1_sess/abra_sess) and datr."""
    has_primary = False
    has_secondary = False
    for c in cookies:
        if not isinstance(c, dict) or not c.get("value"):
            continue
        if not is_meta_ai_domain(str(c.get("domain") or "")):
            continue
        name = c.get("name")
        if name in PRIMARY_AUTH_COOKIE_NAMES:
            has_primary = True
        elif name in SECONDARY_AUTH_COOKIE_NAMES:
            has_secondary = True
        if has_primary and has_secondary:
            return True
    return False


def is_signed_out_url(url: str) -> bool:
    if not url:
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = (parts.path or "").lower()
    for target_host, target_prefix in _SIGNED_OUT_HOST_PATHS:
        if host == target_host or host.endswith("." + target_host):
            if target_prefix == "/" or path == target_prefix or path.startswith(target_prefix + "/"):
                return True
    return False


def cookies_fingerprint(cookies: List[Dict[str, Any]]) -> str:
    pairs = sorted(
        (
            str(c.get("domain", "")),
            str(c.get("path", "/")),
            str(c.get("name", "")),
            str(c.get("value", "")),
            str((c.get("partitionKey") or {}).get("topLevelSite", "")) if isinstance(c.get("partitionKey"), dict) else "",
        )
        for c in cookies
    )
    raw = json.dumps(pairs, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def normalize_postgres_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return ""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    query_items = dict(parse_qsl(parts.query, keep_blank_values=True))
    if "sslmode" not in query_items and host not in ("localhost", "127.0.0.1", "::1"):
        query_items["sslmode"] = "require"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_items), parts.fragment))


class SessionStore:
    """Encrypted Meta AI cookie persistence across ephemeral Heroku restarts."""

    def __init__(self) -> None:
        raw_db = os.getenv("DATABASE_URL", "").strip() or os.getenv("POSTGRES_URL", "").strip()
        self.database_url = normalize_postgres_url(raw_db)
        self.session_key = (
            os.getenv("SESSION_KEY", "").strip()
            or os.getenv("UPSTASH_REDIS_KEY", "").strip()
            or "metaai:session:v1"
        )
        self.profile_key = f"{self.session_key}:profile"
        self.upstash_url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
        self.upstash_token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
        self.upstash_key = self.session_key
        self.store_url = os.getenv("SESSION_STORE_URL", "").strip()
        self.store_token = os.getenv("SESSION_STORE_TOKEN", "").strip()
        self.backup_enc = os.getenv("SESSION_BACKUP_ENC", "").strip()
        self.seed_json = (
            os.getenv("SESSION_SEED_JSON", "").strip()
            or os.getenv("META_AI_COOKIES_JSON", "").strip()
        )
        secret = os.getenv("SESSION_SECRET", "").strip() or os.getenv("API_KEY", "").strip()
        self._fernet: Optional[Fernet] = None
        if secret:
            key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
            self._fernet = Fernet(key)
        self._last_saved_hash: str = ""
        self.last_saved_at: Optional[float] = None
        self.last_saved_count: int = 0
        self.last_save_reason: str = "never"
        self.last_save_error: Optional[str] = None
        self.last_restored_at: Optional[float] = None
        self.last_restored_count: int = 0
        self.last_restore_source: str = "none"
        self.last_restore_error: Optional[str] = None
        self.restore_completed: bool = False
        self.last_import_stats: Optional[Dict[str, Any]] = None

    @property
    def remote_backend(self) -> str:
        if self.database_url and self._fernet is not None:
            return "postgres"
        if self.upstash_url and self.upstash_token and self._fernet is not None:
            return "upstash"
        if self.store_url and self._fernet is not None:
            return "http"
        return "none"

    def _pg_connect(self):
        import psycopg
        return psycopg.connect(self.database_url, connect_timeout=10)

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

    @property
    def can_encrypt(self) -> bool:
        return self._fernet is not None

    def encrypt_cookies(self, cookies: List[Dict[str, Any]]) -> str:
        if self._fernet is None:
            raise RuntimeError("Set SESSION_SECRET (or API_KEY) before encrypting sessions.")
        payload = json.dumps(cookies, separators=(",", ":")).encode("utf-8")
        return self._fernet.encrypt(payload).decode("ascii")

    def decrypt_cookies(self, blob: str) -> List[Dict[str, Any]]:
        if self._fernet is None:
            raise RuntimeError("Set SESSION_SECRET (or API_KEY) to decrypt session backups.")
        try:
            raw = self._fernet.decrypt(blob.strip().encode("ascii"))
        except InvalidToken as exc:
            raise ValueError("Failed to decrypt session backup (wrong SESSION_SECRET/API_KEY or corrupted data).") from exc
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, list):
            raise ValueError("Decrypted session payload is not a JSON list.")
        return filter_meta_cookies(data)

    def _remote_get_meta(self, key: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if self.remote_backend != "postgres":
            return None
        target_key = key or self.session_key
        with self._pg_connect() as conn:
            self._pg_ensure_table(conn)
            row = conn.execute(
                "SELECT cookie_count, updated_at FROM metaai_sessions WHERE session_key = %s",
                (target_key,),
            ).fetchone()
        if not row:
            return None
        return {"count": int(row[0] or 0), "updated_at": float(row[1] or 0.0)}

    def _remote_get(self) -> Optional[str]:
        backend = self.remote_backend
        if backend == "postgres":
            with self._pg_connect() as conn:
                self._pg_ensure_table(conn)
                row = conn.execute(
                    "SELECT blob FROM metaai_sessions WHERE session_key = %s",
                    (self.session_key,),
                ).fetchone()
            if row and isinstance(row[0], str) and row[0].strip():
                return row[0]
            return None
        if backend == "upstash":
            resp = httpx.post(
                self.upstash_url,
                headers={"Authorization": f"Bearer {self.upstash_token}"},
                json=["GET", self.upstash_key],
                timeout=10.0,
            )
            resp.raise_for_status()
            val = resp.json().get("result")
            return val if isinstance(val, str) and val.strip() else None
        if backend == "http":
            headers = {"Authorization": f"Bearer {self.store_token}"} if self.store_token else {}
            resp = httpx.get(self.store_url, headers=headers, timeout=10.0)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            text = resp.text.strip()
            if not text:
                return None
            if text.startswith("{"):
                parsed = resp.json()
                blob = parsed.get("blob")
                return blob if isinstance(blob, str) and blob.strip() else None
            return text
        return None

    def _remote_set(self, blob: str, count: int) -> None:
        backend = self.remote_backend
        if backend == "postgres":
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
                    (self.session_key, blob, count, time.time()),
                )
            return
        if backend == "upstash":
            resp = httpx.post(
                self.upstash_url,
                headers={"Authorization": f"Bearer {self.upstash_token}"},
                json=["SET", self.upstash_key, blob],
                timeout=10.0,
            )
            resp.raise_for_status()
            return
        if backend == "http":
            headers = {"Content-Type": "application/json"}
            if self.store_token:
                headers["Authorization"] = f"Bearer {self.store_token}"
            resp = httpx.put(
                self.store_url,
                headers=headers,
                json={"blob": blob, "count": count, "updated_at": time.time()},
                timeout=10.0,
            )
            resp.raise_for_status()
            return
        raise RuntimeError("No remote session store configured (attach Heroku Postgres, Upstash, or SESSION_STORE_URL).")

    def mark_restored(
        self,
        cookies: List[Dict[str, Any]],
        source: str,
        import_stats: Optional[Dict[str, Any]] = None,
    ) -> None:
        if source != "SESSION_SEED_JSON" and cookies:
            self._last_saved_hash = cookies_fingerprint(cookies)
        self.last_restored_at = time.time()
        self.last_restored_count = len(cookies)
        self.last_restore_source = source
        self.last_restore_error = None
        if import_stats is not None:
            self.last_import_stats = dict(import_stats)
        self.restore_completed = True

    def load_boot_cookies(self) -> Tuple[List[Dict[str, Any]], str]:
        try:
            if self.remote_backend != "none":
                blob = self._remote_get()
                if blob:
                    cookies = self.decrypt_cookies(blob)
                    if cookies:
                        return cookies, self.remote_backend
            if self.backup_enc and self._fernet is not None:
                cookies = self.decrypt_cookies(self.backup_enc)
                if cookies:
                    return cookies, "SESSION_BACKUP_ENC"
            if self.seed_json:
                raw = json.loads(self.seed_json)
                if isinstance(raw, list):
                    cookies = filter_meta_cookies(raw)
                    if cookies:
                        return cookies, "SESSION_SEED_JSON"
            self.last_restore_error = None
            return [], "none"
        except Exception as exc:
            self.last_restore_error = str(exc)
            raise

    def save_if_changed(
        self,
        cookies: List[Dict[str, Any]],
        force: bool = False,
        current_url: str = "",
    ) -> Dict[str, Any]:
        filtered = filter_meta_cookies(cookies)
        if not force and is_signed_out_url(current_url):
            self.last_save_reason = "signed_out_page"
            return {"saved": False, "reason": "signed_out_page", "count": len(filtered)}
        if not has_meta_auth_cookies(filtered):
            self.last_save_reason = "no_meta_auth_cookies"
            return {"saved": False, "reason": "no_meta_auth_cookies", "count": len(filtered)}
        if self.remote_backend == "none":
            self.last_save_reason = "no_remote_store_configured"
            return {"saved": False, "reason": "no_remote_store_configured", "count": len(filtered)}
        fp = cookies_fingerprint(filtered)
        if not force and fp == self._last_saved_hash:
            self.last_save_reason = "unchanged"
            return {"saved": False, "reason": "unchanged", "count": len(filtered)}
        try:
            blob = self.encrypt_cookies(filtered)
            self._remote_set(blob, len(filtered))
        except Exception as exc:
            self.last_save_reason = "error"
            self.last_save_error = str(exc)
            raise
        self._last_saved_hash = fp
        self.last_saved_at = time.time()
        self.last_saved_count = len(filtered)
        self.last_save_reason = "saved"
        self.last_save_error = None
        return {"saved": True, "backend": self.remote_backend, "count": len(filtered)}

    def status(self) -> Dict[str, Any]:
        return {
            "remote_backend": self.remote_backend,
            "database_configured": bool(self.database_url),
            "encryption_ready": self.can_encrypt,
            "session_key": self.session_key,
            "profile_key": self.profile_key,
            "has_seed_backup": bool(self.backup_enc or self.seed_json),
            "restore_completed": self.restore_completed,
            "last_restore_source": self.last_restore_source,
            "last_restored_count": self.last_restored_count,
            "last_restored_at": self.last_restored_at,
            "last_restore_error": self.last_restore_error,
            "last_import_stats": self.last_import_stats,
            "last_saved_at": self.last_saved_at,
            "last_saved_count": self.last_saved_count,
            "last_save_reason": self.last_save_reason,
            "last_save_error": self.last_save_error,
        }
