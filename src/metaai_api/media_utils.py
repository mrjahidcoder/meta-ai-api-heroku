"""Media attachment staging, validation, and ffmpeg transcoding for Meta AI uploads.

Meta AI's web composer (`input[type="file"]` next to
`button[data-testid="composer-add-attachment-button"]`) natively accepts:
- Images: JPEG, PNG, WebP, GIF, HEIC, HEIF, AVIF, TIFF
- Videos: MP4, MOV (video/mp4, video/quicktime)
- Documents / Text / Code: PDF, DOCX, DOC, XLSX, XLS, TXT, MD, CSV, JSON, etc.

For audio files (e.g. WhatsApp voice notes `.ogg`/`.opus`, `.mp3`, `.m4a`, `.wav`,
`.aac`, `.webm`) and non-MP4 videos (`.webm`, `.3gp`, `.mkv`, `.avi`), this module
automatically converts them via `ffmpeg` into compact, standards-compliant `video/mp4`
(H.264 + AAC) so Meta AI accepts the upload natively and processes the audio/video track.
"""
from __future__ import annotations

from io import BytesIO
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .utils import logger

try:
    from PIL import Image as PILImage
except ImportError:
    PILImage = None

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB per file
MAX_ATTACHMENTS_PER_REQUEST = 5
MAX_STAGED_UPLOAD_STORE_BYTES = 60 * 1024 * 1024  # 60 MB total staged via POST /upload
STAGED_UPLOAD_TTL_SECONDS = 15 * 60  # 15 minutes
FFMPEG_TIMEOUT_SECONDS = 90

NATIVE_IMAGE_MIMES = frozenset({
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/heic",
    "image/heif",
    "image/avif",
    "image/tiff",
})

NATIVE_VIDEO_MIMES = frozenset({
    "video/mp4",
    "video/quicktime",
})

NATIVE_DOC_MIMES = frozenset({
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel",
    "text/plain",
    "text/markdown",
    "text/html",
    "text/xml",
    "text/css",
    "text/javascript",
    "application/javascript",
    "text/typescript",
    "application/typescript",
    "application/json",
    "text/yaml",
    "application/x-yaml",
    "application/toml",
    "text/csv",
    "text/tab-separated-values",
    "application/graphql",
    "application/x-tex",
    "application/x-latex",
    "text/x-r-source",
    "text/x-vue",
    "text/x-svelte",
})

AUDIO_MIMES = frozenset({
    "audio/ogg",
    "audio/opus",
    "audio/mpeg",
    "audio/mp3",
    "audio/mp4",
    "audio/m4a",
    "audio/x-m4a",
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/aac",
    "audio/x-aac",
    "audio/webm",
    "audio/flac",
    "audio/amr",
    "audio/3gpp",
    "audio/3gpp2",
    "application/ogg",
})

AUDIO_EXTS = frozenset({
    ".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav", ".aac", ".amr", ".flac", ".wma",
})

CONVERTIBLE_VIDEO_MIMES = frozenset({
    "video/webm",
    "video/3gpp",
    "video/3gpp2",
    "video/x-matroska",
    "video/x-msvideo",
    "video/ogg",
    "video/mpeg",
})

CONVERTIBLE_VIDEO_EXTS = frozenset({
    ".webm", ".3gp", ".3g2", ".mkv", ".avi", ".ogv", ".mpeg", ".mpg", ".flv", ".wmv",
})

NATIVE_DOC_EXTS = frozenset({
    ".pdf", ".docx", ".doc", ".xlsx", ".xls",
    ".txt", ".text", ".rst", ".log", ".md", ".markdown", ".mdx",
    ".html", ".htm", ".xml", ".css", ".scss",
    ".js", ".mjs", ".jsx", ".ts", ".tsx",
    ".json", ".yaml", ".yml", ".toml", ".csv", ".tsv",
    ".graphql", ".gql", ".tex", ".latex", ".r", ".vue", ".svelte",
    ".py", ".pyi", ".rb", ".php", ".lua", ".rs", ".go", ".c", ".h",
    ".cpp", ".cc", ".hpp", ".cs", ".java", ".kt", ".scala", ".swift",
    ".sh", ".bash", ".zsh", ".ps1", ".bat", ".sql", ".ini", ".cfg", ".conf", ".env",
})

