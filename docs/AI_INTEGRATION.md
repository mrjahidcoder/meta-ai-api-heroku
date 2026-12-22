# Meta AI noVNC API — AI Agent Integration Playbook

## Authentication
Send `X-API-Key: <API_KEY>` or `Authorization: Bearer <API_KEY>` on every endpoint except `GET /health` and `GET /healthz`.

## Recommended Async Pattern (Heroku H12-Safe & Image Generation)
1. **Start job:**
   ```json
   POST /api/chat/start
   {
     "prompt": "Draw a cozy neon Dhaka street at night",
     "model": "instant",
     "new_chat": true,
     "include_images": true,
     "image_format": "jpeg"
   }
   ```
   Returns `202 Accepted` with `{"ok": true, "job_id": "...", "status": "queued"}`.

2. **Poll job (lightweight):**
   `GET /api/chat/jobs/{job_id}?exclude_base64=true` every 1.5s until `status` is `"done"` or `"error"`.

3. **Fetch binary generated image(s):**
   `GET /api/chat/jobs/{job_id}/image/0` (returns `image/jpeg` when `image_format: "jpeg"` was requested).

4. **Continue the same conversation (Turn 2+):**
   Save `result.conversation_id` and send:
   ```json
   POST /api/chat/start
   {
     "prompt": "Make the sky sunset orange instead",
     "new_chat": false,
     "chat_url": "<saved conversation_id>",
     "include_images": true,
     "image_format": "jpeg"
   }
   ```
   Omit `model` unless switching between `instant` and `thinking`.
