# Meta AI Chrome noVNC API — Heroku-Ready Browser Server

[![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://dashboard.heroku.com/new?template=https://github.com/mrjahidcoder/meta-ai-api-heroku/tree/headless) - Headless [Europe]

[![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://dashboard.heroku.com/new?template=https://github.com/mrjahidcoder/meta-ai-api-heroku/tree/noVNC) - noVNC [Europe]

Ultra low-RAM **Google Chrome + Xtigervnc + Openbox + noVNC + pure-Python FastAPI CDP API** for [Meta AI](https://www.meta.ai/) with automatic Heroku Postgres Fernet-encrypted cookie & Chrome profile persistence.

Built on the exact same battle-tested browser-based architecture as `ai-studio-api-heroku`:
- **Live noVNC Login (`/`):** Open your Heroku URL, sign into `https://www.meta.ai/` directly in real Google Chrome (email, Facebook, Instagram, 2FA — no Cookie-Editor needed!).
- **Automatic Heroku Postgres Persistence:** Syncs encrypted Meta AI cookies (`datr`, `ecto_1_sess`, `abra_sess`, `rd_challenge`, etc.) every 15s + live encrypted Chrome auth profile snapshots so you stay logged in across daily Heroku restarts.
- **Pure-Python CDP (Zero Playwright / Zero Node.js Overhead):** Drives Chrome directly over `127.0.0.1:9222`, with an automatic RAM watchdog (`MEMORY_LIMIT_MB=600`, `CHROME_JS_MAX_MB=256`, `CHROME_RENDERER_LIMIT=1`) and O(1) long-context DOM reading.
- **Full Chat + Image Generation + Media Uploads:** Supports `instant` / `thinking` in-place mode switching, multi-conversation switching (`conversation_id` / `chat_url`), generated image extraction (`original`, `jpeg`, `webp`, `png` via Pillow), and **image, video, audio/voice note (auto-converted to MP4 via `ffmpeg`), and document** uploads (`/api/chat/start-media`, `/api/chat/upload/start`, `/api/chat/upload`, `/upload`).
- **Chrome Extensions + Sticky Any-Country Urban VPN Persistence:** Chrome Web Store extensions work out of the box (`CHROME_DISABLE_EXTENSIONS=0`), Urban VPN is auto-installed via Chrome managed policy, and whichever country you connect inside noVNC (India, Singapore, UK, USA, Canada, etc.) is automatically saved to Heroku Postgres and reconnected on every daily Heroku dyno restart or Chrome restart until you switch countries.
- **100% Drop-In Compatible with `whatsapp-ai-agent-heroku`:** Works directly with the **Meta AI API** provider tab (text + automatic WhatsApp photo generation + per-contact `conversation_id`).

---

## Quick Start on Heroku

1. Deploy this repo/zip using the Heroku Container Stack (`heroku.yml` + `app.json`).
2. Recommended Config Vars:
   - `API_KEY` (auto-generated) — used as `X-API-Key` / `Authorization: Bearer`
   - `SESSION_SECRET` (auto-generated) — Fernet encryption key for Postgres session backup
   - `VNC_PASS` — strongly recommended password to protect the noVNC Chrome desktop
   - `VNC_RESOLUTION` — `1024x600` (default) or `800x600` for lowest RAM
   - `VNC_FRAMERATE` — `5` (default)
   - `MEMORY_LIMIT_MB` — `650` (512 MB Basic dyno with Urban VPN) or `1700` (Standard-2X)
   - `CHROME_DISABLE_EXTENSIONS` — `0` (default; enables Chrome Web Store extensions & Urban VPN)
   - `VPN_AUTO_RECONNECT` — `1` (default; automatically reconnects Urban VPN to whichever country you last connected in noVNC across Heroku restarts)
   - `VPN_COUNTRY` — optional (leave blank to follow whichever country you pick in noVNC, or set e.g. `India` / `Singapore` / `United Kingdom`)
3. Open `https://YOUR_APP.herokuapp.com/` → enter `VNC_PASS` → click the **Urban VPN** icon (pre-installed) and connect to **any country** you want → log into `https://www.meta.ai/` inside Chrome.
4. Within 15–20 seconds your selected Urban VPN country + encrypted Meta AI session & Chrome profile auto-save to Heroku Postgres (`GET /health` shows `"cookies_configured": true` and `"vpn_sticky_country"`). After every Heroku dyno restart, Urban VPN automatically reconnects to that exact country before loading Meta AI.

---

## Endpoint Summary

| Method | Path (and Alias) | Auth | Purpose |
|---|---|---|---|
| `GET` | `/` | VNC Pass | Live noVNC Google Chrome desktop for direct Meta AI login |
| `GET` | `/health` (`/healthz`) | No | Server, CDP, auth cookies, and session backend health check |
| `POST` | `/chat` (`/api/chat`) | Yes | Send prompt (+ optional JSON `files`) and wait for reply (sync) |
| `POST` | `/api/chat/start` (`/chat/start`) | Yes | Queue async prompt (202 Accepted) — recommended for long replies & image generation |
| `POST` | `/api/chat/upload` (`/chat/upload`) | Yes | Send prompt + `multipart/form-data` images/videos/audio/docs (sync) |
| `POST` | `/api/chat/start-media` (`/api/chat/upload/start`, `/chat/upload/start`) | Yes | Queue prompt + `multipart/form-data` images/videos/audio/docs (async — WhatsApp CRM compatible) |
| `POST` | `/upload` (`/api/upload`) | Yes | Stage an image/video/audio/document file and return `attachment_id` for `/api/chat/start` |
| `GET` | `/api/chat/jobs/{job_id}` (`/chat/jobs/{job_id}`) | Yes | Poll job status, `phase`, live `partial_text`, `image_count`, and final `result` (`?exclude_base64=true`) |
| `GET` | `/api/chat/jobs/{job_id}/image/{index}` | Yes | Download generated image as binary bytes (`image/jpeg`, `image/webp`, `image/png`) |
| `POST` | `/api/chat/cancel` (`/chat/cancel`) | Yes | Cancel active prompt immediately (`?force=true` closes CDP socket) |
| `GET` | `/api/models` (`/models`) | Yes | List Meta AI modes (`instant`, `thinking`) |
| `GET` | `/debug` (`/api/debug`, `/api/debug/page`) | Yes | Live CDP tabs, active task, and DOM state (`?init=true`) |
| `GET` | `/screenshot` (`/api/screenshot`) | Yes | Capture active Chrome tab as PNG |
| `POST` | `/reset` (`/api/reset`) | Yes | Cancel stuck task & disconnect CDP client without closing Chrome |
| `GET` | `/api/session/status` (`/cookies/status`) | Yes | Session persistence & auth status |
| `GET` | `/api/session/export` | Yes | Export Meta AI cookies (`?encrypted=true` or `false`) |
| `POST` | `/api/session/import` (`/cookies`) | Yes | Import encrypted `blob` or Cookie-Editor JSON array |
| `POST` | `/api/session/save` | Yes | Trigger immediate encrypted save to Postgres |
| `GET` | `/api/vpn/status` | Yes | View Urban VPN live status, exit IP, installed extensions, and saved sticky country (`?refresh=true`) |
| `POST` | `/api/vpn/country` | Yes | Pin & connect any country (`{"country": "India"}` / `"Singapore"` / `"UK"` / etc.) |
| `POST` | `/api/vpn/reconnect` | Yes | Force immediate Urban VPN reconnect to the saved sticky country |
| `POST` | `/api/vpn/clear` | Yes | Clear saved sticky VPN country (stops auto-reconnect until you connect a country again) |

---

## WhatsApp AI Agent Integration

In `whatsapp-ai-agent-heroku` → **AI Settings** → **Meta AI API**:
- **Server Base URL:** `https://YOUR_METAAI_NOVNC_APP.herokuapp.com`
- **API Key:** your Heroku `API_KEY`
- **Mode:** `instant` or `thinking`
- Click **Save AI Settings** → **Test Server**. Every WhatsApp contact gets its own isolated `conversation_id`, and asking Meta AI to create an image sends a native JPEG photo + caption back on WhatsApp!