MIME_TO_EXT: Dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/avif": ".avif",
    "image/tiff": ".tiff",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/3gpp": ".3gp",
    "video/x-matroska": ".mkv",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/wav": ".wav",
    "audio/aac": ".aac",
    "audio/webm": ".webm",
    "audio/flac": ".flac",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "application/json": ".json",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
}


def find_ffmpeg() -> Optional[str]:
    return shutil.which("ffmpeg")


def is_ffmpeg_available() -> bool:
    return find_ffmpeg() is not None


def sanitize_filename(name: Optional[str], default_stem: str = "attachment", default_ext: str = ".bin") -> str:
    raw = os.path.basename(str(name or "").replace("\\", "/")).strip()
    raw = re.sub(r"[\x00-\x1f\x7f]+", "", raw)
    raw = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._")
    if not raw:
        ext = default_ext if default_ext.startswith(".") else f".{default_ext}"
        return f"{default_stem}{ext}"
    stem, ext = os.path.splitext(raw)
    stem = (stem or default_stem)[:80]
    ext = ext.lower()[:12]
    if not ext:
        ext = default_ext if default_ext.startswith(".") else f".{default_ext}"
    return f"{stem}{ext}"


def sniff_mime(data: bytes, declared_mime: str = "", filename: str = "") -> str:
    """Detect canonical MIME type from magic bytes, declared header, and filename."""
    base_declared = str(declared_mime or "").split(";")[0].strip().lower()
    ext = os.path.splitext(str(filename or ""))[1].lower()

    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return "video/x-msvideo"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 4 and data[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    if len(data) >= 2 and data[:2] == b"BM":
        return "image/bmp"
    if len(data) >= 5 and data[:5] == b"%PDF-":
        return "application/pdf"
    if len(data) >= 4 and data[:4] == b"OggS":
        return "audio/ogg"
    if len(data) >= 4 and data[:4] == b"fLaC":
        return "audio/flac"
    if len(data) >= 3 and data[:3] == b"ID3":
        return "audio/mpeg"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0 and (ext in (".mp3", ".aac", "") or base_declared.startswith("audio/")):
        if ext == ".aac" or base_declared in ("audio/aac", "audio/x-aac"):
            return "audio/aac"
        return "audio/mpeg"
    if len(data) >= 4 and data[:4] == b"\x1a\x45\xdf\xa3":
        # EBML header: WebM or Matroska (could be audio/webm or video/webm)
        if base_declared.startswith("audio/") or ext in (".weba",):
            return "audio/webm"
        if ext == ".mkv" or base_declared == "video/x-matroska":
            return "video/x-matroska"
        return "video/webm"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12].decode("ascii", errors="ignore").lower()
        if brand in ("avif", "avis"):
            return "image/avif"
        if brand in ("heic", "heix", "hevc", "hevx"):
            return "image/heic"
        if brand in ("mif1", "msf1", "heif"):
            return "image/heif"
        if brand == "qt  ":
            return "video/quicktime"
        if brand.startswith("3gp") or brand.startswith("3g2"):
            return "audio/3gpp" if base_declared.startswith("audio/") else "video/3gpp"
        if brand in ("m4a ", "m4b ") or base_declared in ("audio/mp4", "audio/m4a", "audio/x-m4a") or ext == ".m4a":
            return "audio/mp4"
        return "video/mp4"

    if base_declared and base_declared not in ("application/octet-stream", "binary/octet-stream"):
        return base_declared

    if ext:
        guessed, _ = mimetypes.guess_type(f"file{ext}")
        if guessed:
            return guessed.lower()
        if ext in AUDIO_EXTS:
            return "audio/ogg" if ext in (".ogg", ".oga", ".opus") else "audio/mpeg"
        if ext in CONVERTIBLE_VIDEO_EXTS:
            return "video/webm" if ext == ".webm" else "video/x-matroska"
        if ext in NATIVE_DOC_EXTS:
            return "text/plain"

    return "application/octet-stream"


def classify_media_kind(mime_type: str, filename: str = "") -> str:
    base = str(mime_type or "").split(";")[0].strip().lower()
    ext = os.path.splitext(str(filename or ""))[1].lower()
    if base.startswith("image/"):
        return "image"
    if base in AUDIO_MIMES or base.startswith("audio/") or ext in AUDIO_EXTS:
        return "audio"
    if base.startswith("video/") or ext in CONVERTIBLE_VIDEO_EXTS or ext in (".mp4", ".mov"):
        return "video"
    return "document"


