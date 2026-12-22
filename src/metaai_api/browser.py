"""Browser automation backend for Meta AI using the `agent-browser` CLI.

Fallback backend when Playwright is not installed. Supports multi-conversation
switching, Turn-2+ response isolation, auth expiry detection, and cancellation.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from .exceptions import (
    AuthenticationError,
    BrowserNotInstalledError,
    CancelledError,
    ConnectionError,
    TimeoutError as MetaAITimeoutError,
)
from .utils import (
    DEFAULT_UA,
    conversation_url,
    extract_conversation_id,
    is_media_url,
    logger,
)


SNAPSHOT_JS_INLINE = (
    "(() => {"
    "  const urls = Array.from(document.querySelectorAll('img[src],video[src],source[src],a[href]'))"
    "    .map(e => e.src || e.href || '')"
    "    .filter(s => s && (s.includes('fbcdn') || s.includes('scontent') || s.includes('metaaiusercontent')));"
    "  const msgs = document.querySelectorAll('[data-testid=\"assistant-message\"], [class*=\"assistant-message\"]');"
    "  const last = msgs.length ? msgs[msgs.length - 1] : null;"
    "  const prose = last ? Array.from(last.querySelectorAll('.prose.ur-markdown, .prose, .ur-markdown')).filter(n => !n.closest('[data-testid=\"thinking-status\"], [data-testid=\"subagent-cot-list\"]')) : [];"
    "  const mds = last ? Array.from(last.querySelectorAll('.markdown-content')).filter(n => !n.querySelector('[data-testid=\"thinking-status\"], [data-testid=\"subagent-cot-list\"]')) : [];"
    "  const target = prose.length ? prose[prose.length - 1] : (mds.length ? mds[mds.length - 1] : null);"
    "  const lastText = target ? ((target.innerText || target.textContent) || '').trim() : '';"
    "  const feed = document.querySelector('div[role=\"feed\"][aria-label=\"Conversation messages\"]');"
    "  const feedBusy = feed ? feed.getAttribute('aria-busy') === 'true' : false;"
    "  const stopBtn = document.querySelector('button[data-testid=\"composer-stop-button\"], button[aria-label*=\"Stop\" i]');"
    "  const done = last ? (last.getAttribute('data-streaming-complete') === 'true' || last.getAttribute('data-streaming-state') === 'DONE') : false;"
    "  return { mediaUrls: Array.from(new Set(urls)), assistantCount: msgs.length, lastText, isGenerating: feedBusy || Boolean(stopBtn && stopBtn.offsetParent !== null) || (last ? last.getAttribute('data-streaming-complete') === 'false' : false), isComplete: done };"
    "})()"
)


class BrowserBackend:
    """Browser automation backend using agent-browser."""

    def __init__(
        self,
        cookies: dict,
        headed: bool = False,
        session_name: str = "metaai",
        user_agent: str = DEFAULT_UA,
    ):
        self.cookies = dict(cookies or {})
        self.headed = headed
        self.session_name = session_name
        self.user_agent = user_agent
        self._ab = self._find_ab()
        self._ready = False
        self._current_mode: Optional[str] = None

    def _find_ab(self) -> str:
        ab = shutil.which("agent-browser")
        if not ab:
            raise BrowserNotInstalledError(
                "Neither Playwright nor agent-browser is installed. Install Playwright with:\n"
                "  pip install metaai-sdk[playwright]\n"
                "  playwright install chromium"
            )
        return ab

    def is_alive(self) -> bool:
        return bool(self._ready)

    def _run(self, *args: str, json_output: bool = False, timeout: int = 30) -> Any:
        cmd = [self._ab, "--session", self.session_name] + list(args)
        if json_output:
            cmd.append("--json")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            raise ConnectionError(f"agent-browser failed: {result.stderr[:300]}")
        if json_output:
            try:
                return json.loads(result.stdout)
            except json.JSONDecodeError:
                return {"raw": result.stdout}
        return result.stdout.strip()

    def setup(self) -> None:
        """Start browser and inject cookies."""
        try:
            self._run("close")
        except Exception:
            pass
        time.sleep(1)

        flags = ["--headed"] if self.headed else []
        self._run("open", "https://www.meta.ai/", *flags, timeout=60)
        time.sleep(4)

        for name, value in self.cookies.items():
            if name and value:
                self._run("cookies", "set", str(name), str(value))

        self._run("reload")
        time.sleep(4)
        self._check_auth()
        self._ready = True
        self._current_mode = None
        logger.info("agent-browser backend ready")

    def _check_auth(self) -> None:
        try:
            url = str(self._run("get", "url", timeout=10) or "").lower()
            if any(tok in url for tok in ("facebook.com/login", "auth.meta.com", "/login", "checkpoint")):
                raise AuthenticationError(
                    "Meta AI redirected to login. Update datr and ecto_1_sess cookies."
                )
        except AuthenticationError:
            raise
        except Exception:
            pass

    def _snapshot_dom(self) -> Dict[str, Any]:
        try:
            res = self._run("eval", SNAPSHOT_JS_INLINE, json_output=True, timeout=12)
            data = res.get("data", {}).get("result", {}) if isinstance(res, dict) else {}
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {"mediaUrls": [], "assistantCount": 0, "lastText": "", "isGenerating": False}

    def open_conversation(self, conversation_id: str) -> None:
        """Navigate directly to a specific Meta AI conversation thread."""
        cid = extract_conversation_id(conversation_id)
        if not cid:
            raise ConnectionError("Invalid Meta AI conversation_id.")
        if not self._ready:
            self.setup()
        if self._get_conversation_id() == cid:
            return
        self._run("open", conversation_url(cid), timeout=60)
        time.sleep(3)
        self._check_auth()

    def new_chat(self) -> None:
        """Start a fresh chat conversation with guaranteed URL isolation."""
        if not self._ready:
            self.setup()
        try:
            self._run("find", "role", "link", "click", "--name", "New chat", timeout=8)
            time.sleep(1.5)
        except Exception:
            pass
        if self._get_conversation_id():
            self._run("open", "https://www.meta.ai/", timeout=60)
            time.sleep(3)
        self._check_auth()

    def send_message(
        self,
        prompt: str,
        timeout: int = 120,
        thinking_mode: bool = False,
        new_conversation: bool = False,
        conversation_id: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """Send a prompt and return NEW media URLs + NEW text response."""
        if cancel_event and cancel_event.is_set():
            raise CancelledError("Request cancelled before starting.")
        if not self._ready:
            self.setup()

        if new_conversation:
            self.new_chat()
        elif conversation_id:
            self.open_conversation(conversation_id)

        self._check_auth()
        self._switch_mode("Thinking" if thinking_mode else "Instant")

        baseline = self._snapshot_dom()
        existing_urls: Set[str] = set(baseline.get("mediaUrls") or [])
        prev_count = int(baseline.get("assistantCount") or 0)
        prev_text = str(baseline.get("lastText") or "")

        snapshot = self._run("snapshot", "-i", json_output=True, timeout=15)
        input_ref = self._find_input(snapshot)
        if input_ref:
            self._run("click", input_ref)
        else:
            try:
                self._run("find", "role", "textbox", "click", timeout=10)
            except Exception:
                pass

        self._run("fill", "@last", str(prompt or ""), timeout=10)
        time.sleep(0.4)
        self._run("press", "Enter")

        urls, text = self._wait_for_response(
            timeout=timeout,
            existing_urls=existing_urls,
            prev_count=prev_count,
            prev_text=prev_text,
            cancel_event=cancel_event,
        )
        conv_id = self._get_conversation_id()

        return {"urls": urls, "text": text, "conversation_id": conv_id, "url": conversation_url(conv_id)}

    def _switch_mode(self, mode_name: str) -> None:
        """Switch between Instant and Thinking modes."""
        if self._current_mode == mode_name:
            return
        try:
            self._run(
                "eval",
                "document.querySelector('button[data-testid=\"composer-mode-dropdown-button\"]')?.click()",
                json_output=True,
                timeout=10,
            )
            time.sleep(0.6)
            opt = "composer-mode-option-think_hard" if mode_name == "Thinking" else "composer-mode-option-think_fast"
            self._run(
                "eval",
                f"(document.querySelector('[data-testid=\"{opt}\"]') || Array.from(document.querySelectorAll('[role=menuitemcheckbox]')).find(e => e.textContent?.includes('{mode_name}')))?.click()",
                json_output=True,
                timeout=10,
            )
            time.sleep(0.6)
            self._current_mode = mode_name
        except Exception:
            pass

    @staticmethod
    def _extract_new_text(snap: Dict[str, Any], prev_count: int, prev_text: str) -> str:
        count = int(snap.get("assistantCount") or 0)
        text = str(snap.get("lastText") or "").strip()
        if not text:
            return ""
        if count > prev_count or text != prev_text:
            return text
        return ""

    def _wait_for_response(
        self,
        timeout: int,
        existing_urls: Optional[Set[str]] = None,
        prev_count: int = 0,
        prev_text: str = "",
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[List[str], str]:
        """Wait strictly for NEW media URLs or NEW text response."""
        urls: Set[str] = set()
        last_text = ""
        text_stable_count = 0
        start = time.time()
        existing = existing_urls or set()

        while time.time() - start < timeout:
            if cancel_event and cancel_event.is_set():
                raise CancelledError("Request cancelled while waiting for Meta AI response.")

            time.sleep(1.5)
            snap = self._snapshot_dom()
            is_generating = bool(snap.get("isGenerating"))

            for u in snap.get("mediaUrls") or []:
                if isinstance(u, str) and u not in existing and is_media_url(u):
                    urls.add(u)

            if urls:
                time.sleep(2.5)
                snap2 = self._snapshot_dom()
                for u in snap2.get("mediaUrls") or []:
                    if isinstance(u, str) and u not in existing and is_media_url(u):
                        urls.add(u)
                return sorted(urls), self._extract_new_text(snap2, prev_count, prev_text)

            text = self._extract_new_text(snap, prev_count, prev_text)
            if text:
                if text == last_text and not is_generating:
                    text_stable_count += 1
                    if text_stable_count >= 2:
                        return [], text
                else:
                    text_stable_count = 0
                    last_text = text

        if urls or last_text:
            return sorted(urls), last_text

        self._check_auth()
        raise MetaAITimeoutError(f"Meta AI did not produce a response within {timeout}s.")

    def _get_conversation_id(self) -> str:
        try:
            current_url = self._run("get", "url", timeout=10)
            cid = extract_conversation_id(current_url)
            if cid:
                return cid
            m = re.search(r"/prompt/([A-Za-z0-9_-]+)", current_url)
            if m:
                return m.group(1)
        except Exception:
            pass
        return ""

    def _find_input(self, snapshot: Any) -> Optional[str]:
        if not isinstance(snapshot, dict):
            return None

        def search(node: Any) -> Optional[str]:
            if isinstance(node, dict):
                if node.get("role") in ("textbox", "searchbox", "combobox") or node.get("editable"):
                    ref = node.get("ref")
                    if ref:
                        return f"@{ref}"
                for child in node.get("children", []):
                    r = search(child)
                    if r:
                        return r
            elif isinstance(node, list):
                for item in node:
                    r = search(item)
                    if r:
                        return r
            return None

        return search(snapshot)

    def list_conversations(self) -> List[dict]:
        """Get all conversations from the sidebar."""
        if not self._ready:
            self.setup()
        try:
            result = self._run(
                "eval",
                "(() => {"
                "  const links = Array.from(document.querySelectorAll('a[href*=\"/prompt/\"]'));"
                "  return links.map(a => ({"
                "    title: a.textContent?.trim(),"
                "    url: a.href"
                "  })).filter(c => c.title);"
                "})()",
                json_output=True,
                timeout=15,
            )
            convs = []
            if isinstance(result, dict):
                data = result.get("data", {}).get("result", [])
                if isinstance(data, list):
                    for c in data:
                        if isinstance(c, dict):
                            url = c.get("url", "")
                            convs.append({
                                "id": extract_conversation_id(url) or (url.split("/prompt/")[-1] if "/prompt/" in url else ""),
                                "title": c.get("title", ""),
                                "url": url,
                            })
            return convs
        except Exception:
            return []

    def use_as_reference(self, image_url: str, prompt: str, timeout: int = 120) -> Dict[str, Any]:
        """Use an existing image as a reference for a new generation."""
        if not self._ready:
            self.setup()
        try:
            self._run(
                "eval",
                "Array.from(document.querySelectorAll('button')).find(b => b.getAttribute('aria-label') === 'Use as reference')?.click()",
                json_output=True,
                timeout=10,
            )
            time.sleep(2)
            baseline = self._snapshot_dom()
            self._run("find", "role", "textbox", "click", timeout=10)
            self._run("fill", "@last", prompt, timeout=10)
            time.sleep(0.5)
            self._run("press", "Enter")
            urls, text = self._wait_for_response(
                timeout=timeout,
                existing_urls=set(baseline.get("mediaUrls") or []),
                prev_count=int(baseline.get("assistantCount") or 0),
                prev_text=str(baseline.get("lastText") or ""),
            )
            conv_id = self._get_conversation_id()
            return {"urls": urls, "text": text, "conversation_id": conv_id, "url": conversation_url(conv_id)}
        except Exception as exc:
            return {"urls": [], "text": "", "conversation_id": "", "error": str(exc)}

    def close(self) -> None:
        try:
            self._run("close")
        except Exception:
            pass
        self._ready = False
        self._current_mode = None
