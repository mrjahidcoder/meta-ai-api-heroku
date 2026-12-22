"""FastAPI server for Meta AI — Heroku-ready async job + REST API + Cookie Admin UI.

Endpoints:
    GET    /                              — Built-in status & cookie management dashboard
    GET    /health                        — Unauthenticated health check (Heroku & WhatsApp Agent compatible)
    GET    /healthz                       — Legacy health check
    GET    /api/models                    — Available Meta AI modes ("instant", "thinking")
    POST   /api/chat/start                — Start async chat job (no 30s Heroku H12 timeout)
    POST   /api/image/start               — Start async image generation job
    GET    /api/chat/jobs                 — List recent jobs
    GET    /api/chat/jobs/{job_id}        — Poll job status (?exclude_base64=true)
    GET    /api/chat/jobs/{job_id}/image/{index} — Fetch cached generated image bytes
    POST   /api/chat/cancel               — Cancel running / queued jobs
    GET    /cookies/status                — Masked cookie & persistence status
    POST   /cookies                       — Update cookies at runtime (persisted to Postgres/file)
    DELETE /cookies                       — Clear runtime-saved cookies (reverts to env)

Legacy / direct endpoints (all serialized on single browser worker, non-blocking):
    POST   /chat                          — Send a chat message (supports conversation_id & thinking_mode)
    POST   /image                         — Generate image from text
    POST   /generate-image                — Alias for /image
    GET    /conversations                 — List conversations
    POST   /media                         — Fetch media URLs by card ID
    POST   /reset                         — Reset browser session
    POST   /video, /video/async, /video/extend, /upload — 501 (not available on Meta AI)
    GET    /video/jobs/{job_id}           — 404
    GET    /docs                          — Swagger UI
"""
from __future__ import annotations

import asyncio
import hmac
import os
import time
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, List, Mapping, Optional, Union

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import __version__
from .exceptions import (
    AuthenticationError,
    BrowserNotInstalledError,
    CancelledError,
    GenerationError,
    TimeoutError as MetaAITimeoutError,
)
from .storage import CookieStore
from .utils import logger, normalize_mode
from .worker import BrowserWorker


# ================================================================
# Pydantic Request / Response Models
# ================================================================

class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=32000)
    stream: bool = False
    new_conversation: bool = False
    conversation_id: Optional[str] = None
    chat_url: Optional[str] = None
    thinking_mode: Optional[bool] = None
    model: Optional[str] = None
    timeout: Optional[int] = Field(None, ge=30, le=600)
    media_ids: Optional[list] = None
    attachment_metadata: Optional[dict] = None


class AsyncChatStartRequest(BaseModel):
    prompt: Optional[str] = Field(None, max_length=32000)
    message: Optional[str] = Field(None, max_length=32000)
    new_chat: Optional[bool] = None
    new_conversation: Optional[bool] = None
    chat_url: Optional[str] = None
    conversation_id: Optional[str] = None
    model: Optional[str] = None
    thinking_mode: Optional[bool] = None
    include_images: bool = True
    image_format: Optional[str] = "webp"
    timeout: Optional[int] = Field(None, ge=30, le=600)


class ImageRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8000)
    new_conversation: bool = False
    conversation_id: Optional[str] = None
    chat_url: Optional[str] = None
    media_ids: Optional[list] = None
    attachment_metadata: Optional[dict] = None
    orientation: Optional[str] = None
    num_images: int = Field(1, ge=1, le=4)
    timeout: Optional[int] = Field(None, ge=30, le=600)


class CancelRequest(BaseModel):
    job_id: Optional[str] = None


class CookieUpdateRequest(BaseModel):
    cookies: Optional[Union[List[Dict[str, Any]], Dict[str, str], str]] = None
    datr: Optional[str] = None
    ecto_1_sess: Optional[str] = None
    abra_sess: Optional[str] = None
    access_token: Optional[str] = None
    cookie_string: Optional[str] = None
    extra_cookies: Optional[Dict[str, str]] = None
    replace: Optional[bool] = None


class VideoRequest(BaseModel):
    prompt: str
    media_ids: Optional[list] = None
    attachment_metadata: Optional[dict] = None
    auto_poll: bool = True
    max_poll_attempts: int = Field(15, ge=1, le=60)
    poll_wait_seconds: int = Field(3, ge=1, le=30)
    orientation: Optional[str] = None
    wait_before_poll: int = Field(10, ge=0, le=60)
    max_attempts: int = Field(30, ge=1, le=60)


class VideoExtendRequest(BaseModel):
    media_id: str
    source_media_url: Optional[str] = None
    conversation_id: Optional[str] = None
    auto_poll: bool = True
    max_poll_attempts: int = Field(15, ge=1, le=60)
    poll_wait_seconds: int = Field(3, ge=1, le=30)


class FetchMediaRequest(BaseModel):
    card_id: str
    card_type: str = Field("IMAGE_CARD", pattern="^(IMAGE_CARD|VIDEO_CARD)$")


class LoginStartRequest(BaseModel):
    force: bool = False


class LoginActionRequest(BaseModel):
    type: str = Field(..., min_length=1, max_length=24)
    x: Optional[float] = None
    y: Optional[float] = None
    button: Optional[str] = "left"
    click_count: Optional[int] = Field(1, ge=1, le=3)
    text: Optional[str] = Field(None, max_length=500)
    key: Optional[str] = Field(None, max_length=32)
    delta_x: Optional[int] = Field(0, ge=-2000, le=2000)
    delta_y: Optional[int] = Field(0, ge=-2000, le=2000)
    action: Optional[str] = Field(None, max_length=32)
    url: Optional[str] = Field(None, max_length=2048)


class HealthResponse(BaseModel):
    ok: bool = True
    status: str
    version: str
    browser_ready: bool
    cdp_ready: bool
    browser_attached: bool
    worker_busy: bool
    login_active: bool = False
    queued_jobs: int
    session_backend: str
    cookies_configured: bool
    cookies_source: str
    default_mode: str
    memory_mb: Optional[int] = None
    memory_limit_mb: Optional[int] = None
    recycle_count: int = 0
    last_session_sync_at: Optional[float] = None
    active_job_id: Optional[str] = None
    browser_backend: Optional[str] = None
    last_error: Optional[str] = None


