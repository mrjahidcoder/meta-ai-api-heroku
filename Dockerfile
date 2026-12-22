# Lean pure-Python Playwright + Chromium image for Heroku & Docker (no Node.js required)
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    META_AI_HEADED=false \
    META_AI_BROWSER_BACKEND=playwright \
    META_AI_DEFAULT_MODE=instant \
    META_AI_TIMEOUT_SECONDS=120 \
    DATA_DIR=/tmp/metaai-data \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

# Install Python dependencies first for better Docker layer caching
COPY requirements.txt pyproject.toml ./
RUN pip install --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Install Chromium and its Linux shared libraries into a world-readable location
RUN playwright install --with-deps chromium && \
    chmod -R a+rX /ms-playwright && \
    rm -rf /var/lib/apt/lists/*

# Copy source and install package
COPY src ./src
COPY README.md LICENSE MANIFEST.in ./
RUN pip install --no-cache-dir --no-deps .

# Run as non-root user (compatible with Heroku dynamic UIDs)
RUN useradd -m -u 10001 metaai && \
    mkdir -p /tmp/metaai-data /data && \
    chown -R metaai:metaai /app /tmp/metaai-data /data && \
    chmod -R g+rwX /tmp/metaai-data /data

USER metaai

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('PORT', '8000') + '/health', timeout=4)" || exit 1

# Dynamic $PORT support for Heroku; strictly --workers 1 for single browser instance
CMD ["sh", "-c", "uvicorn metaai_api.api_server:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
