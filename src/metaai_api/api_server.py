"""FastAPI server for Meta AI — Heroku-ready async job + REST API + Cookie Admin UI.

Endpoints:
    GET    /                              — Built-in status & cookie management dashboard
    GET    /health                        — Unauthenticated health check (Heroku & WhatsApp Agent compatible)
    GET    /healthz                       — Legacy health check
    GET    /api/models                    — Available Meta AI modes ("instant", "thinking")
    POST   /api/chat/start                — Start async chat job (supports inline base64 attachments / attachment_ids)
    POST   /api/chat/start-media          — Start async chat job with multipart media upload (image, video, audio, doc)
    POST   /api/image/start               — Start async image generation job
    GET    /api/chat/jobs                 — List recent jobs
    GET    /api/chat/jobs/{job_id}        — Poll job status (?exclude_base64=true)
    GET    /api/chat/jobs/{job_id}/image/{index} — Fetch cached generated image bytes
    POST   /api/chat/cancel               — Cancel running / queued jobs
    POST   /upload                        — Upload & stage media file (image, video, audio, doc) for chat jobs
    GET    /cookies/status                — Masked cookie & persistence status
    POST   /cookies                       — Update cookies at runtime (persisted to Postgres/file)
    DELETE /cookies                       — Clear runtime-saved cookies (reverts to env)

Legacy / direct endpoints (all serialized on single browser worker, non-blocking):
    POST   /chat                          — Send a chat message (supports conversation_id, thinking_mode & attachments)
    POST   /image                         — Generate image from text
    POST   /generate-image                — Alias for /image
    GET    /conversations                 — List conversations
    POST   /media                         — Fetch media URLs by card ID
    POST   /reset                         — Reset browser session
    POST   /video, /video/async, /video/extend — 501 (not available on Meta AI)
    GET    /video/jobs/{job_id}           — 404
    GET    /docs                          — Swagger UI
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import os
import time
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, List, Mapping, Optional, Union

from fastapi import Body, Depends, FastAPI, File, Form, Header, HTTPException, Query, Response, UploadFile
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
from .media_utils import MAX_ATTACHMENTS_PER_REQUEST, MAX_UPLOAD_BYTES
from .storage import CookieStore
from .utils import logger, normalize_mode
from .worker import BrowserWorker


# ================================================================
# Pydantic Request / Response Models
# ================================================================

class AttachmentInput(BaseModel):
    filename: str = Field("attachment", max_length=240)
    mime_type: Optional[str] = Field(None, max_length=160)
    data_base64: str = Field(..., min_length=1)


class ChatRequest(BaseModel):
    message: str = Field("")
    stream: bool = False
    new_conversation: bool = False
    conversation_id: Optional[str] = None
    chat_url: Optional[str] = None
    thinking_mode: Optional[bool] = None
    model: Optional[str] = None
    timeout: Optional[int] = Field(None, ge=30, le=600)
    media_ids: Optional[list] = None
    attachment_ids: Optional[List[str]] = None
    attachments: Optional[List[AttachmentInput]] = None
    attachment_metadata: Optional[dict] = None


class AsyncChatStartRequest(BaseModel):
    prompt: Optional[str] = Field(None)
    message: Optional[str] = Field(None)
    new_chat: Optional[bool] = None
    new_conversation: Optional[bool] = None
    chat_url: Optional[str] = None
    conversation_id: Optional[str] = None
    model: Optional[str] = None
    thinking_mode: Optional[bool] = None
    include_images: bool = True
    image_format: Optional[str] = "webp"
    timeout: Optional[int] = Field(None, ge=30, le=600)
    attachment_ids: Optional[List[str]] = None
    attachments: Optional[List[AttachmentInput]] = None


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


class VPNCountryRequest(BaseModel):
    country: str = Field(..., min_length=2, max_length=80, description="Any Urban VPN country name or ISO-2 code (e.g. 'India', 'Singapore', 'United Kingdom', 'USA').")
    connect_now: bool = True


class VPNTokenRequest(BaseModel):
    auth_token: Union[Dict[str, Any], str] = Field(..., description="Urban VPN anonymous auth token JSON or string.")
    connect_now: bool = True


class HealthResponse(BaseModel):
    ok: bool = True
    status: str
    version: str
    browser_ready: bool
    cdp_ready: bool
    browser_attached: bool
    worker_busy: bool
    queued_jobs: int
    session_backend: str
    cookies_configured: bool
    cookies_source: str
    default_mode: str
    media_upload_supported: bool = True
    ffmpeg_available: bool = False
    active_job_id: Optional[str] = None
    browser_backend: Optional[str] = None
    last_error: Optional[str] = None
    vpn_enabled: bool = False
    vpn_connected: bool = False
    vpn_country: str = ""
    vpn_country_code: str = ""
    vpn_sticky_country: str = ""
    vpn_sticky_country_code: str = ""
    vpn_last_step: str = ""
    vpn_last_error: str = ""
    vpn_steps: List[str] = Field(default_factory=list)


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
  body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); padding: 24px 16px; }
  .wrap { max-width: 780px; margin: 0 auto; display: grid; gap: 16px; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 18px; }
  h1 { margin: 0 0 6px; font-size: 20px; }
  h2 { margin: 0 0 12px; font-size: 15px; color: var(--text); }
  p.sub { margin: 0; color: var(--muted); font-size: 13px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 10px; margin-top: 12px; }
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
    border: 0; border-radius: 8px; padding: 9px 14px; font: inherit; font-size: 13px;
    font-weight: 600; cursor: pointer; background: var(--accent); color: #041d17;
  }
  button.sec { background: #202c33; color: var(--text); border: 1px solid var(--line); }
  button.danger { background: rgba(241,92,109,.15); color: var(--danger); border: 1px solid rgba(241,92,109,.35); }
  button:disabled { opacity: .55; cursor: not-allowed; }
  .msg { margin-top: 10px; padding: 10px; border-radius: 8px; font-size: 13px; background: #0d171d; border: 1px solid var(--line); white-space: pre-wrap; word-break: break-word; }
  .hidden { display: none; }
  a { color: var(--accent); text-decoration: none; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>Meta AI API Server</h1>
    <p class="sub">Heroku-ready async worker &bull; Multi-conversation switching &bull; WhatsApp AI Agent compatible &bull; <a href="/docs" target="_blank">Swagger Docs</a></p>
    <div class="grid" id="health-grid">
      <div class="stat"><div class="k">Status</div><div class="v" id="st-ok">Loading...</div></div>
      <div class="stat"><div class="k">Cookies</div><div class="v" id="st-cookies">-</div></div>
      <div class="stat"><div class="k">Browser</div><div class="v" id="st-browser">-</div></div>
      <div class="stat"><div class="k">Worker</div><div class="v" id="st-worker">-</div></div>
      <div class="stat"><div class="k">Storage</div><div class="v" id="st-storage">-</div></div>
      <div class="stat"><div class="k">Media Upload</div><div class="v" id="st-media">-</div></div>
      <div class="stat"><div class="k">Urban VPN</div><div class="v" id="st-vpn">-</div></div>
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
    <h2>API Authentication</h2>
    <label for="api-key">API Key (<code>X-API-Key</code> / <code>META_AI_API_KEY</code> — leave blank if auth disabled)</label>
    <input type="password" id="api-key" placeholder="Enter your API key">
  </div>

  <div class="card">
    <h2>Urban VPN Country (Headless Auto-Connect — Persisted in Postgres)</h2>
    <p class="sub">Choose <strong>India</strong> or <strong>any country</strong> supported by Urban VPN. Your chosen country is saved in PostgreSQL and auto-reconnects after every Heroku dyno restart until you change it.</p>
    <label for="vpn-select">Quick Pick Country</label>
    <select id="vpn-select">
      <option value="India">India (IN)</option>
      <option value="Singapore">Singapore (SG)</option>
      <option value="United Kingdom">United Kingdom (GB)</option>
      <option value="United States">United States (US)</option>
      <option value="Canada">Canada (CA)</option>
      <option value="Germany">Germany (DE)</option>
      <option value="Australia">Australia (AU)</option>
      <option value="Japan">Japan (JP)</option>
      <option value="United Arab Emirates">United Arab Emirates (AE)</option>
      <option value="Netherlands">Netherlands (NL)</option>
      <option value="France">France (FR)</option>
      <option value="Brazil">Brazil (BR)</option>
      <option value="">-- Or type any country below --</option>
    </select>
    <label for="vpn-custom">Custom Country Name or ISO-2 Code (optional — overrides dropdown)</label>
    <input type="text" id="vpn-custom" placeholder="e.g. India, Singapore, DE, JP, South Korea, Indonesia">
    <div class="row">
      <button type="button" id="vpn-save-btn">Save &amp; Connect VPN</button>
      <button type="button" class="sec" id="vpn-reconnect-btn">Reconnect Now</button>
      <button type="button" class="sec" id="vpn-seed-btn">Register Token from My Browser (Fix 429)</button>
      <button type="button" class="sec" id="vpn-status-btn">Check Live VPN IP</button>
      <button type="button" class="danger" id="vpn-disable-btn">Disable VPN</button>
    </div>
    <div id="vpn-msg" class="msg hidden"></div>
  </div>

  <div class="card">
    <h2>Update Meta AI Cookies (Runtime — No Redeploy)</h2>
    <p class="sub">Paste your <strong>Cookie-Editor JSON array</strong> <code>[{"domain":".meta.ai","name":"datr",...}]</code> directly below (or load a <code>.json</code> file, or paste a <code>Cookie:</code> header).</p>
    <label for="cookie-str">Cookie-Editor JSON Array / Cookie String</label>
    <textarea id="cookie-str" style="min-height:130px;font-family:ui-monospace,Consolas,monospace;font-size:12px;" placeholder='[{"domain": ".meta.ai", "name": "datr", "value": "..."}, {"domain": ".meta.ai", "name": "ecto_1_sess", "value": "..."}]'></textarea>
    <div class="row" style="margin-top:8px;">
      <input type="file" id="cookie-file" accept=".json,application/json,.txt" class="hidden">
      <button type="button" class="sec" id="load-cookie-file-btn">Load .json File</button>
    </div>
    <details style="margin-top:12px;">
      <summary style="cursor:pointer;color:var(--muted);font-size:12.5px;">Or enter individual fields manually (datr / ecto_1_sess / abra_sess)</summary>
      <label for="c-datr">datr</label>
      <input type="password" id="c-datr" placeholder="datr value">
      <label for="c-ecto">ecto_1_sess</label>
      <input type="password" id="c-ecto" placeholder="ecto_1_sess value">
      <label for="c-abra">abra_sess (optional)</label>
      <input type="password" id="c-abra" placeholder="abra_sess value">
    </details>
    <div class="row">
      <button type="button" id="save-cookies-btn">Save Cookies &amp; Reload Browser</button>
      <button type="button" class="sec" id="cookie-status-btn">Check Cookie Status</button>
      <button type="button" class="danger" id="clear-cookies-btn">Clear Saved Cookies</button>
    </div>
    <div id="cookie-msg" class="msg hidden"></div>
  </div>

  <div class="card">
    <h2>Quick Async Chat &amp; Media Upload Test (<code>POST /api/chat/start</code> &amp; <code>/start-media</code>)</h2>
    <label for="test-prompt">Prompt (optional if attaching media)</label>
    <input type="text" id="test-prompt" value="Say hello in one short sentence.">
    <label for="test-files">Attach Media (Optional — Image, Video, Audio, or Document; max 25 MB each)</label>
    <input type="file" id="test-files" multiple accept="image/*,video/*,audio/*,.pdf,.docx,.doc,.xlsx,.xls,.txt,.md,.csv,.json">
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
      $('st-cookies').textContent = d.cookies_configured ? ('Configured (' + d.cookies_source + ')') : 'Missing';
      $('st-cookies').className = 'v ' + (d.cookies_configured ? 'ok' : 'warn');
      $('st-browser').textContent = d.browser_ready ? ('Ready (' + (d.browser_backend || 'playwright') + ')') : 'Idle (lazy)';
      $('st-worker').textContent = d.worker_busy ? ('Busy (queue: ' + d.queued_jobs + ')') : 'Idle';
      $('st-storage').textContent = d.session_backend || 'file';
      $('st-media').textContent = d.ffmpeg_available ? 'Image / Video / Audio' : 'Image / MP4 (no ffmpeg)';
      $('st-media').className = 'v ' + (d.ffmpeg_available ? 'ok' : 'warn');
      if (!d.vpn_enabled) {
        $('st-vpn').textContent = 'Disabled';
        $('st-vpn').className = 'v';
      } else if (d.vpn_connected) {
        $('st-vpn').textContent = 'Connected (' + (d.vpn_country || d.vpn_sticky_country || 'VPN') + ')';
        $('st-vpn').className = 'v ok';
      } else if (d.vpn_last_error && String(d.vpn_last_error).includes('429')) {
        $('st-vpn').textContent = 'Needs 1-Click Token (429)';
        $('st-vpn').className = 'v err';
        show('vpn-msg', 'Heroku IP hit Urban VPN anonymous registration rate limit (HTTP 429). Click "Register Token from My Browser (Fix 429)" once — your browser registers a fresh token, saves it to Postgres permanently, and connects automatically!');
      } else {
        $('st-vpn').textContent = 'Connecting (' + (d.vpn_sticky_country || 'VPN') + ')...';
        $('st-vpn').className = 'v warn';
        if ((window.__vpnAutoPollCount || 0) < 15) {
          window.__vpnAutoPollCount = (window.__vpnAutoPollCount || 0) + 1;
          setTimeout(refreshHealth, 4000);
        }
      }
    } catch (e) {
      $('st-ok').textContent = 'Offline';
      $('st-ok').className = 'v err';
    }
  }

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

  async function registerTokenFromBrowserAndConnect() {
    show('vpn-msg', 'Registering fresh Urban VPN token from your browser IP (bypasses Heroku 429) & saving to Postgres...');
    const regResp = await fetch('https://api-pro.urban-vpn.com/rest/v1/registrations/clientApps/URBAN_VPN_BROWSER_EXTENSION/users/anonymous', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ clientApp: { name: 'URBAN_VPN_BROWSER_EXTENSION', browser: 'CHROME' } }),
    });
    if (!regResp.ok) {
      show('vpn-msg', 'Browser token registration failed (HTTP ' + regResp.status + '). Try again in a minute or set VPN_AUTH_TOKEN.');
      return null;
    }
    const authToken = await regResp.json();
    show('vpn-msg', 'Fresh token registered! Saving to Heroku Postgres & connecting Urban VPN (~10-15s)...');
    const saveResp = await fetch('/api/vpn/token', {
      method: 'POST',
      headers: headers(true),
      body: JSON.stringify({ auth_token: authToken, connect_now: true }),
    });
    const saveData = await saveResp.json().catch(() => ({}));
    show('vpn-msg', 'HTTP ' + saveResp.status + '\\n' + JSON.stringify(saveData, null, 2));
    refreshHealth();
    return saveData;
  }

  $('vpn-save-btn').onclick = async () => {
    const btn = $('vpn-save-btn');
    const country = ($('vpn-custom').value.trim() || $('vpn-select').value.trim());
    if (!country) {
      show('vpn-msg', 'Please select or enter a country name or ISO-2 code.');
      return;
    }
    btn.disabled = true;
    show('vpn-msg', 'Saving & connecting Urban VPN to ' + country + ' (takes ~10-20s)...');
    try {
      const r = await fetch('/api/vpn/country', {
        method: 'POST',
        headers: headers(true),
        body: JSON.stringify({ country, connect_now: true }),
      });
      const d = await r.json().catch(() => ({}));
      const errMsg = String((d && d.connect && d.connect.error) || d.error || '');
      if (r.ok && errMsg.includes('429')) {
        await registerTokenFromBrowserAndConnect();
        return;
      }
      show('vpn-msg', 'HTTP ' + r.status + '\\n' + JSON.stringify(d, null, 2));
      refreshHealth();
    } finally {
      btn.disabled = false;
    }
  };

  $('vpn-reconnect-btn').onclick = async () => {
    const btn = $('vpn-reconnect-btn');
    btn.disabled = true;
    show('vpn-msg', 'Reconnecting Urban VPN...');
    try {
      const r = await fetch('/api/vpn/reconnect', { method: 'POST', headers: headers(false) });
      const d = await r.json().catch(() => ({}));
      const errMsg = String((d && d.error) || '');
      if (r.ok && errMsg.includes('429')) {
        await registerTokenFromBrowserAndConnect();
        return;
      }
      show('vpn-msg', 'HTTP ' + r.status + '\\n' + JSON.stringify(d, null, 2));
      refreshHealth();
    } finally {
      btn.disabled = false;
    }
  };

  $('vpn-seed-btn').onclick = async () => {
    const btn = $('vpn-seed-btn');
    btn.disabled = true;
    try {
      await registerTokenFromBrowserAndConnect();
    } catch (err) {
      show('vpn-msg', 'Error registering token from browser: ' + err.message);
    } finally {
      btn.disabled = false;
    }
  };

  $('vpn-status-btn').onclick = async () => {
    show('vpn-msg', 'Checking live Urban VPN status & exit IP...');
    const r = await fetch('/api/vpn/status?refresh=true', { headers: headers(false) });
    const d = await r.json().catch(() => ({}));
    show('vpn-msg', 'HTTP ' + r.status + '\\n' + JSON.stringify(d, null, 2));
    refreshHealth();
  };

  $('vpn-disable-btn').onclick = async () => {
    const r = await fetch('/api/vpn/clear?disable=true', { method: 'POST', headers: headers(false) });
    const d = await r.json().catch(() => ({}));
    show('vpn-msg', 'HTTP ' + r.status + '\\n' + JSON.stringify(d, null, 2));
    refreshHealth();
  };

  $('run-test-btn').onclick = async () => {
    const btn = $('run-test-btn');
    btn.disabled = true;
    const imgBox = $('test-images');
    imgBox.innerHTML = '';
    imgBox.classList.add('hidden');
    const filesEl = $('test-files');
    const selectedFiles = filesEl && filesEl.files ? Array.from(filesEl.files) : [];
    show('test-msg', selectedFiles.length ? ('Uploading ' + selectedFiles.length + ' media file(s) & starting job...') : 'Submitting async job...');
    try {
      let startRes;
      if (selectedFiles.length) {
        const fd = new FormData();
        fd.append('prompt', $('test-prompt').value.trim());
        fd.append('new_chat', 'true');
        fd.append('model', $('test-mode').value);
        fd.append('include_images', 'true');
        fd.append('image_format', 'jpeg');
        for (const f of selectedFiles) fd.append('files', f, f.name);
        startRes = await fetch('/api/chat/start-media', {
          method: 'POST',
          headers: headers(false),
          body: fd,
        });
      } else {
        startRes = await fetch('/api/chat/start', {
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
      }
      const startData = await startRes.json().catch(() => ({}));
      if (!startRes.ok || !startData.job_id) {
        show('test-msg', 'Failed (HTTP ' + startRes.status + '): ' + JSON.stringify(startData, null, 2));
        return;
      }
      if (filesEl) filesEl.value = '';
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


def _decode_inline_attachments(items: Optional[List[AttachmentInput]]) -> List[Dict[str, Any]]:
    if not items:
        return []
    if len(items) > MAX_ATTACHMENTS_PER_REQUEST:
        raise HTTPException(
            status_code=400,
            detail=f"Too many attachments (max {MAX_ATTACHMENTS_PER_REQUEST} per request).",
        )
    out: List[Dict[str, Any]] = []
    for item in items:
        raw_b64 = (item.data_base64 or "").strip()
        if "," in raw_b64[:80] and raw_b64.lower().startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1].strip()
        try:
            raw_bytes = base64.b64decode(raw_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid base64 in attachment '{item.filename}': {exc}")
        if not raw_bytes:
            raise HTTPException(status_code=400, detail=f"Attachment '{item.filename}' is empty.")
        if len(raw_bytes) > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Attachment '{item.filename}' exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit.",
            )
        out.append({
            "filename": item.filename or "attachment",
            "mime_type": item.mime_type or "",
            "data_bytes": raw_bytes,
        })
    return out


async def _read_upload_file_bounded(upload: UploadFile) -> Dict[str, Any]:
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(512 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"File '{upload.filename or 'upload'}' exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit.",
            )
        chunks.append(chunk)
    raw_bytes = b"".join(chunks)
    if not raw_bytes:
        raise HTTPException(status_code=400, detail=f"File '{upload.filename or 'upload'}' is empty.")
    return {
        "filename": upload.filename or "attachment",
        "mime_type": upload.content_type or "",
        "data_bytes": raw_bytes,
    }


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

    browser_worker = worker or BrowserWorker(
        store,
        headed=headed,
        default_mode=default_mode,
        default_timeout=default_timeout,
        backend_preference=backend_pref,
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
        boot_vpn = str(cfg_env.get("VPN_CONNECT_ON_BOOT", "1")).strip().lower() not in ("0", "false", "no", "off")
        if boot_vpn and browser_worker.vpn_store.is_enabled():
            browser_worker.schedule_boot_vpn_connect()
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
            "supports_media_upload": True,
            "supported_media": ["image", "video", "audio", "document"],
        }

    # ================================================================
    # Async Job Endpoints (Heroku H12-safe & WhatsApp Agent compatible)
    # ================================================================

    @app.post("/api/chat/start")
    async def start_chat_job(req: AsyncChatStartRequest, _=Depends(verify_api_key)):
        prompt = (req.prompt if req.prompt is not None else req.message) or ""
        prompt = prompt.strip()
        inline_atts = _decode_inline_attachments(req.attachments)
        att_ids = [str(a).strip() for a in (req.attachment_ids or []) if str(a).strip()]
        if len(inline_atts) + len(att_ids) > MAX_ATTACHMENTS_PER_REQUEST:
            raise HTTPException(
                status_code=400,
                detail=f"Too many attachments (max {MAX_ATTACHMENTS_PER_REQUEST} per request).",
            )
        if not prompt and not inline_atts and not att_ids:
            raise HTTPException(status_code=400, detail="prompt (or message) or at least one media attachment is required.")

        if not store.is_configured():
            raise HTTPException(
                status_code=401,
                detail="Meta AI cookies are not configured. Set META_AI_DATR & META_AI_ECTO_1_SESS or POST /cookies.",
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
                "attachments": inline_atts,
                "attachment_ids": att_ids,
            },
        )
        return {
            "ok": True,
            "job_id": job.job_id,
            "status": job.status,
            "attachment_count": len(inline_atts) + len(att_ids),
        }

    @app.post("/api/chat/start-media")
    async def start_chat_media_job(
        files: List[UploadFile] = File(...),
        prompt: str = Form(""),
        new_chat: bool = Form(False),
        chat_url: Optional[str] = Form(None),
        conversation_id: Optional[str] = Form(None),
        model: Optional[str] = Form(None),
        thinking_mode: Optional[str] = Form(None),
        include_images: bool = Form(True),
        image_format: Optional[str] = Form("webp"),
        timeout: Optional[str] = Form(None),
        _=Depends(verify_api_key),
    ):
        if not files:
            raise HTTPException(status_code=400, detail="At least one media file is required.")
        if len(files) > MAX_ATTACHMENTS_PER_REQUEST:
            raise HTTPException(
                status_code=400,
                detail=f"Too many files (max {MAX_ATTACHMENTS_PER_REQUEST} per request).",
            )
        if not store.is_configured():
            raise HTTPException(
                status_code=401,
                detail="Meta AI cookies are not configured. Set META_AI_DATR & META_AI_ECTO_1_SESS or POST /cookies.",
            )
        uploaded: List[Dict[str, Any]] = []
        for f in files:
            uploaded.append(await _read_upload_file_bounded(f))

        parsed_thinking: Optional[bool] = None
        if isinstance(thinking_mode, str) and thinking_mode.strip():
            tm_low = thinking_mode.strip().lower()
            if tm_low in ("1", "true", "yes"):
                parsed_thinking = True
            elif tm_low in ("0", "false", "no"):
                parsed_thinking = False

        safe_timeout: Optional[int] = None
        if isinstance(timeout, str) and timeout.strip():
            try:
                safe_timeout = max(30, min(600, int(timeout.strip())))
            except ValueError:
                raise HTTPException(status_code=400, detail="timeout must be an integer between 30 and 600.")

        job = browser_worker.submit_job(
            "chat",
            {
                "prompt": (prompt or "").strip(),
                "new_chat": bool(new_chat),
                "chat_url": (chat_url or conversation_id or "").strip() or None,
                "model": (model or "").strip() or None,
                "thinking_mode": parsed_thinking,
                "include_images": bool(include_images),
                "image_format": (image_format or "webp").strip() or "webp",
                "timeout": safe_timeout,
                "attachments": uploaded,
            },
        )
        return {
            "ok": True,
            "job_id": job.job_id,
            "status": job.status,
            "attachment_count": len(uploaded),
        }

    @app.post("/api/image/start")
    async def start_image_job(req: ImageRequest, _=Depends(verify_api_key)):
        if not store.is_configured():
            raise HTTPException(
                status_code=401,
                detail="Meta AI cookies are not configured. Set META_AI_DATR & META_AI_ECTO_1_SESS or POST /cookies.",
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
            boot_vpn = str(cfg_env.get("VPN_CONNECT_ON_BOOT", "1")).strip().lower() not in ("0", "false", "no", "off")
            if boot_vpn and browser_worker.vpn_store.is_enabled():
                browser_worker.schedule_boot_vpn_connect()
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
    # Urban VPN Management (Any Country, Persistent Across Restarts)
    # ================================================================

    @app.get("/api/vpn/status")
    async def vpn_status(
        refresh: bool = Query(False),
        _=Depends(verify_api_key),
    ):
        return await asyncio.to_thread(browser_worker.get_vpn_status, refresh=refresh)

    @app.post("/api/vpn/country")
    async def vpn_set_country(req: VPNCountryRequest, _=Depends(verify_api_key)):
        try:
            return await asyncio.to_thread(
                browser_worker.set_vpn_country,
                req.country,
                connect_now=req.connect_now,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.post("/api/vpn/reconnect")
    async def vpn_reconnect(_=Depends(verify_api_key)):
        try:
            return await asyncio.to_thread(browser_worker.reconnect_vpn)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.post("/api/vpn/token")
    async def vpn_set_token(req: VPNTokenRequest, _=Depends(verify_api_key)):
        try:
            return await asyncio.to_thread(
                browser_worker.set_vpn_auth_token,
                req.auth_token,
                connect_now=req.connect_now,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.post("/api/vpn/clear")
    async def vpn_clear(
        disable: bool = Query(True),
        _=Depends(verify_api_key),
    ):
        try:
            return await asyncio.to_thread(browser_worker.clear_vpn, disable=disable)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    # ================================================================
    # Legacy Synchronous Endpoints (Serialized & Non-Blocking Event Loop)
    # ================================================================

    @app.post("/chat")
    async def chat(req: ChatRequest, _=Depends(verify_api_key)):
        start = time.time()
        inline_atts = _decode_inline_attachments(req.attachments)
        att_ids = [str(a).strip() for a in (req.attachment_ids or req.media_ids or []) if str(a).strip()]
        if not req.message.strip() and not inline_atts and not att_ids:
            raise HTTPException(status_code=400, detail="message or at least one attachment is required.")
        if not store.is_configured():
            raise HTTPException(
                status_code=401,
                detail="Meta AI cookies are not configured. Set META_AI_DATR & META_AI_ECTO_1_SESS or POST /cookies.",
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
                "attachments": inline_atts,
                "attachment_ids": att_ids,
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
        if not store.is_configured():
            raise HTTPException(
                status_code=401,
                detail="Meta AI cookies are not configured. Set META_AI_DATR & META_AI_ECTO_1_SESS or POST /cookies.",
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
    async def upload_media(
        file: UploadFile = File(...),
        _=Depends(verify_api_key),
    ):
        staged = await _read_upload_file_bounded(file)
        try:
            meta = await asyncio.to_thread(
                browser_worker.upload_store.save,
                staged["data_bytes"],
                staged["filename"],
                staged["mime_type"],
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {
            "ok": True,
            "success": True,
            **meta,
        }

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
            boot_vpn = str(cfg_env.get("VPN_CONNECT_ON_BOOT", "1")).strip().lower() not in ("0", "false", "no", "off")
            if boot_vpn and browser_worker.vpn_store.is_enabled():
                browser_worker.schedule_boot_vpn_connect()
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
