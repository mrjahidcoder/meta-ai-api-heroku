import asyncio
import base64
import binascii
import hmac
import mimetypes
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import urlsplit

import httpx
import websockets
from fastapi import (
    Body,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from media_utils import (
    MAX_ATTACHMENTS_PER_REQUEST,
    MAX_UPLOAD_BYTES,
    UploadedMediaStore,
    default_prompt_for_attachments,
    is_ffmpeg_available,
    prepare_attachment_file,
)
from metaai_client import (
    MetaAIAuthError,
    MetaAICDPClient,
    MetaAILimitError,
    RequestCancelledError,
    normalize_mode,
)
from profile_sync import read_profile_meta, save_profile_to_postgres
from session_store import (
    SessionStore,
    cookies_to_meta_ai_map,
    filter_meta_cookies,
    has_meta_auth_cookies,
    parse_cookie_header_string,
)
from vpn_manager import UrbanVPNManager

__version__ = "1.2.0"

NOVNC_BACKEND = os.getenv("NOVNC_BACKEND", "http://127.0.0.1:6080").rstrip("/")
CDP_URL = os.getenv("CDP_URL", "http://127.0.0.1:9222").strip()
CHROME_PROFILE_DIR = Path(os.getenv("CHROME_PROFILE_DIR", "/tmp/chrome-profile"))
SESSION_SYNC_INTERVAL_SEC = max(10, int(os.getenv("SESSION_SYNC_INTERVAL_SEC", "15") or "15"))
PROFILE_SYNC_INTERVAL_SEC = max(60, int(os.getenv("PROFILE_SYNC_INTERVAL_SEC", "180") or "180"))
VPN_CHECK_INTERVAL_SEC = max(2, int(os.getenv("VPN_CHECK_INTERVAL_SEC", "2") or "2"))
DEFAULT_META_MODE = normalize_mode(os.getenv("META_AI_DEFAULT_MODE", "instant"), default="instant")
_RAW_SYNC_DEADLINE = int(os.getenv("SYNC_CHAT_DEADLINE_SEC", "26") or "26")
SYNC_CHAT_DEADLINE_SEC = _RAW_SYNC_DEADLINE if _RAW_SYNC_DEADLINE > 0 else None


def _parse_cors_origins(raw: str) -> List[str]:
    val = (raw or "").strip()
    if not val or val.lower() in ("off", "none", "false", "0"):
        return []
    if val == "*":
        return ["*"]
    return [item.strip().rstrip("/") for item in val.split(",") if item.strip()]


CORS_ALLOW_ORIGINS = _parse_cors_origins(os.getenv("CORS_ALLOW_ORIGINS", "*"))
CORS_ALLOW_CREDENTIALS = (
    bool(CORS_ALLOW_ORIGINS)
    and "*" not in CORS_ALLOW_ORIGINS
    and os.getenv("CORS_ALLOW_CREDENTIALS", "0").strip() == "1"
)
_API_CORS_EXACT = frozenset({
    "/health",
    "/healthz",
    "/models",
    "/debug",
    "/screenshot",
    "/reset",
    "/chat",
    "/chat/start",
    "/chat/start-media",
    "/chat/upload",
    "/chat/upload/start",
    "/chat/cancel",
    "/upload",
    "/image",
    "/generate-image",
    "/cookies",
    "/cookies/status",
    "/openapi.json",
})
_API_CORS_PREFIXES = ("/api/", "/chat/jobs/")


def _is_api_cors_path(path: str) -> bool:
    clean = (path or "/").rstrip("/") or "/"
    if clean == "/api/clipboard" or clean.startswith("/api/clipboard/"):
        return False
    return clean in _API_CORS_EXACT or clean.startswith(_API_CORS_PREFIXES)


class _APICORSMiddleware:
    """Apply FastAPI CORSMiddleware to API routes only (keeps noVNC and /api/clipboard same-origin)."""

    def __init__(
        self,
        app: Any,
        allow_origins: List[str],
        allow_credentials: bool = False,
    ) -> None:
        self.app = app
        self.cors_app = CORSMiddleware(
            app=app,
            allow_origins=allow_origins,
            allow_credentials=allow_credentials,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
            allow_headers=["*"],
            expose_headers=["Content-Type", "Content-Length", "Cache-Control", "X-Request-Id"],
            max_age=86400,
        )

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and _is_api_cors_path(str(scope.get("path") or "")):
            await self.cors_app(scope, receive, send)
            return
        await self.app(scope, receive, send)


MAX_UPLOAD_FILES = MAX_ATTACHMENTS_PER_REQUEST
MAX_UPLOAD_FILE_BYTES = MAX_UPLOAD_BYTES
MAX_UPLOAD_TOTAL_BYTES = 50 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 1024 * 1024
_SAFE_FILENAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_DATA_URL_RE = re.compile(r"^data:([^;,]+)?(?:;base64)?,(.*)$", re.DOTALL)
_upload_store = UploadedMediaStore()

_HOP_BY_HOP = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "content-encoding",
})

_executor = ThreadPoolExecutor(max_workers=1)
_client_lock = threading.Lock()
_client: Optional[MetaAICDPClient] = None
_http_client: Optional[httpx.AsyncClient] = None
_session_store = SessionStore()
_vpn_manager = UrbanVPNManager(cdp_url=CDP_URL, profile_dir=CHROME_PROFILE_DIR)
_sync_task: Optional[asyncio.Task] = None
_restore_settled = False
_last_browser_ws = ""
_post_chat_save_due = False
_last_post_chat_save_at = 0.0
_profile_dirty = False
_profile_save_lock = threading.Lock()
_last_profile_save_at = 0.0
_last_profile_save_info: Dict[str, Any] = {}
_auth_state_lock = threading.Lock()
_auth_state: Dict[str, Any] = {
    "cookies_configured": False,
    "cookies_source": "none",
    "cookie_count": 0,
    "datr_hint": "",
    "ecto_1_sess_hint": "",
    "cookie_names": [],
}
_jobs_lock = threading.Lock()
_jobs: Dict[str, Dict[str, Any]] = {}
_MAX_JOBS = 20
_MAX_IMAGE_RESULTS = 4
_active_lock = threading.Lock()
_active_state: Dict[str, Any] = {
    "busy": False,
    "phase": "idle",
    "job_id": None,
    "prompt_preview": "",
    "started_at": None,
    "finished_at": None,
    "last_error": None,
    "cancel_event": None,
}


def _mask_secret(val: Optional[str]) -> str:
    if not val:
        return ""
    s = str(val).strip()
    if len(s) <= 4:
        return "••••"
    return f"••••{s[-4:]}"


def _update_cached_auth_state(cookies: List[Dict[str, Any]], source: str = "chrome") -> Dict[str, Any]:
    filtered = filter_meta_cookies(cookies)
    cmap = cookies_to_meta_ai_map(filtered)
    configured = has_meta_auth_cookies(filtered)
    snap = {
        "cookies_configured": configured,
        "cookies_source": source if configured else "none",
        "cookie_count": len(filtered),
        "datr_hint": _mask_secret(cmap.get("datr")),
        "ecto_1_sess_hint": _mask_secret(cmap.get("ecto_1_sess")),
        "cookie_names": sorted(cmap.keys()),
    }
    with _auth_state_lock:
        _auth_state.update(snap)
    return snap


def _get_cached_auth_state() -> Dict[str, Any]:
    with _auth_state_lock:
        return dict(_auth_state)