ADMIN_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Meta AI API Server</title>
<style>
  :root {
    --bg: #0b141a; --card: #111b21; --line: #233138; --text: #e9edef;
    --muted: #8696a0; --accent: #00a884; --danger: #f15c6d; --warn: #eab308;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); padding: 20px 14px; }
  .wrap { max-width: 960px; margin: 0 auto; display: grid; gap: 16px; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 18px; }
  h1 { margin: 0 0 6px; font-size: 20px; }
  h2 { margin: 0 0 10px; font-size: 15px; color: var(--text); }
  p.sub { margin: 0; color: var(--muted); font-size: 13px; line-height: 1.45; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 10px; margin-top: 12px; }
  .stat { background: #0d171d; border: 1px solid var(--line); border-radius: 8px; padding: 10px; }
  .stat .k { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }
  .stat .v { font-size: 14px; font-weight: 600; margin-top: 4px; word-break: break-word; }
  .ok { color: var(--accent); } .warn { color: var(--warn); } .err { color: var(--danger); }
  label { display: block; font-size: 12px; color: var(--muted); margin: 10px 0 4px; }
  input, textarea, select {
    width: 100%; background: #0d171d; color: var(--text); border: 1px solid var(--line);
    border-radius: 8px; padding: 9px 11px; font: inherit; font-size: 13.5px;
  }
  textarea { resize: vertical; min-height: 68px; }
  .row { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px; align-items: center; }
  button {
    border: 0; border-radius: 8px; padding: 8px 13px; font: inherit; font-size: 13px;
    font-weight: 600; cursor: pointer; background: var(--accent); color: #041d17;
  }
  button.sec { background: #202c33; color: var(--text); border: 1px solid var(--line); }
  button.danger { background: rgba(241,92,109,.15); color: var(--danger); border: 1px solid rgba(241,92,109,.35); }
  button:disabled { opacity: .55; cursor: not-allowed; }
  .msg { margin-top: 10px; padding: 10px; border-radius: 8px; font-size: 13px; background: #0d171d; border: 1px solid var(--line); white-space: pre-wrap; word-break: break-word; }
  .hidden { display: none !important; }
  a { color: var(--accent); text-decoration: none; }
  .badge { display: inline-block; padding: 3px 9px; border-radius: 999px; font-size: 12px; font-weight: 600; background: #202c33; color: var(--muted); }
  .badge.ok { background: rgba(0,168,132,.18); color: var(--accent); }
  .badge.warn { background: rgba(234,179,8,.16); color: var(--warn); }
  .login-stage { margin-top: 12px; border: 1px solid var(--line); border-radius: 10px; overflow: hidden; background: #050a0d; }
  .login-bar { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; padding: 8px 10px; background: #0d171d; border-bottom: 1px solid var(--line); }
  .login-url { flex: 1; min-width: 180px; font-size: 12px; color: var(--muted); font-family: ui-monospace, Consolas, monospace; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .screen-wrap { position: relative; width: 100%; background: #000; outline: none; }
  .screen-wrap:focus { box-shadow: inset 0 0 0 2px var(--accent); }
  #login-screen { display: block; width: 100%; height: auto; cursor: crosshair; user-select: none; -webkit-user-drag: none; }
  .type-bar { display: flex; gap: 6px; flex-wrap: wrap; padding: 8px 10px; background: #0d171d; border-top: 1px solid var(--line); align-items: center; }
  .type-bar input { flex: 1; min-width: 180px; margin: 0; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>Meta AI API Server</h1>
    <p class="sub">Ultra-Low-RAM Async Worker &bull; Built-in Live Browser Login &bull; Auto Postgres Session Sync &bull; O(1) Long-Context DOM &bull; <a href="/docs" target="_blank">Swagger Docs</a></p>
    <div class="grid" id="health-grid">
      <div class="stat"><div class="k">Status</div><div class="v" id="st-ok">Loading...</div></div>
      <div class="stat"><div class="k">Session</div><div class="v" id="st-cookies">-</div></div>
      <div class="stat"><div class="k">Browser</div><div class="v" id="st-browser">-</div></div>
      <div class="stat"><div class="k">RAM / Limit</div><div class="v" id="st-ram">-</div></div>
      <div class="stat"><div class="k">Worker</div><div class="v" id="st-worker">-</div></div>
      <div class="stat"><div class="k">Storage</div><div class="v" id="st-storage">-</div></div>
    </div>
    <div class="row">
      <button type="button" class="sec" id="refresh-btn">Refresh Status</button>
      <button type="button" class="sec" id="debug-btn">Debug Browser (DOM + Screenshot)</button>
      <button type="button" class="sec" id="reset-btn">Reset Browser</button>
      <button type="button" class="danger" id="cancel-btn">Cancel Active Job</button>
    </div>
    <div id="debug-msg" class="msg hidden"></div>
    <img id="debug-img" class="hidden" alt="Headless browser screenshot" style="margin-top:10px;width:100%;border-radius:8px;border:1px solid var(--line);">
  </div>

  <div class="card">
    <h2>1. API Authentication</h2>
    <label for="api-key">API Key (<code>X-API-Key</code> / <code>META_AI_API_KEY</code> — leave blank if auth disabled)</label>
    <input type="password" id="api-key" placeholder="Enter your Heroku API_KEY">
  </div>

  <div class="card">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
      <h2 style="margin:0;">2. Live Browser Login (No Cookie-Editor Needed)</h2>
      <span id="login-badge" class="badge">Closed (0 extra RAM)</span>
    </div>
    <p class="sub" style="margin-top:6px;">
      Log in directly to <strong>meta.ai</strong> right here (like noVNC, without VNC RAM overhead). Click buttons on the live screen, type email/password/2FA, and your session + rotated cookies auto-save to <strong>PostgreSQL</strong> across Heroku restarts.
    </p>
    <div class="row">
      <button type="button" id="login-open-btn">Open Live Meta AI Login</button>
      <button type="button" class="sec hidden" id="login-save-btn">Save Session Now</button>
      <button type="button" class="danger hidden" id="login-close-btn">Close Live Login</button>
    </div>

    <div id="login-stage" class="login-stage hidden">
      <div class="login-bar">
        <button type="button" class="sec" id="nav-home-btn">Meta AI Home</button>
        <button type="button" class="sec" id="nav-back-btn">Back</button>
        <button type="button" class="sec" id="nav-reload-btn">Reload</button>
        <button type="button" class="sec hidden" id="nav-popup-btn">Close Popup Tab</button>
        <button type="button" class="sec" id="scroll-up-btn">Scroll Up</button>
        <button type="button" class="sec" id="scroll-down-btn">Scroll Down</button>
        <span class="login-url" id="login-url">https://www.meta.ai/</span>
      </div>
      <div class="screen-wrap" id="screen-wrap" tabindex="0" title="Click on the screen to interact, then type directly or use the text box below">
        <img id="login-screen" alt="Live Meta AI browser viewport">
      </div>
      <div class="type-bar">
        <input type="text" id="login-type-input" placeholder="Click an email/password field above, then type or paste text here (or type directly on screen)">
        <button type="button" id="login-type-send-btn">Type Text</button>
        <button type="button" class="sec" id="key-enter-btn">Enter</button>
        <button type="button" class="sec" id="key-tab-btn">Tab</button>
        <button type="button" class="sec" id="key-bksp-btn">Backspace</button>
        <button type="button" class="sec" id="key-selall-btn">Ctrl+A</button>
      </div>
    </div>
    <div id="login-msg" class="msg hidden"></div>

    <details style="margin-top:14px;">
      <summary style="cursor:pointer;color:var(--muted);font-size:13px;">Optional Fallback: Paste Cookie-Editor JSON / Manual Cookies</summary>
      <p class="sub" style="margin-top:8px;">Paste your <strong>Cookie-Editor JSON array</strong> <code>[{"domain":".meta.ai","name":"datr",...}]</code> or load a <code>.json</code> file.</p>
      <label for="cookie-str">Cookie-Editor JSON Array / Cookie String</label>
      <textarea id="cookie-str" style="min-height:110px;font-family:ui-monospace,Consolas,monospace;font-size:12px;" placeholder='[{"domain": ".meta.ai", "name": "datr", "value": "..."}, {"domain": ".meta.ai", "name": "ecto_1_sess", "value": "..."}]'></textarea>
      <div class="row" style="margin-top:8px;">
        <input type="file" id="cookie-file" accept=".json,application/json,.txt" class="hidden">
        <button type="button" class="sec" id="load-cookie-file-btn">Load .json File</button>
      </div>
      <details style="margin-top:10px;">
        <summary style="cursor:pointer;color:var(--muted);font-size:12.5px;">Individual fields (datr / ecto_1_sess / abra_sess)</summary>
        <label for="c-datr">datr</label>
        <input type="password" id="c-datr" placeholder="datr value">
        <label for="c-ecto">ecto_1_sess</label>
        <input type="password" id="c-ecto" placeholder="ecto_1_sess value">
        <label for="c-abra">abra_sess (optional)</label>
        <input type="password" id="c-abra" placeholder="abra_sess value">
      </details>
      <div class="row">
        <button type="button" id="save-cookies-btn">Save Cookies &amp; Reload Browser</button>
        <button type="button" class="sec" id="cookie-status-btn">Check Session Status</button>
        <button type="button" class="danger" id="clear-cookies-btn">Clear Saved Session</button>
      </div>
      <div id="cookie-msg" class="msg hidden"></div>
    </details>
  </div>

  <div class="card">
    <h2>3. Quick Async Chat &amp; Image Test (<code>POST /api/chat/start</code>)</h2>
    <label for="test-prompt">Prompt</label>
    <input type="text" id="test-prompt" value="Say hello in one short sentence.">
    <label for="test-mode">Mode</label>
    <select id="test-mode">
      <option value="instant">instant</option>
      <option value="thinking">thinking</option>
    </select>
    <div class="row">
      <button type="button" id="run-test-btn">Run Async Test</button>
    </div>
    <div id="test-msg" class="msg hidden"></div>
    <div id="test-images" class="grid hidden"></div>
  </div>
</div>
<script>
(function(){
  const $ = id => document.getElementById(id);
  const keyInput = $('api-key');
  keyInput.value = sessionStorage.getItem('metaai_api_key') || '';
  keyInput.addEventListener('input', () => sessionStorage.setItem('metaai_api_key', keyInput.value.trim()));

  let loginActive = false;
  let loginTimer = null;
  let frameBusy = false;
  let vpWidth = 1024;
  let vpHeight = 680;
  let lastObjectUrl = null;

  function headers(json) {
    const h = { Accept: 'application/json' };
    if (json) h['Content-Type'] = 'application/json';
    const k = keyInput.value.trim();
    if (k) h['X-API-Key'] = k;
    return h;
  }

  function show(id, text) {
    const el = $(id);
    el.textContent = text;
    el.classList.remove('hidden');
  }

  async function refreshHealth() {
    try {
      const r = await fetch('/health');
      const d = await r.json();
      $('st-ok').textContent = d.ok ? ('OK v' + d.version) : 'Error';
      $('st-ok').className = 'v ' + (d.ok ? 'ok' : 'err');
      const srcLabel = d.cookies_source === 'login' ? 'Live Login' : (d.cookies_source || 'none');
      $('st-cookies').textContent = d.cookies_configured ? ('Logged In (' + srcLabel + ')') : 'Not Logged In';
      $('st-cookies').className = 'v ' + (d.cookies_configured ? 'ok' : 'warn');
      $('st-browser').textContent = d.browser_ready ? (d.login_active ? 'Login Mode' : 'Ready') : 'Idle (lazy)';
      if (typeof d.memory_mb === 'number') {
        const lim = d.memory_limit_mb ? (' / ' + d.memory_limit_mb + ' MB') : ' MB';
        $('st-ram').textContent = d.memory_mb + lim + (d.recycle_count ? (' (' + d.recycle_count + 'x rec)') : '');
        $('st-ram').className = 'v ' + (d.memory_limit_mb && d.memory_mb > d.memory_limit_mb * 0.85 ? 'warn' : 'ok');
      } else {
        $('st-ram').textContent = d.memory_limit_mb ? ('Limit ' + d.memory_limit_mb + ' MB') : 'N/A';
      }
      $('st-worker').textContent = d.login_active ? 'Live Login' : (d.worker_busy ? ('Busy (q:' + d.queued_jobs + ')') : 'Idle');
      $('st-storage').textContent = d.session_backend || 'file';
    } catch (e) {
      $('st-ok').textContent = 'Offline';
      $('st-ok').className = 'v err';
    }
  }

  function setLoginUi(active, badgeText, badgeCls) {
    loginActive = active;
    $('login-stage').classList.toggle('hidden', !active);
    $('login-save-btn').classList.toggle('hidden', !active);
    $('login-close-btn').classList.toggle('hidden', !active);
    $('login-open-btn').classList.toggle('hidden', active);
    const b = $('login-badge');
    b.textContent = badgeText || (active ? 'Live Login Active' : 'Closed (0 extra RAM)');
    b.className = 'badge' + (badgeCls ? (' ' + badgeCls) : '');
    if (!active && loginTimer) {
      clearInterval(loginTimer);
      loginTimer = null;
    }
  }

  async function pullLoginFrame() {
    if (!loginActive || frameBusy) return;
    frameBusy = true;
    try {
      const r = await fetch('/api/login/frame?q=68&t=' + Date.now(), { headers: headers(false) });
      if (!r.ok) {
        if (r.status === 409 || r.status === 400) {
          setLoginUi(false, 'Session Closed', '');
        }
        return;
      }
      const vp = (r.headers.get('X-Login-Viewport') || '').split('x');
      if (vp.length === 2 && Number(vp[0]) > 0 && Number(vp[1]) > 0) {
        vpWidth = Number(vp[0]);
        vpHeight = Number(vp[1]);
      }
      const url = r.headers.get('X-Login-Url') || '';
      const loggedIn = r.headers.get('X-Login-Logged-In') === '1';
      const saved = r.headers.get('X-Login-Saved') === '1';
      const pages = Number(r.headers.get('X-Login-Page-Count') || '1');
      if (url) $('login-url').textContent = (pages > 1 ? ('[Popup ' + pages + '] ') : '') + url;
      $('nav-popup-btn').classList.toggle('hidden', pages <= 1);

      const blob = await r.blob();
      const nextUrl = URL.createObjectURL(blob);
      $('login-screen').src = nextUrl;
      if (lastObjectUrl) URL.revokeObjectURL(lastObjectUrl);
      lastObjectUrl = nextUrl;

      if (loggedIn && saved) {
        setLoginUi(true, 'Logged In & Auto-Saved!', 'ok');
        show('login-msg', 'Logged into Meta AI and automatically saved session to storage! You can click "Close Live Login" and start chatting immediately.');
        refreshHealth();
      } else if (loggedIn) {
        setLoginUi(true, 'Logged In (Click Save)', 'ok');
      } else {
        setLoginUi(true, 'Waiting for Meta AI login...', 'warn');
      }
    } catch (e) {
      // transient network skip
    } finally {
      frameBusy = false;
    }
  }

  async function sendLoginAction(payload) {
    if (!loginActive) return;
    try {
      const r = await fetch('/api/login/action', {
        method: 'POST',
        headers: headers(true),
        body: JSON.stringify(payload),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) {
        show('login-msg', 'Action error (HTTP ' + r.status + '): ' + (d.detail || JSON.stringify(d)));
        return;
      }
      if (d.saved) {
        setLoginUi(true, 'Logged In & Auto-Saved!', 'ok');
        show('login-msg', 'Meta AI session saved (' + (d.cookie_count || 0) + ' cookies). Click "Close Live Login" when ready.');
        refreshHealth();
      }
      await pullLoginFrame();
    } catch (err) {
      show('login-msg', 'Action failed: ' + err.message);
    }
  }

  $('login-open-btn').onclick = async () => {
    const btn = $('login-open-btn');
    btn.disabled = true;
    show('login-msg', 'Launching headless Chromium on https://www.meta.ai/ (takes ~3-5s)...');
    try {
      const r = await fetch('/api/login/start', {
        method: 'POST',
        headers: headers(true),
        body: JSON.stringify({ force: false }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) {
        show('login-msg', 'Failed (HTTP ' + r.status + '): ' + (d.detail || JSON.stringify(d)));
        return;
      }
      if (d.viewport) {
        vpWidth = d.viewport.width || 1024;
        vpHeight = d.viewport.height || 680;
      }
      setLoginUi(true, d.logged_in ? 'Already Logged In' : 'Waiting for Meta AI login...', d.logged_in ? 'ok' : 'warn');
      show('login-msg', d.logged_in
        ? 'Already logged into Meta AI! Session synced. You can close Live Login or interact below.'
        : 'Live Meta AI screen opened. Click "Log in" on the image below, then type your email/password using the keyboard or text bar.');
      await pullLoginFrame();
      loginTimer = setInterval(pullLoginFrame, 850);
      refreshHealth();
    } finally {
      btn.disabled = false;
    }
  };

  $('login-save-btn').onclick = () => sendLoginAction({ type: 'save' });

  $('login-close-btn').onclick = async () => {
    const r = await fetch('/api/login/stop', { method: 'POST', headers: headers(false) });
    const d = await r.json().catch(() => ({}));
    setLoginUi(false, d.saved ? 'Logged In (Closed)' : 'Closed (0 extra RAM)', d.saved ? 'ok' : '');
    show('login-msg', d.saved
      ? 'Live Login closed. Meta AI session is saved and ready for chats & WhatsApp!'
      : 'Live Login closed and browser stopped to save RAM.');
    refreshHealth();
  };

  $('login-screen').addEventListener('click', (e) => {
    if (!loginActive) return;
    $('screen-wrap').focus();
    const rect = e.target.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const x = Math.round(((e.clientX - rect.left) / rect.width) * vpWidth);
    const y = Math.round(((e.clientY - rect.top) / rect.height) * vpHeight);
    sendLoginAction({ type: 'click', x, y, button: 'left', click_count: e.detail >= 2 ? 2 : 1 });
  });

  $('login-screen').addEventListener('wheel', (e) => {
    if (!loginActive) return;
    e.preventDefault();
    sendLoginAction({ type: 'scroll', delta_y: Math.round(e.deltaY || 240) });
  }, { passive: false });

  $('screen-wrap').addEventListener('keydown', (e) => {
    if (!loginActive) return;
    const mapped = {
      Enter: 'Enter', Backspace: 'Backspace', Tab: 'Tab', Escape: 'Escape', Delete: 'Delete',
      ArrowUp: 'ArrowUp', ArrowDown: 'ArrowDown', ArrowLeft: 'ArrowLeft', ArrowRight: 'ArrowRight',
    };
    if (e.ctrlKey && e.key.toLowerCase() === 'a') {
      e.preventDefault();
      sendLoginAction({ type: 'key', key: 'Control+a' });
      return;
    }
    if (mapped[e.key]) {
      e.preventDefault();
      sendLoginAction({ type: 'key', key: e.shiftKey && e.key === 'Tab' ? 'Shift+Tab' : mapped[e.key] });
      return;
    }
    if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      sendLoginAction({ type: 'type', text: e.key });
    }
  });

  $('login-type-send-btn').onclick = async () => {
    const inp = $('login-type-input');
    const txt = inp.value;
    if (!txt) return;
    inp.value = '';
    await sendLoginAction({ type: 'type', text: txt });
  };
  $('login-type-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      $('login-type-send-btn').click();
    }
  });
  $('key-enter-btn').onclick = () => sendLoginAction({ type: 'key', key: 'Enter' });
  $('key-tab-btn').onclick = () => sendLoginAction({ type: 'key', key: 'Tab' });
  $('key-bksp-btn').onclick = () => sendLoginAction({ type: 'key', key: 'Backspace' });
  $('key-selall-btn').onclick = () => sendLoginAction({ type: 'key', key: 'Control+a' });
  $('nav-home-btn').onclick = () => sendLoginAction({ type: 'nav', action: 'home' });
  $('nav-back-btn').onclick = () => sendLoginAction({ type: 'nav', action: 'back' });
  $('nav-reload-btn').onclick = () => sendLoginAction({ type: 'nav', action: 'reload' });
  $('nav-popup-btn').onclick = () => sendLoginAction({ type: 'nav', action: 'close_popup' });
  $('scroll-up-btn').onclick = () => sendLoginAction({ type: 'scroll', delta_y: -360 });
  $('scroll-down-btn').onclick = () => sendLoginAction({ type: 'scroll', delta_y: 360 });

  $('refresh-btn').onclick = refreshHealth;

  $('debug-btn').onclick = async () => {
    show('debug-msg', 'Inspecting headless browser...');
    const imgEl = $('debug-img');
    imgEl.classList.add('hidden');
    const r = await fetch('/api/debug/page', { headers: headers(false) });
    const d = await r.json().catch(() => ({}));
    show('debug-msg', 'HTTP ' + r.status + '\\n' + JSON.stringify(d, null, 2));
    if (r.ok && d.has_screenshot) {
      const sr = await fetch('/api/debug/screenshot?t=' + Date.now(), { headers: headers(false) });
      if (sr.ok) {
        const blob = await sr.blob();
        imgEl.src = URL.createObjectURL(blob);
        imgEl.classList.remove('hidden');
      }
    }
  };

  $('reset-btn').onclick = async () => {
    const r = await fetch('/reset', { method: 'POST', headers: headers(false) });
    const d = await r.json().catch(() => ({}));
    show('cookie-msg', JSON.stringify(d, null, 2));
    refreshHealth();
  };

  $('cancel-btn').onclick = async () => {
    const r = await fetch('/api/chat/cancel', { method: 'POST', headers: headers(true), body: '{}' });
    const d = await r.json().catch(() => ({}));
    show('test-msg', JSON.stringify(d, null, 2));
    refreshHealth();
  };

  $('cookie-status-btn').onclick = async () => {
    const r = await fetch('/cookies/status', { headers: headers(false) });
    const d = await r.json().catch(() => ({}));
    show('cookie-msg', JSON.stringify(d, null, 2));
  };

  $('load-cookie-file-btn').onclick = () => $('cookie-file').click();
  $('cookie-file').onchange = async (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    $('cookie-str').value = await file.text();
    show('cookie-msg', 'Loaded ' + file.name + '. Click "Save Cookies & Reload Browser" to apply.');
    e.target.value = '';
  };

  $('save-cookies-btn').onclick = async () => {
    const rawStr = $('cookie-str').value.trim();
    const datr = $('c-datr').value.trim();
    const ecto = $('c-ecto').value.trim();
    const abra = $('c-abra').value.trim();

    let bodyObj;
    if (rawStr && rawStr.startsWith('[') && !datr && !ecto && !abra) {
      try {
        bodyObj = JSON.parse(rawStr);
      } catch (err) {
        show('cookie-msg', 'Invalid JSON array: ' + err.message);
        return;
      }
    } else {
      bodyObj = {
        cookie_string: rawStr || null,
        datr: datr || null,
        ecto_1_sess: ecto || null,
        abra_sess: abra || null,
      };
    }
    const r = await fetch('/cookies', { method: 'POST', headers: headers(true), body: JSON.stringify(bodyObj) });
    const d = await r.json().catch(() => ({}));
    show('cookie-msg', 'HTTP ' + r.status + '\\n' + JSON.stringify(d, null, 2));
    if (r.ok) {
      $('cookie-str').value = ''; $('c-datr').value = ''; $('c-ecto').value = ''; $('c-abra').value = '';
    }
    refreshHealth();
  };

  $('clear-cookies-btn').onclick = async () => {
    const r = await fetch('/cookies', { method: 'DELETE', headers: headers(false) });
    const d = await r.json().catch(() => ({}));
    show('cookie-msg', 'HTTP ' + r.status + '\\n' + JSON.stringify(d, null, 2));
    refreshHealth();
  };

  $('run-test-btn').onclick = async () => {
    const btn = $('run-test-btn');
    btn.disabled = true;
    const imgBox = $('test-images');
    imgBox.innerHTML = '';
    imgBox.classList.add('hidden');
    show('test-msg', 'Submitting async job...');
    try {
      const startRes = await fetch('/api/chat/start', {
        method: 'POST',
        headers: headers(true),
        body: JSON.stringify({
          prompt: $('test-prompt').value.trim() || 'Hi',
          new_chat: true,
          model: $('test-mode').value,
          include_images: true,
          image_format: 'jpeg'
        })
      });
      const startData = await startRes.json().catch(() => ({}));
      if (!startRes.ok || !startData.job_id) {
        show('test-msg', 'Failed (HTTP ' + startRes.status + '): ' + JSON.stringify(startData, null, 2));
        return;
      }
      const jobId = startData.job_id;
      show('test-msg', 'Job queued: ' + jobId + '\\nPolling...');
      for (let i = 0; i < 120; i++) {
        await new Promise(res => setTimeout(res, 1500));
        const pollRes = await fetch('/api/chat/jobs/' + encodeURIComponent(jobId) + '?exclude_base64=true', { headers: headers(false) });
        const job = await pollRes.json().catch(() => ({}));
        if (job.status === 'done' || job.status === 'error' || job.status === 'cancelled') {
          show('test-msg', JSON.stringify(job, null, 2));
          if (job.status === 'done' && job.result && Array.isArray(job.result.images) && job.result.images.length) {
            for (const im of job.result.images) {
              if (!im || im.evicted || !im.url) continue;
              const ir = await fetch(im.url, { headers: headers(false) });
              if (ir.ok) {
                const blob = await ir.blob();
                const el = document.createElement('img');
                el.src = URL.createObjectURL(blob);
                el.alt = 'Generated Meta AI image';
                el.style.cssText = 'width:100%;border-radius:8px;border:1px solid var(--line);';
                imgBox.appendChild(el);
              }
            }
            if (imgBox.children.length) imgBox.classList.remove('hidden');
          }
          refreshHealth();
          return;
        }
        const stageInfo = job.stage ? (' [' + job.stage + ']') : '';
        show('test-msg', 'Job ' + jobId + ' status: ' + (job.status || 'running') + stageInfo + ' (' + Math.round((i + 1) * 1.5) + 's)...');
      }
      show('test-msg', 'Timed out polling job ' + jobId);
    } finally {
      btn.disabled = false;
    }
  };

  refreshHealth();
})();
</script>
</body>
</html>
"""


def _error_code_from_exception(exc: Exception) -> int:
    if isinstance(exc, AuthenticationError):
        return 401
    if isinstance(exc, CancelledError):
        return 499
    if isinstance(exc, MetaAITimeoutError):
        return 504
    if isinstance(exc, GenerationError):
        return 502
    if isinstance(exc, BrowserNotInstalledError):
        return 500
    return 500


def create_app(
    *,
    env: Optional[Mapping[str, str]] = None,
    cookie_store: Optional[CookieStore] = None,
    worker: Optional[BrowserWorker] = None,
    client_factory: Optional[Callable[[Dict[str, str], Optional[str]], Any]] = None,
) -> FastAPI:
    """Create and configure a MetaAI FastAPI application instance."""
    cfg_env = dict(env if env is not None else os.environ)
    store = cookie_store or CookieStore(env=cfg_env)

    headed = str(cfg_env.get("META_AI_HEADED", "false")).strip().lower() in ("1", "true", "yes")
    default_mode = normalize_mode(cfg_env.get("META_AI_DEFAULT_MODE", "instant"), default="instant")
    try:
        default_timeout = max(30, min(600, int(cfg_env.get("META_AI_TIMEOUT_SECONDS", "120"))))
    except ValueError:
        default_timeout = 120
    backend_pref = (cfg_env.get("META_AI_BROWSER_BACKEND") or "auto").strip().lower()
    try:
        memory_limit_mb = max(0, int(cfg_env.get("MEMORY_LIMIT_MB", "420") or "420"))
    except ValueError:
        memory_limit_mb = 420

    browser_worker = worker or BrowserWorker(
        store,
        headed=headed,
        default_mode=default_mode,
        default_timeout=default_timeout,
        backend_preference=backend_pref,
        memory_limit_mb=memory_limit_mb,
        client_factory=client_factory,
    )

    def _expected_api_key() -> str:
        # Read dynamically from env unless explicit env dict was provided
        src = cfg_env if env is not None else os.environ
        return (src.get("META_AI_API_KEY") or src.get("API_KEY") or "").strip()

    def verify_api_key(
        authorization: Optional[str] = Header(None),
        x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    ) -> bool:
        expected = _expected_api_key()
        if not expected:
            return True
        provided = ""
        if x_api_key and x_api_key.strip():
            provided = x_api_key.strip()
        elif authorization and authorization.strip():
            auth = authorization.strip()
            provided = auth[7:].strip() if auth.lower().startswith("bearer ") else auth
        if not provided:
            raise HTTPException(
                status_code=401,
                detail="Missing API key. Pass X-API-Key or Authorization: Bearer <key>.",
            )
        if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(status_code=401, detail="Invalid API key.")
        return True

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        browser_worker.start()
        try:
            yield
        finally:
            browser_worker.shutdown()

    app = FastAPI(
        title="MetaAI API",
        description="Heroku-ready async API server for Meta AI — chat, image generation, multi-conversation switching, and runtime cookie management.",
        version=__version__,
        docs_url="/docs",
        lifespan=lifespan,
    )

    app.state.cookie_store = store
    app.state.worker = browser_worker

    cors_raw = (cfg_env.get("CORS_ORIGINS") or "*").strip()
    cors_origins = ["*"] if cors_raw == "*" else [o.strip() for o in cors_raw.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=cors_origins != ["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "X-Login-Url",
            "X-Login-Logged-In",
            "X-Login-Saved",
            "X-Login-Page-Count",
            "X-Login-Viewport",
            "X-Login-Cookie-Count",
        ],
    )

    # ================================================================
    # Admin UI & Health
    # ================================================================

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def admin_dashboard():
        return HTMLResponse(content=ADMIN_HTML)

    @app.get("/health", response_model=HealthResponse)
    @app.get("/healthz", response_model=HealthResponse)
    async def health():
        return HealthResponse(**browser_worker.get_health())

    @app.get("/api/models")
    async def list_models(_=Depends(verify_api_key)):
        return {
            "ok": True,
            "models": ["instant", "thinking"],
            "examples": ["instant", "thinking"],
            "default": browser_worker.default_mode,
        }

    # ================================================================
    # Async Job Endpoints (Heroku H12-safe & WhatsApp Agent compatible)
    # ================================================================

    @app.post("/api/chat/start")
    async def start_chat_job(req: AsyncChatStartRequest, _=Depends(verify_api_key)):
        prompt = (req.prompt if req.prompt is not None else req.message) or ""
        prompt = prompt.strip()
        if not prompt:
            raise HTTPException(status_code=400, detail="prompt (or message) cannot be empty.")

        if browser_worker.is_login_active():
            raise HTTPException(
                status_code=409,
                detail="Live Browser Login session is open. Close Live Login at / before sending chat requests.",
            )

        if not store.is_configured():
            raise HTTPException(
                status_code=401,
                detail="Meta AI is not logged in yet. Open Live Browser Login at / (or POST /cookies).",
            )

        new_chat = bool(req.new_chat) if req.new_chat is not None else bool(req.new_conversation)
        chat_ref = req.chat_url or req.conversation_id

        job = browser_worker.submit_job(
            "chat",
            {
                "prompt": prompt,
                "new_chat": new_chat,
                "chat_url": chat_ref,
                "model": req.model,
                "thinking_mode": req.thinking_mode,
                "include_images": req.include_images,
                "image_format": req.image_format or "webp",
                "timeout": req.timeout,
            },
        )
        return {
            "ok": True,
            "job_id": job.job_id,
            "status": job.status,
        }

    @app.post("/api/image/start")
    async def start_image_job(req: ImageRequest, _=Depends(verify_api_key)):
        if browser_worker.is_login_active():
            raise HTTPException(
                status_code=409,
                detail="Live Browser Login session is open. Close Live Login at / first.",
            )
        if not store.is_configured():
            raise HTTPException(
                status_code=401,
                detail="Meta AI is not logged in yet. Open Live Browser Login at / (or POST /cookies).",
            )
        job = browser_worker.submit_job(
            "image",
            {
                "prompt": req.prompt.strip(),
                "new_chat": req.new_conversation,
                "chat_url": req.chat_url or req.conversation_id,
                "orientation": req.orientation or "VERTICAL",
                "num_images": req.num_images,
                "include_images": True,
                "timeout": req.timeout,
            },
        )
        return {
            "ok": True,
            "job_id": job.job_id,
            "status": job.status,
        }

    @app.get("/api/chat/jobs")
    async def list_chat_jobs(
        limit: int = Query(20, ge=1, le=100),
        _=Depends(verify_api_key),
    ):
        return {"ok": True, "jobs": browser_worker.list_jobs(limit=limit)}

    @app.get("/api/chat/jobs/{job_id}")
    async def get_chat_job(
        job_id: str,
        exclude_base64: bool = Query(False),
        _=Depends(verify_api_key),
    ):
        data = browser_worker.serialize_job(job_id, exclude_base64=exclude_base64)
        if data is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        return data

    @app.get("/api/chat/jobs/{job_id}/image/{index}")
    async def get_chat_job_image(
        job_id: str,
        index: int,
        _=Depends(verify_api_key),
    ):
        img = browser_worker.get_job_image(job_id, index)
        if img is None:
            raise HTTPException(status_code=404, detail="Image not found for this job.")
        if img.get("evicted"):
            raise HTTPException(status_code=410, detail="Cached image was evicted to preserve memory.")
        return Response(
            content=img["bytes"],
            media_type=img["mime_type"],
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/api/chat/cancel")
    async def cancel_chat_jobs(
        req: Optional[CancelRequest] = None,
        _=Depends(verify_api_key),
    ):
        job_id = req.job_id if req else None
        result = browser_worker.cancel_active(job_id=job_id)
        return {"ok": True, **result}

    # ================================================================
    # On-Demand Interactive Live Browser Login (No VNC / No Cookie-Editor)
    # ================================================================

    @app.post("/api/login/start")
    async def login_start(req: Optional[LoginStartRequest] = None, _=Depends(verify_api_key)):
        force = bool(req.force) if req else False
        try:
            return await asyncio.to_thread(browser_worker.start_login_session, force=force, timeout=45.0)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=_error_code_from_exception(exc), detail=str(exc))

    @app.get("/api/login/state")
    async def login_state(_=Depends(verify_api_key)):
        return browser_worker.get_login_state()

    @app.get("/api/login/frame")
    async def login_frame(
        q: int = Query(68, ge=35, le=90),
        _=Depends(verify_api_key),
    ):
        try:
            frame = await asyncio.to_thread(browser_worker.capture_login_frame, quality=q, timeout=15.0)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        vp = frame.get("viewport") or {"width": 1024, "height": 680}
        return Response(
            content=frame["jpeg"],
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Login-Url": str(frame.get("url") or "")[:500],
                "X-Login-Logged-In": "1" if frame.get("logged_in") else "0",
                "X-Login-Saved": "1" if frame.get("saved") else "0",
                "X-Login-Page-Count": str(frame.get("page_count") or 1),
                "X-Login-Viewport": f"{vp.get('width', 1024)}x{vp.get('height', 680)}",
                "X-Login-Cookie-Count": str(frame.get("cookie_count") or 0),
            },
        )

    @app.post("/api/login/action")
    async def login_action(req: LoginActionRequest, _=Depends(verify_api_key)):
        try:
            return await asyncio.to_thread(
                browser_worker.perform_login_action,
                req.model_dump(exclude_none=True),
                30.0,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.post("/api/login/stop")
    async def login_stop(_=Depends(verify_api_key)):
        try:
            return await asyncio.to_thread(browser_worker.stop_login_session, 20.0)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    # ================================================================
    # Live Browser Diagnostics (Protected by API Key)
    # ================================================================

    @app.get("/api/debug/page")
    async def debug_page(
        refresh: bool = Query(True),
        _=Depends(verify_api_key),
    ):
        return await asyncio.to_thread(browser_worker.get_debug_page, refresh_if_idle=refresh)

    @app.get("/api/debug/screenshot")
    async def debug_screenshot(
        refresh: bool = Query(False),
        _=Depends(verify_api_key),
    ):
        png = await asyncio.to_thread(browser_worker.get_debug_screenshot, refresh_if_idle=refresh)
        if not png:
            raise HTTPException(status_code=404, detail="No browser screenshot available yet.")
        return Response(
            content=png,
            media_type="image/png",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    # ================================================================
    # Runtime Cookie Management (No Redeploy Needed)
    # ================================================================

    @app.get("/cookies/status")
    async def get_cookies_status(_=Depends(verify_api_key)):
        return {"ok": True, **store.get_public_status()}

    @app.post("/cookies")
    async def update_cookies(
        payload: Union[List[Dict[str, Any]], CookieUpdateRequest] = Body(...),
        _=Depends(verify_api_key),
    ):
        try:
            if isinstance(payload, list):
                status_obj = store.update(cookies=payload, replace=True)
            else:
                status_obj = store.update(
                    cookies=payload.cookies,
                    datr=payload.datr,
                    ecto_1_sess=payload.ecto_1_sess,
                    abra_sess=payload.abra_sess,
                    access_token=payload.access_token,
                    cookie_string=payload.cookie_string,
                    extra_cookies=payload.extra_cookies,
                    replace=payload.replace,
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Failed saving cookies: {exc}")

        try:
            await asyncio.to_thread(browser_worker.reset_browser, 15.0)
        except Exception as exc:
            logger.warning("[api] Browser reset after cookie update reported: %s", exc)

        return {
            "ok": True,
            "message": "Cookies saved and browser session reset. Next request will use the updated cookies.",
            **status_obj,
        }

    @app.delete("/cookies")
    async def clear_cookies(_=Depends(verify_api_key)):
        status_obj = store.clear_saved()
        try:
            await asyncio.to_thread(browser_worker.reset_browser, 15.0)
        except Exception:
            pass
        return {
            "ok": True,
            "message": "Saved runtime cookies cleared (reverted to environment variables if present).",
            **status_obj,
        }

    # ================================================================
    # Legacy Synchronous Endpoints (Serialized & Non-Blocking Event Loop)
    # ================================================================

    @app.post("/chat")
    async def chat(req: ChatRequest, _=Depends(verify_api_key)):
        start = time.time()
        if browser_worker.is_login_active():
            raise HTTPException(status_code=409, detail="Live Browser Login session is open. Close it at / first.")
        if not store.is_configured():
            raise HTTPException(
                status_code=401,
                detail="Meta AI is not logged in yet. Open Live Browser Login at / (or POST /cookies).",
            )
        timeout_sec = req.timeout or browser_worker.default_timeout
        job = browser_worker.submit_job(
            "chat",
            {
                "prompt": req.message.strip(),
                "new_chat": req.new_conversation,
                "chat_url": req.chat_url or req.conversation_id,
                "model": req.model,
                "thinking_mode": req.thinking_mode,
                "include_images": False,
                "timeout": timeout_sec,
            },
        )
        try:
            await asyncio.to_thread(browser_worker.wait_for_job, job, float(timeout_sec + 15))
        except Exception as exc:
            raise HTTPException(status_code=_error_code_from_exception(exc), detail=str(exc))

        if job.status != "done" or job.result is None:
            raise HTTPException(status_code=job.error_code or 500, detail=job.error or "Chat request failed.")

        return {
            "success": True,
            "message": job.result.get("text", ""),
            "conversation_id": job.result.get("conversation_id"),
            "url": job.result.get("url"),
            "model": job.result.get("model"),
            "image_urls": job.result.get("image_urls", []),
            "elapsed_seconds": round(time.time() - start, 1),
        }

    @app.post("/image")
    @app.post("/generate-image")
    async def generate_image(req: ImageRequest, _=Depends(verify_api_key)):
        start = time.time()
        if browser_worker.is_login_active():
            raise HTTPException(status_code=409, detail="Live Browser Login session is open. Close it at / first.")
        if not store.is_configured():
            raise HTTPException(
                status_code=401,
                detail="Meta AI is not logged in yet. Open Live Browser Login at / (or POST /cookies).",
            )
        timeout_sec = req.timeout or browser_worker.default_timeout
        job = browser_worker.submit_job(
            "image",
            {
                "prompt": req.prompt.strip(),
                "new_chat": req.new_conversation,
                "chat_url": req.chat_url or req.conversation_id,
                "orientation": req.orientation or "VERTICAL",
                "num_images": req.num_images,
                "include_images": False,
                "timeout": timeout_sec,
            },
        )
        try:
            await asyncio.to_thread(browser_worker.wait_for_job, job, float(timeout_sec + 15))
        except Exception as exc:
            raise HTTPException(status_code=_error_code_from_exception(exc), detail=str(exc))

        if job.status != "done" or job.result is None:
            raise HTTPException(status_code=job.error_code or 502, detail=job.error or "Image generation failed.")

        return {
            "success": True,
            "image_urls": job.result.get("image_urls", []),
            "conversation_id": job.result.get("conversation_id"),
            "url": job.result.get("url"),
            "prompt": req.prompt,
            "elapsed_seconds": round(time.time() - start, 1),
        }

    @app.post("/video")
    @app.post("/generate-video")
    async def generate_video(req: VideoRequest, _=Depends(verify_api_key)):
        raise HTTPException(
            status_code=501,
            detail="Video generation is not available on Meta AI. Meta AI responds: 'I can't generate videos right now.'",
        )

    @app.post("/video/async")
    async def generate_video_async(req: VideoRequest, _=Depends(verify_api_key)):
        raise HTTPException(status_code=501, detail="Video generation is not available on Meta AI.")

    @app.get("/video/jobs/{job_id}")
    async def video_job_status(job_id: str):
        raise HTTPException(status_code=404, detail="No video jobs — video generation is not available.")

    @app.post("/video/extend")
    async def video_extend(req: VideoExtendRequest, _=Depends(verify_api_key)):
        raise HTTPException(status_code=501, detail="Video extend is not available on Meta AI.")

    @app.post("/upload")
    async def upload_image(_=Depends(verify_api_key)):
        raise HTTPException(
            status_code=501,
            detail="Image upload is not yet supported via the browser method.",
        )

    @app.get("/conversations")
    async def list_conversations(_=Depends(verify_api_key)):
        try:
            convs = await asyncio.to_thread(browser_worker.list_conversations, 30.0)
            return {"success": True, "conversations": convs}
        except Exception as exc:
            raise HTTPException(status_code=_error_code_from_exception(exc), detail=str(exc))

    @app.post("/media")
    async def fetch_media(req: FetchMediaRequest, _=Depends(verify_api_key)):
        try:
            res = await asyncio.to_thread(browser_worker.fetch_card_media, req.card_id, req.card_type, 30.0)
            return {
                "success": True,
                "urls": res["urls"],
                "card_id": req.card_id,
                "card_type": req.card_type,
            }
        except Exception as exc:
            raise HTTPException(status_code=_error_code_from_exception(exc), detail=str(exc))

    @app.post("/reset")
    async def reset_client(_=Depends(verify_api_key)):
        try:
            await asyncio.to_thread(browser_worker.reset_browser, 20.0)
            return {"ok": True, "status": "reset", "message": "Browser session closed and will restart on next request."}
        except Exception as exc:
            raise HTTPException(status_code=_error_code_from_exception(exc), detail=str(exc))

    return app


app = create_app()


def main():
    import uvicorn

    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    has_key = bool((os.getenv("META_AI_API_KEY") or os.getenv("API_KEY") or "").strip())
    has_cookies = app.state.cookie_store.is_configured()

    print(f"Starting MetaAI API server v{__version__} on http://{host}:{port}")
    print(f"  Dashboard: http://localhost:{port}/")
    print(f"  Docs:      http://localhost:{port}/docs")
    print(f"  API key:   {'enabled' if has_key else 'disabled (WARNING: open access)'}")
    print(f"  Cookies:   {'configured' if has_cookies else 'not set yet (POST /cookies or open / to configure)'}")
    print(f"  Storage:   {app.state.cookie_store.backend_name}")
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