def _run_ffmpeg_convert(cmd: List[str], label: str) -> None:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=FFMPEG_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"Timed out converting {label} via ffmpeg after {FFMPEG_TIMEOUT_SECONDS}s.") from exc
    if proc.returncode != 0:
        err_tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise ValueError(f"ffmpeg failed converting {label}: {err_tail or f'exit code {proc.returncode}'}")


def _convert_audio_to_mp4(src_path: str, dst_path: str) -> None:
    """Wrap any audio/voice note into a tiny H.264+AAC MP4 accepted by Meta AI's composer."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise ValueError(
            "Audio upload requires ffmpeg on the Meta AI server to wrap audio into MP4 for Meta AI's file uploader."
        )
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        "-f", "lavfi",
        "-i", "color=c=black:s=320x180:r=1",
        "-i", src_path,
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-tune", "stillimage",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "96k",
        "-ac", "1",
        "-ar", "44100",
        "-shortest",
        "-movflags", "+faststart",
        dst_path,
    ]
    _run_ffmpeg_convert(cmd, "audio to MP4")


def _convert_video_to_mp4(src_path: str, dst_path: str) -> None:
    """Transcode non-MP4/MOV videos (webm, 3gp, mkv, avi) into H.264+AAC MP4 for Meta AI."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise ValueError(
            "Converting non-MP4 video requires ffmpeg on the Meta AI server."
        )
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        "-i", src_path,
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "96k",
        "-movflags", "+faststart",
        dst_path,
    ]
    _run_ffmpeg_convert(cmd, "video to MP4")


