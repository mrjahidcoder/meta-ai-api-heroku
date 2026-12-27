import argparse
import base64
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cryptography.fernet import Fernet, InvalidToken

from session_store import (
    PRIMARY_AUTH_COOKIE_NAMES,
    SECONDARY_AUTH_COOKIE_NAMES,
    is_meta_ai_domain,
    normalize_postgres_url,
)

PROFILE_META_FILENAME = ".restored_profile_meta.json"
MAX_SINGLE_FILE_BYTES = 10 * 1024 * 1024
FORCELIST_EXTENSION_IDS = frozenset({"eppiocemhmnlbhjplcgkofciiegomcon"})
MAX_DIR_BYTES = {
    "Default/Network": 6 * 1024 * 1024,
    "Default/Local Storage/leveldb": 4 * 1024 * 1024,
    "Default/Session Storage": 2 * 1024 * 1024,
    "Default/WebStorage": 2 * 1024 * 1024,
    "Default/Local Extension Settings": 8 * 1024 * 1024,
    "Default/Sync Extension Settings": 4 * 1024 * 1024,
    "Default/Extension State": 4 * 1024 * 1024,
    "Default/Extension Rules": 4 * 1024 * 1024,
    "Default/Extension Scripts": 4 * 1024 * 1024,
    "Default/IndexedDB": 6 * 1024 * 1024,
    "Default/Extensions": 25 * 1024 * 1024,
}
MAX_ARCHIVE_COMPRESSED_BYTES = 25 * 1024 * 1024

ROOT_FILES = (
    "Local State",
    "Last Version",
    "First Run",
)
DEFAULT_FILES = (
    "Preferences",
    "Secure Preferences",
    "Cookies",
    "Cookies-journal",
    "Cookies-wal",
    "Cookies-shm",
    "Trust Tokens",
    "Trust Tokens-journal",
    "Login Data",
    "Login Data-journal",
    "Login Data For Account",
    "Login Data For Account-journal",
    "Account Web Data",
    "Account Web Data-journal",
    "Web Data",
    "Web Data-journal",
    "DIPS",
    "DIPS-journal",
    "DIPS-wal",
    "Device Bound Sessions",
    "Device Bound Sessions-journal",
    "DeviceBoundSessions",
    "DeviceBoundSessions-journal",
)
SKIP_FILENAMES = frozenset({"LOCK", "SingletonLock", "SingletonCookie", "SingletonSocket"})
SQLITE_FILES_FOR_LIVE_BACKUP = frozenset({
    "Default/Cookies",
    "Default/Network/Cookies",
    "Default/Trust Tokens",
    "Default/Network/Trust Tokens",
    "Default/Login Data",
    "Default/Login Data For Account",
    "Default/Account Web Data",
    "Default/Web Data",
    "Default/DIPS",
    "Default/Device Bound Sessions",
    "Default/Network/Device Bound Sessions",
    "Default/Network/DeviceBoundSessions",
})


def _get_session_key() -> str:
    return (
        os.getenv("SESSION_KEY", "").strip()
        or os.getenv("UPSTASH_REDIS_KEY", "").strip()
        or "metaai:session:v1"
    )


def get_profile_key(session_key: Optional[str] = None) -> str:
    return f"{session_key or _get_session_key()}:profile"


def get_profile_meta_key(session_key: Optional[str] = None) -> str:
    return f"{get_profile_key(session_key)}:meta"


def _is_extension_id(name: str) -> bool:
    return len(name) == 32 and all("a" <= ch <= "p" for ch in name)


