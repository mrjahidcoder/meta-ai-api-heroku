"""Comprehensive unit & API tests for bug-fixed, Heroku-ready metaai-api."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

# Ensure local src/ is importable without installing
SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from metaai_api.exceptions import AuthenticationError, CancelledError, TimeoutError as MetaAITimeoutError
from metaai_api.playwright_backend import PlaywrightBackend, SNAPSHOT_JS
from metaai_api.storage import CookieStore, _normalize_pg_dsn
from metaai_api.utils import (
    conversation_url,
    extract_conversation_id,
    filter_meta_browser_cookies,
    is_allowed_login_url,
    is_allowed_meta_media_url,
    mask_secret,
    normalize_mode,
    parse_cookie_records,
    parse_cookie_string,
)
from metaai_api.worker import BrowserWorker, _convert_image_format


class FakePgKv:
    """In-memory stand-in for PostgreSQL KV storage."""

    def __init__(self):
        self.rows: Dict[str, Dict[str, Any]] = {}

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        val = self.rows.get(key)
        return dict(val) if val is not None else None

    def set(self, key: str, value: Dict[str, Any]) -> None:
        self.rows[key] = dict(value)

    def delete(self, key: str) -> None:
        self.rows.pop(key, None)


class FakeMetaAIClient:
    """Deterministic mock MetaAI client that records calls and worker thread IDs."""

    def __init__(self, cookies: Dict[str, str], access_token: Optional[str] = None, *, delay: float = 0.05):
        self.cookies = dict(cookies)
        self.access_token = access_token
        self.delay = delay
        self.backend_name = "playwright"
        self.closed = False
        self.thread_ids: List[int] = []
        self.calls: List[Dict[str, Any]] = []
        self.fail_auth = False
        self.return_images: List[str] = []
        self._turn = 0
        self.login_logged_in = False
        self.login_actions: List[Dict[str, Any]] = []
        self.exported_cookies: List[Dict[str, Any]] = []
        self.exported_origins: List[Dict[str, Any]] = []

    def is_alive(self) -> bool:
        return not self.closed

    def export_session_state(self):
        return list(self.exported_cookies), list(self.exported_origins)

    def login_inspect(self) -> Dict[str, Any]:
        return {
            "url": "https://www.meta.ai/",
            "title": "Meta AI",
            "viewport": {"width": 1024, "height": 680},
            "page_count": 1,
            "has_auth_cookies": self.login_logged_in,
            "logged_in_composer": self.login_logged_in,
            "logged_in": self.login_logged_in,
            "cookie_count": len(self.exported_cookies),
            "has_region_block": False,
        }

    def login_capture_frame(self, quality: int = 68) -> Dict[str, Any]:
        info = self.login_inspect()
        info["jpeg"] = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 16
        return info

    def login_action(self, action: Dict[str, Any]) -> Dict[str, Any]:
        self.login_actions.append(dict(action))
        if action.get("type") == "key" and action.get("key") == "Enter":
            self.login_logged_in = True
            self.exported_cookies = [
                {"domain": ".meta.ai", "name": "datr", "value": "login_datr_7777", "path": "/", "httpOnly": True, "secure": True, "sameSite": "Lax"},
                {"domain": ".meta.ai", "name": "ecto_1_sess", "value": "login_ecto_8888", "path": "/", "httpOnly": True, "secure": True, "sameSite": "Lax"},
                {"domain": ".facebook.com", "name": "datr", "value": "fb_other_datr_0000", "path": "/", "httpOnly": True, "secure": True, "sameSite": "Lax"},
            ]
            self.exported_origins = [
                {"origin": "https://www.meta.ai", "localStorage": [{"name": "theme", "value": "dark"}]}
            ]
        return self.login_inspect()

    def finalize_login_page(self) -> None:
        pass

    def capture_debug_state(self, *, take_screenshot: bool = False) -> Dict[str, Any]:
        return {
            "alive": not self.closed,
            "url": "https://www.meta.ai/",
            "title": "Meta AI",
            "logged_in_composer": True,
            "is_logged_out": False,
            "screenshot": (b"\x89PNG\r\n\x1a\n" + b"\x00" * 16) if take_screenshot else None,
        }

    def _get_browser(self):
        self.thread_ids.append(threading.get_ident())
        return self

    def is_browser_ready(self) -> bool:
        return not self.closed

    def prompt(
        self,
        message: str,
        *,
        new_conversation: bool = True,
        conversation_id: Optional[str] = None,
        timeout: int = 120,
        thinking_mode: bool = False,
        cancel_event: Optional[threading.Event] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        self.thread_ids.append(threading.get_ident())
        self.calls.append({
            "op": "prompt",
            "message": message,
            "new_conversation": new_conversation,
            "conversation_id": conversation_id,
            "thinking_mode": thinking_mode,
        })
        if self.fail_auth:
            raise AuthenticationError("Meta AI cookies expired.")

        deadline = time.time() + self.delay
        while time.time() < deadline:
            if cancel_event and cancel_event.is_set():
                raise CancelledError("Cancelled during mock prompt.")
            time.sleep(0.01)

        self._turn += 1
        cid = f"11111111-2222-3333-4444-{self._turn:012d}" if new_conversation else (
            conversation_id or "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        )
        mode_tag = "thinking" if thinking_mode else "instant"
        return {
            "message": f"[{mode_tag}] Reply to: {message}",
            "text": f"[{mode_tag}] Reply to: {message}",
            "urls": list(self.return_images),
            "image_urls": list(self.return_images),
            "conversation_id": cid,
            "url": f"https://www.meta.ai/prompt/{cid}",
        }

    def generate_image_new(
        self,
        prompt: str,
        *,
        orientation: str = "VERTICAL",
        num_images: int = 1,
        new_conversation: bool = False,
        conversation_id: Optional[str] = None,
        timeout: int = 120,
        cancel_event: Optional[threading.Event] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        self.thread_ids.append(threading.get_ident())
        self.calls.append({
            "op": "image",
            "prompt": prompt,
            "new_conversation": new_conversation,
            "conversation_id": conversation_id,
        })
        if cancel_event and cancel_event.is_set():
            raise CancelledError("Cancelled during mock image generation.")
        cid = conversation_id or "99999999-8888-7777-6666-555555555555"
        urls = list(self.return_images) or ["https://scontent.xx.fbcdn.net/v/t39.30808-6/fake_cat.jpg"]
        return {
            "success": True,
            "prompt": prompt,
            "text": "",
            "image_urls": urls,
            "images": urls,
            "conversation_id": cid,
            "url": f"https://www.meta.ai/prompt/{cid}",
        }

    def list_conversations(self) -> List[Dict[str, str]]:
        self.thread_ids.append(threading.get_ident())
        return [
            {
                "id": "11111111-2222-3333-4444-000000000001",
                "title": "Test thread",
                "url": "https://www.meta.ai/prompt/11111111-2222-3333-4444-000000000001",
            }
        ]

    def close(self) -> None:
        self.thread_ids.append(threading.get_ident())
        self.closed = True


class UtilsTests(unittest.TestCase):
    def test_parse_cookie_string_variants(self):
        c1 = parse_cookie_string("Cookie: datr=abc123; ecto_1_sess=xyz789; abra_sess=kkk")
        self.assertEqual(c1, {"datr": "abc123", "ecto_1_sess": "xyz789", "abra_sess": "kkk"})

        c2 = parse_cookie_string('{"datr": "d1", "ecto_1_sess": "e1"}')
        self.assertEqual(c2, {"datr": "d1", "ecto_1_sess": "e1"})

        c3 = parse_cookie_string('[{"name": "datr", "value": "d2"}, {"name": "ecto_1_sess", "value": "e2"}]')
        self.assertEqual(c3, {"datr": "d2", "ecto_1_sess": "e2"})

    def test_extract_conversation_id_and_ssrf_safety(self):
        uuid_str = "550e8400-e29b-41d4-a716-446655440000"
        self.assertEqual(extract_conversation_id(uuid_str), uuid_str)
        self.assertEqual(extract_conversation_id(f"https://www.meta.ai/prompt/{uuid_str}"), uuid_str)
        self.assertEqual(extract_conversation_id(f"/prompt/{uuid_str}"), uuid_str)
        self.assertEqual(conversation_url(uuid_str), f"https://www.meta.ai/prompt/{uuid_str}")

        # Reject invalid or non-meta.ai hosts
        self.assertIsNone(extract_conversation_id("new_chat"))
        self.assertIsNone(extract_conversation_id("https://evil.example/prompt/" + uuid_str))
        self.assertIsNone(extract_conversation_id("javascript:alert(1)"))

    def test_allowed_meta_media_url(self):
        self.assertTrue(is_allowed_meta_media_url("https://scontent.xx.fbcdn.net/v/img.jpg"))
        self.assertTrue(is_allowed_meta_media_url("https://cdn.metaaiusercontent.com/pic.webp"))
        self.assertFalse(is_allowed_meta_media_url("http://scontent.xx.fbcdn.net/v/img.jpg"))
        self.assertFalse(is_allowed_meta_media_url("https://169.254.169.254/latest/meta-data"))
        self.assertFalse(is_allowed_meta_media_url("https://evil.com/fbcdn.net/img.jpg"))

    def test_filter_meta_browser_cookies_prioritizes_meta_ai_and_ssrf_login_urls(self):
        raw = [
            {"domain": ".meta.ai", "name": "datr", "value": "META_DATR", "path": "/", "httpOnly": True, "secure": True},
            {"domain": ".facebook.com", "name": "datr", "value": "FB_DATR", "path": "/", "httpOnly": True, "secure": True},
            {"domain": ".meta.ai", "name": "ecto_1_sess", "value": "META_ECTO", "path": "/", "httpOnly": True, "secure": True},
            {"domain": ".instagram.com", "name": "ig_did", "value": "IG_123", "path": "/", "httpOnly": True, "secure": True},
            {"domain": ".evil-tracker.example", "name": "sid", "value": "TRACK", "path": "/", "httpOnly": False, "secure": True},
        ]
        cmap, recs = filter_meta_browser_cookies(raw)
        self.assertEqual(cmap["datr"], "META_DATR")
        self.assertEqual(cmap["ecto_1_sess"], "META_ECTO")
        self.assertEqual(cmap["ig_did"], "IG_123")
        self.assertNotIn("sid", cmap)
        self.assertEqual(len(recs), 4)

        self.assertTrue(is_allowed_login_url("https://www.meta.ai/"))
        self.assertTrue(is_allowed_login_url("https://auth.meta.com/login"))
        self.assertTrue(is_allowed_login_url("https://www.facebook.com/login"))
        self.assertFalse(is_allowed_login_url("http://www.meta.ai/"))
        self.assertFalse(is_allowed_login_url("https://169.254.169.254/latest"))
        self.assertFalse(is_allowed_login_url("https://evil.example/meta.ai"))

    def test_cookie_editor_json_array_normalization_for_playwright(self):
        sample_export = [
            {
                "domain": ".meta.ai",
                "expirationDate": 1832188449.470849,
                "hostOnly": False,
                "httpOnly": True,
                "name": "datr",
                "path": "/",
                "sameSite": "lax",
                "secure": True,
                "session": False,
                "storeId": None,
                "value": "FAKE_DATR_1234",
            },
            {
                "domain": ".meta.ai",
                "expirationDate": 1829476649.549638,
                "hostOnly": False,
                "httpOnly": True,
                "name": "ecto_1_sess",
                "path": "/",
                "sameSite": "lax",
                "secure": True,
                "session": False,
                "storeId": None,
                "value": "FAKE_ECTO_LONG_VALUE_5678",
            },
            {
                "domain": ".meta.ai",
                "expirationDate": 1829169369.262606,
                "hostOnly": False,
                "httpOnly": False,
                "name": "theme",
                "path": "/",
                "sameSite": None,
                "secure": True,
                "session": False,
                "storeId": None,
                "value": "%7B%22connectorsDismissed%22%3Atrue%7D",
            },
            {
                "domain": ".meta.ai",
                "expirationDate": 1805405127,
                "hostOnly": False,
                "httpOnly": False,
                "name": "_fbp",
                "path": "/",
                "sameSite": "lax",
                "secure": False,
                "session": False,
                "storeId": None,
                "value": "fb.1.1797629006411.904077672191942982",
            },
            {
                "domain": ".meta.ai",
                "expirationDate": 1798021316.456021,
                "hostOnly": False,
                "httpOnly": True,
                "name": "rd_challenge",
                "path": "/",
                "sameSite": "lax",
                "secure": True,
                "session": False,
                "storeId": None,
                "value": "FAKE_RD_CHALLENGE",
            },
        ]
        c_map, c_recs = parse_cookie_records(sample_export)
        self.assertEqual(len(c_map), 5)
        self.assertEqual(c_map["rd_challenge"], "FAKE_RD_CHALLENGE")

        backend = PlaywrightBackend(sample_export)
        pw_cookies = backend.build_playwright_cookies()
        by_name = {c["name"]: c for c in pw_cookies}
        allowed_keys = {"name", "value", "domain", "path", "httpOnly", "secure", "sameSite", "expires"}
        for c in pw_cookies:
            self.assertTrue(set(c.keys()).issubset(allowed_keys), f"Unexpected Playwright keys: {c.keys()}")
            if "sameSite" in c:
                self.assertIn(c["sameSite"], ("Strict", "Lax", "None"))

        self.assertEqual(by_name["datr"]["sameSite"], "Lax")
        self.assertTrue(by_name["datr"]["httpOnly"])
        self.assertAlmostEqual(by_name["datr"]["expires"], 1832188449.470849, places=3)
        self.assertNotIn("sameSite", by_name["theme"])
        self.assertFalse(by_name["_fbp"]["secure"])
        self.assertTrue(by_name["rd_challenge"]["httpOnly"])

    def test_helpers(self):
        self.assertEqual(mask_secret("abcdef1234"), "••••1234")
        self.assertEqual(mask_secret("abc"), "••••")
        self.assertEqual(normalize_mode("thinking"), "thinking")
        self.assertEqual(normalize_mode("instant"), "instant")
        self.assertEqual(normalize_mode(""), "instant")
        dsn = _normalize_pg_dsn("postgres://u:p@ec2-1-2-3.compute.amazonaws.com:5432/mydb", {})
        self.assertTrue(dsn.startswith("postgresql://"))
        self.assertIn("sslmode=require", dsn)


class CookieStoreTests(unittest.TestCase):
    def test_env_runtime_persistence_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"META_AI_DATR": "env_datr_1111", "META_AI_ECTO_1_SESS": "env_ecto_2222"}
            store = CookieStore(env=env, data_dir=tmp)
            self.assertTrue(store.is_configured())
            status = store.get_public_status()
            self.assertEqual(status["source"], "env")
            self.assertEqual(status["datr_hint"], "••••1111")
            self.assertNotIn("env_datr_1111", str(status))

            # Runtime update via cookie_string overrides env & persists to disk
            updated = store.update(cookie_string="datr=new_datr_8888; ecto_1_sess=new_ecto_9999")
            self.assertEqual(updated["source"], "api")
            self.assertEqual(updated["datr_hint"], "••••8888")

            # Reload in fresh instance -> still sees persisted API cookies
            store2 = CookieStore(env=env, data_dir=tmp)
            self.assertEqual(store2.get_active()["cookies"]["datr"], "new_datr_8888")
            self.assertEqual(store2.get_active()["source"], "api")

            # Clear saved -> reverts cleanly back to env
            cleared = store2.clear_saved()
            self.assertEqual(cleared["source"], "env")
            self.assertEqual(store2.get_active()["cookies"]["datr"], "env_datr_1111")

    def test_meta_ai_cookies_json_env_var(self):
        sample_export = [
            {
                "domain": ".meta.ai",
                "expirationDate": 1832188449.47,
                "httpOnly": True,
                "name": "datr",
                "path": "/",
                "sameSite": "lax",
                "secure": True,
                "value": "ENV_JSON_DATR_1111",
            },
            {
                "domain": ".meta.ai",
                "expirationDate": 1829476649.55,
                "httpOnly": True,
                "name": "ecto_1_sess",
                "path": "/",
                "sameSite": "lax",
                "secure": True,
                "value": "ENV_JSON_ECTO_2222",
            },
            {
                "domain": ".meta.ai",
                "httpOnly": False,
                "name": "sidebar_state",
                "path": "/",
                "sameSite": None,
                "secure": True,
                "value": "true",
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = CookieStore(env={"META_AI_COOKIES_JSON": json.dumps(sample_export)}, data_dir=tmp)
            self.assertTrue(store.is_configured())
            st = store.get_public_status()
            self.assertEqual(st["source"], "env")
            self.assertEqual(st["cookie_count"], 3)
            self.assertEqual(st["datr_hint"], "••••1111")
            self.assertEqual(st["ecto_1_sess_expires_at"], 1829476649)
            self.assertIn("sidebar_state", st["cookie_names"])

    def test_postgres_kv_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_pg = FakePgKv()
            store = CookieStore(env={}, data_dir=tmp, pg_kv=fake_pg)
            self.assertEqual(store.backend_name, "postgres")
            self.assertFalse(store.is_configured())

            with self.assertRaises(ValueError):
                store.update(datr="only_datr")

            store.update(datr="pg_datr_1234", ecto_1_sess="pg_ecto_5678")
            self.assertTrue(store.is_configured())

            # Fresh store with empty local dir loads from FakePgKv
            with tempfile.TemporaryDirectory() as tmp2:
                store_reloaded = CookieStore(env={}, data_dir=tmp2, pg_kv=fake_pg)
                self.assertEqual(store_reloaded.get_active()["cookies"]["ecto_1_sess"], "pg_ecto_5678")
                self.assertEqual(store_reloaded.get_public_status()["storage_backend"], "postgres")

    def test_save_browser_session_with_origins_and_change_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_pg = FakePgKv()
            store = CookieStore(env={}, data_dir=tmp, pg_kv=fake_pg)
            # Logged-out cookies without ecto_1_sess must NOT save
            saved_bad, _ = store.save_browser_session(
                [{"domain": ".meta.ai", "name": "datr", "value": "only_d"}],
                only_if_changed=True,
            )
            self.assertFalse(saved_bad)
            self.assertFalse(store.is_configured())

            live_cookies = [
                {"domain": ".meta.ai", "name": "datr", "value": "live_d_1", "path": "/", "httpOnly": True, "secure": True},
                {"domain": ".meta.ai", "name": "ecto_1_sess", "value": "live_e_1", "path": "/", "httpOnly": True, "secure": True},
            ]
            origins = [{"origin": "https://www.meta.ai", "localStorage": [{"name": "k1", "value": "v1"}]}]
            saved1, st1 = store.save_browser_session(live_cookies, origins=origins, source="login", only_if_changed=True)
            self.assertTrue(saved1)
            self.assertEqual(st1["source"], "login")

            # Identical call with only_if_changed=True skips redundant DB write
            saved_dup, _ = store.save_browser_session(live_cookies, origins=origins, source="login", only_if_changed=True)
            self.assertFalse(saved_dup)

            # Reloading from Postgres restores origins too
            with tempfile.TemporaryDirectory() as tmp2:
                store2 = CookieStore(env={}, data_dir=tmp2, pg_kv=fake_pg)
                act = store2.get_active()
                self.assertEqual(act["source"], "login")
                self.assertEqual(act["cookies"]["ecto_1_sess"], "live_e_1")
                self.assertEqual(len(act["origins"]), 1)
                self.assertEqual(act["origins"][0]["origin"], "https://www.meta.ai")


class PlaywrightBackendBugFixTests(unittest.TestCase):
    def test_turn2_ignores_stale_turn1_reply_and_waits_for_streaming_finish(self):
        backend = PlaywrightBackend({"datr": "d", "ecto_1_sess": "e"})
        backend._check_auth = mock.Mock()

        snapshots = iter([
            # Poll 1: Turn 1 text still on screen (stale!)
            {"mediaUrls": ["https://scontent.xx.fbcdn.net/old.jpg"], "assistantCount": 1, "lastText": "Old Turn 1 Reply", "isGenerating": False},
            # Poll 2: Still stale! Old code returned "Old Turn 1 Reply" here!
            {"mediaUrls": ["https://scontent.xx.fbcdn.net/old.jpg"], "assistantCount": 1, "lastText": "Old Turn 1 Reply", "isGenerating": False},
            # Poll 3: New bubble starts streaming
            {"mediaUrls": ["https://scontent.xx.fbcdn.net/old.jpg"], "assistantCount": 2, "lastText": "New Turn 2...", "isGenerating": True},
            # Poll 4: Still streaming
            {"mediaUrls": ["https://scontent.xx.fbcdn.net/old.jpg"], "assistantCount": 2, "lastText": "New Turn 2 Reply!", "isGenerating": True},
            # Poll 5: Finished streaming (stability count 1)
            {"mediaUrls": ["https://scontent.xx.fbcdn.net/old.jpg"], "assistantCount": 2, "lastText": "New Turn 2 Reply!", "isGenerating": False},
            # Poll 6: Stable (stability count 2 -> returns!)
            {"mediaUrls": ["https://scontent.xx.fbcdn.net/old.jpg"], "assistantCount": 2, "lastText": "New Turn 2 Reply!", "isGenerating": False},
        ])
        backend._snapshot_dom = lambda: next(snapshots)

        with mock.patch("metaai_api.playwright_backend.time.sleep", return_value=None):
            urls, text = backend._wait_for_response(
                timeout=30,
                existing_urls={"https://scontent.xx.fbcdn.net/old.jpg"},
                prev_count=1,
                prev_text="Old Turn 1 Reply",
            )
        self.assertEqual(urls, [])
        self.assertEqual(text, "New Turn 2 Reply!")

    def test_wait_for_response_respects_cancellation(self):
        backend = PlaywrightBackend({"datr": "d", "ecto_1_sess": "e"})
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(CancelledError):
            backend._wait_for_response(timeout=30, cancel_event=cancel)

    def test_auth_wall_detection_raises_authentication_error(self):
        backend = PlaywrightBackend({"datr": "d", "ecto_1_sess": "e"})
        fake_page = mock.Mock()
        fake_page.url = "https://www.facebook.com/login/?next=meta.ai"
        backend._page = fake_page
        with self.assertRaises(AuthenticationError):
            backend._check_auth()

    def test_multiline_prompt_uses_lexical_force_click_and_send_button(self):
        backend = PlaywrightBackend({"datr": "d", "ecto_1_sess": "e"})
        fake_el = mock.Mock()
        fake_el.is_visible.return_value = True
        fake_el.evaluate.side_effect = [False, "div"]  # not in logged-out composer, tagName="div"

        fake_send = mock.Mock()
        fake_send.is_visible.return_value = True
        fake_send.is_enabled.return_value = True

        fake_page = mock.Mock()
        fake_page.query_selector_all.side_effect = lambda sel: [fake_el] if 'composer-input' in sel else []
        fake_page.query_selector.side_effect = lambda sel: fake_send if 'composer-send-button' in sel else None
        backend._page = fake_page

        multiline = "[System Instructions]\nBe helpful\n\n[Latest User Message]\nHello"
        with mock.patch("metaai_api.playwright_backend.time.sleep", return_value=None):
            backend._fill_and_submit(multiline)

        fake_el.click.assert_called_once_with(force=True, timeout=4000)
        fake_page.keyboard.type.assert_not_called()
        self.assertGreaterEqual(fake_page.keyboard.insert_text.call_count, 3)
        fake_send.click.assert_called_once_with(timeout=3000)

    def test_single_line_lexical_uses_force_click_and_fill(self):
        backend = PlaywrightBackend({"datr": "d", "ecto_1_sess": "e"})
        fake_el = mock.Mock()
        fake_el.is_visible.return_value = True
        fake_el.evaluate.side_effect = [False, "div"]

        fake_send = mock.Mock()
        fake_send.is_visible.return_value = True
        fake_send.is_enabled.return_value = True

        fake_page = mock.Mock()
        fake_page.query_selector_all.side_effect = lambda sel: [fake_el] if 'composer-input' in sel else []
        fake_page.query_selector.side_effect = lambda sel: fake_send if 'composer-send-button' in sel else None
        backend._page = fake_page

        with mock.patch("metaai_api.playwright_backend.time.sleep", return_value=None):
            backend._fill_and_submit("Reply with just: OK")

        fake_el.click.assert_called_once_with(force=True, timeout=4000)
        fake_el.fill.assert_called_once_with("Reply with just: OK", timeout=5000)
        fake_send.click.assert_called_once_with(timeout=3000)

    def test_native_streaming_complete_returns_immediately_on_turn2(self):
        backend = PlaywrightBackend({"datr": "d", "ecto_1_sess": "e"})
        backend._check_auth = mock.Mock()
        snapshots = iter([
            {"mediaUrls": [], "lastMediaUrls": [], "assistantCount": 1, "lastText": "OK", "isGenerating": False, "isComplete": True, "hasPendingImage": False},
            {"mediaUrls": [], "lastMediaUrls": [], "assistantCount": 2, "lastText": "SEC", "isGenerating": True, "isComplete": False, "hasPendingImage": False},
            {"mediaUrls": [], "lastMediaUrls": [], "assistantCount": 2, "lastText": "SECOND", "isGenerating": False, "isComplete": True, "hasPendingImage": False},
            {"mediaUrls": [], "lastMediaUrls": [], "assistantCount": 2, "lastText": "SECOND", "isGenerating": False, "isComplete": True, "hasPendingImage": False},
        ])
        backend._snapshot_dom = lambda: next(snapshots)
        with mock.patch("metaai_api.playwright_backend.time.sleep", return_value=None):
            urls, text = backend._wait_for_response(timeout=30, prev_count=1, prev_text="OK")
        self.assertEqual(urls, [])
        self.assertEqual(text, "SECOND")

    def test_late_arriving_image_captured_on_done_recheck(self):
        backend = PlaywrightBackend({"datr": "d", "ecto_1_sess": "e"})
        backend._check_auth = mock.Mock()
        img_url = "https://scontent.xx.fbcdn.net/v/t39.105495-1/generated_cat.webp"
        snapshots = iter([
            {"mediaUrls": [], "lastMediaUrls": [], "assistantCount": 1, "lastText": "Ei nao!", "isGenerating": False, "isComplete": True, "hasPendingImage": False},
            {"mediaUrls": [img_url], "lastMediaUrls": [img_url], "assistantCount": 1, "lastText": "Ei nao!", "isGenerating": False, "isComplete": True, "hasPendingImage": False},
        ])
        backend._snapshot_dom = lambda: next(snapshots)
        with mock.patch("metaai_api.playwright_backend.time.sleep", return_value=None):
            urls, text = backend._wait_for_response(timeout=30, prev_count=0, prev_text="")
        self.assertEqual(urls, [img_url])
        self.assertEqual(text, "Ei nao!")

    def test_snapshot_js_skips_show_thinking_and_extracts_prose_answer(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed in this interpreter")

        html = """
        <div role="feed" aria-label="Conversation messages" aria-busy="false">
          <div role="article" aria-label="Meta AI response">
            <div data-testid="assistant-message" data-streaming-state="DONE" data-streaming-complete="true">
              <div class="mx-auto flex w-full max-w-conversation items-start gap-3">
                <div class="markdown-content min-w-0">
                  <div class="select-none cursor-pointer" role="button" tabindex="0">
                    <div data-testid="thinking-status" data-thinking-state="in-progress">Show thinking</div>
                  </div>
                  <div data-testid="subagent-cot-list" data-subagent-list-phase="live"></div>
                </div>
              </div>
              <div class="mt-4">
                <div class="markdown-content min-w-0">
                  <div class="prose prose-trimmed ur-markdown citation-aware">
                    <p dir="auto">Hello! How can I help you today?</p>
                  </div>
                </div>
              </div>
              <img src="https://scontent.xx.fbcdn.net/v/t39.105495-1/tiny_avatar.png" style="width:24px;height:24px;display:block" />
              <img src="https://scontent.xx.fbcdn.net/v/t39.105495-1/cat_generated.webp" style="width:512px;height:512px;display:block" />
              <button data-testid="sources-pill">Sources</button>
            </div>
          </div>
        </div>
        """
        loading_html = """
        <div role="feed" aria-label="Conversation messages" aria-busy="false">
          <div data-testid="assistant-message" data-streaming-state="DONE" data-streaming-complete="true">
            <div class="prose ur-markdown"><p>Creating your image...</p></div>
            <div role="progressbar"></div>
          </div>
        </div>
        """
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            try:
                page = b.new_page()
                page.set_content(html)
                snap = page.evaluate(SNAPSHOT_JS)
                page.set_content(loading_html)
                snap_loading = page.evaluate(SNAPSHOT_JS)
            finally:
                b.close()

        self.assertEqual(snap["assistantCount"], 1)
        self.assertTrue(snap["isComplete"])
        self.assertFalse(snap["isGenerating"])
        self.assertEqual(snap["lastText"], "Hello! How can I help you today?")
        self.assertEqual(snap["lastMediaUrls"], ["https://scontent.xx.fbcdn.net/v/t39.105495-1/cat_generated.webp"])
        self.assertEqual(snap["mainText"], "")  # O(1) DOM optimization skips full-feed cloneNode when assistant-message exists
        self.assertTrue(snap_loading["hasPendingImage"])

    def test_convert_image_format_passthrough_and_jpeg_conversion(self):
        # Unknown target or matching mime -> unchanged bytes
        raw_fake = b"\xff\xd8\xff\xe0\x00\x10JFIF"
        out, mime = _convert_image_format(raw_fake, "image/jpeg", "jpeg")
        self.assertEqual((out, mime), (raw_fake, "image/jpeg"))

        try:
            from io import BytesIO
            from PIL import Image
        except ImportError:
            # Without Pillow, gracefully passes through original WebP bytes
            webp_stub = b"RIFF\x00\x00\x00\x00WEBP"
            out2, mime2 = _convert_image_format(webp_stub, "image/webp", "jpeg")
            self.assertEqual((out2, mime2), (webp_stub, "image/webp"))
            return

        buf = BytesIO()
        Image.new("RGBA", (32, 32), (255, 100, 50, 200)).save(buf, format="WEBP")
        converted, conv_mime = _convert_image_format(buf.getvalue(), "image/webp", "jpeg")
        self.assertEqual(conv_mime, "image/jpeg")
        self.assertTrue(converted.startswith(b"\xff\xd8\xff"))

    def test_logged_out_landing_page_raises_auth_error(self):
        backend = PlaywrightBackend({"datr": "d", "ecto_1_sess": "e"})
        fake_page = mock.Mock()
        fake_page.url = "https://www.meta.ai/?hatch_aymh_complete=1"
        fake_page.evaluate.return_value = {
            "href": fake_page.url,
            "loggedInComposer": False,
            "loggedOutComposer": True,
            "loginBtnVisible": True,
            "hasRegionBlock": False,
            "isLoggedOut": True,
        }
        backend._page = fake_page
        with self.assertRaises(AuthenticationError):
            backend._check_auth()


class WorkerTests(unittest.TestCase):
    def test_single_thread_affinity_and_multi_contact_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CookieStore(env={"META_AI_DATR": "d1", "META_AI_ECTO_1_SESS": "e1"}, data_dir=tmp)
            created_clients: List[FakeMetaAIClient] = []

            def factory(cookies, token):
                c = FakeMetaAIClient(cookies, token, delay=0.05)
                created_clients.append(c)
                return c

            worker = BrowserWorker(store, client_factory=factory)
            worker.start()
            try:
                j1 = worker.submit_job("chat", {"prompt": "Hi from A", "new_chat": True, "model": "instant"})
                j2 = worker.submit_job("chat", {"prompt": "Hi from B", "new_chat": True, "model": "thinking"})
                worker.wait_for_job(j1, timeout=10)
                worker.wait_for_job(j2, timeout=10)

                self.assertEqual(j1.status, "done")
                self.assertEqual(j2.status, "done")
                cid_a = j1.result["conversation_id"]
                cid_b = j2.result["conversation_id"]
                self.assertNotEqual(cid_a, cid_b)
                self.assertIn("[instant]", j1.result["text"])
                self.assertIn("[thinking]", j2.result["text"])

                # Turn 2 for Contact A passes Contact A's exact conversation_id
                j3 = worker.submit_job("chat", {"prompt": "Follow up A", "new_chat": False, "chat_url": cid_a})
                worker.wait_for_job(j3, timeout=10)
                self.assertEqual(j3.result["conversation_id"], cid_a)
                self.assertEqual(created_clients[0].calls[2]["conversation_id"], cid_a)
                self.assertFalse(created_clients[0].calls[2]["new_conversation"])

                # Every single client call happened on ONE dedicated worker thread
                self.assertEqual(len(set(created_clients[0].thread_ids)), 1)
                self.assertNotEqual(created_clients[0].thread_ids[0], threading.get_ident())
            finally:
                worker.shutdown()

    def test_cancel_running_job_and_cookie_recycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CookieStore(env={"META_AI_DATR": "d1", "META_AI_ECTO_1_SESS": "e1"}, data_dir=tmp)
            created_clients: List[FakeMetaAIClient] = []

            def factory(cookies, token):
                c = FakeMetaAIClient(cookies, token, delay=0.8)
                created_clients.append(c)
                return c

            worker = BrowserWorker(store, client_factory=factory)
            worker.start()
            try:
                job = worker.submit_job("chat", {"prompt": "Slow job", "new_chat": True})
                time.sleep(0.08)
                res = worker.cancel_active()
                self.assertGreaterEqual(res["count"], 1)
                worker.wait_for_job(job, timeout=5)
                self.assertEqual(job.status, "cancelled")

                ser = worker.serialize_job(job.job_id)
                self.assertEqual(ser["status"], "error")
                self.assertTrue(ser["cancelled"])

                # Updating cookies recycles client on next job
                store.update(datr="d2_updated", ecto_1_sess="e2_updated")
                created_clients[0].delay = 0.02
                j2 = worker.submit_job("chat", {"prompt": "After cookie refresh", "new_chat": True})
                worker.wait_for_job(j2, timeout=5)
                self.assertEqual(len(created_clients), 2)
                self.assertTrue(created_clients[0].closed)
                self.assertEqual(created_clients[1].cookies["datr"], "d2_updated")
            finally:
                worker.shutdown()

    def test_ram_watchdog_flushes_rotated_cookies_and_recycles_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_pg = FakePgKv()
            store = CookieStore(env={}, data_dir=tmp, pg_kv=fake_pg)
            store.update(datr="old_d_1111", ecto_1_sess="old_e_2222")
            created: List[FakeMetaAIClient] = []

            def factory(cookies, token):
                c = FakeMetaAIClient(cookies, token, delay=0.02)
                c.exported_cookies = [
                    {"domain": ".meta.ai", "name": "datr", "value": "old_d_1111", "path": "/", "httpOnly": True, "secure": True},
                    {"domain": ".meta.ai", "name": "ecto_1_sess", "value": "rotated_e_9999", "path": "/", "httpOnly": True, "secure": True},
                ]
                created.append(c)
                return c

            worker = BrowserWorker(store, memory_limit_mb=400, client_factory=factory)
            worker.start()
            try:
                with mock.patch("metaai_api.worker.get_process_memory_mb", return_value=450):
                    j1 = worker.submit_job("chat", {"prompt": "Long context turn", "new_chat": True})
                    worker.wait_for_job(j1, timeout=10)
                    self.assertEqual(j1.status, "done")
                    # Watchdog flushed rotated cookie to Postgres AND recycled browser cleanly
                    self.assertTrue(created[0].closed)
                    self.assertEqual(store.get_active()["cookies"]["ecto_1_sess"], "rotated_e_9999")
                    h = worker.get_health()
                    self.assertEqual(h["recycle_count"], 1)
                    self.assertEqual(h["memory_mb"], 450)
                    self.assertEqual(h["memory_limit_mb"], 400)
            finally:
                worker.shutdown()


class FastAPIServerTests(unittest.TestCase):
    def test_full_http_contract_and_whatsapp_agent_compatibility(self):
        try:
            from fastapi.testclient import TestClient
            from metaai_api.api_server import create_app
        except ImportError as exc:
            self.skipTest(f"FastAPI/TestClient not installed in this interpreter: {exc}")

        fake_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 32
        fake_resp = mock.Mock()
        fake_resp.ok = True
        fake_resp.status_code = 200
        fake_resp.headers = {"content-type": "image/jpeg", "content-length": str(len(fake_jpeg))}
        fake_resp.content = fake_jpeg

        with tempfile.TemporaryDirectory() as tmp:
            fake_pg = FakePgKv()
            store = CookieStore(env={}, data_dir=tmp, pg_kv=fake_pg)
            clients: List[FakeMetaAIClient] = []

            def factory(cookies, token):
                c = FakeMetaAIClient(cookies, token, delay=0.03)
                c.return_images = ["https://scontent.xx.fbcdn.net/v/t39.30808-6/gen_0.jpg"]
                clients.append(c)
                return c

            app = create_app(
                env={"API_KEY": "super-secret-key-1234", "META_AI_DEFAULT_MODE": "instant"},
                cookie_store=store,
                client_factory=factory,
            )

            with mock.patch("metaai_api.worker.requests.Session.get", return_value=fake_resp):
                with TestClient(app) as tc:
                    # 1. Admin dashboard & unauthenticated health
                    r_home = tc.get("/")
                    self.assertEqual(r_home.status_code, 200)
                    self.assertIn("Meta AI API Server", r_home.text)

                    r_health = tc.get("/health")
                    self.assertEqual(r_health.status_code, 200)
                    h = r_health.json()
                    self.assertTrue(h["ok"])
                    self.assertEqual(h["session_backend"], "postgres")
                    self.assertFalse(h["cookies_configured"])

                    # 2. Auth checks (rejects missing/wrong key; accepts both X-API-Key & Bearer)
                    self.assertEqual(tc.get("/api/models").status_code, 401)
                    self.assertEqual(tc.get("/api/models", headers={"X-API-Key": "wrong"}).status_code, 401)

                    auth_x = {"X-API-Key": "super-secret-key-1234"}
                    auth_b = {"Authorization": "Bearer super-secret-key-1234"}
                    r_models = tc.get("/api/models", headers=auth_x)
                    self.assertEqual(r_models.status_code, 200)
                    self.assertEqual(r_models.json()["examples"], ["instant", "thinking"])
                    self.assertEqual(tc.get("/cookies/status", headers=auth_b).status_code, 200)

                    # 3. Before cookies are set -> /api/chat/start returns 401
                    r_no_cookie = tc.post("/api/chat/start", headers=auth_x, json={"prompt": "Hi", "new_chat": True})
                    self.assertEqual(r_no_cookie.status_code, 401)

                    # 4. Update cookies at runtime via DIRECT Cookie-Editor JSON array body on POST /cookies
                    cookie_editor_array = [
                        {
                            "domain": ".meta.ai",
                            "expirationDate": 1832188449.470849,
                            "hostOnly": False,
                            "httpOnly": True,
                            "name": "datr",
                            "path": "/",
                            "sameSite": "lax",
                            "secure": True,
                            "session": False,
                            "storeId": None,
                            "value": "live_datr_9001",
                        },
                        {
                            "domain": ".meta.ai",
                            "expirationDate": 1829476649.549638,
                            "hostOnly": False,
                            "httpOnly": True,
                            "name": "ecto_1_sess",
                            "path": "/",
                            "sameSite": "lax",
                            "secure": True,
                            "session": False,
                            "storeId": None,
                            "value": "live_ecto_9002",
                        },
                        {
                            "domain": ".meta.ai",
                            "expirationDate": 1798021316.456021,
                            "hostOnly": False,
                            "httpOnly": True,
                            "name": "rd_challenge",
                            "path": "/",
                            "sameSite": "lax",
                            "secure": True,
                            "session": False,
                            "storeId": None,
                            "value": "live_rd_9003",
                        },
                        {
                            "domain": ".meta.ai",
                            "expirationDate": 1805405127,
                            "hostOnly": False,
                            "httpOnly": False,
                            "name": "_fbp",
                            "path": "/",
                            "sameSite": "lax",
                            "secure": False,
                            "session": False,
                            "storeId": None,
                            "value": "fb.1.123456.7890",
                        },
                    ]
                    r_ck = tc.post("/cookies", headers=auth_x, json=cookie_editor_array)
                    self.assertEqual(r_ck.status_code, 200)
                    self.assertTrue(r_ck.json()["configured"])
                    self.assertEqual(r_ck.json()["cookie_count"], 4)
                    self.assertEqual(r_ck.json()["datr_hint"], "••••9001")
                    self.assertEqual(r_ck.json()["ecto_1_sess_expires_at"], 1829476649)
                    self.assertIn("rd_challenge", r_ck.json()["cookie_names"])
                    self.assertEqual(len(store.get_active()["cookie_records"]), 4)

                    # Also verify wrapped {"cookies": [...]} format works cleanly
                    r_ck_wrap = tc.post("/cookies", headers=auth_x, json={"cookies": cookie_editor_array})
                    self.assertEqual(r_ck_wrap.status_code, 200)
                    self.assertEqual(r_ck_wrap.json()["cookie_count"], 4)

                    # 5. Async chat job flow (exact whatsapp-ai-agent-heroku contract!)
                    r_start = tc.post(
                        "/api/chat/start",
                        headers=auth_x,
                        json={
                            "prompt": "Draw a red panda",
                            "new_chat": True,
                            "model": "thinking",
                            "include_images": True,
                            "image_format": "webp",
                        },
                    )
                    self.assertEqual(r_start.status_code, 200)
                    job_id = r_start.json()["job_id"]

                    job = None
                    for _ in range(40):
                        r_poll = tc.get(f"/api/chat/jobs/{job_id}?exclude_base64=true", headers=auth_x)
                        self.assertEqual(r_poll.status_code, 200)
                        job = r_poll.json()
                        if job["status"] in ("done", "error"):
                            break
                        time.sleep(0.03)

                    self.assertEqual(job["status"], "done")
                    self.assertEqual(job["stage"], "done")
                    res = job["result"]

                    # 5b. Live debug page + screenshot endpoints
                    r_dbg = tc.get("/api/debug/page", headers=auth_x)
                    self.assertEqual(r_dbg.status_code, 200)
                    self.assertTrue(r_dbg.json()["ok"])
                    self.assertTrue(r_dbg.json()["has_screenshot"])

                    r_shot = tc.get("/api/debug/screenshot", headers=auth_x)
                    self.assertEqual(r_shot.status_code, 200)
                    self.assertEqual(r_shot.headers["content-type"], "image/png")
                    self.assertTrue(r_shot.content.startswith(b"\x89PNG"))
                    self.assertIn("[thinking]", res["text"])
                    self.assertEqual(res["model"], "thinking")
                    self.assertTrue(res["conversation_id"])
                    self.assertEqual(res["image_count"], 1)
                    self.assertNotIn("base64", res["images"][0])

                    # 6. Fetch proxied image bytes via /api/chat/jobs/{job_id}/image/0
                    img_url = res["images"][0]["url"]
                    r_img = tc.get(img_url, headers=auth_x)
                    self.assertEqual(r_img.status_code, 200)
                    self.assertEqual(r_img.headers["content-type"], "image/jpeg")
                    self.assertEqual(r_img.content, fake_jpeg)

                    # 7. Turn 2 resume using chat_url = saved conversation_id
                    saved_cid = res["conversation_id"]
                    r_start2 = tc.post(
                        "/api/chat/start",
                        headers=auth_x,
                        json={"prompt": "Make it blue", "new_chat": False, "chat_url": saved_cid},
                    )
                    self.assertEqual(r_start2.status_code, 200)
                    job2_id = r_start2.json()["job_id"]
                    for _ in range(40):
                        job2 = tc.get(f"/api/chat/jobs/{job2_id}?exclude_base64=true", headers=auth_x).json()
                        if job2["status"] in ("done", "error"):
                            break
                        time.sleep(0.03)
                    self.assertEqual(job2["status"], "done")
                    self.assertEqual(job2["result"]["conversation_id"], saved_cid)

                    # 8. Legacy endpoints (/chat, /image, /generate-image, /conversations, /reset, /video)
                    r_chat = tc.post(
                        "/chat",
                        headers=auth_b,
                        json={"message": "Direct chat", "new_conversation": False, "conversation_id": saved_cid},
                    )
                    self.assertEqual(r_chat.status_code, 200)
                    self.assertTrue(r_chat.json()["success"])
                    self.assertEqual(r_chat.json()["conversation_id"], saved_cid)

                    r_img_legacy = tc.post("/generate-image", headers=auth_x, json={"prompt": "sunset"})
                    self.assertEqual(r_img_legacy.status_code, 200)
                    self.assertTrue(r_img_legacy.json()["success"])

                    r_convs = tc.get("/conversations", headers=auth_x)
                    self.assertEqual(r_convs.status_code, 200)
                    self.assertEqual(len(r_convs.json()["conversations"]), 1)

                    r_video = tc.post("/video", headers=auth_x, json={"prompt": "a video"})
                    self.assertEqual(r_video.status_code, 501)

                    r_reset = tc.post("/reset", headers=auth_x)
                    self.assertEqual(r_reset.status_code, 200)

                    # 9. Delete runtime cookies
                    r_del = tc.delete("/cookies", headers=auth_x)
                    self.assertEqual(r_del.status_code, 200)
                    self.assertFalse(r_del.json()["configured"])

                    # 10. Built-in Live Browser Login flow (no Cookie-Editor needed!)
                    r_ls = tc.post("/api/login/start", headers=auth_x, json={"force": False})
                    self.assertEqual(r_ls.status_code, 200)
                    self.assertTrue(r_ls.json()["active"])
                    self.assertFalse(r_ls.json()["logged_in"])

                    # While Live Login is open, chat requests return 409 so they don't interrupt login
                    r_busy = tc.post("/api/chat/start", headers=auth_x, json={"prompt": "wait", "new_chat": True})
                    self.assertEqual(r_busy.status_code, 409)

                    # Pull live JPEG frame
                    r_fr = tc.get("/api/login/frame?q=70", headers=auth_x)
                    self.assertEqual(r_fr.status_code, 200)
                    self.assertEqual(r_fr.headers["content-type"], "image/jpeg")
                    self.assertEqual(r_fr.headers["x-login-logged-in"], "0")

                    # Click + Type + Press Enter -> mock logs in & auto-saves to Postgres!
                    self.assertEqual(
                        tc.post("/api/login/action", headers=auth_x, json={"type": "click", "x": 500, "y": 300}).status_code,
                        200,
                    )
                    self.assertEqual(
                        tc.post("/api/login/action", headers=auth_x, json={"type": "type", "text": "user@example.com"}).status_code,
                        200,
                    )
                    r_enter = tc.post("/api/login/action", headers=auth_x, json={"type": "key", "key": "Enter"})
                    self.assertEqual(r_enter.status_code, 200)
                    self.assertTrue(r_enter.json()["logged_in"])
                    self.assertTrue(r_enter.json()["saved"])

                    # Stop Live Login -> session stays saved & ready for chats immediately!
                    r_stop = tc.post("/api/login/stop", headers=auth_x)
                    self.assertEqual(r_stop.status_code, 200)
                    self.assertFalse(r_stop.json()["active"])
                    self.assertTrue(r_stop.json()["saved"])
                    self.assertEqual(store.get_active()["source"], "login")
                    self.assertEqual(store.get_active()["cookies"]["datr"], "login_datr_7777")
                    self.assertEqual(store.get_active()["cookies"]["ecto_1_sess"], "login_ecto_8888")

                    r_after_login = tc.post("/api/chat/start", headers=auth_x, json={"prompt": "After live login", "new_chat": True})
                    self.assertEqual(r_after_login.status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
