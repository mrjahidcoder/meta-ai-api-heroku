#!/usr/bin/env python3
"""Websockify proxy with an authenticated UTF-8 X11 clipboard endpoint."""

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:  # pragma: no cover (non-POSIX test environments)
    fcntl = None

from websockify.websocketproxy import ProxyRequestHandler, WebSocketProxy

MAX_CLIP_BYTES = 262_144  # 256 KiB cap to protect 512 MB dynos
MAX_BODY_BYTES = MAX_CLIP_BYTES * 2
MAX_AUTH_HEADER_BYTES = 256
RL_MAX_FAILURES = 10
RL_WINDOW_SEC = 60.0
RL_LOCK_SEC = 60.0


def hash_vnc_password(password: str) -> bytes:
    """Hash the first 8 characters (matching standard RFB VncAuth truncation)."""
    return hashlib.sha256(password[:8].encode("utf-8")).digest()


def decode_auth_header(header_value: str):
    """Decode base64 UTF-8 password from X-Clipboard-Auth; return None on error."""
    if not header_value or len(header_value) > MAX_AUTH_HEADER_BYTES:
        return None
    try:
        raw = base64.b64decode(header_value.strip(), validate=True)
        return raw.decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None


def load_auth_digest(auth_file: str) -> bytes:
    """Read password from private file, return its digest, and remove the file."""
    try:
        with open(auth_file, "r", encoding="utf-8") as fh:
            secret = fh.read()
    finally:
        try:
            os.unlink(auth_file)
        except OSError:
            pass
    if len(secret) < 4:
        raise ValueError("Clipboard auth password must be at least 4 characters")
    return hash_vnc_password(secret)


def extract_client_ip(xff: str, peer_ip: str) -> str:
    """Use rightmost X-Forwarded-For entry (appended by Heroku router) if present."""
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return peer_ip or "unknown"