def list_installed_extensions(profile_dir: Path) -> List[Dict[str, Any]]:
    """Inspect Chrome Default/Extensions on disk and return metadata for installed extensions."""
    ext_root = profile_dir / "Default" / "Extensions"
    if not ext_root.is_dir():
        return []
    found: List[Dict[str, Any]] = []
    for ext_dir in sorted(ext_root.iterdir()):
        if not ext_dir.is_dir() or not _is_extension_id(ext_dir.name):
            continue
        ver_dirs = sorted(
            (d for d in ext_dir.iterdir() if d.is_dir() and (d / "manifest.json").is_file()),
            key=lambda p: p.name,
            reverse=True,
        )
        if not ver_dirs:
            continue
        ver_dir = ver_dirs[0]
        manifest_path = ver_dir / "manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            manifest = {}
        action = manifest.get("action") or manifest.get("browser_action") or {}
        popup = str(action.get("default_popup") or "").strip().lstrip("/")
        perms = set(str(p) for p in (manifest.get("permissions") or []))
        name = str(manifest.get("name") or ext_dir.name)
        if name.startswith("__MSG_"):
            loc_en = ver_dir / "_locales" / "en" / "messages.json"
            if loc_en.is_file():
                try:
                    msgs = json.loads(loc_en.read_text(encoding="utf-8", errors="ignore"))
                    msg_key = name[6:-2] if name.endswith("__") else name
                    resolved = (msgs.get(msg_key) or {}).get("message")
                    if isinstance(resolved, str) and resolved.strip():
                        name = resolved.strip()
                except Exception:
                    pass
        found.append({
            "id": ext_dir.name,
            "name": name,
            "version": str(manifest.get("version") or ver_dir.name),
            "default_popup": popup,
            "has_proxy": "proxy" in perms,
            "force_installed": ext_dir.name in FORCELIST_EXTENSION_IDS,
        })
    return found


def has_extension_settings(profile_dir: Path) -> bool:
    for rel in ("Default/Local Extension Settings", "Default/Sync Extension Settings"):
        d = profile_dir / rel
        if d.is_dir():
            for child in d.iterdir():
                if child.is_dir() and any(child.iterdir()):
                    return True
    return False


def _get_database_url() -> str:
    raw = os.getenv("DATABASE_URL", "").strip() or os.getenv("POSTGRES_URL", "").strip()
    return normalize_postgres_url(raw)


def _get_fernet() -> Optional[Fernet]:
    secret = os.getenv("SESSION_SECRET", "").strip() or os.getenv("API_KEY", "").strip()
    if not secret:
        return None
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
    return Fernet(key)


def _pg_connect(database_url: str):
    import psycopg
    return psycopg.connect(database_url, connect_timeout=10)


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


def _find_cookie_db(profile_dir: Path) -> Optional[Path]:
    for rel in ("Default/Network/Cookies", "Default/Cookies"):
        candidate = profile_dir / rel
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def _backup_sqlite_to_temp(src: Path, dst: Path) -> bool:
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn: Optional[sqlite3.Connection] = None
    dst_conn: Optional[sqlite3.Connection] = None
    try:
        src_conn = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True, timeout=3.0)
        dst_conn = sqlite3.connect(str(dst), timeout=3.0)
        src_conn.backup(dst_conn)
        return True
    except Exception:
        return False
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()


def has_meta_auth_cookies_in_sqlite(profile_dir: Path) -> Tuple[bool, int]:
    """Check cookie NAMES/host_key only (never reads or decrypts cookie values)."""
    cookie_db = _find_cookie_db(profile_dir)
    if cookie_db is None:
        return False, 0
    tmp_dir = Path(tempfile.mkdtemp(prefix="metaai-cookie-chk-"))
    try:
        inspect_path = cookie_db
        tmp_copy = tmp_dir / "Cookies"
        if _backup_sqlite_to_temp(cookie_db, tmp_copy):
            inspect_path = tmp_copy
        conn = sqlite3.connect(f"file:{inspect_path.as_posix()}?mode=ro", uri=True, timeout=3.0)
        try:
            rows = conn.execute(
                "SELECT host_key, name FROM cookies "
                "WHERE host_key LIKE '%meta.ai' OR host_key LIKE '%meta.com' OR host_key LIKE '%facebook.com'"
            ).fetchall()
        finally:
            conn.close()
        meta_ai_names = {
            str(r[1])
            for r in rows
            if r and len(r) >= 2 and r[1] and is_meta_ai_domain(str(r[0] or ""))
        }
        has_primary = bool(meta_ai_names & PRIMARY_AUTH_COOKIE_NAMES)
        has_secondary = bool(meta_ai_names & SECONDARY_AUTH_COOKIE_NAMES)
        return (has_primary and has_secondary), len(rows)
    except Exception:
        return False, 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _should_skip_file(path: Path) -> bool:
    name = path.name
    if name in SKIP_FILENAMES or name.startswith("Singleton") or name == PROFILE_META_FILENAME:
        return True
    if name.endswith(".tmp") or name.endswith(".lock"):
        return True
    return False


