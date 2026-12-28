"""Dedicated single-thread browser worker and async job queue for MetaAI API.

Playwright's sync API is strictly single-thread affine, and a single Meta AI
browser tab cannot serve two prompts concurrently without corrupting state.
`BrowserWorker` owns the MetaAI client exclusively on one background thread:
- Serializes all chat, image, conversation, and reset operations cleanly.
- Keeps FastAPI's async event loop 100% non-blocking (avoids Heroku H12 timeouts).
- Supports per-job cancellation, image downloading/caching with memory bounds,
  and automatic browser crash recovery.
"""
from __future__ import annotations

from io import BytesIO
import base64
import queue
import shutil
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

import requests

from . import __version__
from .exceptions import (
    AuthenticationError,
    BrowserNotInstalledError,
    CancelledError,
    GenerationError,
    MetaAIError,
    TimeoutError as MetaAITimeoutError,
)
from .main import MetaAI
from .media_utils import (
    MAX_ATTACHMENTS_PER_REQUEST,
    UploadedMediaStore,
    default_prompt_for_attachments,
    is_ffmpeg_available,
    prepare_attachment_file,
)
from .storage import CookieStore
from .utils import (
    DEFAULT_UA,
    conversation_url,
    extract_conversation_id,
    is_allowed_meta_media_url,
    logger,
    normalize_mode,
)
from .vpn_manager import COUNTRY_CODE_TO_NAME, VPNConfigStore

try:
    from PIL import Image as PILImage
except ImportError:
    PILImage = None

MAX_STORED_JOBS = 60
MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MB per image
MAX_TOTAL_IMAGE_CACHE_BYTES = 40 * 1024 * 1024  # 40 MB total across all cached jobs
MAX_IMAGES_PER_JOB = 4


@dataclass
class JobRecord:
    job_id: str
    kind: str  # "chat" | "image"
    status: str = "queued"  # queued | running | done | error | cancelled
    stage: str = "queued"
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    error_code: Optional[int] = None
    image_blobs: List[Dict[str, Any]] = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    done_event: threading.Event = field(default_factory=threading.Event)


class _ControlTask:
    def __init__(self, fn: Callable[[], Any]):
        self.fn = fn
        self.result: Any = None
        self.error: Optional[BaseException] = None
        self.done_event = threading.Event()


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


def _convert_image_format(data: bytes, src_mime: str, target_format: Optional[str]) -> tuple[bytes, str]:
    """Convert generated WebP/PNG images to JPEG or PNG when requested (ideal for WhatsApp)."""
    fmt = str(target_format or "").strip().lower()
    if fmt not in ("jpeg", "jpg", "png", "webp"):
        return data, src_mime
    if fmt == "jpg":
        fmt = "jpeg"
    desired_mime = f"image/{fmt}"
    if src_mime == desired_mime or PILImage is None:
        return data, src_mime
    try:
        with PILImage.open(BytesIO(data)) as img:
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
                return converted, desired_mime
    except Exception as exc:
        logger.debug("[worker] Image format conversion to %s skipped: %s", fmt, exc)
    return data, src_mime