class FileRateLimiter:
    """Cross-process rate limiter backed by a 0600 JSON file (websockify forks)."""

    def __init__(self, path: str = "/tmp/.clip_rl.json"):
        self.path = path

    def _with_state(self, mutator):
        flags = os.O_RDWR | os.O_CREAT
        fd = os.open(self.path, flags, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            with os.fdopen(fd, "r+", encoding="utf-8") as fh:
                fd = -1
                raw = fh.read()
                try:
                    state = json.loads(raw) if raw.strip() else {}
                    if not isinstance(state, dict):
                        state = {}
                except json.JSONDecodeError:
                    state = {}
                result, changed = mutator(state)
                if changed:
                    fh.seek(0)
                    fh.truncate()
                    json.dump(state, fh)
                    fh.flush()
                return result
        finally:
            if fd != -1:
                os.close(fd)

    @staticmethod
    def _prune(state: dict, now: float) -> bool:
        changed = False
        stale = []
        for ip, entry in state.items():
            if not isinstance(entry, dict):
                stale.append(ip)
                continue
            until = float(entry.get("until", 0.0))
            fails = [t for t in entry.get("fails", []) if now - float(t) < RL_WINDOW_SEC]
            if len(fails) != len(entry.get("fails", [])):
                entry["fails"] = fails
                changed = True
            if not fails and until <= now:
                stale.append(ip)
        for ip in stale:
            del state[ip]
            changed = True
        return changed

    def is_locked(self, ip: str, now: float = None) -> bool:
        ts = time.time() if now is None else now
        if not os.path.exists(self.path):
            return False

        def check(state):
            changed = self._prune(state, ts)
            entry = state.get(ip)
            locked = bool(entry and float(entry.get("until", 0.0)) > ts)
            return locked, changed

        try:
            return self._with_state(check)
        except OSError:
            return False

    def record_failure(self, ip: str, now: float = None) -> bool:
        ts = time.time() if now is None else now

        def update(state):
            self._prune(state, ts)
            entry = state.setdefault(ip, {"fails": [], "until": 0.0})
            fails = [float(t) for t in entry.get("fails", []) if ts - float(t) < RL_WINDOW_SEC]
            fails.append(ts)
            entry["fails"] = fails
            locked = len(fails) >= RL_MAX_FAILURES
            if locked:
                entry["until"] = ts + RL_LOCK_SEC
            return locked, True

        try:
            return self._with_state(update)
        except OSError:
            return False


def _x_env(display: str) -> dict:
    return {
        "DISPLAY": display,
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LC_ALL": "C.UTF-8",
    }


def read_x_clipboard(display: str) -> str:
    """Read X11 CLIPBOARD as UTF-8 (falls back to STRING; returns '' when empty)."""
    env = _x_env(display)
    for args in (
        ["xclip", "-selection", "clipboard", "-o", "-t", "UTF8_STRING"],
        ["xclip", "-selection", "clipboard", "-o"],
    ):
        try:
            proc = subprocess.run(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
                env=env,
            )
        except (subprocess.TimeoutExpired, OSError):
            return ""
        if proc.returncode == 0:
            data = proc.stdout[:MAX_CLIP_BYTES]
            return data.decode("utf-8", errors="replace")
    return ""


def write_x_clipboard(display: str, data: bytes) -> None:
    """Write UTF-8 bytes to X11 CLIPBOARD without hanging on xclip's background child."""
    env = _x_env(display)
    proc = subprocess.Popen(
        ["xclip", "-selection", "clipboard", "-in", "-t", "UTF8_STRING"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        env=env,
    )
    try:
        assert proc.stdin is not None
        try:
            proc.stdin.write(data)
        except BrokenPipeError:
            pass
        finally:
            proc.stdin.close()
        rc = proc.wait(timeout=2.0)
        if rc != 0:
            raise RuntimeError(f"xclip exited with status {rc}")
    except Exception:
        proc.kill()
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        raise


def make_handler(auth_digest, display: str, rate_limiter: FileRateLimiter):
    """Create a ProxyRequestHandler subclass bound to runtime auth & display config.

    When auth_digest is None (--no-auth), clipboard requests do not require a password
    but still enforce same-origin checks (X-Clipboard-Sync header + Origin/Host match).
    """

    class ClipboardProxyHandler(ProxyRequestHandler):
        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def _is_same_origin(self) -> bool:
            if self.headers.get("X-Clipboard-Sync") != "1":
                return False
            origin = self.headers.get("Origin", "").strip()
            if origin:
                host = self.headers.get("Host", "").strip().lower()
                origin_host = urlsplit(origin).netloc.lower()
                if not host or origin_host != host:
                    return False
            return True

        def _is_authorized(self) -> bool:
            if auth_digest is None:
                if not self._is_same_origin():
                    self._send_json(403, {"error": "Cross-origin clipboard request denied"})
                    return False
                return True
            peer = self.client_address[0] if self.client_address else ""
            ip = extract_client_ip(self.headers.get("X-Forwarded-For", ""), peer)
            if rate_limiter.is_locked(ip):
                self._send_json(429, {"error": "Too many attempts. Try again shortly."})
                return False
            provided = decode_auth_header(self.headers.get("X-Clipboard-Auth", ""))
            if not provided or len(provided) < 4:
                rate_limiter.record_failure(ip)
                self._send_json(401, {"error": "Unauthorized"})
                return False
            if not hmac.compare_digest(hash_vnc_password(provided), auth_digest):
                rate_limiter.record_failure(ip)
                self._send_json(401, {"error": "Unauthorized"})
                return False
            return True

        def do_GET(self):
            path = urlsplit(self.path).path
            upgrade = self.headers.get("Upgrade", "").lower()
            if path == "/api/clipboard" and upgrade != "websocket":
                if not self._is_authorized():
                    return
                text = read_x_clipboard(display)
                self._send_json(200, {"text": text})
                return
            return super().do_GET()

        def do_POST(self):
            path = urlsplit(self.path).path
            if path != "/api/clipboard":
                self._send_json(404, {"error": "Not found"})
                return
            if not self._is_authorized():
                return
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len is not None else -1
            except ValueError:
                length = -1
            if length < 0:
                self._send_json(400, {"error": "Invalid Content-Length"})
                return
            if length > MAX_BODY_BYTES:
                self._send_json(413, {"error": "Clipboard text too large (max 256 KB)"})
                return
            body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Invalid JSON body"})
                return
            if not isinstance(data, dict) or not isinstance(data.get("text"), str):
                self._send_json(400, {"error": "Expected JSON object with string 'text'"})
                return
            encoded = data["text"].encode("utf-8")
            if len(encoded) > MAX_CLIP_BYTES:
                self._send_json(413, {"error": "Clipboard text too large (max 256 KB)"})
                return
            try:
                write_x_clipboard(display, encoded)
            except Exception as exc:
                sys.stderr.write(f"[proxy] clipboard write failed: {exc}\n")
                sys.stderr.flush()
                self._send_json(503, {"error": "Clipboard service unavailable"})
                return
            self._send_json(200, {"ok": True, "bytes": len(encoded)})

        def do_OPTIONS(self):
            self._send_json(405, {"error": "Method not allowed"})

        def log_request(self, code="-", size="-"):
            if urlsplit(getattr(self, "path", "")).path == "/api/clipboard" and str(code) == "200":
                return
            return super().log_request(code, size)

    return ClipboardProxyHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="noVNC proxy with UTF-8 clipboard bridge")
    parser.add_argument("--listen-host", default="0.0.0.0")
    parser.add_argument("--listen-port", type=int, default=8080)
    parser.add_argument("--target-host", default="127.0.0.1")
    parser.add_argument("--target-port", type=int, default=5900)
    parser.add_argument("--web", default="/tmp/novnc")
    parser.add_argument("--heartbeat", type=int, default=30)
    parser.add_argument("--auth-file", default="/tmp/.clipauth")
    parser.add_argument("--no-auth", action="store_true", help="Disable clipboard auth when VNC has no password")
    parser.add_argument("--display", default=os.environ.get("DISPLAY", ":0"))
    parser.add_argument("--rate-limit-file", default="/tmp/.clip_rl.json")
    args = parser.parse_args()

    if args.no_auth:
        auth_digest = None
    else:
        try:
            auth_digest = load_auth_digest(args.auth_file)
        except Exception as exc:
            sys.stderr.write(f"[proxy] FATAL: failed to load clipboard auth: {exc}\n")
            return 1

    limiter = FileRateLimiter(args.rate_limit_file)
    handler_cls = make_handler(auth_digest, args.display, limiter)

    server = WebSocketProxy(
        RequestHandlerClass=handler_cls,
        listen_host=args.listen_host,
        listen_port=args.listen_port,
        target_host=args.target_host,
        target_port=args.target_port,
        web=args.web,
        file_only=True,
        heartbeat=args.heartbeat,
    )
    server.start_server()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