def verify_api_key(
    x_api_key: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    expected = (os.getenv("META_AI_API_KEY", "").strip() or os.getenv("API_KEY", "").strip())
    if not expected:
        return True
    provided = ""
    if x_api_key:
        provided = x_api_key.strip()
    elif authorization:
        auth_val = authorization.strip()
        provided = auth_val[7:].strip() if auth_val[:7].lower() == "bearer " else auth_val
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid or missing API key.")
    return True


def _get_or_create_client(navigate_if_blank: bool = True) -> MetaAICDPClient:
    global _client
    with _client_lock:
        if _client is not None:
            return _client
    client = MetaAICDPClient(cdp_url=CDP_URL, default_mode=DEFAULT_META_MODE)
    client.setup(navigate_if_blank=navigate_if_blank)
    with _client_lock:
        if _client is None:
            _client = client
            return _client
    client.close()
    with _client_lock:
        assert _client is not None
        return _client


def _shutdown_client() -> None:
    global _client
    with _client_lock:
        client = _client
        _client = None
    if client is not None:
        client.close()


def _is_worker_busy() -> bool:
    with _active_lock:
        return bool(_active_state["busy"])


def _begin_active_task(prompt: str, job_id: Optional[str], cancel_event: threading.Event) -> None:
    with _active_lock:
        _active_state.update({
            "busy": True,
            "phase": "starting",
            "job_id": job_id,
            "prompt_preview": (prompt or "")[:80],
            "started_at": time.time(),
            "finished_at": None,
            "last_error": None,
            "cancel_event": cancel_event,
        })


def _set_active_phase(phase: str, job_id: Optional[str] = None) -> None:
    with _active_lock:
        if _active_state["busy"]:
            _active_state["phase"] = phase
    if job_id:
        with _jobs_lock:
            j = _jobs.get(job_id)
            if j is not None and j.get("status") == "running":
                j["phase"] = phase


def _finish_active_task(cancel_event: threading.Event, error: Optional[str] = None) -> None:
    with _active_lock:
        if _active_state["cancel_event"] is cancel_event:
            _active_state.update({
                "busy": False,
                "phase": "idle",
                "job_id": None,
                "finished_at": time.time(),
                "last_error": error,
                "cancel_event": None,
            })


def _active_snapshot() -> Dict[str, Any]:
    with _active_lock:
        started_at = _active_state["started_at"]
        elapsed = round(max(0.0, time.time() - started_at), 2) if (_active_state["busy"] and started_at) else 0.0
        return {
            "busy": bool(_active_state["busy"]),
            "phase": _active_state["phase"],
            "job_id": _active_state["job_id"],
            "prompt_preview": _active_state["prompt_preview"],
            "elapsed_sec": elapsed,
            "last_error": _active_state["last_error"],
        }


def _cancel_active_task(force_close_socket: bool = False) -> Tuple[bool, Optional[threading.Event]]:
    with _active_lock:
        cancel_event: Optional[threading.Event] = _active_state["cancel_event"]
        was_busy = bool(_active_state["busy"])
    if cancel_event is not None:
        cancel_event.set()
    if force_close_socket:
        _shutdown_client()
    return was_busy, cancel_event


def _force_close_if_still_active(target_event: threading.Event) -> None:
    with _active_lock:
        if _active_state["cancel_event"] is not target_event or not _active_state["busy"]:
            return
    _shutdown_client()


async def _probe_cdp_tabs() -> List[Dict[str, str]]:
    try:
        async with httpx.AsyncClient(timeout=1.5) as probe:
            r = await probe.get(f"{CDP_URL}/json/list")
            if r.status_code != 200:
                return []
            items = r.json()
            return [
                {
                    "id": str(t.get("id") or ""),
                    "title": str(t.get("title") or ""),
                    "url": str(t.get("url") or ""),
                }
                for t in items
                if t.get("type") == "page"
            ]
    except Exception:
        return []


async def _probe_browser_ws() -> str:
    try:
        async with httpx.AsyncClient(timeout=1.5) as probe:
            r = await probe.get(f"{CDP_URL}/json/version")
            if r.status_code == 200:
                return str(r.json().get("webSocketDebuggerUrl") or "")
    except Exception:
        return ""
    return ""


def _mark_profile_dirty() -> None:
    global _profile_dirty
    _profile_dirty = True


def _reload_meta_ai_if_attached() -> None:
    try:
        client = _get_or_create_client(navigate_if_blank=True)
        client.ensure_page_loaded(timeout=30.0)
    except Exception:
        pass


def _vpn_boot_connect() -> Dict[str, Any]:
    if not _vpn_manager.has_sticky_target():
        return {"skipped": True, "reason": "no_sticky_country"}
    return _vpn_manager.ensure_connected_on_boot()


def _vpn_periodic_check(chrome_restarted: bool = False) -> Dict[str, Any]:
    if chrome_restarted:
        # Close stale CDP websocket handle from the exited Chrome instance first!
        _shutdown_client()
    res = _vpn_manager.periodic_tick(
        chrome_restarted=chrome_restarted,
        on_state_saved=_mark_profile_dirty,
    )
    if chrome_restarted:
        # Always navigate the freshly restarted Chrome instance from about:blank back to Meta AI
        # (after Urban VPN reconnects, or immediately if no sticky VPN was configured).
        _reload_meta_ai_if_attached()
    return res


def _cleanup_temp_dir(tmp_dir: Optional[str]) -> None:
    if tmp_dir:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _sanitize_filename(raw_name: str, mime_type: Optional[str], index: int, used_names: set) -> str:
    raw = (raw_name or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("Invalid filename.")
    normalized = raw.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[a-zA-Z]:", raw) or ".." in normalized.split("/"):
        raise ValueError("Invalid filename (path traversal is not allowed).")
    base = normalized.rsplit("/", 1)[-1].strip()
    if not base or base in (".", ".."):
        raise ValueError("Invalid filename.")
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._") or f"upload_{index}"
    if "." not in cleaned and mime_type:
        ext = mimetypes.guess_extension(mime_type.split(";", 1)[0].strip().lower()) or ""
        if ext == ".jpe":
            ext = ".jpg"
        cleaned = f"{cleaned}{ext}"
    if len(cleaned) > 120:
        stem, dot, ext = cleaned.rpartition(".")
        cleaned = f"{stem[:120 - len(ext) - 1]}.{ext}" if (dot and len(ext) <= 12) else cleaned[:120]
    candidate = f"{index}_{cleaned}" if cleaned.lower() in used_names else cleaned
    used_names.add(candidate.lower())
    return candidate


def _materialize_json_files(
    files: Optional[List["FileInput"]],
    attachment_ids: Optional[List[str]] = None,
) -> Tuple[List[str], List[Dict[str, Any]], Optional[str]]:
    inline_items = list(files or [])
    att_ids = [str(a).strip() for a in (attachment_ids or []) if str(a).strip()]
    if not inline_items and not att_ids:
        return [], [], None
    if len(inline_items) + len(att_ids) > MAX_UPLOAD_FILES:
        raise ValueError(f"Too many files (max {MAX_UPLOAD_FILES}).")
    tmp_dir = tempfile.mkdtemp(prefix="metaai-upload-")
    paths: List[str] = []
    metas: List[Dict[str, Any]] = []
    used_names: set = set()
    total_bytes = 0
    try:
        if att_ids:
            copied = _upload_store.copy_to_dir(att_ids, tmp_dir)
            for rec in copied:
                total_bytes += int(rec.get("size_bytes") or 0)
                if total_bytes > MAX_UPLOAD_TOTAL_BYTES:
                    raise ValueError(f"Total upload size exceeds max of {MAX_UPLOAD_TOTAL_BYTES // (1024 * 1024)} MB.")
                paths.append(rec["path"])
                metas.append(rec)
        for idx, item in enumerate(inline_items):
            has_b64 = item.data_base64 is not None
            has_text = item.content_text is not None
            if not has_b64 and not has_text:
                raise ValueError(f"File '{item.filename}' must include either 'data_base64' or 'content_text'.")
            mime = (item.mime_type or "").strip() or ""
            if has_b64:
                raw_b64 = (item.data_base64 or "").strip()
                m = _DATA_URL_RE.match(raw_b64)
                if m:
                    if not mime and m.group(1):
                        mime = m.group(1).strip()
                    raw_b64 = m.group(2)
                b64_clean = re.sub(r"\s+", "", raw_b64)
                if not b64_clean:
                    raise ValueError(f"File '{item.filename}' data_base64 must not be empty.")
                if (len(b64_clean) * 3) // 4 > MAX_UPLOAD_FILE_BYTES + 1024:
                    raise ValueError(f"File '{item.filename}' exceeds max size of {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB.")
                try:
                    data = base64.b64decode(b64_clean, validate=True)
                except (binascii.Error, ValueError):
                    raise ValueError(f"File '{item.filename}' contains invalid base64 data.")
            else:
                text_val = item.content_text or ""
                if not text_val:
                    raise ValueError(f"File '{item.filename}' content_text must not be empty.")
                data = text_val.encode("utf-8")
            if not data:
                raise ValueError(f"File '{item.filename}' is empty.")
            if len(data) > MAX_UPLOAD_FILE_BYTES:
                raise ValueError(f"File '{item.filename}' exceeds max size of {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB.")
            total_bytes += len(data)
            if total_bytes > MAX_UPLOAD_TOTAL_BYTES:
                raise ValueError(f"Total upload size exceeds max of {MAX_UPLOAD_TOTAL_BYTES // (1024 * 1024)} MB.")
            safe_name = _sanitize_filename(item.filename, mime or None, idx, used_names)
            meta = prepare_attachment_file(data, filename=safe_name, mime_type=mime, target_dir=tmp_dir)
            paths.append(meta["path"])
            metas.append(meta)
        return paths, metas, tmp_dir
    except Exception:
        _cleanup_temp_dir(tmp_dir)
        raise


async def _materialize_upload_files(uploads: List[UploadFile]) -> Tuple[List[str], List[Dict[str, Any]], Optional[str]]:
    if not uploads:
        return [], [], None
    if len(uploads) > MAX_UPLOAD_FILES:
        raise ValueError(f"Too many files (max {MAX_UPLOAD_FILES}).")
    tmp_dir = tempfile.mkdtemp(prefix="metaai-upload-")
    paths: List[str] = []
    metas: List[Dict[str, Any]] = []
    used_names: set = set()
    total_bytes = 0
    try:
        for idx, upload in enumerate(uploads):
            safe_name = _sanitize_filename(upload.filename or f"upload_{idx}", upload.content_type, idx, used_names)
            chunks: List[bytes] = []
            file_bytes = 0
            while True:
                chunk = await upload.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                file_bytes += len(chunk)
                total_bytes += len(chunk)
                if file_bytes > MAX_UPLOAD_FILE_BYTES:
                    raise ValueError(f"File '{upload.filename}' exceeds max size of {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB.")
                if total_bytes > MAX_UPLOAD_TOTAL_BYTES:
                    raise ValueError(f"Total upload size exceeds max of {MAX_UPLOAD_TOTAL_BYTES // (1024 * 1024)} MB.")
                chunks.append(chunk)
            if file_bytes == 0:
                raise ValueError(f"File '{upload.filename}' is empty.")
            raw_data = b"".join(chunks)
            meta = await asyncio.to_thread(
                prepare_attachment_file,
                raw_data,
                safe_name,
                upload.content_type or "",
                tmp_dir,
            )
            paths.append(meta["path"])
            metas.append(meta)
        return paths, metas, tmp_dir
    except Exception:
        _cleanup_temp_dir(tmp_dir)
        raise
    finally:
        for upload in uploads:
            try:
                await upload.close()
            except Exception:
                pass


def _resolve_model_arg(model: Optional[str], thinking_mode: Optional[bool]) -> Optional[str]:
    if thinking_mode is not None:
        return "thinking" if thinking_mode else "instant"
    if model and str(model).strip():
        return normalize_mode(model, default=DEFAULT_META_MODE)
    return None


def _run_prompt(
    prompt: str,
    model: Optional[str],
    new_chat: bool,
    chat_url: Optional[str],
    timeout: Optional[int],
    file_paths: Optional[List[str]] = None,
    include_images: bool = True,
    image_format: str = "original",
    tmp_dir: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
):
    ev = cancel_event or threading.Event()
    _begin_active_task(prompt, job_id=None, cancel_event=ev)
    err_msg: Optional[str] = None
    try:
        if ev.is_set():
            raise RequestCancelledError("Request cancelled.")
        client = _get_or_create_client()
        return client.send_prompt(
            prompt=prompt,
            model=model,
            new_chat=new_chat,
            chat_url=chat_url,
            timeout=timeout,
            files=file_paths,
            extract_images=include_images,
            image_format=image_format,
            cancel_event=ev,
            on_phase=lambda phase: _set_active_phase(phase),
        )
    except Exception as exc:
        err_msg = str(exc)
        raise
    finally:
        _finish_active_task(ev, error=err_msg)
        _cleanup_temp_dir(tmp_dir)
        if err_msg is None:
            _maybe_save_session_after_chat()


def _inspect_client(init: bool, inspect_turn: bool = False):
    client = _get_or_create_client() if init else _client
    if client is None:
        return {"ready": False, "initialized": False, "cdp_url": CDP_URL, "session": _session_store.status()}
    info = client.debug_state()
    if inspect_turn:
        info["last_turn"] = client.inspect_last_turn()
    info["initialized"] = True
    info["session"] = _session_store.status()
    return info


def _capture_screenshot() -> bytes:
    client = _get_or_create_client()
    return client.screenshot_png()


def _has_any_session_source() -> bool:
    return bool(
        _session_store.remote_backend != "none"
        or _session_store.backup_enc
        or _session_store.seed_json
    )


def _restore_session_once() -> bool:
    global _restore_settled, _last_browser_ws
    try:
        profile_meta = read_profile_meta(CHROME_PROFILE_DIR)
        cookie_meta = None
        if profile_meta and profile_meta.get("restored"):
            try:
                cookie_meta = _session_store._remote_get_meta()
            except Exception:
                cookie_meta = None
            profile_ts = float(profile_meta.get("profile_updated_at") or 0.0)
            cookie_ts = float((cookie_meta or {}).get("updated_at") or 0.0)
            if not cookie_meta or cookie_ts <= profile_ts + 1.0:
                client = _get_or_create_client(navigate_if_blank=True)
                client.ensure_page_loaded(timeout=30.0)
                _last_browser_ws = client.browser_ws_url()
                current_cookies = client.export_cookies()
                _update_cached_auth_state(current_cookies, source="postgres_profile")
                if has_meta_auth_cookies(current_cookies) or not cookie_meta:
                    _session_store.mark_restored(current_cookies, "postgres_profile")
                    _restore_settled = True
                    print(
                        f"[session] Keeping restored Chrome profile snapshot "
                        f"({profile_meta.get('file_count', 0)} files, {len(current_cookies)} cookies visible).",
                        file=sys.stderr,
                        flush=True,
                    )
                    return True
                print(
                    "[session] Restored Chrome profile lacked Meta AI auth cookies; falling back to cookie backup.",
                    file=sys.stderr,
                    flush=True,
                )

        cookies, source = _session_store.load_boot_cookies()
        client = _get_or_create_client(navigate_if_blank=False)
        _last_browser_ws = client.browser_ws_url()
        if not cookies:
            client.ensure_page_loaded(timeout=30.0)
            _update_cached_auth_state(client.export_cookies(), source="chrome")
            _restore_settled = True
            _session_store.restore_completed = True
            return True
        count = client.import_cookies(cookies, reload_meta_ai=True)
        stats = client.last_import_stats
        _update_cached_auth_state(client.export_cookies(), source=source)
        if count <= 0:
            client.ensure_page_loaded(timeout=30.0)
            _session_store.last_restore_error = f"Imported 0 of {len(cookies)} cookies from {source}."
            _session_store.last_import_stats = stats
            print(f"[session] {_session_store.last_restore_error}", file=sys.stderr, flush=True)
            return False
        _session_store.mark_restored(cookies, source, import_stats=stats)
        _restore_settled = True
        failed = (stats or {}).get("failed", 0)
        suffix = f" ({failed} skipped: {(stats or {}).get('failed_names')})" if failed else ""
        print(f"[session] Restored {count} Meta AI cookies from {source}{suffix}.", file=sys.stderr, flush=True)
        return True
    except Exception as exc:
        _session_store.last_restore_error = str(exc)
        print(f"[session] Boot restore skipped/failed: {exc}", file=sys.stderr, flush=True)
        return False


def _ensure_page_loaded_best_effort() -> None:
    try:
        client = _get_or_create_client(navigate_if_blank=True)
        client.ensure_page_loaded(timeout=30.0)
        _update_cached_auth_state(client.export_cookies(), source="chrome")
    except Exception:
        pass


def _maybe_save_session_after_chat() -> None:
    global _post_chat_save_due
    if _session_store.remote_backend == "none" or not _restore_settled:
        return
    _post_chat_save_due = True


def _save_profile_snapshot_live() -> Dict[str, Any]:
    global _last_profile_save_info, _profile_dirty
    if not _profile_save_lock.acquire(blocking=False):
        return {"saved": False, "reason": "profile_save_in_progress"}
    try:
        res = save_profile_to_postgres(CHROME_PROFILE_DIR, live=True)
        _last_profile_save_info = res
        if res.get("saved"):
            _profile_dirty = False
            print(
                f"[session] Live-saved Chrome profile snapshot "
                f"({res['file_count']} files, {res['archive_bytes']} bytes) to postgres.",
                file=sys.stderr,
                flush=True,
            )
        return res
    except Exception as exc:
        err = {"saved": False, "reason": "error", "error": str(exc)}
        _last_profile_save_info = err
        print(f"[session] Live profile snapshot failed: {exc}", file=sys.stderr, flush=True)
        return err
    finally:
        _profile_save_lock.release()


def _trigger_profile_snapshot_background() -> None:
    threading.Thread(
        target=_save_profile_snapshot_live,
        name="profile-snapshot-live",
        daemon=True,
    ).start()


def _session_status_payload() -> Dict[str, Any]:
    info = _session_store.status()
    info["auth"] = _get_cached_auth_state()
    info["profile_backup"] = {
        "boot_restore": read_profile_meta(CHROME_PROFILE_DIR),
        "last_live_save": _last_profile_save_info or None,
    }
    return info


def _save_session_sync(force: bool = False, allow_restore_on_browser_restart: bool = True) -> Dict[str, Any]:
    global _last_browser_ws, _restore_settled, _profile_dirty
    client = _get_or_create_client(navigate_if_blank=True)
    ws_now = client.browser_ws_url()
    cookies = client.export_cookies()
    browser_restarted = bool(ws_now and _last_browser_ws and ws_now != _last_browser_ws)
    if (
        not force
        and allow_restore_on_browser_restart
        and browser_restarted
        and _has_any_session_source()
        and not has_meta_auth_cookies(cookies)
    ):
        print("[session] Detected Chrome restart without Meta AI auth cookies; re-restoring saved session.", file=sys.stderr, flush=True)
        _restore_session_once()
        return {
            "saved": False,
            "reason": "re_restored_after_browser_restart",
            "count": _session_store.last_restored_count,
        }
    if ws_now:
        _last_browser_ws = ws_now
    _update_cached_auth_state(cookies, source="novnc")
    current_url = client.current_url_safe()
    res = _session_store.save_if_changed(cookies, force=force, current_url=current_url)
    if force and res.get("saved"):
        _restore_settled = True
    if res.get("saved"):
        _profile_dirty = True
        print(
            f"[session] Saved {res['count']} Meta AI cookies to {res['backend']}.",
            file=sys.stderr,
            flush=True,
        )
    return res


def _export_session(encrypted: bool) -> Dict[str, Any]:
    client = _get_or_create_client()
    cookies = client.export_cookies()
    _update_cached_auth_state(cookies, source="chrome")
    if encrypted:
        return {
            "encrypted": True,
            "count": len(cookies),
            "blob": _session_store.encrypt_cookies(cookies),
        }
    return {"encrypted": False, "count": len(cookies), "cookies": cookies}


def _import_session(cookies: Optional[List[Dict[str, Any]]], blob: Optional[str], reload_page: bool) -> Dict[str, Any]:
    global _restore_settled, _last_browser_ws, _profile_dirty
    if blob:
        loaded = _session_store.decrypt_cookies(blob)
    elif cookies is not None:
        loaded = filter_meta_cookies(cookies)
    else:
        raise ValueError("Provide either 'blob' (encrypted) or 'cookies' (JSON list).")
    if not loaded:
        raise ValueError("No valid Meta AI / Facebook / Instagram cookies found in payload.")
    client = _get_or_create_client(navigate_if_blank=False)
    count = client.import_cookies(loaded, reload_meta_ai=reload_page)
    _last_browser_ws = client.browser_ws_url()
    _session_store.last_import_stats = client.last_import_stats
    live_cookies = client.export_cookies()
    auth_snap = _update_cached_auth_state(live_cookies, source="api")
    saved = None
    if _session_store.remote_backend != "none" and count > 0:
        saved = _session_store.save_if_changed(
            live_cookies,
            force=True,
            current_url=client.current_url_safe(),
        )
        if saved.get("saved"):
            _restore_settled = True
            _profile_dirty = True
    elif count > 0:
        _session_store.mark_restored(loaded, "manual_import", import_stats=client.last_import_stats)
        _restore_settled = True
    return {
        "ok": True,
        "configured": auth_snap["cookies_configured"],
        "cookie_count": auth_snap["cookie_count"],
        "datr_hint": auth_snap["datr_hint"],
        "ecto_1_sess_hint": auth_snap["ecto_1_sess_hint"],
        "imported": count,
        "import_stats": client.last_import_stats,
        "saved": saved,
    }


async def _session_sync_loop() -> None:
    global _post_chat_save_due, _last_post_chat_save_at, _last_profile_save_at, _last_browser_ws
    loop = asyncio.get_running_loop()

    # Wait briefly for Chrome CDP to be listening before boot VPN reconnect & session restore.
    for _ in range(15):
        ws_now = await _probe_browser_ws()
        if ws_now:
            _last_browser_ws = ws_now
            break
        await asyncio.sleep(0.5)

    # 1. If a sticky VPN country is saved (from noVNC or VPN_COUNTRY), reconnect Urban VPN
    #    BEFORE restoring/navigating to Meta AI so Meta AI never hits Heroku's raw US/EU IP.
    if _vpn_manager.has_sticky_target():
        try:
            await loop.run_in_executor(_executor, _vpn_boot_connect)
        except Exception as exc:
            print(f"[vpn] Boot reconnect failed: {exc}", file=sys.stderr, flush=True)

    if _has_any_session_source():
        retry_delays = (0.5, 1.5, 2.5, 3.5, 5.0)
        restored = False
        for delay in retry_delays:
            await asyncio.sleep(delay)
            if _is_worker_busy():
                continue
            restored = await loop.run_in_executor(_executor, _restore_session_once)
            if restored:
                break
        if not restored:
            await loop.run_in_executor(_executor, _ensure_page_loaded_best_effort)
    else:
        _session_store.restore_completed = True
        await asyncio.sleep(2.0)
        if not _is_worker_busy():
            await loop.run_in_executor(_executor, _ensure_page_loaded_best_effort)

    next_periodic = time.monotonic() + 5.0
    next_vpn_check = time.monotonic() + 2.0
    while True:
        await asyncio.sleep(1.0)
        if _is_worker_busy():
            continue
        now = time.monotonic()

        # Detect Chrome exit/restart (e.g. closing the last tab, crash, or RAM watchdog)
        # within 2 seconds so Urban VPN reconnects to the sticky country immediately.
        chrome_restarted = False
        if now >= next_vpn_check or now >= next_periodic:
            ws_now = await _probe_browser_ws()
            if ws_now and _last_browser_ws and ws_now != _last_browser_ws:
                chrome_restarted = True
                _last_browser_ws = ws_now
                print("[vpn] Detected Chrome restart; reconnecting sticky VPN before session sync.", file=sys.stderr, flush=True)
                try:
                    await loop.run_in_executor(_executor, _vpn_periodic_check, True)
                except Exception as exc:
                    print(f"[vpn] Post-restart reconnect failed: {exc}", file=sys.stderr, flush=True)
                next_vpn_check = time.monotonic() + VPN_CHECK_INTERVAL_SEC
            elif ws_now and not _last_browser_ws:
                _last_browser_ws = ws_now

        if not chrome_restarted and now >= next_vpn_check:
            try:
                await loop.run_in_executor(_executor, _vpn_periodic_check, False)
            except Exception as exc:
                print(f"[vpn] Periodic check failed: {exc}", file=sys.stderr, flush=True)
            next_vpn_check = time.monotonic() + VPN_CHECK_INTERVAL_SEC

        logged_in_now = _get_cached_auth_state().get("cookies_configured", False)
        interval = SESSION_SYNC_INTERVAL_SEC if logged_in_now else 5.0
        post_chat = _post_chat_save_due and (now - _last_post_chat_save_at >= 5.0)
        profile_min_gap = 15.0 if _last_profile_save_at == 0.0 else float(PROFILE_SYNC_INTERVAL_SEC)
        profile_due = (
            _session_store.remote_backend == "postgres"
            and _restore_settled
            and _profile_dirty
            and (now - _last_profile_save_at >= profile_min_gap)
        )
        if not post_chat and not profile_due and now < next_periodic:
            continue
        try:
            if _session_store.remote_backend != "none" and not _restore_settled:
                await loop.run_in_executor(_executor, _restore_session_once)
                next_periodic = time.monotonic() + interval
                continue
            if post_chat or now >= next_periodic:
                _post_chat_save_due = False
                if post_chat:
                    _last_post_chat_save_at = now
                await loop.run_in_executor(_executor, _save_session_sync, False, True)
                next_periodic = time.monotonic() + interval
            if _session_store.remote_backend == "postgres" and _profile_dirty and (
                time.monotonic() - _last_profile_save_at >= profile_min_gap
            ):
                _last_profile_save_at = time.monotonic()
                _trigger_profile_snapshot_background()
        except Exception as exc:
            print(f"[session] Periodic save failed: {exc}", file=sys.stderr, flush=True)
            next_periodic = time.monotonic() + interval


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _http_client, _sync_task
    _http_client = httpx.AsyncClient(
        base_url=NOVNC_BACKEND,
        follow_redirects=False,
        timeout=httpx.Timeout(30.0, connect=5.0),
    )
    _sync_task = asyncio.create_task(_session_sync_loop())
    yield
    if _sync_task is not None:
        _sync_task.cancel()
        try:
            await _sync_task
        except asyncio.CancelledError:
            pass
        _sync_task = None
    if _session_store.remote_backend != "none" and _restore_settled:
        try:
            _cancel_active_task(force_close_socket=False)
            loop = asyncio.get_running_loop()
            res = await asyncio.wait_for(
                loop.run_in_executor(_executor, _save_session_sync, False, False),
                timeout=9.0,
            )
            print(f"[session] Shutdown save result: {res}", file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"[session] Shutdown save failed: {exc}", file=sys.stderr, flush=True)
    if _http_client is not None:
        await _http_client.aclose()
        _http_client = None
    _upload_store.clear_all()
    _executor.submit(_shutdown_client).result()
    _executor.shutdown(wait=True)


app = FastAPI(title="Meta AI Chrome noVNC API (Low-RAM)", version=__version__, lifespan=lifespan)
if CORS_ALLOW_ORIGINS:
    app.add_middleware(
        _APICORSMiddleware,
        allow_origins=CORS_ALLOW_ORIGINS,
        allow_credentials=CORS_ALLOW_CREDENTIALS,
    )


class FileInput(BaseModel):
    filename: str = Field(..., min_length=1)
    mime_type: Optional[str] = None
    data_base64: Optional[str] = None
    content_text: Optional[str] = None


class PromptRequest(BaseModel):
    prompt: Optional[str] = None
    message: Optional[str] = None
    model: Optional[str] = None
    thinking_mode: Optional[bool] = None
    new_chat: Optional[bool] = None
    new_conversation: Optional[bool] = None
    chat_url: Optional[str] = None
    conversation_id: Optional[str] = None
    timeout: Optional[int] = Field(None, ge=5, le=3600)
    files: Optional[List[FileInput]] = None
    attachments: Optional[List[FileInput]] = None
    attachment_ids: Optional[List[str]] = None
    include_images: bool = True
    image_format: str = "original"


class SessionImportRequest(BaseModel):
    blob: Optional[str] = None
    cookies: Optional[List[Dict[str, Any]]] = None
    cookie_string: Optional[str] = None
    reload: bool = True


class VPNCountryRequest(BaseModel):
    country: str = Field(..., min_length=2, description="Any Urban VPN country name or ISO-2 code (e.g. 'India', 'Singapore', 'United Kingdom', 'USA').")
    connect_now: bool = True
    reload_meta_ai: bool = True


KNOWN_MODES = ["instant", "thinking"]


@app.get("/models")
@app.get("/api/models")
def list_models(_=Depends(verify_api_key)):
    return {
        "ok": True,
        "accepts_any_model": False,
        "models": KNOWN_MODES,
        "examples": KNOWN_MODES,
        "default": DEFAULT_META_MODE,
        "supports_media_upload": True,
        "supported_media": ["image", "video", "audio", "document"],
        "note": "Pass 'instant' (fast) or 'thinking' (deeper reasoning), or omit to keep the active mode.",
    }


@app.get("/health")
@app.get("/healthz")
async def health():
    cdp_ok = False
    try:
        async with httpx.AsyncClient(timeout=1.5) as probe:
            r = await probe.get(f"{CDP_URL}/json/version")
            cdp_ok = r.status_code == 200
    except Exception:
        cdp_ok = False
    auth = _get_cached_auth_state()
    return {
        "ok": True,
        "status": "ok",
        "version": __version__,
        "cdp_ready": cdp_ok,
        "browser_ready": cdp_ok,
        "browser_attached": _client is not None,
        "worker_busy": _is_worker_busy(),
        "cookies_configured": auth["cookies_configured"],
        "cookies_source": auth["cookies_source"],
        "session_backend": _session_store.remote_backend,
        "default_mode": DEFAULT_META_MODE,
        "media_upload_supported": True,
        "ffmpeg_available": is_ffmpeg_available(),
        **_vpn_manager.health_summary(),
    }


@app.get("/debug")
@app.get("/api/debug")
@app.get("/api/debug/page")
async def debug(init: bool = False, inspect_turn: bool = False, _=Depends(verify_api_key)):
    active = _active_snapshot()
    if (not init and not inspect_turn) or active["busy"]:
        tabs = await _probe_cdp_tabs()
        return {
            "ok": True,
            "ready": _client is not None,
            "initialized": _client is not None,
            "cdp_url": CDP_URL,
            "tab_count": len(tabs),
            "tabs": tabs,
            "active_task": active,
            "session": _session_status_payload(),
            "note": (
                "Worker is currently busy; returned live non-blocking state."
                if active["busy"]
                else "Pass ?init=true when idle to inspect full Meta AI DOM state."
            ),
        }
    try:
        loop = asyncio.get_running_loop()
        info = await asyncio.wait_for(
            loop.run_in_executor(_executor, _inspect_client, init or inspect_turn, inspect_turn),
            timeout=10.0,
        )
        info["ok"] = True
        info["active_task"] = _active_snapshot()
        return info
    except asyncio.TimeoutError:
        tabs = await _probe_cdp_tabs()
        return {
            "ok": True,
            "ready": _client is not None,
            "initialized": _client is not None,
            "cdp_url": CDP_URL,
            "tab_count": len(tabs),
            "tabs": tabs,
            "active_task": _active_snapshot(),
            "session": _session_status_payload(),
            "note": "DOM inspection timed out; returned non-blocking tab snapshot.",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/screenshot")
@app.get("/api/screenshot")
@app.get("/api/debug/screenshot")
def screenshot(_=Depends(verify_api_key)):
    try:
        png = _executor.submit(_capture_screenshot).result(timeout=30)
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/chat/cancel")
@app.post("/chat/cancel")
def chat_cancel(force: bool = False, _=Depends(verify_api_key)):
    was_busy, ev = _cancel_active_task(force_close_socket=force)
    if was_busy and ev is not None and not force:
        threading.Timer(1.5, _force_close_if_still_active, args=(ev,)).start()
    return {"ok": True, "cancelled": was_busy, "forced": force}


@app.post("/reset")
@app.post("/api/reset")
def reset(_=Depends(verify_api_key)):
    was_busy, _ = _cancel_active_task(force_close_socket=True)
    return {"ok": True, "status": "disconnected", "cancelled_active": was_busy}


@app.get("/api/session/status")
@app.get("/cookies/status")
def session_status(_=Depends(verify_api_key)):
    payload = _session_status_payload()
    auth = payload.get("auth") or {}
    return {
        "ok": True,
        "configured": bool(auth.get("cookies_configured")),
        "source": auth.get("cookies_source", "none"),
        "storage_backend": _session_store.remote_backend,
        "cookie_count": auth.get("cookie_count", 0),
        "datr_hint": auth.get("datr_hint", ""),
        "ecto_1_sess_hint": auth.get("ecto_1_sess_hint", ""),
        "cookie_names": auth.get("cookie_names", []),
        **payload,
    }


@app.get("/api/session/export")
def session_export(encrypted: bool = True, _=Depends(verify_api_key)):
    try:
        return _executor.submit(_export_session, encrypted).result(timeout=20)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/session/import")
def session_import(req: SessionImportRequest, _=Depends(verify_api_key)):
    try:
        cookies_list = req.cookies
        if cookies_list is None and req.cookie_string:
            cookies_list = parse_cookie_header_string(req.cookie_string)
        return _executor.submit(_import_session, cookies_list, req.blob, req.reload).result(timeout=45)
    except MetaAIAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except MetaAILimitError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/cookies")
def import_cookies_compat(
    payload: Union[List[Dict[str, Any]], SessionImportRequest, Dict[str, Any]] = Body(...),
    _=Depends(verify_api_key),
):
    """Drop-in compatibility endpoint for Cookie-Editor JSON arrays (e.g., from WhatsApp AI Agent)."""
    try:
        cookies_list: Optional[List[Dict[str, Any]]] = None
        blob: Optional[str] = None
        reload_page = True
        if isinstance(payload, list):
            cookies_list = payload
        elif isinstance(payload, SessionImportRequest):
            blob = payload.blob
            cookies_list = payload.cookies or (
                parse_cookie_header_string(payload.cookie_string) if payload.cookie_string else None
            )
            reload_page = payload.reload
        elif isinstance(payload, dict):
            blob = payload.get("blob")
            reload_page = bool(payload.get("reload", True))
            raw_c = payload.get("cookies")
            if isinstance(raw_c, list):
                cookies_list = raw_c
            elif isinstance(raw_c, dict):
                cookies_list = [
                    {"name": k, "value": str(v), "domain": ".meta.ai", "path": "/", "secure": True, "httpOnly": True, "sameSite": "Lax"}
                    for k, v in raw_c.items()
                    if v
                ]
            elif isinstance(payload.get("cookie_string"), str):
                cookies_list = parse_cookie_header_string(payload["cookie_string"])
        return _executor.submit(_import_session, cookies_list, blob, reload_page).result(timeout=45)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/session/save")
def session_save(force: bool = True, _=Depends(verify_api_key)):
    try:
        return _executor.submit(_save_session_sync, force).result(timeout=20)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/vpn/status")
def vpn_status(refresh: bool = False, _=Depends(verify_api_key)):
    try:
        if refresh and not _is_worker_busy():
            return _executor.submit(_vpn_manager.status_payload, True).result(timeout=25)
        return _vpn_manager.status_payload(refresh_live=False)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/vpn/country")
def vpn_set_country(req: VPNCountryRequest, _=Depends(verify_api_key)):
    def _do():
        res = _vpn_manager.set_sticky_country(req.country, connect_now=req.connect_now)
        _mark_profile_dirty()
        if req.connect_now and req.reload_meta_ai and (res.get("reconnect") or {}).get("connected"):
            _reload_meta_ai_if_attached()
        return res

    try:
        return _executor.submit(_do).result(timeout=65)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/vpn/reconnect")
def vpn_reconnect(reload_meta_ai: bool = True, _=Depends(verify_api_key)):
    def _do():
        res = _vpn_manager.ensure_connected_on_boot()
        if reload_meta_ai and res.get("connected"):
            _reload_meta_ai_if_attached()
        return res

    try:
        return _executor.submit(_do).result(timeout=65)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/vpn/clear")
def vpn_clear(_=Depends(verify_api_key)):
    try:
        return _vpn_manager.clear_sticky()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _prune_jobs() -> None:
    image_jobs = sorted(
        (
            (jid, j.get("finished_at") or j.get("created_at", 0.0))
            for jid, j in _jobs.items()
            if j.get("status") == "done"
            and isinstance(j.get("result"), dict)
            and any(
                isinstance(img, dict) and img.get("data_base64")
                for img in (j["result"].get("images") or [])
            )
        ),
        key=lambda item: item[1],
        reverse=True,
    )
    for jid, _ in image_jobs[_MAX_IMAGE_RESULTS:]:
        res = _jobs[jid].get("result")
        if isinstance(res, dict) and isinstance(res.get("images"), list):
            for img in res["images"]:
                if isinstance(img, dict):
                    img.pop("data_base64", None)
                    img["evicted"] = True

    if len(_jobs) <= _MAX_JOBS:
        return
    finished = sorted(
        ((jid, j.get("created_at", 0.0)) for jid, j in _jobs.items() if j.get("status") in ("done", "error")),
        key=lambda item: item[1],
    )
    for jid, _ in finished[: max(0, len(_jobs) - _MAX_JOBS)]:
        _jobs.pop(jid, None)


def _run_job(
    job_id: str,
    prompt: str,
    model: Optional[str],
    new_chat: bool,
    chat_url: Optional[str],
    timeout: Optional[int],
    file_paths: Optional[List[str]] = None,
    include_images: bool = True,
    image_format: str = "original",
    tmp_dir: Optional[str] = None,
) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            _cleanup_temp_dir(tmp_dir)
            return
        job["status"] = "running"
        job["phase"] = "starting"
        job["started_at"] = time.time()

    ev = threading.Event()
    _begin_active_task(prompt, job_id=job_id, cancel_event=ev)
    err_msg: Optional[str] = None
    err_code: Optional[int] = None

    def on_progress(partial_text: str, generating: bool, image_count: int = 0) -> None:
        with _jobs_lock:
            j = _jobs.get(job_id)
            if j is not None:
                j["partial_text"] = partial_text
                j["generating"] = generating
                j["image_count"] = image_count

    try:
        if ev.is_set():
            raise RequestCancelledError("Request cancelled.")
        client = _get_or_create_client()
        result = client.send_prompt(
            prompt=prompt,
            model=model,
            new_chat=new_chat,
            chat_url=chat_url,
            timeout=timeout,
            files=file_paths,
            extract_images=include_images,
            image_format=image_format,
            cancel_event=ev,
            on_progress=on_progress,
            on_phase=lambda phase: _set_active_phase(phase, job_id=job_id),
        )
        raw_imgs = result.get("images") or []
        for idx, img in enumerate(raw_imgs):
            if isinstance(img, dict):
                img["index"] = idx
                img["url"] = f"/api/chat/jobs/{job_id}/image/{idx}"
                img["evicted"] = False
        with _jobs_lock:
            j = _jobs.get(job_id)
            if j is not None:
                j["status"] = "done"
                j["phase"] = "done"
                j["generating"] = result.get("generating", False)
                j["partial_text"] = result.get("text", j.get("partial_text", ""))
                j["image_count"] = int(result.get("image_count") or len(raw_imgs))
                j["result"] = result
                j["finished_at"] = time.time()
                _prune_jobs()
    except Exception as exc:
        err_msg = str(exc)
        if isinstance(exc, MetaAIAuthError):
            err_code = 401
        elif isinstance(exc, MetaAILimitError):
            err_code = 429
        elif isinstance(exc, RequestCancelledError):
            err_code = 499
        elif isinstance(exc, ValueError):
            err_code = 400
        else:
            err_code = 500
        with _jobs_lock:
            j = _jobs.get(job_id)
            if j is not None:
                j["status"] = "error"
                j["phase"] = "error"
                j["generating"] = False
                j["error"] = err_msg
                j["error_code"] = err_code
                j["finished_at"] = time.time()
    finally:
        _finish_active_task(ev, error=err_msg)
        _cleanup_temp_dir(tmp_dir)
        if err_msg is None:
            _maybe_save_session_after_chat()


def _enqueue_job(
    prompt: str,
    model: Optional[str],
    new_chat: bool,
    chat_url: Optional[str],
    timeout: Optional[int],
    file_paths: List[str],
    include_images: bool,
    image_format: str,
    tmp_dir: Optional[str],
) -> Dict[str, Any]:
    job_id = uuid.uuid4().hex
    now = time.time()
    with _jobs_lock:
        _prune_jobs()
        _jobs[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "phase": "queued",
            "created_at": now,
            "started_at": None,
            "finished_at": None,
            "generating": False,
            "partial_text": "",
            "image_count": 0,
            "result": None,
            "error": None,
            "error_code": None,
        }
    try:
        _executor.submit(
            _run_job,
            job_id,
            prompt,
            model,
            new_chat,
            chat_url,
            timeout,
            file_paths,
            include_images,
            image_format,
            tmp_dir,
        )
    except Exception:
        _cleanup_temp_dir(tmp_dir)
        with _jobs_lock:
            _jobs.pop(job_id, None)
        raise
    return {"ok": True, "job_id": job_id, "status": "queued"}


@app.post("/upload")
@app.post("/api/upload")
async def upload_media(
    file: UploadFile = File(...),
    _=Depends(verify_api_key),
):
    chunks: List[bytes] = []
    total = 0
    try:
        while True:
            chunk = await file.read(_UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_UPLOAD_FILE_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"File '{file.filename or 'upload'}' exceeds {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB limit.",
                )
            chunks.append(chunk)
    finally:
        try:
            await file.close()
        except Exception:
            pass
    raw = b"".join(chunks)
    if not raw:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    try:
        meta = await asyncio.to_thread(
            _upload_store.save,
            raw,
            file.filename or "attachment",
            file.content_type or "",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "success": True, **meta}


@app.post("/chat/start", status_code=202)
@app.post("/api/chat/start", status_code=202)
@app.post("/api/image/start", status_code=202)
def chat_start(req: PromptRequest, _=Depends(verify_api_key)):
    prompt = (req.prompt if req.prompt is not None else req.message) or ""
    combined_files = list(req.files or []) + list(req.attachments or [])
    att_ids = list(req.attachment_ids or [])
    if not prompt.strip() and not combined_files and not att_ids:
        raise HTTPException(status_code=400, detail="Provide a prompt or at least one media file.")
    try:
        file_paths, metas, tmp_dir = _materialize_json_files(combined_files, att_ids)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not prompt.strip() and metas:
        prompt = default_prompt_for_attachments(metas)
    new_chat = bool(req.new_chat) if req.new_chat is not None else bool(req.new_conversation)
    chat_ref = req.chat_url or req.conversation_id
    eff_model = _resolve_model_arg(req.model, req.thinking_mode)
    res = _enqueue_job(
        prompt=prompt,
        model=eff_model,
        new_chat=new_chat,
        chat_url=chat_ref,
        timeout=req.timeout,
        file_paths=file_paths,
        include_images=req.include_images,
        image_format=req.image_format,
        tmp_dir=tmp_dir,
    )
    res["attachment_count"] = len(file_paths)
    return res


@app.get("/chat/jobs/{job_id}")
@app.get("/api/chat/jobs/{job_id}")
def chat_job_status(job_id: str, exclude_base64: bool = False, _=Depends(verify_api_key)):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        end_ts = job["finished_at"] or time.time()
        elapsed = round(max(0.0, end_ts - job["created_at"]), 2)
        payload: Dict[str, Any] = {
            "ok": job["status"] != "error",
            "job_id": job["job_id"],
            "status": job["status"],
            "phase": job.get("phase", job["status"]),
            "generating": job["generating"],
            "elapsed_sec": elapsed,
            "partial_text": job["partial_text"],
            "image_count": job.get("image_count", 0),
        }
        if job["status"] == "queued":
            active = _active_snapshot()
            payload["blocked_by"] = active if active["busy"] else None
        if job["status"] == "done":
            res = job["result"]
            if exclude_base64 and isinstance(res, dict) and isinstance(res.get("images"), list):
                trimmed = dict(res)
                trimmed["images"] = [
                    {k: v for k, v in img.items() if k != "data_base64"}
                    if isinstance(img, dict)
                    else img
                    for img in res["images"]
                ]
                payload["result"] = trimmed
            else:
                payload["result"] = res
        elif job["status"] == "error":
            payload["error"] = job["error"]
            payload["error_code"] = job.get("error_code")
        return payload


@app.get("/chat/jobs/{job_id}/image/{index}")
@app.get("/api/chat/jobs/{job_id}/image/{index}")
def chat_job_image(job_id: str, index: int, _=Depends(verify_api_key)):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        result = job.get("result") or {}
        images = result.get("images") or []
        if index < 0 or index >= len(images):
            raise HTTPException(status_code=404, detail="Image not found.")
        img = images[index]
        mime = str(img.get("mime_type") or "image/jpeg")
        b64 = str(img.get("data_base64") or "")
        if not b64:
            raise HTTPException(
                status_code=410,
                detail="Image payload was evicted from memory to stay within dyno RAM limits.",
            )
    try:
        raw = base64.b64decode(b64)
    except Exception:
        raise HTTPException(status_code=500, detail="Stored image data is corrupted.")
    return Response(
        content=raw,
        media_type=mime,
        headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


async def _await_prompt_or_disconnect(
    request: Request,
    fut: asyncio.Future,
    cancel_event: threading.Event,
    future_timeout: Optional[float],
):
    from fastapi.responses import JSONResponse

    loop = asyncio.get_running_loop()
    effective_timeout = future_timeout
    if SYNC_CHAT_DEADLINE_SEC is not None:
        effective_timeout = (
            min(future_timeout, float(SYNC_CHAT_DEADLINE_SEC))
            if future_timeout is not None
            else float(SYNC_CHAT_DEADLINE_SEC)
        )
    deadline = (time.monotonic() + effective_timeout) if effective_timeout is not None else None
    while not fut.done():
        wait_slice = 0.4
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                cancel_event.set()
                loop.call_later(1.5, _force_close_if_still_active, cancel_event)
                tabs = await _probe_cdp_tabs()
                active = _active_snapshot()
                return JSONResponse(
                    status_code=504,
                    content={
                        "detail": (
                            f"Sync request exceeded {round(float(effective_timeout), 1)}s "
                            "(returned JSON before Heroku's 30s H12 HTML timeout). "
                            "Use POST /api/chat/start + GET /api/chat/jobs/{job_id} for slow responses / image generation."
                        ),
                        "timed_out": True,
                        "active_task": active,
                        "tabs": tabs,
                        "session": _session_status_payload(),
                    },
                )
            wait_slice = min(wait_slice, remaining)
        done, _ = await asyncio.wait({fut}, timeout=wait_slice)
        if done:
            break
        if await request.is_disconnected():
            cancel_event.set()
            loop.call_later(1.5, _force_close_if_still_active, cancel_event)
            return Response(status_code=499)
    return fut.result()


@app.post("/chat")
@app.post("/api/chat")
@app.post("/image")
@app.post("/generate-image")
async def chat(req: PromptRequest, request: Request, _=Depends(verify_api_key)):
    prompt = (req.prompt if req.prompt is not None else req.message) or ""
    combined_files = list(req.files or []) + list(req.attachments or [])
    att_ids = list(req.attachment_ids or [])
    if not prompt.strip() and not combined_files and not att_ids:
        raise HTTPException(status_code=400, detail="Provide a prompt or at least one media file.")
    new_chat = bool(req.new_chat) if req.new_chat is not None else bool(req.new_conversation)
    chat_ref = req.chat_url or req.conversation_id
    eff_model = _resolve_model_arg(req.model, req.thinking_mode)

    tmp_dir: Optional[str] = None
    submitted = False
    cancel_event = threading.Event()
    try:
        file_paths, metas, tmp_dir = await asyncio.to_thread(_materialize_json_files, combined_files, att_ids)
        if not prompt.strip() and metas:
            prompt = default_prompt_for_attachments(metas)
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(
            _executor,
            _run_prompt,
            prompt,
            eff_model,
            new_chat,
            chat_ref,
            req.timeout,
            file_paths,
            req.include_images,
            req.image_format,
            tmp_dir,
            cancel_event,
        )
        submitted = True
        future_timeout = (req.timeout + 135) if (req.timeout is not None and req.timeout > 0) else None
        return await _await_prompt_or_disconnect(request, fut, cancel_event, future_timeout)
    except MetaAIAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except MetaAILimitError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if not submitted:
            _cleanup_temp_dir(tmp_dir)


def _validate_timeout_form(timeout: Optional[Union[int, str]]) -> Optional[int]:
    if timeout is None:
        return None
    if isinstance(timeout, str):
        s = timeout.strip()
        if not s:
            return None
        try:
            timeout = int(s)
        except ValueError:
            raise HTTPException(status_code=400, detail="timeout must be an integer between 5 and 3600.")
    if timeout < 5 or timeout > 3600:
        raise HTTPException(status_code=400, detail="timeout must be between 5 and 3600 seconds.")
    return timeout


def _parse_optional_bool_form(raw: Optional[str]) -> Optional[bool]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    low = raw.strip().lower()
    if low in ("1", "true", "yes"):
        return True
    if low in ("0", "false", "no"):
        return False
    return None


@app.post("/chat/upload")
@app.post("/api/chat/upload")
async def chat_upload(
    request: Request,
    prompt: str = Form(""),
    model: Optional[str] = Form(None),
    thinking_mode: Optional[str] = Form(None),
    new_chat: bool = Form(False),
    chat_url: Optional[str] = Form(None),
    conversation_id: Optional[str] = Form(None),
    timeout: Optional[str] = Form(None),
    include_images: bool = Form(True),
    image_format: str = Form("original"),
    files: List[UploadFile] = File(default=[]),
    _=Depends(verify_api_key),
):
    validated_timeout = _validate_timeout_form(timeout)
    if not (prompt or "").strip() and not files:
        raise HTTPException(status_code=400, detail="Provide a prompt or at least one file.")
    tmp_dir: Optional[str] = None
    submitted = False
    cancel_event = threading.Event()
    try:
        file_paths, metas, tmp_dir = await _materialize_upload_files(files)
        eff_prompt = prompt if (prompt or "").strip() else (default_prompt_for_attachments(metas) if metas else "")
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(
            _executor,
            _run_prompt,
            eff_prompt,
            _resolve_model_arg(model, _parse_optional_bool_form(thinking_mode)),
            new_chat,
            (chat_url or conversation_id or "").strip() or None,
            validated_timeout,
            file_paths,
            include_images,
            image_format,
            tmp_dir,
            cancel_event,
        )
        submitted = True
        future_timeout = (validated_timeout + 135) if (validated_timeout is not None and validated_timeout > 0) else None
        return await _await_prompt_or_disconnect(request, fut, cancel_event, future_timeout)
    except MetaAIAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except MetaAILimitError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if not submitted:
            _cleanup_temp_dir(tmp_dir)


@app.post("/chat/upload/start", status_code=202)
@app.post("/api/chat/upload/start", status_code=202)
@app.post("/chat/start-media", status_code=202)
@app.post("/api/chat/start-media", status_code=202)
async def chat_upload_start(
    prompt: str = Form(""),
    model: Optional[str] = Form(None),
    thinking_mode: Optional[str] = Form(None),
    new_chat: bool = Form(False),
    chat_url: Optional[str] = Form(None),
    conversation_id: Optional[str] = Form(None),
    timeout: Optional[str] = Form(None),
    include_images: bool = Form(True),
    image_format: str = Form("original"),
    files: List[UploadFile] = File(default=[]),
    _=Depends(verify_api_key),
):
    validated_timeout = _validate_timeout_form(timeout)
    if not (prompt or "").strip() and not files:
        raise HTTPException(status_code=400, detail="Provide a prompt or at least one file.")
    try:
        file_paths, metas, tmp_dir = await _materialize_upload_files(files)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    eff_prompt = prompt if (prompt or "").strip() else (default_prompt_for_attachments(metas) if metas else "")
    res = _enqueue_job(
        prompt=eff_prompt,
        model=_resolve_model_arg(model, _parse_optional_bool_form(thinking_mode)),
        new_chat=new_chat,
        chat_url=(chat_url or conversation_id or "").strip() or None,
        timeout=validated_timeout,
        file_paths=file_paths,
        include_images=include_images,
        image_format=image_format,
        tmp_dir=tmp_dir,
    )
    res["attachment_count"] = len(file_paths)
    return res


def _ws_backend_url(path: str, query: str) -> str:
    parsed = urlsplit(NOVNC_BACKEND)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    suffix = f"?{query}" if query else ""
    return f"{scheme}://{parsed.netloc}/{path.lstrip('/')}{suffix}"


async def _proxy_websocket(websocket: WebSocket, path: str) -> None:
    raw_protos = websocket.headers.get("sec-websocket-protocol", "")
    subprotocols = [p.strip() for p in raw_protos.split(",") if p.strip()]
    target_url = _ws_backend_url(path, websocket.url.query)

    try:
        async with websockets.connect(
            target_url,
            subprotocols=subprotocols or None,
            max_size=None,
            open_timeout=10,
            ping_interval=20,
            ping_timeout=20,
        ) as upstream:
            await websocket.accept(subprotocol=upstream.subprotocol)

            async def client_to_upstream():
                while True:
                    msg = await websocket.receive()
                    if msg["type"] == "websocket.disconnect":
                        break
                    if msg.get("bytes") is not None:
                        await upstream.send(msg["bytes"])
                    elif msg.get("text") is not None:
                        await upstream.send(msg["text"])

            async def upstream_to_client():
                async for data in upstream:
                    if isinstance(data, bytes):
                        await websocket.send_bytes(data)
                    else:
                        await websocket.send_text(data)

            t1 = asyncio.create_task(client_to_upstream())
            t2 = asyncio.create_task(upstream_to_client())
            done, pending = await asyncio.wait(
                {t1, t2},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, websockets.ConnectionClosed)):
                    raise exc
    except (WebSocketDisconnect, websockets.ConnectionClosed):
        pass
    except Exception:
        try:
            await websocket.close(code=1011)
        except Exception:
            pass


@app.websocket("/websockify")
async def websockify_proxy(websocket: WebSocket):
    await _proxy_websocket(websocket, "websockify")


@app.api_route("/{full_path:path}", methods=["GET", "POST", "HEAD", "OPTIONS"])
async def novnc_http_proxy(full_path: str, request: Request):
    assert _http_client is not None
    headers = {}
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in _HOP_BY_HOP or lk == "accept-encoding":
            continue
        headers[k] = v
    client_host = request.client.host if request.client else ""
    if client_host:
        existing_xff = headers.get("x-forwarded-for") or headers.get("X-Forwarded-For") or ""
        headers["X-Forwarded-For"] = f"{existing_xff}, {client_host}".strip(", ")

    target_path = "/" + full_path.lstrip("/")
    if request.url.query:
        target_path = f"{target_path}?{request.url.query}"

    body = await request.body() if request.method == "POST" else None
    try:
        upstream_resp = await _http_client.request(
            method=request.method,
            url=target_path,
            headers=headers,
            content=body,
        )
    except httpx.ConnectError:
        return Response(
            content=(
                '{"ok":true,"service":"metaai-novnc-api",'
                '"novnc":"not running (local Chrome mode)","docs":"/docs","health":"/health"}'
            ),
            status_code=503 if full_path.startswith("api/") else 200,
            media_type="application/json",
        )

    resp_headers = {
        k: v for k, v in upstream_resp.headers.items() if k.lower() not in _HOP_BY_HOP
    }
    return Response(
        content=upstream_resp.content,
        status_code=upstream_resp.status_code,
        headers=resp_headers,
    )