class BrowserWorker:
    """Single-thread worker owning the MetaAI browser instance and job queue."""

    def __init__(
        self,
        cookie_store: CookieStore,
        *,
        headed: bool = False,
        default_mode: str = "instant",
        default_timeout: int = 120,
        backend_preference: str = "auto",
        client_factory: Optional[Callable[[Dict[str, str], Optional[str]], Any]] = None,
        vpn_store: Optional[VPNConfigStore] = None,
    ):
        self.cookie_store = cookie_store
        self.vpn_store = vpn_store or VPNConfigStore(
            env=getattr(cookie_store, "_env", None),
            data_dir=str(getattr(cookie_store, "_data_dir", "")) or None,
            pg_kv=getattr(cookie_store, "_pg", None),
        )
        self.headed = headed
        self.default_mode = normalize_mode(default_mode, default="instant")
        self.default_timeout = max(30, min(600, int(default_timeout or 120)))
        self.backend_preference = backend_preference
        self._client_factory = client_factory

        self._client: Optional[Any] = None
        self._client_cookie_sig: Optional[str] = None
        self._client_vpn_sig: Optional[str] = None
        self._vpn_warmup_backend: Optional[Any] = None
        self._vpn_live: Dict[str, Any] = {}
        self._queue: queue.Queue = queue.Queue()
        self._state_lock = threading.RLock()
        self._jobs: "OrderedDict[str, JobRecord]" = OrderedDict()

        self._worker_busy = False
        self._active_job_id: Optional[str] = None
        self._browser_ready = False
        self._browser_backend: Optional[str] = None
        self._last_error: Optional[str] = None
        self._last_mode: str = self.default_mode
        self._last_debug_info: Dict[str, Any] = {}
        self._last_screenshot_png: Optional[bytes] = None
        self._last_screenshot_at: Optional[float] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.upload_store = UploadedMediaStore()

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="metaai-browser-worker",
                daemon=True,
            )
            self._thread.start()

    def shutdown(self) -> None:
        self._stop_event.set()
        self.cancel_active()
        self._queue.put(None)
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=8.0)
        try:
            self.upload_store.clear_all()
        except Exception:
            pass
        with self._state_lock:
            self._thread = None
            self._browser_ready = False
            self._worker_busy = False
            self._active_job_id = None

    def _cookie_signature(
        self,
        cookies: Dict[str, str],
        cookie_records: List[Dict[str, Any]],
        access_token: Optional[str],
    ) -> str:
        items = sorted((k, v) for k, v in cookies.items())
        rec_items = sorted(
            (r.get("domain", ""), r.get("name", ""), r.get("value", ""), bool(r.get("httpOnly")), bool(r.get("secure")), r.get("sameSite", ""))
            for r in cookie_records
        )
        return f"{items}|{rec_items}|{access_token or ''}"

    def _vpn_signature(self, vpn_cfg: Dict[str, Any]) -> str:
        if not vpn_cfg or not vpn_cfg.get("enabled"):
            return "off"
        return f"on|{vpn_cfg.get('country_code') or ''}|{vpn_cfg.get('country') or ''}"

    def _sync_vpn_live_from_backend(self, backend: Optional[Any]) -> None:
        if backend is None or not hasattr(backend, "get_vpn_status"):
            return
        st = backend.get_vpn_status()
        if isinstance(st, dict) and st:
            with self._state_lock:
                self._vpn_live = dict(st)

    def _close_vpn_warmup_on_worker(self) -> None:
        if self._vpn_warmup_backend is not None:
            try:
                self._vpn_warmup_backend.close()
            except Exception:
                pass
            self._vpn_warmup_backend = None

    def _close_client_on_worker(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception as exc:
                logger.debug("Error closing MetaAI client: %s", exc)
            self._client = None
        self._close_vpn_warmup_on_worker()
        self._client_cookie_sig = None
        self._client_vpn_sig = None
        with self._state_lock:
            self._browser_ready = False
            if self._vpn_live:
                self._vpn_live["connected"] = False
                self._vpn_live["proxy_active"] = False

    def _capture_debug_on_worker(self, *, take_screenshot: bool = False) -> Dict[str, Any]:
        if self._client is None or not hasattr(self._client, "capture_debug_state"):
            return {"alive": False, "url": None, "title": None}
        info = self._client.capture_debug_state(take_screenshot=take_screenshot)
        shot = info.pop("screenshot", None)
        with self._state_lock:
            self._last_debug_info = dict(info)
            if shot:
                self._last_screenshot_png = shot
                self._last_screenshot_at = time.time()
        return info

    def _ensure_client_on_worker(self, on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None) -> Any:
        active = self.cookie_store.get_active()
        cookies = active["cookies"]
        cookie_records = active.get("cookie_records") or []
        access_token = active.get("access_token")
        if not cookies.get("datr") or not cookies.get("ecto_1_sess"):
            raise AuthenticationError(
                "Meta AI cookies are not configured. Set META_AI_COOKIES_JSON (or META_AI_DATR & META_AI_ECTO_1_SESS) or POST /cookies."
            )

        vpn_cfg = self.vpn_store.get_active()
        vpn_sig = self._vpn_signature(vpn_cfg)
        sig = self._cookie_signature(cookies, cookie_records, access_token)

        if self._client is not None and (self._client_cookie_sig != sig or self._client_vpn_sig != vpn_sig):
            # If only cookies changed on an already VPN-connected Playwright browser, reuse the VPN tunnel!
            pw_browser = getattr(self._client, "_browser", None)
            if (
                self._client_vpn_sig == vpn_sig
                and vpn_cfg.get("enabled")
                and pw_browser is not None
                and hasattr(pw_browser, "load_meta_ai_with_cookies")
                and pw_browser.is_context_alive()
            ):
                logger.info("[worker] Cookies updated; reloading Meta AI over active Urban VPN session.")
                pw_browser.load_meta_ai_with_cookies(cookies, cookie_records, on_progress=on_progress)
                self._client.cookies = dict(cookies)
                self._client.cookie_records = list(cookie_records)
                self._client_cookie_sig = sig
                self._sync_vpn_live_from_backend(pw_browser)
                with self._state_lock:
                    self._browser_ready = True
                    self._browser_backend = getattr(self._client, "backend_name", None) or "playwright"
                return self._client
            logger.info("[worker] Cookies or VPN country changed; recycling browser session.")
            self._close_client_on_worker()

        if self._client is None:
            if self._client_factory is not None:
                self._close_vpn_warmup_on_worker()
                self._client = self._client_factory(cookies, access_token)
            else:
                self._client = MetaAI(
                    cookies=cookies,
                    cookie_records=cookie_records,
                    access_token=access_token,
                    headed=self.headed,
                    backend=self.backend_preference,
                    vpn_config=vpn_cfg if vpn_cfg.get("enabled") else None,
                    vpn_store=self.vpn_store,
                )
                # Hand off already-connected boot VPN browser so first request has zero VPN wait!
                if (
                    self._vpn_warmup_backend is not None
                    and self._client_vpn_sig == vpn_sig
                    and hasattr(self._vpn_warmup_backend, "is_context_alive")
                    and self._vpn_warmup_backend.is_context_alive()
                ):
                    warm = self._vpn_warmup_backend
                    self._vpn_warmup_backend = None
                    warm.load_meta_ai_with_cookies(cookies, cookie_records, on_progress=on_progress)
                    self._client._browser = warm
                    self._client.backend_name = "playwright"
                    self._client.generation_api.browser = warm
                else:
                    self._close_vpn_warmup_on_worker()
            self._client_cookie_sig = sig
            self._client_vpn_sig = vpn_sig

        # Ensure browser is launched (and auto-recover if dead)
        if hasattr(self._client, "_get_browser"):
            try:
                self._client._get_browser(on_progress=on_progress)
            except TypeError:
                self._client._get_browser()
        self._sync_vpn_live_from_backend(getattr(self._client, "_browser", None))
        with self._state_lock:
            self._browser_ready = True
            self._browser_backend = getattr(self._client, "backend_name", None) or "playwright"
        return self._client

    def _download_images(
        self,
        urls: List[str],
        cookies: Dict[str, str],
        target_format: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        blobs: List[Dict[str, Any]] = []
        if not urls:
            return blobs

        session = requests.Session()
        if cookies:
            session.cookies.update(cookies)
        headers = {
            "User-Agent": DEFAULT_UA,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Referer": "https://www.meta.ai/",
        }

        for src in urls[:MAX_IMAGES_PER_JOB]:
            if not is_allowed_meta_media_url(src):
                logger.warning("[worker] Skipping disallowed media URL host: %s", src[:80])
                continue
            try:
                resp = session.get(src, headers=headers, timeout=25, allow_redirects=False)
                if not resp.ok:
                    logger.warning("[worker] Failed fetching generated image (HTTP %d)", resp.status_code)
                    continue
                cl = resp.headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > MAX_IMAGE_BYTES:
                    continue
                raw = resp.content
                if not raw or len(raw) > MAX_IMAGE_BYTES:
                    continue
                mime = _sniff_image_mime(raw, resp.headers.get("content-type", ""))
                raw, mime = _convert_image_format(raw, mime, target_format)
                blobs.append({
                    "bytes": raw,
                    "mime_type": mime,
                    "source_url": src,
                    "size_bytes": len(raw),
                    "evicted": False,
                })
            except Exception as exc:
                logger.warning("[worker] Error fetching generated image: %s", exc)
        return blobs

    def _enforce_memory_limits(self) -> None:
        with self._state_lock:
            # 1. Bound total number of stored jobs (evict oldest completed jobs first)
            while len(self._jobs) > MAX_STORED_JOBS:
                evicted_key = None
                for jid, rec in self._jobs.items():
                    if rec.status in ("done", "error", "cancelled"):
                        evicted_key = jid
                        break
                if evicted_key is None:
                    break
                del self._jobs[evicted_key]

            # 2. Bound total cached image bytes across jobs
            total_bytes = sum(
                len(blob.get("bytes") or b"")
                for rec in self._jobs.values()
                for blob in rec.image_blobs
                if not blob.get("evicted")
            )
            if total_bytes <= MAX_TOTAL_IMAGE_CACHE_BYTES:
                return
            for rec in self._jobs.values():
                if total_bytes <= MAX_TOTAL_IMAGE_CACHE_BYTES:
                    break
                if rec.status not in ("done", "error", "cancelled"):
                    continue
                for blob in rec.image_blobs:
                    if not blob.get("evicted") and blob.get("bytes"):
                        total_bytes -= len(blob["bytes"])
                        blob["bytes"] = b""
                        blob["evicted"] = True

    def _execute_job_on_worker(self, job: JobRecord, payload: Dict[str, Any]) -> None:
        if job.cancel_event.is_set():
            with self._state_lock:
                job.status = "cancelled"
                job.error = "Job was cancelled before execution."
                job.error_code = 499
                job.finished_at = time.time()
            job.done_event.set()
            return

        with self._state_lock:
            job.status = "running"
            job.stage = "initializing"
            job.started_at = time.time()
            self._worker_busy = True
            self._active_job_id = job.job_id

        def _on_progress(stage_text: str, debug_dict: Optional[Dict[str, Any]] = None) -> None:
            with self._state_lock:
                job.stage = str(stage_text or "running")
                if isinstance(debug_dict, dict):
                    self._last_debug_info = dict(debug_dict)

        att_temp_dir: Optional[str] = None
        try:
            client = self._ensure_client_on_worker(on_progress=_on_progress)
            active_cookies = self.cookie_store.get_active()["cookies"]
            prompt = str(payload.get("prompt") or "").strip()
            new_chat = bool(payload.get("new_chat", False))
            chat_url = payload.get("chat_url")
            conv_id = None if new_chat else extract_conversation_id(chat_url)
            timeout_sec = max(30, min(600, int(payload.get("timeout") or self.default_timeout)))
            include_images = bool(payload.get("include_images", True))

            raw_attachments = list(payload.get("attachments") or [])
            attachment_ids = list(payload.get("attachment_ids") or [])
            staged_metas: List[Dict[str, Any]] = []
            staged_paths: List[str] = []
            if raw_attachments or attachment_ids:
                if len(raw_attachments) + len(attachment_ids) > MAX_ATTACHMENTS_PER_REQUEST:
                    raise ValueError(f"Too many attachments (max {MAX_ATTACHMENTS_PER_REQUEST} per message).")
                _on_progress("preparing_media")
                att_temp_dir = tempfile.mkdtemp(prefix="metaai-job-att-")
                if attachment_ids:
                    staged_metas.extend(self.upload_store.copy_to_dir(attachment_ids, att_temp_dir))
                for item in raw_attachments:
                    data_bytes = item.get("data_bytes")
                    if not isinstance(data_bytes, (bytes, bytearray)) or not data_bytes:
                        continue
                    staged_metas.append(
                        prepare_attachment_file(
                            bytes(data_bytes),
                            filename=str(item.get("filename") or "attachment"),
                            mime_type=str(item.get("mime_type") or ""),
                            target_dir=att_temp_dir,
                        )
                    )
                staged_paths = [m["path"] for m in staged_metas]
                if not prompt and staged_metas:
                    prompt = default_prompt_for_attachments(staged_metas)

            if payload.get("thinking_mode") is not None:
                thinking_mode = bool(payload["thinking_mode"])
                effective_mode = "thinking" if thinking_mode else "instant"
            elif payload.get("model"):
                effective_mode = normalize_mode(payload["model"], default=self.default_mode)
                thinking_mode = effective_mode == "thinking"
            else:
                effective_mode = self._last_mode if not new_chat else self.default_mode
                thinking_mode = effective_mode == "thinking"

            if job.kind == "image":
                _on_progress("generating_image")
                res = client.generate_image_new(
                    prompt,
                    orientation=payload.get("orientation") or "VERTICAL",
                    num_images=int(payload.get("num_images") or 1),
                    new_conversation=new_chat,
                    conversation_id=conv_id,
                    timeout=timeout_sec,
                    cancel_event=job.cancel_event,
                )
                raw_text = str(res.get("text") or "").strip()
                raw_urls = list(res.get("image_urls") or res.get("images") or [])
                out_cid = extract_conversation_id(res.get("conversation_id") or res.get("url")) or conv_id
            else:
                prompt_kwargs: Dict[str, Any] = {
                    "new_conversation": new_chat,
                    "conversation_id": conv_id,
                    "timeout": timeout_sec,
                    "thinking_mode": thinking_mode,
                    "cancel_event": job.cancel_event,
                    "on_progress": _on_progress,
                }
                if staged_paths:
                    prompt_kwargs["attachments"] = staged_paths
                res = client.prompt(prompt, **prompt_kwargs)
                raw_text = str(res.get("message") or res.get("text") or "").strip()
                raw_urls = list(res.get("image_urls") or res.get("urls") or [])
                out_cid = extract_conversation_id(res.get("conversation_id") or res.get("url")) or conv_id

            image_format = payload.get("image_format")
            blobs = self._download_images(raw_urls, active_cookies, target_format=image_format) if (include_images and raw_urls) else []
            out_url = conversation_url(out_cid)

            with self._state_lock:
                self._last_mode = effective_mode
                self._last_error = None
                job.image_blobs = blobs
                job.result = {
                    "text": raw_text,
                    "message": raw_text,
                    "conversation_id": out_cid,
                    "url": out_url,
                    "model": effective_mode,
                    "image_urls": raw_urls,
                    "image_count": len(blobs) if blobs else len(raw_urls),
                    "attachment_count": len(staged_metas),
                    "attachments": [
                        {
                            "filename": m.get("filename"),
                            "mime_type": m.get("mime_type"),
                            "original_mime_type": m.get("original_mime_type"),
                            "media_kind": m.get("media_kind"),
                            "size_bytes": m.get("size_bytes"),
                            "converted": bool(m.get("converted")),
                            "conversion_note": m.get("conversion_note"),
                        }
                        for m in staged_metas
                    ],
                    "elapsed_seconds": round(time.time() - (job.started_at or job.created_at), 2),
                }
                job.stage = "done"
                job.status = "done"
                job.finished_at = time.time()
        except ValueError as exc:
            with self._state_lock:
                self._last_error = str(exc)
                job.stage = "media_error"
                job.status = "error"
                job.error = str(exc)
                job.error_code = 400
                job.finished_at = time.time()
        except AuthenticationError as exc:
            self._capture_debug_on_worker(take_screenshot=True)
            self._close_client_on_worker()
            with self._state_lock:
                self._last_error = str(exc)
                job.stage = "auth_error"
                job.status = "error"
                job.error = str(exc)
                job.error_code = 401
                job.finished_at = time.time()
        except CancelledError as exc:
            self._capture_debug_on_worker(take_screenshot=True)
            with self._state_lock:
                job.stage = "cancelled"
                job.status = "cancelled"
                job.error = str(exc)
                job.error_code = 499
                job.finished_at = time.time()
        except MetaAITimeoutError as exc:
            self._capture_debug_on_worker(take_screenshot=True)
            with self._state_lock:
                self._last_error = str(exc)
                job.stage = "timeout"
                job.status = "error"
                job.error = str(exc)
                job.error_code = 504
                job.finished_at = time.time()
        except GenerationError as exc:
            self._capture_debug_on_worker(take_screenshot=True)
            with self._state_lock:
                self._last_error = str(exc)
                job.stage = "generation_error"
                job.status = "error"
                job.error = str(exc)
                job.error_code = 502
                job.finished_at = time.time()
        except BrowserNotInstalledError as exc:
            with self._state_lock:
                self._last_error = str(exc)
                job.stage = "browser_missing"
                job.status = "error"
                job.error = str(exc)
                job.error_code = 500
                job.finished_at = time.time()
        except Exception as exc:
            logger.exception("[worker] Unexpected job failure: %s", exc)
            self._capture_debug_on_worker(take_screenshot=True)
            if self._client is not None and hasattr(self._client, "is_browser_ready") and not self._client.is_browser_ready():
                self._close_client_on_worker()
            with self._state_lock:
                self._last_error = str(exc)
                job.stage = "error"
                job.status = "error"
                job.error = str(exc)
                job.error_code = 500
                job.finished_at = time.time()
        finally:
            if att_temp_dir:
                shutil.rmtree(att_temp_dir, ignore_errors=True)
            with self._state_lock:
                self._worker_busy = False
                self._active_job_id = None
            job.done_event.set()
            self._enforce_memory_limits()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue

            if item is None:
                break

            kind, arg1, arg2 = item
            if kind == "job":
                self._execute_job_on_worker(arg1, arg2)
            elif kind == "control":
                task: _ControlTask = arg1
                try:
                    task.result = task.fn()
                except BaseException as exc:
                    task.error = exc
                finally:
                    task.done_event.set()

        self._close_client_on_worker()

    # ================================================================
    # Public thread-safe API
    # ================================================================

    def submit_job(self, kind: str, payload: Dict[str, Any]) -> JobRecord:
        """Enqueue a chat or image job and return immediately."""
        self.start()
        job = JobRecord(job_id=uuid.uuid4().hex, kind=kind)
        with self._state_lock:
            self._jobs[job.job_id] = job
        self._queue.put(("job", job, dict(payload)))
        self._enforce_memory_limits()
        return job

    def wait_for_job(self, job: JobRecord, timeout: float = 180.0) -> JobRecord:
        """Block the calling worker thread (not asyncio loop!) until job finishes."""
        finished = job.done_event.wait(timeout=timeout)
        if not finished:
            job.cancel_event.set()
            raise MetaAITimeoutError(f"Job {job.job_id} timed out after {int(timeout)}s.")
        return job

    def run_control(self, fn: Callable[[], Any], timeout: float = 30.0) -> Any:
        """Execute a callable exclusively on the browser worker thread."""
        self.start()
        task = _ControlTask(fn)
        self._queue.put(("control", task, None))
        if not task.done_event.wait(timeout=timeout):
            raise MetaAITimeoutError("Timed out waiting for browser worker.")
        if task.error is not None:
            raise task.error
        return task.result

    def reset_browser(self, timeout: float = 20.0) -> None:
        """Cancel active jobs and recycle the browser session safely on the worker thread."""
        self.cancel_active()

        def _do_reset():
            self._close_client_on_worker()
            with self._state_lock:
                self._last_error = None
            return True

        self.run_control(_do_reset, timeout=timeout)

    def list_conversations(self, timeout: float = 30.0) -> List[Dict[str, str]]:
        def _do_list():
            client = self._ensure_client_on_worker()
            return client.list_conversations()

        return self.run_control(_do_list, timeout=timeout)

    def fetch_card_media(self, card_id: str, card_type: str = "IMAGE_CARD", timeout: float = 30.0) -> Dict[str, Any]:
        def _do_fetch():
            active = self.cookie_store.get_active()
            cookies = active["cookies"]
            if not cookies.get("datr") or not cookies.get("ecto_1_sess"):
                raise AuthenticationError("Meta AI cookies are not configured.")
            # Does not even require launching Chrome — uses HTTP GraphQL directly!
            client = self._client
            if client is None:
                if self._client_factory is not None:
                    client = self._client_factory(cookies, active.get("access_token"))
                else:
                    client = MetaAI(
                        cookies=cookies,
                        access_token=active.get("access_token"),
                        headed=self.headed,
                        backend=self.backend_preference,
                    )
            data = client.fetch_card_media(card_id, card_type)
            urls = client.generation_api.extract_media_urls(data)
            return {"data": data, "urls": urls}

        return self.run_control(_do_fetch, timeout=timeout)

    def cancel_active(self, job_id: Optional[str] = None) -> Dict[str, Any]:
        """Cancel a specific job or all currently active/queued jobs."""
        cancelled: List[str] = []
        with self._state_lock:
            targets = [self._jobs[job_id]] if (job_id and job_id in self._jobs) else list(self._jobs.values())
            for rec in targets:
                if rec.status in ("queued", "running"):
                    rec.cancel_event.set()
                    if rec.status == "queued":
                        rec.status = "cancelled"
                        rec.error = "Job cancelled."
                        rec.error_code = 499
                        rec.finished_at = time.time()
                        rec.done_event.set()
                    cancelled.append(rec.job_id)
        return {"cancelled_jobs": cancelled, "count": len(cancelled)}

    def serialize_job(self, job_id: str, *, exclude_base64: bool = False) -> Optional[Dict[str, Any]]:
        with self._state_lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return None
            is_cancelled = rec.status == "cancelled"
            public_status = "error" if is_cancelled else rec.status
            out: Dict[str, Any] = {
                "ok": public_status != "error",
                "job_id": rec.job_id,
                "kind": rec.kind,
                "status": public_status,
                "stage": rec.stage,
                "cancelled": is_cancelled,
                "created_at": rec.created_at,
                "started_at": rec.started_at,
                "finished_at": rec.finished_at,
                "error": rec.error,
                "error_code": rec.error_code,
                "result": None,
            }
            if rec.result is not None:
                images_meta = []
                for idx, blob in enumerate(rec.image_blobs):
                    entry: Dict[str, Any] = {
                        "index": idx,
                        "url": f"/api/chat/jobs/{rec.job_id}/image/{idx}",
                        "source_url": blob.get("source_url"),
                        "mime_type": blob.get("mime_type") or "image/jpeg",
                        "size_bytes": blob.get("size_bytes") or 0,
                        "evicted": bool(blob.get("evicted")),
                    }
                    if not exclude_base64 and not blob.get("evicted") and blob.get("bytes"):
                        entry["base64"] = base64.b64encode(blob["bytes"]).decode("ascii")
                    images_meta.append(entry)
                res_copy = dict(rec.result)
                res_copy["images"] = images_meta
                res_copy["image_count"] = len(images_meta)
                out["result"] = res_copy
            return out

    def get_job_image(self, job_id: str, index: int) -> Optional[Dict[str, Any]]:
        with self._state_lock:
            rec = self._jobs.get(job_id)
            if rec is None or index < 0 or index >= len(rec.image_blobs):
                return None
            blob = rec.image_blobs[index]
            if blob.get("evicted") or not blob.get("bytes"):
                return {"evicted": True}
            return {
                "evicted": False,
                "bytes": blob["bytes"],
                "mime_type": blob.get("mime_type") or "image/jpeg",
            }

    def list_jobs(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._state_lock:
            items = list(self._jobs.values())[-max(1, min(100, limit)):]
            items.reverse()
            out = []
            for rec in items:
                out.append({
                    "job_id": rec.job_id,
                    "kind": rec.kind,
                    "status": rec.status,
                    "created_at": rec.created_at,
                    "started_at": rec.started_at,
                    "finished_at": rec.finished_at,
                    "error": rec.error,
                    "conversation_id": (rec.result or {}).get("conversation_id"),
                    "model": (rec.result or {}).get("model"),
                    "image_count": len(rec.image_blobs),
                })
            return out

    def get_debug_page(self, *, refresh_if_idle: bool = True) -> Dict[str, Any]:
        """Return live browser diagnostic info (non-blocking if worker is busy)."""
        with self._state_lock:
            busy = self._worker_busy
            cached_info = dict(self._last_debug_info)
            active_id = self._active_job_id
            active_stage = self._jobs[active_id].stage if (active_id and active_id in self._jobs) else None
            has_shot = bool(self._last_screenshot_png)
            shot_at = self._last_screenshot_at
            last_err = self._last_error
            ready = self._browser_ready

        if not busy and refresh_if_idle and ready:
            try:
                live = self.run_control(lambda: self._capture_debug_on_worker(take_screenshot=True), timeout=12.0)
                cached_info = live
                with self._state_lock:
                    has_shot = bool(self._last_screenshot_png)
                    shot_at = self._last_screenshot_at
            except Exception as exc:
                cached_info["refresh_error"] = str(exc)

        return {
            "ok": True,
            "worker_busy": busy,
            "browser_ready": ready,
            "active_job_id": active_id,
            "active_stage": active_stage,
            "has_screenshot": has_shot,
            "screenshot_at": shot_at,
            "last_error": last_err,
            "page": cached_info,
        }

    def get_debug_screenshot(self, *, refresh_if_idle: bool = True) -> Optional[bytes]:
        """Return latest PNG screenshot of the headless browser (or capture fresh when idle)."""
        with self._state_lock:
            busy = self._worker_busy
            ready = self._browser_ready
            cached = self._last_screenshot_png

        if not busy and refresh_if_idle and ready:
            try:
                self.run_control(lambda: self._capture_debug_on_worker(take_screenshot=True), timeout=12.0)
                with self._state_lock:
                    cached = self._last_screenshot_png
            except Exception:
                pass
        return cached

    # ================================================================
    # Urban VPN Headless Controls (Thread-safe -> Worker Thread)
    # ================================================================

    def _active_playwright_backend_on_worker(self) -> Optional[Any]:
        if self._client is not None:
            b = getattr(self._client, "_browser", None)
            if b is not None and hasattr(b, "connect_vpn"):
                return b
        if self._vpn_warmup_backend is not None:
            return self._vpn_warmup_backend
        return None

    def _connect_vpn_on_worker(self, country: Optional[str] = None, country_code: str = "") -> Dict[str, Any]:
        vpn_cfg = self.vpn_store.get_active()
        target_country = str(country or vpn_cfg.get("country") or "").strip()
        target_code = str(country_code or vpn_cfg.get("country_code") or "").strip().upper()
        if not target_country and not target_code:
            return {"ok": False, "connected": False, "error": "VPN is disabled or no country is configured."}

        backend = self._active_playwright_backend_on_worker()
        if backend is not None and hasattr(backend, "is_context_alive") and backend.is_context_alive() and getattr(backend, "_vpn_context_alive", False):
            res = backend.connect_vpn(target_country, target_code)
            self._sync_vpn_live_from_backend(backend)
            self._client_vpn_sig = self._vpn_signature(self.vpn_store.get_active())
            if res.get("connected") and self._client is not None and getattr(backend, "_ready", False):
                try:
                    backend._page.goto("https://www.meta.ai/", wait_until="domcontentloaded", timeout=35000)
                except Exception:
                    pass
            return res

        # If cookies are configured and no client exists, launch full client (connects VPN before Meta AI).
        if self.cookie_store.is_configured() and self._client_factory is None:
            self._close_client_on_worker()
            try:
                self._ensure_client_on_worker()
                b = self._active_playwright_backend_on_worker()
                if b is not None:
                    self._sync_vpn_live_from_backend(b)
                    return b.get_vpn_status()
            except AuthenticationError as exc:
                # Even if Meta AI cookies were expired, keep live VPN status visible!
                b = self._active_playwright_backend_on_worker()
                if b is not None:
                    self._sync_vpn_live_from_backend(b)
                    st = dict(b.get_vpn_status())
                    st["meta_ai_note"] = str(exc)
                    return st
                with self._state_lock:
                    st = dict(self._vpn_live)
                st["meta_ai_note"] = str(exc)
                return st

        # No cookies configured yet (or warmup-only mode): launch persistent Playwright with Urban VPN only!
        from .playwright_backend import PlaywrightBackend

        self._close_client_on_worker()
        warm = PlaywrightBackend(
            cookies={},
            headed=self.headed,
            vpn_config={"enabled": True, "country": target_country, "country_code": target_code},
            vpn_store=self.vpn_store,
        )
        warm.setup(navigate_to_meta=False)
        self._vpn_warmup_backend = warm
        self._client_vpn_sig = self._vpn_signature(self.vpn_store.get_active())
        self._sync_vpn_live_from_backend(warm)
        with self._state_lock:
            self._browser_backend = "playwright"
        return warm.get_vpn_status()

    def schedule_boot_vpn_connect(self) -> None:
        """Queue non-blocking Urban VPN auto-connect right after FastAPI startup."""
        if self._client_factory is not None or not self.vpn_store.is_enabled():
            return
        self.start()

        def _do_boot():
            try:
                cfg = self.vpn_store.get_active()
                if not cfg.get("enabled") or not cfg.get("country"):
                    return {"skipped": True}
                logger.info(
                    "[vpn] Boot auto-connect starting for sticky country: %s (%s)",
                    cfg.get("country"),
                    cfg.get("country_code") or "?",
                )
                return self._connect_vpn_on_worker(cfg["country"], cfg.get("country_code", ""))
            except Exception as exc:
                logger.warning("[vpn] Boot auto-connect failed: %s", exc)
                with self._state_lock:
                    self._vpn_live["error"] = str(exc)
                    self._vpn_live["connected"] = False
                return {"ok": False, "error": str(exc)}

        self._queue.put(("control", _ControlTask(_do_boot), None))

    def get_vpn_status(self, *, refresh: bool = False) -> Dict[str, Any]:
        cfg = self.vpn_store.get_active()
        with self._state_lock:
            busy = self._worker_busy
            live = dict(self._vpn_live)

        if refresh and not busy and self._client_factory is None:
            def _do_inspect():
                b = self._active_playwright_backend_on_worker()
                if b is None or not hasattr(b, "inspect_vpn"):
                    return None
                st = b.inspect_vpn(check_ip=True)
                self._sync_vpn_live_from_backend(b)
                return st

            try:
                inspected = self.run_control(_do_inspect, timeout=25.0)
                if isinstance(inspected, dict):
                    live = dict(inspected)
            except Exception as exc:
                live["inspect_error"] = str(exc)

        return {
            "ok": True,
            "configured": cfg,
            "has_auth_token": bool(self.vpn_store.load_auth_tokens().get("AUTH_ANONYMOUS_AUTH_TOKEN")),
            "live": live,
            "supported_countries_count": len(COUNTRY_CODE_TO_NAME),
        }

    def set_vpn_auth_token(self, auth_token: Any, *, connect_now: bool = True) -> Dict[str, Any]:
        """Persist a fresh Urban VPN anonymous auth token (e.g. registered in browser) to Postgres & connect."""
        self.vpn_store.save_raw_auth_token(auth_token)
        cfg = self.vpn_store.get_active()
        out: Dict[str, Any] = {
            "ok": True,
            "token_saved": True,
            "configured": cfg,
        }
        if connect_now and cfg.get("enabled") and cfg.get("country") and self._client_factory is None:
            out["connect"] = self.run_control(
                lambda: self._connect_vpn_on_worker(cfg["country"], cfg.get("country_code", "")),
                timeout=85.0,
            )
        return out

    def set_vpn_country(self, country: str, *, connect_now: bool = True) -> Dict[str, Any]:
        saved = self.vpn_store.set_country(country)
        out: Dict[str, Any] = {"ok": True, "configured": saved}
        if connect_now and self._client_factory is None:
            out["connect"] = self.run_control(
                lambda: self._connect_vpn_on_worker(saved["country"], saved.get("country_code", "")),
                timeout=85.0,
            )
        return out

    def reconnect_vpn(self) -> Dict[str, Any]:
        cfg = self.vpn_store.get_active()
        if not cfg.get("enabled") or not cfg.get("country"):
            return {"ok": False, "connected": False, "error": "No sticky VPN country configured."}
        if self._client_factory is not None:
            return {"ok": True, "skipped": True, "configured": cfg}
        return self.run_control(
            lambda: self._connect_vpn_on_worker(cfg["country"], cfg.get("country_code", "")),
            timeout=85.0,
        )

    def clear_vpn(self, *, disable: bool = True) -> Dict[str, Any]:
        cfg = self.vpn_store.disable() if disable else self.vpn_store.clear_override()
        if self._client_factory is None:
            try:
                self.reset_browser(timeout=20.0)
            except Exception:
                pass
        with self._state_lock:
            self._vpn_live = {}
        return {"ok": True, "configured": cfg}

    def get_health(self) -> Dict[str, Any]:
        cookie_status = self.cookie_store.get_public_status()
        vpn_cfg = self.vpn_store.get_active()
        with self._state_lock:
            queued = sum(1 for r in self._jobs.values() if r.status == "queued")
            v_live = dict(self._vpn_live)
            v_steps = [str(s) for s in (v_live.get("steps") or [])[-6:]]
            return {
                "ok": True,
                "status": "ok",
                "version": __version__,
                "browser_ready": self._browser_ready,
                "cdp_ready": self._browser_ready,
                "browser_attached": self._browser_ready,
                "worker_busy": self._worker_busy,
                "queued_jobs": queued,
                "active_job_id": self._active_job_id,
                "session_backend": cookie_status["storage_backend"],
                "browser_backend": self._browser_backend,
                "cookies_configured": cookie_status["configured"],
                "cookies_source": cookie_status["source"],
                "default_mode": self.default_mode,
                "media_upload_supported": True,
                "ffmpeg_available": is_ffmpeg_available(),
                "last_error": self._last_error,
                "vpn_enabled": bool(vpn_cfg.get("enabled")),
                "vpn_connected": bool(v_live.get("connected")),
                "vpn_country": str(v_live.get("country") or ""),
                "vpn_country_code": str(v_live.get("country_code") or ""),
                "vpn_sticky_country": str(vpn_cfg.get("country") or "") if vpn_cfg.get("enabled") else "",
                "vpn_sticky_country_code": str(vpn_cfg.get("country_code") or "") if vpn_cfg.get("enabled") else "",
                "vpn_last_step": str(v_live.get("last_step") or (v_steps[-1] if v_steps else "")),
                "vpn_last_error": str(v_live.get("error") or ""),
                "vpn_steps": v_steps,
            }