def _collect_allowlisted_files(profile_dir: Path) -> List[Tuple[Path, str]]:
    items: List[Tuple[Path, str]] = []
    seen = set()

    def add_file(src: Path, arc: str) -> None:
        if arc in seen or not src.is_file() or src.is_symlink() or _should_skip_file(src):
            return
        try:
            if src.stat().st_size > MAX_SINGLE_FILE_BYTES:
                return
        except OSError:
            return
        seen.add(arc)
        items.append((src, arc))

    for name in ROOT_FILES:
        add_file(profile_dir / name, name)

    for name in DEFAULT_FILES:
        add_file(profile_dir / "Default" / name, f"Default/{name}")

    for rel_dir, budget in MAX_DIR_BYTES.items():
        base_dir = profile_dir / rel_dir
        if not base_dir.is_dir():
            continue
        used = 0
        for root, dirs, files in os.walk(base_dir):
            root_path = Path(root)
            if rel_dir == "Default/IndexedDB" and root_path == base_dir:
                # Only persist extension IndexedDB databases (skip large website caches like Meta AI).
                dirs[:] = [d for d in sorted(dirs) if d.startswith("chrome-extension_")]
            elif rel_dir == "Default/Extensions" and root_path == base_dir:
                # Force-installed extensions (e.g. Urban VPN) are reinstalled automatically by Chrome policy;
                # skip their multi-MB binaries in Postgres while still preserving all manually installed extensions.
                dirs[:] = [d for d in sorted(dirs) if d not in FORCELIST_EXTENSION_IDS]
            else:
                dirs.sort()
            for fname in sorted(files):
                if rel_dir == "Default/Extensions" and fname.endswith(".map"):
                    continue
                src = root_path / fname
                if src.is_symlink() or _should_skip_file(src):
                    continue
                try:
                    sz = src.stat().st_size
                except OSError:
                    continue
                if sz > MAX_SINGLE_FILE_BYTES or used + sz > budget:
                    continue
                arc = src.relative_to(profile_dir).as_posix()
                if arc not in seen:
                    seen.add(arc)
                    items.append((src, arc))
                    used += sz

    return items


