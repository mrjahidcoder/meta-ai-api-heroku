FROM debian:bookworm-slim

LABEL description="Ultra Low-RAM Google Chrome + Xtigervnc + Openbox + noVNC + FastAPI Pure-CDP Meta AI API for Heroku"

ARG DEBIAN_FRONTEND=noninteractive

ENV DISPLAY=:0 \
    PORT=8080 \
    NOVNC_PORT=6080 \
    CDP_PORT=9222 \
    HOME=/tmp \
    TMPDIR=/tmp \
    XDG_CONFIG_HOME=/tmp/.config \
    XDG_CACHE_HOME=/tmp/.cache \
    XDG_RUNTIME_DIR=/tmp/.run \
    NO_AT_BRIDGE=1 \
    MALLOC_ARENA_MAX=2 \
    VNC_TITLE="Meta AI Chrome" \
    VNC_RESOLUTION="1024x600" \
    VNC_SHARED=0 \
    VNC_FRAMERATE=5 \
    MEMORY_LIMIT_MB=650 \
    CHROME_JS_MAX_MB=256 \
    CHROME_LOW_END_MODE=0 \
    CHROME_RENDERER_LIMIT=1 \
    CHROME_DISABLE_EXTENSIONS=0 \
    CHROME_ENABLE_SYNC=0 \
    VPN_AUTO_RECONNECT=1 \
    CHROME_START_URL="https://www.meta.ai/" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LC_ALL=C.UTF-8 \
    LANG=C.UTF-8 \
    TZ=UTC

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      bash \
      ca-certificates \
      tzdata \
      wget \
      gnupg \
      tigervnc-standalone-server \
      tigervnc-tools \
      openbox \
      xclip \
      ffmpeg \
      python3-pip \
      python3-venv \
      python3-websockify \
      xfonts-base \
      x11-xkb-utils \
      xkb-data \
      libatomic1 \
      libu2f-udev \
      xdg-utils \
      fonts-liberation \
      fonts-dejavu-core \
      fonts-lohit-beng-bengali && \
    mkdir -p /usr/share/keyrings && \
    wget -qO- https://dl.google.com/linux/linux_signing_key.pub | \
      gpg --batch --yes --dearmor -o /usr/share/keyrings/google-chrome.gpg && \
    echo "deb [arch=amd64 signed-by=/usr/share/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main" \
      > /etc/apt/sources.list.d/google-chrome.list && \
    apt-get update && \
    apt-get install -y --no-install-recommends google-chrome-stable && \
    rm -f /etc/apt/sources.list.d/google-chrome.list /usr/share/keyrings/google-chrome.gpg && \
    ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime && \
    echo "${TZ}" > /etc/timezone && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* && \
    (command -v Xtigervnc >/dev/null || command -v Xvnc >/dev/null) && \
    (command -v vncpasswd >/dev/null || command -v tigervncpasswd >/dev/null) && \
    command -v google-chrome-stable >/dev/null && \
    google-chrome-stable --version && \
    if ldd /opt/google/chrome/chrome | grep "not found"; then \
      echo "ERROR: Missing shared libraries for Google Chrome." >&2; \
      exit 1; \
    fi && \
    command -v xclip >/dev/null && \
    command -v openbox >/dev/null && \
    printf '7f9b2c4e6a1d4f8b9c3e5a7d1b2f4c6e\n' > /etc/machine-id && \
    mkdir -p /var/lib/dbus && \
    ln -sf /etc/machine-id /var/lib/dbus/machine-id && \
    useradd -m -u 1001 -s /bin/bash appuser

COPY requirements.txt /app/requirements.txt
RUN python3 -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir --upgrade pip && \
    /opt/venv/bin/pip install --no-cache-dir -r /app/requirements.txt && \
    chmod -R a+rX /opt/venv

COPY rootfs/ /
COPY app/ /app/

RUN sed -i 's/\r$//' /entrypoint.sh /novnc-proxy.py && \
    chmod 0755 /entrypoint.sh /novnc-proxy.py && \
    chown -R root:root /etc/opt/chrome/policies && \
    chmod 0755 /etc/opt/chrome /etc/opt/chrome/policies /etc/opt/chrome/policies/managed /etc/opt/chrome/policies/recommended && \
    chmod 0644 /etc/opt/chrome/policies/managed/*.json /etc/opt/chrome/policies/recommended/*.json && \
    chmod -R a+rX /opt/novnc /app && \
    python3 -m py_compile /novnc-proxy.py /app/session_store.py /app/profile_sync.py /app/vpn_manager.py /app/media_utils.py /app/metaai_client.py /app/server.py && \
    rm -rf /__pycache__ /app/__pycache__ && \
    python3 -c "from websockify.websocketproxy import ProxyRequestHandler, WebSocketProxy"

USER 1001

ENTRYPOINT ["/entrypoint.sh"]
