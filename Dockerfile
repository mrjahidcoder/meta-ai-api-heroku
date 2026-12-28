# Lean pure-Python Playwright + Chromium image for Heroku & Docker (no Node.js required)
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    XDG_CONFIG_HOME=/tmp/.config \
    XDG_CACHE_HOME=/tmp/.cache \
    META_AI_HEADED=false \
    META_AI_BROWSER_BACKEND=playwright \
    META_AI_DEFAULT_MODE=instant \
    META_AI_TIMEOUT_SECONDS=120 \
    VPN_COUNTRY="India" \
    VPN_AUTO_RECONNECT=1 \
    VPN_CONNECT_ON_BOOT=1 \
    VPN_EXTENSION_DIR=/opt/urban-vpn \
    DATA_DIR=/tmp/metaai-data \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

# Install Python dependencies first for better Docker layer caching
COPY requirements.txt pyproject.toml ./
RUN pip install --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Install libatomic1 (Playwright Node driver) + ffmpeg (audio/video -> MP4 upload conversion),
# then install Chromium + Linux shared libraries into a world-readable path.
RUN apt-get update && \
    apt-get install -y --no-install-recommends libatomic1 ca-certificates ffmpeg && \
    playwright install --with-deps chromium && \
    chmod -R a+rX /ms-playwright && \
    rm -rf /var/lib/apt/lists/*

# Copy source and install package, then pre-bake unpacked Urban VPN Proxy extension
# (canonical RSA key injected into manifest.json so Chromium always loads eppiocemhmnlbhjplcgkofciiegomcon)
COPY src ./src
COPY README.md LICENSE MANIFEST.in ./
RUN pip install --no-cache-dir --no-deps . && \
    python -c "import metaai_api.api_server; print('metaai_api import OK')" && \
    python -m metaai_api.vpn_manager install --dir /opt/urban-vpn && \
    chmod -R a+rX /opt/urban-vpn

# Run as non-root user (also writable by Heroku's dynamic random UIDs)
RUN useradd -m -u 10001 metaai && \
    mkdir -p /tmp/metaai-data /tmp/.config /tmp/.cache /data && \
    chown -R metaai:metaai /app /tmp/metaai-data /tmp/.config /tmp/.cache /data && \
    chmod 1777 /tmp/metaai-data /tmp/.config /tmp/.cache /data

USER metaai

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('PORT', '8000') + '/health', timeout=4)" || exit 1

# Dynamic $PORT support for Heroku; exec forwards SIGTERM directly to uvicorn; strictly --workers 1
CMD ["sh", "-c", "exec uvicorn metaai_api.api_server:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