def build_profile_archive(profile_dir: Path, live: bool = False) -> Tuple[bytes, int]:
    """Build a compact tar.gz of essential Chrome auth files (no caches/metrics/locks)."""
    items = _collect_allowlisted_files(profile_dir)
    if not items:
        return b"", 0
    buf = io.BytesIO()
    tmp_dir = Path(tempfile.mkdtemp(prefix="metaai-prof-bak-")) if live else None
    file_count = 0
    try:
        with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tf:
            for src, arc in items:
                if live and arc.endswith(("-journal", "-wal", "-shm")) and arc[:-8] in SQLITE_FILES_FOR_LIVE_BACKUP:
                    continue
                if live and arc.endswith(("-wal", "-shm")) and arc[:-4] in SQLITE_FILES_FOR_LIVE_BACKUP:
                    continue
                target = src
                if live and tmp_dir is not None and arc in SQLITE_FILES_FOR_LIVE_BACKUP:
                    tmp_db = tmp_dir / arc
                    if _backup_sqlite_to_temp(src, tmp_db):
                        target = tmp_db
                    else:
                        continue
                try:
                    data = target.read_bytes()
                except OSError:
                    continue
                info = tarfile.TarInfo(name=arc)
                info.size = len(data)
                info.mode = 0o600
                info.mtime = int(time.time())
                tf.addfile(info, io.BytesIO(data))
                file_count += 1
        raw_gz = buf.getvalue()
        if len(raw_gz) > MAX_ARCHIVE_COMPRESSED_BYTES:
            raise RuntimeError(
                f"Chrome profile archive too large ({len(raw_gz)} bytes > {MAX_ARCHIVE_COMPRESSED_BYTES})."
            )
        return raw_gz, file_count
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def extract_profile_archive(
    profile_dir: Path,
    raw_gz: bytes,
    profile_updated_at: float,
    source: str = "postgres",
) -> Dict[str, Any]:
    """Safely extract tar.gz into profile_dir with strict traversal/symlink checks."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    base_resolved = profile_dir.resolve()
    file_count = 0
    with tarfile.open(fileobj=io.BytesIO(raw_gz), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile() or member.issym() or member.islnk():
                continue
            norm_name = member.name.replace("\\", "/").lstrip("/")
            if not norm_name or norm_name.startswith("/") or ".." in norm_name.split("/"):
                raise ValueError(f"Unsafe archive entry rejected: {member.name}")
            if member.size > MAX_SINGLE_FILE_BYTES:
                raise ValueError(f"Archive entry exceeds size limit: {norm_name}")
            dest = (base_resolved / norm_name).resolve()
            try:
                dest.relative_to(base_resolved)
            except ValueError as exc:
                raise ValueError(f"Archive path escapes profile dir: {member.name}") from exc
            dest.parent.mkdir(parents=True, exist_ok=True)
            fobj = tf.extractfile(member)
            if fobj is None:
                continue
            data = fobj.read()
            tmp_out = dest.with_name(dest.name + ".restore_tmp")
            tmp_out.write_bytes(data)
            try:
                os.chmod(tmp_out, 0o600)
            except OSError:
                pass
            os.replace(tmp_out, dest)
            file_count += 1

    meta = {
        "restored": True,
        "source": source,
        "profile_updated_at": float(profile_updated_at),
        "restored_at": time.time(),
        "file_count": file_count,
        "archive_bytes": len(raw_gz),
    }
    write_profile_meta(profile_dir, meta)
    return meta


def write_profile_meta(profile_dir: Path, meta: Dict[str, Any]) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    meta_path = profile_dir / PROFILE_META_FILENAME
    tmp_path = profile_dir / (PROFILE_META_FILENAME + ".tmp")
    tmp_path.write_text(json.dumps(meta, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp_path, meta_path)


def read_profile_meta(profile_dir: Path) -> Optional[Dict[str, Any]]:
    meta_path = profile_dir / PROFILE_META_FILENAME
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_profile_to_postgres(profile_dir: Path, live: bool = False) -> Dict[str, Any]:
    db_url = _get_database_url()
    fernet = _get_fernet()
    if not db_url or fernet is None:
        return {"saved": False, "reason": "postgres_or_secret_not_configured"}
    has_auth, meta_cookie_rows = has_meta_auth_cookies_in_sqlite(profile_dir)
    installed_exts = list_installed_extensions(profile_dir)
    has_exts = bool(installed_exts) or has_extension_settings(profile_dir)
    if not has_auth and not has_exts:
        return {
            "saved": False,
            "reason": "no_meta_auth_cookies_in_profile",
            "meta_cookie_rows": meta_cookie_rows,
        }
    pkey = get_profile_key()
    mkey = get_profile_meta_key()
    if not has_auth:
        # Protect an existing authenticated Meta AI profile from being overwritten by a logged-out profile,
        # while still allowing initial extension/VPN settings to persist BEFORE the user logs into Meta AI.
        with _pg_connect(db_url) as conn:
            _pg_ensure_table(conn)
            meta_row = conn.execute(
                "SELECT blob FROM metaai_sessions WHERE session_key = %s",
                (mkey,),
            ).fetchone()
            if meta_row and isinstance(meta_row[0], str):
                try:
                    meta_info = json.loads(meta_row[0])
                    if isinstance(meta_info, dict) and meta_info.get("has_auth"):
                        return {
                            "saved": False,
                            "reason": "preserving_existing_auth_profile",
                            "meta_cookie_rows": meta_cookie_rows,
                        }
                except Exception:
                    pass
            else:
                legacy_row = conn.execute(
                    "SELECT cookie_count FROM metaai_sessions WHERE session_key = %s",
                    (pkey,),
                ).fetchone()
                if legacy_row and int(legacy_row[0] or 0) > 0:
                    return {
                        "saved": False,
                        "reason": "preserving_existing_auth_profile",
                        "meta_cookie_rows": meta_cookie_rows,
                    }

    raw_gz, file_count = build_profile_archive(profile_dir, live=live)
    if not raw_gz or file_count == 0:
        return {"saved": False, "reason": "empty_profile_archive"}
    blob = fernet.encrypt(raw_gz).decode("ascii")
    now = time.time()
    meta_blob = json.dumps(
        {
            "has_auth": bool(has_auth),
            "extension_ids": [e["id"] for e in installed_exts],
            "updated_at": now,
        },
        separators=(",", ":"),
    )
    with _pg_connect(db_url) as conn:
        _pg_ensure_table(conn)
        conn.execute(
            """
            INSERT INTO metaai_sessions (session_key, blob, cookie_count, updated_at)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (session_key) DO UPDATE SET
                blob = EXCLUDED.blob,
                cookie_count = EXCLUDED.cookie_count,
                updated_at = EXCLUDED.updated_at
            """,
            (pkey, blob, file_count, now),
        )
        conn.execute(
            """
            INSERT INTO metaai_sessions (session_key, blob, cookie_count, updated_at)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (session_key) DO UPDATE SET
                blob = EXCLUDED.blob,
                cookie_count = EXCLUDED.cookie_count,
                updated_at = EXCLUDED.updated_at
            """,
            (mkey, meta_blob, len(installed_exts), now),
        )
    return {
        "saved": True,
        "profile_key": pkey,
        "file_count": file_count,
        "archive_bytes": len(raw_gz),
        "meta_cookie_rows": meta_cookie_rows,
        "has_auth": bool(has_auth),
        "extension_count": len(installed_exts),
        "updated_at": now,
    }


def restore_profile_from_postgres(profile_dir: Path, retries: int = 3) -> Dict[str, Any]:
    db_url = _get_database_url()
    fernet = _get_fernet()
    if not db_url or fernet is None:
        return {"restored": False, "reason": "postgres_or_secret_not_configured"}
    pkey = get_profile_key()
    last_err: Optional[Exception] = None
    row = None
    for attempt in range(max(1, retries)):
        try:
            with _pg_connect(db_url) as conn:
                _pg_ensure_table(conn)
                row = conn.execute(
                    "SELECT blob, updated_at FROM metaai_sessions WHERE session_key = %s",
                    (pkey,),
                ).fetchone()
            last_err = None
            break
        except Exception as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    if last_err is not None:
        raise last_err
    if not row or not isinstance(row[0], str) or not row[0].strip():
        return {"restored": False, "reason": "no_saved_profile"}
    try:
        raw_gz = fernet.decrypt(row[0].strip().encode("ascii"))
    except InvalidToken as exc:
        raise ValueError("Failed to decrypt Chrome profile backup (wrong SESSION_SECRET/API_KEY).") from exc
    meta = extract_profile_archive(profile_dir, raw_gz, float(row[1] or 0.0), source="postgres")
    return meta


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Encrypted Chrome auth profile sync for Heroku Postgres (Meta AI).")
    parser.add_argument("action", choices=("save", "restore"))
    parser.add_argument("--profile", default=os.getenv("CHROME_PROFILE_DIR", "/tmp/chrome-profile"))
    parser.add_argument("--live", action="store_true", help="Use SQLite online backup API for live Chrome.")
    parser.add_argument("--retries", type=int, default=3)
    args = parser.parse_args(argv)
    profile_dir = Path(args.profile)

    try:
        if args.action == "restore":
            res = restore_profile_from_postgres(profile_dir, retries=args.retries)
            if res.get("restored"):
                print(
                    f"[profile_sync] Restored {res['file_count']} Chrome auth files "
                    f"({res['archive_bytes']} bytes gzipped) from postgres.",
                    file=sys.stderr,
                    flush=True,
                )
                return 0
            print(f"[profile_sync] No profile restored ({res.get('reason')}).", file=sys.stderr, flush=True)
            return 2

        res = save_profile_to_postgres(profile_dir, live=args.live)
        if res.get("saved"):
            print(
                f"[profile_sync] Saved {res['file_count']} Chrome auth files "
                f"({res['archive_bytes']} bytes gzipped, {res['meta_cookie_rows']} meta cookies) to postgres.",
                file=sys.stderr,
                flush=True,
            )
            return 0
        print(f"[profile_sync] Profile save skipped ({res.get('reason')}).", file=sys.stderr, flush=True)
        return 2
    except Exception as exc:
        print(f"[profile_sync] {args.action} failed: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
