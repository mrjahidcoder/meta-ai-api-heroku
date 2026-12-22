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
import glob
import os
import queue
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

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
from .storage import CookieStore
from .utils import (
    DEFAULT_UA,
    conversation_url,
    extract_conversation_id,
    is_allowed_meta_media_url,
    logger,
    normalize_mode,
)

try:
    from PIL import Image as PILImage
except ImportError:
    PILImage = None

MAX_STORED_JOBS = 60
MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MB per image
MAX_TOTAL_IMAGE_CACHE_BYTES = 40 * 1024 * 1024  # 40 MB total across all cached jobs
MAX_IMAGES_PER_JOB = 4
LOGIN_IDLE_TIMEOUT_SEC = 300.0  # Auto-close interactive login if abandoned for 5 min
IDLE_WATCHDOG_INTERVAL_SEC = 30.0


def get_process_memory_mb() -> Optional[int]:
    """Read Linux/Heroku cgroup memory (RSS + swap in MB). Returns None on non-Linux hosts."""
    try:
        # 1. cgroup v2 (modern Heroku containers)
        cg2_stat = Path("/sys/fs/cgroup/memory.stat")
        if cg2_stat.is_file():
            anon = 0
            for line in cg2_stat.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("anon "):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        anon = int(parts[1])
                    break
            swap = 0
            cg2_swap = Path("/sys/fs/cgroup/memory.swap.current")
            if cg2_swap.is_file():
                raw = cg2_swap.read_text(encoding="utf-8", errors="ignore").strip()
                if raw.isdigit():
                    swap = int(raw)
            if anon > 0:
                return int((anon + swap) // (1024 * 1024))

        # 2. cgroup v1 fallback
        cg1_stat = Path("/sys/fs/cgroup/memory/memory.stat")
        if cg1_stat.is_file():
            vals: Dict[str, int] = {}
            for line in cg1_stat.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    vals[parts[0]] = int(parts[1])
            rss = vals.get("total_rss", vals.get("rss", 0))
            swp = vals.get("total_swap", vals.get("swap", 0))
            if rss > 0:
                return int((rss + swp) // (1024 * 1024))

        # 3. /proc/*/smaps_rollup fallback
        total_kb = 0
        found = False
        for path_str in glob.glob("/proc/[0-9]*/smaps_rollup"):
            try:
                for line in Path(path_str).read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith(("Pss:", "SwapPss:")):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            total_kb += int(parts[1])
                            found = True
            except OSError:
                continue
        if found:
            return int(total_kb // 1024)
    except Exception:
        pass
    return None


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
        memory_limit_mb: Optional[int] = None,
        client_factory: Optional[Callable[[Dict[str, str], Optional[str]], Any]] = None,
    ):
        self.cookie_store = cookie_store
        self.headed = headed
        self.default_mode = normalize_mode(default_mode, default="instant")
        self.default_timeout = max(30, min(600, int(default_timeout or 120)))
        self.backend_preference = backend_preference
        if memory_limit_mb is None:
            try:
                raw_mem = int(os.getenv("MEMORY_LIMIT_MB", "420") or "420")
            except ValueError:
                raw_mem = 420
            self.memory_limit_mb = max(0, raw_mem)
        else:
            self.memory_limit_mb = max(0, int(memory_limit_mb))
        self._client_factory = client_factory

        self._client: Optional[Any] = None
        self._client_cookie_sig: Optional[str] = None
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
        self._last_watchdog_check: float = 0.0
        self._recycle_count: int = 0
        self._last_session_sync_at: Optional[float] = None

        # On-demand interactive login state (zero extra RAM when closed)
        self._login_mode: bool = False
        self._login_last_activity: float = 0.0
        self._login_saved: bool = False
        self._login_state_info: Dict[str, Any] = {}

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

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
        # Best-effort flush of rotated browser cookies to Postgres before stopping Chromium
        t = self._thread
        if t is not None and t.is_alive():
            try:
                self.run_control(lambda: self._sync_browser_session_on_worker(only_if_changed=True), timeout=3.0)
            except Exception:
                pass
        self._stop_event.set()
        self.cancel_active()
        self._queue.put(None)
        if t is not None and t.is_alive():
            t.join(timeout=8.0)
        with self._state_lock:
            self._thread = None
            self._browser_ready = False
            self._worker_busy = False
            self._active_job_id = None
            self._login_mode = False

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

    def _close_client_on_worker(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception as exc:
                logger.debug("Error closing MetaAI client: %s", exc)
            self._client = None
        self._client_cookie_sig = None
        with self._state_lock:
            self._browser_ready = False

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

    def _sync_browser_session_on_worker(self, *, source: str = "login", only_if_changed: bool = True) -> bool:
        """Capture live rotated cookies + localStorage from Playwright and persist to Postgres/file."""
        if self._client is None or not hasattr(self._client, "export_session_state"):
            return False
        try:
            records, origins = self._client.export_session_state()
            if not records:
                return False
            saved, _ = self.cookie_store.save_browser_session(
                records,
                origins=origins,
                source=source,
                only_if_changed=only_if_changed,
            )
            if saved:
                active = self.cookie_store.get_active()
                self._client_cookie_sig = self._cookie_signature(
                    active["cookies"],
                    active.get("cookie_records") or [],
                    active.get("access_token"),
                )
                if hasattr(self._client, "cookies"):
                    self._client.cookies = dict(active["cookies"])
                if hasattr(self._client, "cookie_records"):
                    self._client.cookie_records = list(active.get("cookie_records") or [])
                with self._state_lock:
                    self._last_session_sync_at = time.time()
                logger.info("[worker] Auto-synced %d live Meta AI cookies to %s.", len(records), self.cookie_store.backend_name)
            return saved
        except Exception as exc:
            logger.debug("[worker] Session auto-sync skipped: %s", exc)
            return False

    def _check_memory_watchdog_on_worker(self) -> bool:
        """If dyno RAM hits MEMORY_LIMIT_MB, flush cookies and recycle Chromium cleanly."""
        if self.memory_limit_mb <= 0 or self._client is None:
            return False
        with self._state_lock:
            if self._login_mode or self._worker_busy:
                return False
        mem_mb = get_process_memory_mb()
        if mem_mb is None or mem_mb < self.memory_limit_mb:
            return False
        logger.warning(
            "[worker] Dyno RAM %d MB >= limit %d MB; syncing cookies and recycling Chromium cleanly.",
            mem_mb,
            self.memory_limit_mb,
        )
        self._sync_browser_session_on_worker(only_if_changed=True)
        self._close_client_on_worker()
        with self._state_lock:
            self._recycle_count += 1
        return True

    def _ensure_client_on_worker(self, on_progress: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None) -> Any:
        active = self.cookie_store.get_active()
        cookies = active["cookies"]
        cookie_records = active.get("cookie_records") or []
        origins = active.get("origins") or []
        access_token = active.get("access_token")
        if not cookies.get("datr") or not cookies.get("ecto_1_sess"):
            raise AuthenticationError(
                "Meta AI session is not logged in. Use Live Browser Login at / (or POST /cookies)."
            )

        sig = self._cookie_signature(cookies, cookie_records, access_token)
        if self._client is not None and self._client_cookie_sig != sig:
            logger.info("[worker] Cookies changed; recycling browser session.")
            self._close_client_on_worker()

        if self._client is None:
            if self._client_factory is not None:
                self._client = self._client_factory(cookies, access_token)
            else:
                self._client = MetaAI(
                    cookies=cookies,
                    cookie_records=cookie_records,
                    origins=origins,
                    access_token=access_token,
                    headed=self.headed,
                    backend=self.backend_preference,
                )
            self._client_cookie_sig = sig

        # Ensure browser is launched (and auto-recover if dead)
        if hasattr(self._client, "_get_browser"):
            try:
                self._client._get_browser(on_progress=on_progress)
            except TypeError:
                self._client._get_browser()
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

        try:
            client = self._ensure_client_on_worker(on_progress=_on_progress)
            active_cookies = self.cookie_store.get_active()["cookies"]
            prompt = str(payload.get("prompt") or "").strip()
            new_chat = bool(payload.get("new_chat", False))
            chat_url = payload.get("chat_url")
            conv_id = None if new_chat else extract_conversation_id(chat_url)
            timeout_sec = max(30, min(600, int(payload.get("timeout") or self.default_timeout)))
            include_images = bool(payload.get("include_images", True))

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
                res = client.prompt(
                    prompt,
                    new_conversation=new_chat,
                    conversation_id=conv_id,
                    timeout=timeout_sec,
                    thinking_mode=thinking_mode,
                    cancel_event=job.cancel_event,
                    on_progress=_on_progress,
                )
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
                    "elapsed_seconds": round(time.time() - (job.started_at or job.created_at), 2),
                }
                job.stage = "done"
                job.status = "done"
                job.finished_at = time.time()
            # Auto-persist any rotated Meta AI session cookies after a successful turn
            self._sync_browser_session_on_worker(only_if_changed=True)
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
            with self._state_lock:
                self._worker_busy = False
                self._active_job_id = None
            job.done_event.set()
            self._enforce_memory_limits()
            self._check_memory_watchdog_on_worker()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                now = time.time()
                with self._state_lock:
                    login_expired = (
                        self._login_mode
                        and self._login_last_activity > 0
                        and (now - self._login_last_activity) >= LOGIN_IDLE_TIMEOUT_SEC
                    )
                if login_expired:
                    logger.info("[worker] Interactive login session timed out after idle period; closing.")
                    self._stop_login_on_worker()
                elif (now - self._last_watchdog_check) >= IDLE_WATCHDOG_INTERVAL_SEC:
                    self._last_watchdog_check = now
                    self._check_memory_watchdog_on_worker()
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
    # On-Demand Interactive Browser Login (No VNC / No Cookie-Editor Needed)
    # ================================================================

    def is_login_active(self) -> bool:
        with self._state_lock:
            return self._login_mode

    def _get_playwright_backend_on_worker(self):
        if self._client is None:
            return None
        browser = getattr(self._client, "_browser", None)
        if browser is not None and hasattr(browser, "login_capture_frame"):
            return browser
        if hasattr(self._client, "login_capture_frame"):
            return self._client
        return None

    def _save_if_logged_in_on_worker(self, info: Dict[str, Any], *, force_save: bool = False) -> bool:
        should_save = bool(info.get("logged_in")) or (force_save and bool(info.get("has_auth_cookies")))
        if not should_save:
            return False
        saved = self._sync_browser_session_on_worker(source="login", only_if_changed=not force_save)
        with self._state_lock:
            if saved or self.cookie_store.is_configured():
                self._login_saved = True
        return saved or self.cookie_store.is_configured()

    def _stop_login_on_worker(self) -> Dict[str, Any]:
        backend = self._get_playwright_backend_on_worker()
        saved_ok = False
        if backend is not None:
            try:
                info = backend.login_inspect()
                saved_ok = self._save_if_logged_in_on_worker(info, force_save=True)
                if saved_ok or self.cookie_store.is_configured():
                    if hasattr(backend, "finalize_login_page"):
                        backend.finalize_login_page()
                    with self._state_lock:
                        self._browser_ready = True
                else:
                    # Free RAM immediately if user closed login without signing in
                    self._close_client_on_worker()
            except Exception as exc:
                logger.debug("[worker] Login stop cleanup note: %s", exc)
                if not self.cookie_store.is_configured():
                    self._close_client_on_worker()

        with self._state_lock:
            self._login_mode = False
            self._login_last_activity = 0.0
            self._login_saved = saved_ok or self._login_saved
            state = dict(self._login_state_info)
        return {
            "ok": True,
            "active": False,
            "saved": saved_ok or self.cookie_store.is_configured(),
            "cookies": self.cookie_store.get_public_status(),
            "state": state,
        }

    def start_login_session(self, *, force: bool = False, timeout: float = 45.0) -> Dict[str, Any]:
        """Launch Chromium on https://www.meta.ai/ for interactive login via the dashboard."""
        with self._state_lock:
            if self._worker_busy and not force:
                raise RuntimeError("A chat/image job is currently running. Cancel it or pass force=true first.")
        if force:
            self.cancel_active()

        def _do_start():
            active = self.cookie_store.get_active()
            # Reuse alive browser if already running; otherwise start fresh allowing logged-out state
            backend = self._get_playwright_backend_on_worker()
            if backend is None or not backend.is_alive():
                self._close_client_on_worker()
                if self._client_factory is not None:
                    self._client = self._client_factory(active["cookies"], active.get("access_token"))
                else:
                    self._client = MetaAI(
                        cookies=active["cookies"],
                        cookie_records=active.get("cookie_records") or [],
                        origins=active.get("origins") or [],
                        access_token=active.get("access_token"),
                        headed=self.headed,
                        backend="playwright",
                        allow_empty_cookies=True,
                    )
                if hasattr(self._client, "_get_browser"):
                    try:
                        self._client._get_browser(allow_logged_out=True)
                    except TypeError:
                        self._client._get_browser()
                self._client_cookie_sig = self._cookie_signature(
                    active["cookies"],
                    active.get("cookie_records") or [],
                    active.get("access_token"),
                )
                backend = self._get_playwright_backend_on_worker()

            if backend is None:
                raise BrowserNotInstalledError("Playwright backend is required for Live Browser Login.")

            info = backend.login_inspect()
            saved = self._save_if_logged_in_on_worker(info, force_save=False)
            with self._state_lock:
                self._login_mode = True
                self._login_last_activity = time.time()
                self._login_saved = saved
                self._login_state_info = dict(info)
                self._browser_ready = True
                self._browser_backend = "playwright"
            return {
                "ok": True,
                "active": True,
                "saved": saved,
                **info,
            }

        return self.run_control(_do_start, timeout=timeout)

    def get_login_state(self) -> Dict[str, Any]:
        with self._state_lock:
            return {
                "ok": True,
                "active": self._login_mode,
                "saved": self._login_saved,
                "cookies_configured": self.cookie_store.is_configured(),
                **dict(self._login_state_info),
            }

    def capture_login_frame(self, quality: int = 68, timeout: float = 15.0) -> Dict[str, Any]:
        with self._state_lock:
            if not self._login_mode:
                raise RuntimeError("Live login session is not active. Click 'Open Live Meta AI Login' first.")
            self._login_last_activity = time.time()

        def _do_frame():
            backend = self._get_playwright_backend_on_worker()
            if backend is None or not backend.is_alive():
                raise RuntimeError("Login browser closed unexpectedly. Reopen Live Login.")
            frame = backend.login_capture_frame(quality=quality)
            saved = self._save_if_logged_in_on_worker(frame, force_save=False)
            meta = {k: v for k, v in frame.items() if k != "jpeg"}
            with self._state_lock:
                self._login_last_activity = time.time()
                self._login_state_info = dict(meta)
                if saved:
                    self._login_saved = True
            frame["saved"] = saved or self._login_saved
            return frame

        return self.run_control(_do_frame, timeout=timeout)

    def perform_login_action(self, action: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        with self._state_lock:
            if not self._login_mode:
                raise RuntimeError("Live login session is not active.")
            self._login_last_activity = time.time()

        def _do_action():
            backend = self._get_playwright_backend_on_worker()
            if backend is None or not backend.is_alive():
                raise RuntimeError("Login browser is not running.")
            kind = str(action.get("type") or "").strip().lower()
            if kind == "save":
                info = backend.login_inspect()
                saved = self._save_if_logged_in_on_worker(info, force_save=True)
                with self._state_lock:
                    self._login_last_activity = time.time()
                    self._login_state_info = dict(info)
                return {
                    "ok": True,
                    "saved": saved,
                    "cookies": self.cookie_store.get_public_status(),
                    **info,
                }

            info = backend.login_action(action)
            saved = self._save_if_logged_in_on_worker(info, force_save=False)
            with self._state_lock:
                self._login_last_activity = time.time()
                self._login_state_info = dict(info)
                if saved:
                    self._login_saved = True
            return {"ok": True, "saved": saved or self._login_saved, **info}

        return self.run_control(_do_action, timeout=timeout)

    def stop_login_session(self, timeout: float = 20.0) -> Dict[str, Any]:
        return self.run_control(self._stop_login_on_worker, timeout=timeout)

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

    def get_health(self) -> Dict[str, Any]:
        cookie_status = self.cookie_store.get_public_status()
        mem_mb = get_process_memory_mb()
        with self._state_lock:
            queued = sum(1 for r in self._jobs.values() if r.status == "queued")
            return {
                "ok": True,
                "status": "ok",
                "version": __version__,
                "browser_ready": self._browser_ready,
                "cdp_ready": self._browser_ready,
                "browser_attached": self._browser_ready,
                "worker_busy": self._worker_busy,
                "login_active": self._login_mode,
                "queued_jobs": queued,
                "active_job_id": self._active_job_id,
                "session_backend": cookie_status["storage_backend"],
                "browser_backend": self._browser_backend,
                "cookies_configured": cookie_status["configured"],
                "cookies_source": cookie_status["source"],
                "default_mode": self.default_mode,
                "memory_mb": mem_mb,
                "memory_limit_mb": self.memory_limit_mb,
                "recycle_count": self._recycle_count,
                "last_session_sync_at": self._last_session_sync_at,
                "last_error": self._last_error,
            }
