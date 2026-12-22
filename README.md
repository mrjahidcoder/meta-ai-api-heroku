# metaai-api (Heroku-Ready Async Edition)

[![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://dashboard.heroku.com/new?template=https://github.com/mrjahidcoder/meta-ai-api-heroku/tree/headless) - Headless 

[![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://dashboard.heroku.com/new?template=https://github.com/mrjahidcoder/meta-ai-api-heroku/tree/noVNC) - noVNC [Europe]


Unofficial Python SDK and **Heroku-ready async REST API server** for Meta AI — multi-turn chat (`instant` + `thinking` modes), multi-contact conversation switching, image generation & proxying, and runtime cookie updates without redeploying.

> ⚠️ **Disclaimer:** Unofficial, reverse-engineered browser automation client. Not affiliated with Meta. Cookie-based auth (`ecto_1_sess`) can expire and may need refreshing from `https://www.meta.ai/`.

## What's Fixed & Upgraded in v5.4.0

1. **Fixed Turn-2+ Stale Reply Bug:** Both `PlaywrightBackend` and `BrowserBackend` now snapshot existing assistant message count, text, and media URLs before submitting, and wait strictly for a **new** reply/image (plus streaming completion detection).
2. **Fixed Multi-line Prompt Submission:** Replaced slow character-by-character typing (`keyboard.type` which hit Enter on `\n`) with instant `fill()` / `insert_text()` + `Shift+Enter`, so multi-line prompts and system instructions submit intact.
3. **Multi-Conversation Switching (`conversation_id` / `chat_url`):** Added `open_conversation(conversation_id)` and guaranteed fresh `new_chat()` isolation so multiple WhatsApp contacts never cross-contaminate threads.
4. **Dedicated Single-Thread Playwright Worker (`worker.py`):** Runs all Playwright sync operations exclusively on one background thread, eliminating cross-thread `greenlet` crashes, event-loop blocking, and concurrent tab collisions.
5. **Heroku H12-Safe Async Job API:** Added `POST /api/chat/start`, `POST /api/image/start`, `GET /api/chat/jobs/{job_id}`, `GET /api/chat/jobs/{job_id}/image/{index}`, and `POST /api/chat/cancel` so long image/chat generations never hit Heroku's 30-second router timeout.
6. **Drop-In Compatible with `whatsapp-ai-agent-heroku`:** Exposes the exact `/health`, `/api/models`, `/api/chat/start`, `/api/chat/jobs/{id}?exclude_base64=true`, `/api/chat/jobs/{id}/image/{idx}`, and `/api/chat/cancel` contract expected by `whatsapp-ai-agent-heroku`'s **AI Studio API Server** tab.
7. **Runtime Cookie Updates (Zero Redeploy):** Update `datr` / `ecto_1_sess` (or paste a raw `Cookie:` header / Cookie-Editor JSON) anytime via the built-in dashboard at `/` or `POST /cookies`. Persists to **Heroku PostgreSQL** (`DATABASE_URL`) or local disk (`DATA_DIR/cookies.json`) so cookies survive dyno restarts.
8. **Auth Expiry Detection:** Detects login redirects/walls and immediately returns HTTP `401` instead of hanging until timeout.
9. **Lean Pure-Python Docker Image:** Uses Playwright + Chromium directly (no Node.js / `agent-browser` bloat), dynamic `$PORT`, `--workers 1`, and memory-bounded image caching (40 MB cap).

---

## Deploying to Heroku

### Option 1: Heroku Container Deploy (CLI)

```bash
heroku create your-metaai-app
heroku stack:set container -a your-metaai-app
heroku addons:create heroku-postgresql:essential-0 -a your-metaai-app
heroku config:set API_KEY="$(openssl rand -hex 24)" -a your-metaai-app
# Optional: set cookies via Config Vars, or paste them later at https://your-metaai-app.herokuapp.com/
heroku config:set META_AI_DATR="..." META_AI_ECTO_1_SESS="..." -a your-metaai-app

git init
git add .
git commit -m "Deploy Heroku-ready MetaAI API"
heroku git:remote -a your-metaai-app
git push heroku main
```

### Important Heroku Notes
- **Always keep `web` dyno quantity = `1`.** Only one Chromium worker process should run (`--workers 1`).
- **Dyno RAM:** Headless Chromium uses ~300–500 MB RAM. **Standard-2X (1 GB)** is recommended for best stability; **Standard-1X / Basic (512 MB)** works for light personal usage thanks to `--renderer-process-limit=1` and the 40 MB image cache cap.
- **Refreshing expired cookies:** Open `https://your-metaai-app.herokuapp.com/` (or call `POST /cookies`), enter your `API_KEY`, paste your fresh `datr` + `ecto_1_sess` (or full Cookie header / Cookie-Editor JSON), and click **Save Cookies & Reload Browser**. No redeploy needed!

---

## Connecting to `whatsapp-ai-agent-heroku`

Because this server implements the exact async job contract, you can plug it directly into **`whatsapp-ai-agent-heroku`** with zero code changes:

1. Open your WhatsApp dashboard → **AI Settings** (gear icon).
2. Switch **AI Provider** to **AI Studio API Server**.
3. Set:
   - **Server Base URL:** `https://your-metaai-app.herokuapp.com`
   - **Client API Key (`X-API-Key`):** your `API_KEY` (or `META_AI_API_KEY`)
   - **Model ID (Optional):** custom `instant` or `thinking` (or leave blank for default)
4. Click **Test Server** (verifies `/health` and `/api/models`), then enable **Master Switch** and toggle any 1-on-1 chat to **AI**.

---

## REST API Reference

Authentication (when `API_KEY` or `META_AI_API_KEY` is set): pass either `X-API-Key: <key>` or `Authorization: Bearer <key>`.

| Endpoint | Method | Auth | Description |
|---|---|---|---|
| `/` | GET | No | Built-in status, test & cookie management dashboard |
| `/health`, `/healthz` | GET | No | Liveness, browser status, worker busy flag, cookie status |
| `/docs` | GET | No | Swagger UI |
| `/api/models` | GET | Yes | Available modes (`["instant", "thinking"]`) |
| `/api/chat/start` | POST | Yes | Start async chat job (`prompt`, `new_chat`, `chat_url`/`conversation_id`, `model`, `include_images`) |
| `/api/image/start` | POST | Yes | Start async image generation job |
| `/api/chat/jobs` | GET | Yes | List recent jobs |
| `/api/chat/jobs/{job_id}` | GET | Yes | Poll job status (`?exclude_base64=true`) |
| `/api/chat/jobs/{job_id}/image/{idx}` | GET | Yes | Fetch cached generated image bytes |
| `/api/chat/cancel` | POST | Yes | Cancel running/queued job(s) |
| `/cookies/status` | GET | Yes | Masked cookie & storage status |
| `/cookies` | POST | Yes | Update cookies at runtime & reload browser |
| `/cookies` | DELETE | Yes | Clear runtime-saved cookies (reverts to env) |
| `/chat` | POST | Yes | Direct chat (`message`, `new_conversation`, `conversation_id`, `thinking_mode`) |
| `/image`, `/generate-image` | POST | Yes | Direct image generation |
| `/conversations` | GET | Yes | List Meta AI sidebar conversations |
| `/media` | POST | Yes | Fetch media by GraphQL card ID |
| `/reset` | POST | Yes | Close & reset browser session |

### Example: Update Cookies at Runtime (Cookie-Editor JSON Array)

Paste your exact Cookie-Editor JSON export directly as the request body (or via the dashboard at `/` or `META_AI_COOKIES_JSON` Heroku Config Var). All Playwright attributes (`domain`, `path`, `httpOnly`, `secure`, `sameSite`, `expirationDate` → `expires`, plus extra cookies like `rd_challenge`, `theme`, `wd`, `_fbp`, `dpr`, `sidebar_state`) are preserved automatically:

```bash
curl -X POST https://your-metaai-app.herokuapp.com/cookies \
  -H "X-API-Key: YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '[
    {"domain": ".meta.ai", "expirationDate": 1832188449, "httpOnly": true, "name": "datr", "path": "/", "sameSite": "lax", "secure": true, "value": "YOUR_DATR"},
    {"domain": ".meta.ai", "expirationDate": 1829476649, "httpOnly": true, "name": "ecto_1_sess", "path": "/", "sameSite": "lax", "secure": true, "value": "YOUR_ECTO_1_SESS"}
  ]'
```

### Example: Async Chat + Multi-Turn Resume

```bash
# Turn 1 (new chat)
curl -X POST https://your-metaai-app.herokuapp.com/api/chat/start \
  -H "X-API-Key: YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Hello Meta AI!", "new_chat": true, "model": "instant"}'

# Poll result
curl -H "X-API-Key: YOUR_API_KEY" \
  "https://your-metaai-app.herokuapp.com/api/chat/jobs/<job_id>?exclude_base64=true"

# Turn 2 (resume exact thread)
curl -X POST https://your-metaai-app.herokuapp.com/api/chat/start \
  -H "X-API-Key: YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Remember what I said?", "new_chat": false, "chat_url": "<conversation_id>"}'
```

---

## Local Development

```bash
pip install -e ".[all,dev]"
playwright install chromium
python -m metaai_api.api_server
```

## License

MIT