def prepare_attachment_file(
    data: bytes,
    filename: str = "attachment",
    mime_type: str = "",
    target_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate, optionally convert (audio/non-MP4 video/exotic image), and write attachment to target_dir."""
    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        raise ValueError("Uploaded media file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"Uploaded media exceeds maximum allowed size ({MAX_UPLOAD_BYTES // (1024 * 1024)} MB).")

    out_dir = target_dir or tempfile.mkdtemp(prefix="metaai-att-")
    os.makedirs(out_dir, exist_ok=True)

    detected_mime = sniff_mime(bytes(data), declared_mime=mime_type, filename=filename)
    media_kind = classify_media_kind(detected_mime, filename=filename)
    ext = os.path.splitext(str(filename or ""))[1].lower()
    unique_prefix = uuid.uuid4().hex[:8]

    # 1. Audio -> wrap in compact MP4 video so Meta AI's composer natively accepts & hears it
    if media_kind == "audio":
        src_ext = ext if ext in AUDIO_EXTS else MIME_TO_EXT.get(detected_mime, ".ogg")
        safe_src = sanitize_filename(filename, default_stem="audio", default_ext=src_ext)
        src_path = os.path.join(out_dir, f"src_{unique_prefix}_{safe_src}")
        stem = os.path.splitext(safe_src)[0]
        dst_name = f"{stem}.mp4"
        dst_path = os.path.join(out_dir, f"{unique_prefix}_{dst_name}")
        with open(src_path, "wb") as f:
            f.write(data)
        try:
            _convert_audio_to_mp4(src_path, dst_path)
        finally:
            try:
                os.remove(src_path)
            except OSError:
                pass
        size_out = os.path.getsize(dst_path)
        if size_out <= 0 or size_out > MAX_UPLOAD_BYTES:
            raise ValueError("Converted audio MP4 is empty or exceeds size limit.")
        return {
            "path": dst_path,
            "filename": dst_name,
            "mime_type": "video/mp4",
            "original_mime_type": detected_mime,
            "media_kind": "audio",
            "size_bytes": size_out,
            "converted": True,
            "conversion_note": "audio_to_mp4",
        }

    # 2. Video: native MP4/MOV passes straight through; other containers convert to MP4
    if media_kind == "video":
        if detected_mime in NATIVE_VIDEO_MIMES or ext in (".mp4", ".mov"):
            final_mime = "video/quicktime" if (detected_mime == "video/quicktime" or ext == ".mov") else "video/mp4"
            final_ext = ".mov" if final_mime == "video/quicktime" else ".mp4"
            clean_name = sanitize_filename(filename, default_stem="video", default_ext=final_ext)
            if os.path.splitext(clean_name)[1].lower() not in (".mp4", ".mov"):
                clean_name = f"{os.path.splitext(clean_name)[0]}{final_ext}"
            dst_path = os.path.join(out_dir, f"{unique_prefix}_{clean_name}")
            with open(dst_path, "wb") as f:
                f.write(data)
            return {
                "path": dst_path,
                "filename": clean_name,
                "mime_type": final_mime,
                "original_mime_type": detected_mime,
                "media_kind": "video",
                "size_bytes": len(data),
                "converted": False,
                "conversion_note": None,
            }

        src_ext = ext if ext in CONVERTIBLE_VIDEO_EXTS else MIME_TO_EXT.get(detected_mime, ".webm")
        safe_src = sanitize_filename(filename, default_stem="video", default_ext=src_ext)
        src_path = os.path.join(out_dir, f"src_{unique_prefix}_{safe_src}")
        stem = os.path.splitext(safe_src)[0]
        dst_name = f"{stem}.mp4"
        dst_path = os.path.join(out_dir, f"{unique_prefix}_{dst_name}")
        with open(src_path, "wb") as f:
            f.write(data)
        try:
            _convert_video_to_mp4(src_path, dst_path)
        finally:
            try:
                os.remove(src_path)
            except OSError:
                pass
        size_out = os.path.getsize(dst_path)
        if size_out <= 0 or size_out > MAX_UPLOAD_BYTES:
            raise ValueError("Converted video MP4 is empty or exceeds size limit.")
        return {
            "path": dst_path,
            "filename": dst_name,
            "mime_type": "video/mp4",
            "original_mime_type": detected_mime,
            "media_kind": "video",
            "size_bytes": size_out,
            "converted": True,
            "conversion_note": "video_to_mp4",
        }

    # 3. Image: native Meta AI image formats pass straight through; others convert to PNG
    if media_kind == "image":
        if detected_mime in NATIVE_IMAGE_MIMES:
            final_ext = MIME_TO_EXT.get(detected_mime, ".jpg")
            clean_name = sanitize_filename(filename, default_stem="image", default_ext=final_ext)
            if os.path.splitext(clean_name)[1].lower() not in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif", ".avif", ".tif", ".tiff"):
                clean_name = f"{os.path.splitext(clean_name)[0]}{final_ext}"
            dst_path = os.path.join(out_dir, f"{unique_prefix}_{clean_name}")
            with open(dst_path, "wb") as f:
                f.write(data)
            return {
                "path": dst_path,
                "filename": clean_name,
                "mime_type": detected_mime,
                "original_mime_type": detected_mime,
                "media_kind": "image",
                "size_bytes": len(data),
                "converted": False,
                "conversion_note": None,
            }
        if PILImage is not None:
            try:
                with PILImage.open(BytesIO(data)) as im:
                    buf = BytesIO()
                    im.save(buf, format="PNG")
                    png_bytes = buf.getvalue()
                stem = os.path.splitext(sanitize_filename(filename, default_stem="image", default_ext=".png"))[0]
                dst_name = f"{stem}.png"
                dst_path = os.path.join(out_dir, f"{unique_prefix}_{dst_name}")
                with open(dst_path, "wb") as f:
                    f.write(png_bytes)
                return {
                    "path": dst_path,
                    "filename": dst_name,
                    "mime_type": "image/png",
                    "original_mime_type": detected_mime,
                    "media_kind": "image",
                    "size_bytes": len(png_bytes),
                    "converted": True,
                    "conversion_note": "image_to_png",
                }
            except Exception as exc:
                logger.warning("[media] Pillow conversion fallback failed: %s", exc)
        raise ValueError(f"Unsupported image format: {detected_mime}")

    # 4. Documents / text / code accepted by Meta AI
    if detected_mime in NATIVE_DOC_MIMES or detected_mime.startswith("text/") or ext in NATIVE_DOC_EXTS:
        final_ext = ext if ext in NATIVE_DOC_EXTS else MIME_TO_EXT.get(detected_mime, ".txt")
        clean_name = sanitize_filename(filename, default_stem="document", default_ext=final_ext)
        dst_path = os.path.join(out_dir, f"{unique_prefix}_{clean_name}")
        with open(dst_path, "wb") as f:
            f.write(data)
        return {
            "path": dst_path,
            "filename": clean_name,
            "mime_type": detected_mime,
            "original_mime_type": detected_mime,
            "media_kind": "document",
            "size_bytes": len(data),
            "converted": False,
            "conversion_note": None,
        }

    raise ValueError(f"Unsupported attachment type '{detected_mime}' ({filename}). Supported: image, video, audio, PDF, Office docs, and text/code.")


def default_prompt_for_attachments(metas: List[Dict[str, Any]]) -> str:
    """Return a clean default prompt when a user sends media with no text caption."""
    kinds = {m.get("media_kind") for m in metas}
    if kinds == {"audio"}:
        return "Please listen to this audio message and respond naturally in the same language."
    if kinds == {"video"}:
        return "Please watch and listen to this video and respond naturally."
    if kinds == {"image"}:
        return "Please look at this image and respond naturally."
    if kinds == {"document"}:
        return "Please review this document and respond naturally."
    return "Please review the attached media and respond naturally."


class UploadedMediaStore:
    """Bounded, TTL-expiring temporary store for files staged via POST /upload."""

    def __init__(self, base_dir: Optional[str] = None):
        root = base_dir or os.path.join(tempfile.gettempdir(), "metaai-uploads")
        self.base_dir = root
        os.makedirs(self.base_dir, exist_ok=True)
        self._lock = threading.RLock()
        self._items: Dict[str, Dict[str, Any]] = {}

    def _prune_locked(self) -> None:
        now = time.time()
        expired = [
            aid for aid, rec in self._items.items()
            if (now - rec.get("created_at", 0)) > STAGED_UPLOAD_TTL_SECONDS
            or not os.path.exists(rec.get("path", ""))
        ]
        for aid in expired:
            rec = self._items.pop(aid, None)
            if rec:
                self._remove_path(rec.get("path"))

        total = sum(int(r.get("size_bytes") or 0) for r in self._items.values())
        if total > MAX_STAGED_UPLOAD_STORE_BYTES:
            ordered = sorted(self._items.items(), key=lambda kv: kv[1].get("created_at", 0))
            for aid, rec in ordered:
                if total <= MAX_STAGED_UPLOAD_STORE_BYTES:
                    break
                total -= int(rec.get("size_bytes") or 0)
                self._items.pop(aid, None)
                self._remove_path(rec.get("path"))

    @staticmethod
    def _remove_path(file_path: Optional[str]) -> None:
        if not file_path:
            return
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
        except OSError:
            pass

    def save(self, data: bytes, filename: str = "attachment", mime_type: str = "") -> Dict[str, Any]:
        aid = uuid.uuid4().hex
        meta = prepare_attachment_file(data, filename=filename, mime_type=mime_type, target_dir=self.base_dir)
        record = {
            "attachment_id": aid,
            "media_id": aid,
            "created_at": time.time(),
            **meta,
        }
        with self._lock:
            self._prune_locked()
            self._items[aid] = record
            self._prune_locked()
        return {
            "attachment_id": aid,
            "media_id": aid,
            "filename": meta["filename"],
            "mime_type": meta["mime_type"],
            "original_mime_type": meta["original_mime_type"],
            "media_kind": meta["media_kind"],
            "size_bytes": meta["size_bytes"],
            "converted": meta["converted"],
            "conversion_note": meta["conversion_note"],
        }

    def copy_to_dir(self, attachment_ids: List[str], target_dir: str) -> List[Dict[str, Any]]:
        """Copy staged uploads into a job-scoped temp directory so cleanup stays isolated."""
        os.makedirs(target_dir, exist_ok=True)
        out: List[Dict[str, Any]] = []
        with self._lock:
            self._prune_locked()
            for raw_id in attachment_ids:
                aid = str(raw_id or "").strip()
                if not aid:
                    continue
                rec = self._items.get(aid)
                if not rec or not os.path.exists(rec["path"]):
                    raise ValueError(f"Attachment '{aid}' not found or expired. Re-upload via POST /upload.")
                dst = os.path.join(target_dir, os.path.basename(rec["path"]))
                shutil.copy2(rec["path"], dst)
                copy_rec = dict(rec)
                copy_rec["path"] = dst
                out.append(copy_rec)
        return out

    def clear_all(self) -> None:
        with self._lock:
            for rec in self._items.values():
                self._remove_path(rec.get("path"))
            self._items.clear()
