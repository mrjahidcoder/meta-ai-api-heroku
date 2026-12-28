#!/usr/bin/env bash
set -uo pipefail

CGROUP_V2_STAT="${CGROUP_V2_STAT:-/sys/fs/cgroup/memory.stat}"
CGROUP_V2_CUR="${CGROUP_V2_CUR:-/sys/fs/cgroup/memory.current}"
CGROUP_V2_SWAP="${CGROUP_V2_SWAP:-/sys/fs/cgroup/memory.swap.current}"
CGROUP_V1_STAT="${CGROUP_V1_STAT:-/sys/fs/cgroup/memory/memory.stat}"
PROC_ROOT="${PROC_ROOT:-/proc}"

render_novnc_title() {
  local html_path="$1" title="$2"
  python3 -c '
import html, pathlib, sys
p = pathlib.Path(sys.argv[1])
safe = html.escape(sys.argv[2], quote=True)
p.write_text(p.read_text(encoding="utf-8").replace("$DESKTOP", safe), encoding="utf-8")
' "$html_path" "$title"
}

clamp_int() {
  local val="$1" def="$2" min="$3" max="$4" name="$5"
  if [[ ! "$val" =~ ^[0-9]+$ ]]; then
    echo "[entrypoint] Warning: invalid ${name}='${val}'; using ${def}." >&2
    printf '%s' "$def"
    return
  fi
  val=$((10#$val))
  if (( val < min )); then
    echo "[entrypoint] Warning: ${name}=${val} below ${min}; clamping to ${min}." >&2
    printf '%s' "$min"
  elif (( val > max )); then
    echo "[entrypoint] Warning: ${name}=${val} above ${max}; clamping to ${max}." >&2
    printf '%s' "$max"
  else
    printf '%s' "$val"
  fi
}

parse_resolution() {
  local raw="$1"
  if [[ ! "$raw" =~ ^([0-9]{3,4})x([0-9]{3,4})$ ]]; then
    echo "[entrypoint] Warning: invalid VNC_RESOLUTION='${raw}'; using 800x600." >&2
    printf '800x600'
    return
  fi
  local w h
  w="$(clamp_int "${BASH_REMATCH[1]}" 800 640 1920 "VNC_RESOLUTION width")"
  h="$(clamp_int "${BASH_REMATCH[2]}" 600 480 1080 "VNC_RESOLUTION height")"
  printf '%sx%s' "$w" "$h"
}

get_dyno_mem_mb() {
  if [[ -r "$CGROUP_V2_STAT" && -r "$CGROUP_V2_CUR" ]]; then
    local anon=0 swap=0
    anon="$(awk '/^anon / { print $2; exit }' "$CGROUP_V2_STAT" 2>/dev/null || echo 0)"
    if [[ -r "$CGROUP_V2_SWAP" ]]; then
      swap="$(cat "$CGROUP_V2_SWAP" 2>/dev/null || echo 0)"
    fi
    [[ "$anon" =~ ^[0-9]+$ ]] || anon=0
    [[ "$swap" =~ ^[0-9]+$ ]] || swap=0
    printf '%d\n' $(( (anon + swap) / 1048576 ))
    return
  fi

  if [[ -r "$CGROUP_V1_STAT" ]]; then
    awk '
      /^total_rss /  { tr = $2; has_tr = 1 }
      /^total_swap / { ts = $2; has_ts = 1 }
      /^rss /        { r = $2 }
      /^swap /       { s = $2 }
      END {
        rss = has_tr ? tr : r
        swp = has_ts ? ts : s
        printf "%d\n", int((rss + swp) / 1048576)
      }
    ' "$CGROUP_V1_STAT" 2>/dev/null || printf '0\n'
    return
  fi

  local files=() f
  for f in "${PROC_ROOT}"/[0-9]*/smaps_rollup; do
    [[ -r "$f" ]] && files+=("$f")
  done
  if (( ${#files[@]} > 0 )); then
    awk '
      /^(Pss|SwapPss):/ { kb += $2 }
      END { printf "%d\n", int(kb / 1024) }
    ' "${files[@]}" 2>/dev/null || printf '0\n'
  else
    printf '0\n'
  fi
}

wait_for_port() {
  local name="$1" pid="$2" hex_port="$3" tries=24
  while (( tries > 0 )); do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "[entrypoint] FATAL: ${name} exited during startup." >&2
      return 1
    fi
    if grep -qiE ":${hex_port} [0-9a-f]+:[0-9a-f]+ 0A " "${PROC_ROOT}/net/tcp" "${PROC_ROOT}/net/tcp6" 2>/dev/null; then
      return 0
    fi
    sleep 0.5
    tries=$((tries - 1))
  done
  echo "[entrypoint] Warning: ${name} port 0x${hex_port} not visible in /proc/net/tcp; continuing (pid=${pid})."
  return 0
}

BROWSER_PID=""
XVNC_PID=""
OPENBOX_PID=""
WS_PID=""
API_PID=""
DISP_NUM="0"

start_browser() {
  rm -f "${CHROME_PROFILE}"/Singleton* 2>/dev/null || true
  rm -rf "${CHROME_CACHE:?}"/* 2>/dev/null || true
  # Strip stale Urban VPN fixed_servers proxy from Preferences before launching Chrome
  # so Chrome never shows a blocking "The proxy requires a username and password" Sign-In popup.
  PYTHONPATH="/app" /opt/venv/bin/python /app/vpn_manager.py clear-stale-proxy --profile "$CHROME_PROFILE" || true
  local launch_url="${1:-$CHROME_LAUNCH_URL}"
  setsid google-chrome-stable "${CHROME_FLAGS[@]}" -- "${launch_url}" >/tmp/chrome.log 2>&1 &
  BROWSER_PID=$!
  echo "[entrypoint] Started Google Chrome (pid=${BROWSER_PID}, cdp=127.0.0.1:${CDP_PORT}, renderer_limit=${CHROME_RENDERER_LIMIT}, js_max=${CHROME_JS_MAX_MB}MB, url=${launch_url})."
}

save_session_best_effort() {
  [[ -z "${API_PID:-}" ]] && return 0
  kill -0 "$API_PID" 2>/dev/null || return 0
  [[ -n "${DATABASE_URL:-}${POSTGRES_URL:-}${UPSTASH_REDIS_REST_URL:-}${SESSION_STORE_URL:-}" ]] || return 0
  python3 -c '
import os, urllib.request
port = os.getenv("PORT", "8080")
api_key = os.getenv("API_KEY", "").strip()
headers = {"X-API-Key": api_key} if api_key else {}
req = urllib.request.Request(f"http://127.0.0.1:{port}/api/session/save?force=false", method="POST", headers=headers)
with urllib.request.urlopen(req, timeout=4.0) as r:
    r.read()
' >/dev/null 2>&1 || true
}

stop_browser() {
  local pid="${BROWSER_PID:-}"
  [[ -z "$pid" ]] && return 0
  BROWSER_PID=""
  # Signal the main Chrome browser process FIRST so its network service flushes SQLite Cookies/Local State cleanly.
  kill -TERM "$pid" 2>/dev/null || true
  local i=0
  while (( i < 8 )); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
    i=$((i + 1))
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -TERM -- -"$pid" 2>/dev/null || true
    i=0
    while (( i < 4 )); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.5
      i=$((i + 1))
    done
  fi
  kill -KILL -- -"$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
}

save_profile_best_effort() {
  [[ -n "${DATABASE_URL:-}${POSTGRES_URL:-}" ]] || return 0
  [[ -n "${SESSION_SECRET:-}${API_KEY:-}" ]] || return 0
  [[ -d "${CHROME_PROFILE:-}" ]] || return 0
  PYTHONPATH="/app" /opt/venv/bin/python /app/profile_sync.py save --profile "$CHROME_PROFILE" || true
}

restore_profile_before_chrome() {
  [[ -n "${DATABASE_URL:-}${POSTGRES_URL:-}" ]] || return 2
  [[ -n "${SESSION_SECRET:-}${API_KEY:-}" ]] || return 2
  PYTHONPATH="/app" /opt/venv/bin/python /app/profile_sync.py restore --profile "$CHROME_PROFILE" --retries 3
}

has_sticky_vpn_before_chrome() {
  [[ "${CHROME_DISABLE_EXTENSIONS:-0}" != "1" ]] || return 1
  [[ "${VPN_AUTO_RECONNECT:-1}" == "1" ]] || return 1
  if [[ -n "${VPN_COUNTRY:-}" ]]; then
    return 0
  fi
  if [[ -f "/tmp/.vpn_state.json" ]]; then
    PYTHONPATH="/app" /opt/venv/bin/python /app/vpn_manager.py has-sticky >/dev/null 2>&1 && return 0
  fi
  [[ -n "${DATABASE_URL:-}${POSTGRES_URL:-}${UPSTASH_REDIS_REST_URL:-}${SESSION_STORE_URL:-}" ]] || return 1
  PYTHONPATH="/app" /opt/venv/bin/python /app/vpn_manager.py has-sticky >/dev/null 2>&1
}

cleanup() {
  trap - EXIT INT TERM
  echo "[entrypoint] Shutting down..."
  # 1. Stop FastAPI FIRST while Google Chrome is still alive so lifespan flushes rotated CDP cookies.
  if [[ -n "${API_PID:-}" ]]; then
    kill -TERM "$API_PID" 2>/dev/null || true
    local i=0
    while (( i < 20 )); do
      kill -0 "$API_PID" 2>/dev/null || break
      sleep 0.5
      i=$((i + 1))
    done
    if kill -0 "$API_PID" 2>/dev/null; then
      kill -KILL "$API_PID" 2>/dev/null || true
    fi
    wait "$API_PID" 2>/dev/null || true
    API_PID=""
  fi
  # 2. Stop Chrome cleanly so SQLite Cookies / Trust Tokens / Local State / Local Storage flush to disk.
  stop_browser
  # 3. Upload encrypted compact Chrome auth profile snapshot to Heroku Postgres.
  save_profile_best_effort
  local p
  for p in "${WS_PID:-}" "${OPENBOX_PID:-}" "${XVNC_PID:-}"; do
    [[ -n "$p" ]] && kill -TERM "$p" 2>/dev/null || true
  done
  wait 2>/dev/null || true
  rm -f /tmp/.vncpass /tmp/.clipauth /tmp/.clip_rl.json "/tmp/.X${DISP_NUM}-lock"
}

main() {
  export HOME="${HOME:-/tmp}"
  export TMPDIR="${TMPDIR:-/tmp}"
  export XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-/tmp/.config}"
  export XDG_CACHE_HOME="${XDG_CACHE_HOME:-/tmp/.cache}"
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/.run}"

  trap cleanup EXIT INT TERM

  local xvnc_bin vncpasswd_bin auth_enabled=0
  xvnc_bin="$(command -v Xtigervnc || command -v Xvnc || true)"
  if [[ -z "$xvnc_bin" ]]; then
    echo "[entrypoint] FATAL: TigerVNC binary (Xtigervnc / Xvnc) not found." >&2
    exit 1
  fi

  rm -f /tmp/.vncpass /tmp/.clipauth /tmp/.clip_rl.json
  if [[ -n "${VNC_PASS:-}" ]]; then
    if (( ${#VNC_PASS} < 4 )); then
      echo "[entrypoint] FATAL: VNC_PASS must be at least 4 characters long (or leave it blank for no password)." >&2
      exit 1
    fi
    if [[ "$VNC_PASS" =~ [[:space:]] ]]; then
      echo "[entrypoint] FATAL: VNC_PASS cannot contain spaces." >&2
      exit 1
    fi
    if (( ${#VNC_PASS} > 8 )); then
      echo "[entrypoint] Note: standard VNC auth checks only the first 8 characters of VNC_PASS."
    fi
    vncpasswd_bin="$(command -v vncpasswd || command -v tigervncpasswd || true)"
    if [[ -z "$vncpasswd_bin" ]]; then
      echo "[entrypoint] FATAL: vncpasswd binary not found." >&2
      exit 1
    fi
    ( umask 077 && printf '%s\n' "$VNC_PASS" | "$vncpasswd_bin" -f > /tmp/.vncpass ) || {
      echo "[entrypoint] FATAL: failed to create VNC password file." >&2
      exit 1
    }
    ( umask 077 && printf '%s' "$VNC_PASS" > /tmp/.clipauth ) || {
      echo "[entrypoint] FATAL: failed to create clipboard auth file." >&2
      exit 1
    }
    auth_enabled=1
  else
    echo "[entrypoint] WARNING: VNC_PASS is blank — starting WITHOUT VNC authentication (anyone with the URL can access Chrome and its clipboard)." >&2
  fi
  unset VNC_PASS

  PORT="$(clamp_int "${PORT:-8080}" 8080 1 65535 "PORT")"
  NOVNC_PORT="$(clamp_int "${NOVNC_PORT:-6080}" 6080 1 65535 "NOVNC_PORT")"
  CDP_PORT="$(clamp_int "${CDP_PORT:-9222}" 9222 1 65535 "CDP_PORT")"
  VNC_RESOLUTION="$(parse_resolution "${VNC_RESOLUTION:-1024x600}")"
  WIN_W="${VNC_RESOLUTION%x*}"
  WIN_H="${VNC_RESOLUTION#*x}"
  VNC_FRAMERATE="$(clamp_int "${VNC_FRAMERATE:-5}" 5 1 60 "VNC_FRAMERATE")"
  MEMORY_LIMIT_MB="$(clamp_int "${MEMORY_LIMIT_MB:-650}" 650 0 16384 "MEMORY_LIMIT_MB")"
  CHROME_JS_MAX_MB="$(clamp_int "${CHROME_JS_MAX_MB:-256}" 256 64 2048 "CHROME_JS_MAX_MB")"
  CHROME_RENDERER_LIMIT="$(clamp_int "${CHROME_RENDERER_LIMIT:-1}" 1 1 8 "CHROME_RENDERER_LIMIT")"
  CHROME_LOW_END_MODE="${CHROME_LOW_END_MODE:-0}"
  export MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}"
  CHROME_DISABLE_EXTENSIONS="${CHROME_DISABLE_EXTENSIONS:-0}"
  CHROME_ENABLE_SYNC="${CHROME_ENABLE_SYNC:-0}"
  VPN_AUTO_RECONNECT="${VPN_AUTO_RECONNECT:-1}"
  VNC_SHARED="${VNC_SHARED:-0}"
  VNC_TITLE="${VNC_TITLE:-Meta AI Chrome}"
  CHROME_START_URL="${METAAI_URL:-${CHROME_START_URL:-https://www.meta.ai/}}"

  case "$CHROME_START_URL" in
    about:blank|http://*|https://*) ;;
    *)
      echo "[entrypoint] Warning: invalid CHROME_START_URL; defaulting to https://www.meta.ai/." >&2
      CHROME_START_URL="https://www.meta.ai/"
      ;;
  esac

  local raw_disp="${DISPLAY:-:0}"
  raw_disp="${raw_disp##*:}"
  raw_disp="${raw_disp%%.*}"
  DISP_NUM="$(clamp_int "${raw_disp:-0}" 0 0 99 "DISPLAY")"
  local display_arg=":${DISP_NUM}"
  local x11_hex_port
  x11_hex_port="$(printf '%04X' $((6000 + DISP_NUM)))"
  export DISPLAY="127.0.0.1:${DISP_NUM}"

  CHROME_PROFILE="/tmp/chrome-profile"
  CHROME_CACHE="/tmp/chrome-cache"
  mkdir -p "$CHROME_PROFILE" "$CHROME_CACHE" "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" || {
    echo "[entrypoint] FATAL: failed to create runtime directories in /tmp." >&2
    exit 1
  }
  mkdir -p -m 700 "$XDG_RUNTIME_DIR" || true

  rm -rf /tmp/novnc && cp -a /opt/novnc /tmp/novnc || {
    echo "[entrypoint] FATAL: failed to prepare /tmp/novnc." >&2
    exit 1
  }
  render_novnc_title /tmp/novnc/index.html "$VNC_TITLE" || {
    echo "[entrypoint] FATAL: failed to render noVNC title." >&2
    exit 1
  }

  # 1. Start TigerVNC Xtigervnc on localhost only
  rm -f "/tmp/.X${DISP_NUM}-lock" 2>/dev/null || true
  local xvnc_args=(
    "$display_arg"
    -geometry "$VNC_RESOLUTION"
    -depth 24
    -dpi 96
    -rfbport 5900
    -localhost=1
    -nolisten unix
    -listen tcp
    -ac
    -AcceptCutText=0
    -SendCutText=0
    -SendPrimary=0
    -SetPrimary=0
    -AcceptSetDesktopSize=0
    -FrameRate="$VNC_FRAMERATE"
    -desktop "$VNC_TITLE"
  )
  if (( auth_enabled == 1 )); then
    xvnc_args+=(-SecurityTypes VncAuth -rfbauth /tmp/.vncpass)
  else
    xvnc_args+=(-SecurityTypes None)
  fi
  if [[ "$VNC_SHARED" == "1" ]]; then
    xvnc_args+=(-AlwaysShared=1 -DisconnectClients=0)
  else
    xvnc_args+=(-NeverShared=1 -DisconnectClients=1)
  fi
  "$xvnc_bin" "${xvnc_args[@]}" >/tmp/xvnc.log 2>&1 &
  XVNC_PID=$!
  if ! wait_for_port "Xtigervnc-X11" "$XVNC_PID" "$x11_hex_port"; then
    tail -n 40 /tmp/xvnc.log >&2 2>/dev/null || true
    exit 1
  fi
  if ! wait_for_port "Xtigervnc-RFB" "$XVNC_PID" "170C"; then
    tail -n 40 /tmp/xvnc.log >&2 2>/dev/null || true
    exit 1
  fi

  # 2. Start Openbox window manager
  openbox >/tmp/openbox.log 2>&1 &
  OPENBOX_PID=$!
  sleep 0.5

  # 3. Start novnc-proxy.py on localhost only (FastAPI proxies /, /websockify, /api/clipboard)
  local novnc_hex
  novnc_hex="$(printf '%04X' "$NOVNC_PORT")"
  local proxy_args=(
    --listen-host 127.0.0.1
    --listen-port "$NOVNC_PORT"
    --target-host 127.0.0.1
    --target-port 5900
    --web /tmp/novnc
    --heartbeat 30
    --display "$DISPLAY"
    --rate-limit-file /tmp/.clip_rl.json
  )
  if (( auth_enabled == 1 )); then
    proxy_args+=(--auth-file /tmp/.clipauth)
  else
    proxy_args+=(--no-auth)
  fi
  python3 /novnc-proxy.py "${proxy_args[@]}" >/tmp/proxy.log 2>&1 &
  WS_PID=$!
  if ! wait_for_port "novnc-proxy" "$WS_PID" "$novnc_hex"; then
    tail -n 40 /tmp/proxy.log >&2 2>/dev/null || true
    exit 1
  fi

  # 4. Build Google Chrome flags (CDP strictly bound to 127.0.0.1)
  CHROME_FLAGS=(
    "--no-sandbox"
    "--test-type"
    "--disable-dev-shm-usage"
    "--remote-debugging-address=127.0.0.1"
    "--remote-debugging-port=${CDP_PORT}"
    "--user-data-dir=${CHROME_PROFILE}"
    "--disk-cache-dir=${CHROME_CACHE}"
    "--disk-cache-size=5242880"
    "--media-cache-size=5242880"
    "--start-maximized"
    "--window-position=0,0"
    "--window-size=${WIN_W},${WIN_H}"
    "--no-first-run"
    "--no-default-browser-check"
    "--disable-gpu"
    "--disable-gpu-compositing"
    "--process-per-site"
    "--disable-site-isolation-trials"
    "--disable-smooth-scrolling"
    "--renderer-process-limit=${CHROME_RENDERER_LIMIT}"
    "--js-flags=--max-old-space-size=${CHROME_JS_MAX_MB}"
    "--mute-audio"
    "--disable-translate"
    "--disable-default-apps"
    "--disable-component-update"
    "--disable-domain-reliability"
    "--disable-print-preview"
    "--disable-speech-api"
    "--disable-breakpad"
    "--disable-crash-reporter"
    "--metrics-recording-only"
    "--no-pings"
    "--password-store=basic"
    "--use-mock-keychain"
    "--log-level=3"
    "--disable-features=Translate,BackForwardCache,MediaRouter,OptimizationHints,DialMediaRouteProvider,AutofillServerCommunication,CertificateTransparencyComponentUpdater,InterestFeedContentSuggestions,CalculateNativeWinOcclusion,Prerender2"
  )
  if [[ "$CHROME_LOW_END_MODE" == "1" ]]; then
    CHROME_FLAGS+=("--enable-low-end-device-mode")
  fi
  if [[ "$CHROME_DISABLE_EXTENSIONS" == "1" ]]; then
    CHROME_FLAGS+=("--disable-extensions")
  else
    CHROME_FLAGS+=("--enable-unsafe-extension-debugging")
  fi
  if [[ "$CHROME_ENABLE_SYNC" != "1" ]]; then
    CHROME_FLAGS+=("--disable-sync")
    # Never pass --disable-background-networking when extensions are enabled,
    # otherwise Chrome Web Store installs and ExtensionInstallForcelist fail.
    if [[ "$CHROME_DISABLE_EXTENSIONS" == "1" ]]; then
      CHROME_FLAGS+=("--disable-background-networking")
    fi
  fi

  # Restore encrypted Chrome auth profile + extension settings from Heroku Postgres BEFORE launching Chrome.
  # If a sticky VPN country is configured/saved, launch on about:blank first so FastAPI reconnects
  # Urban VPN to that exact country BEFORE opening Meta AI (prevents region-block on Heroku US/EU IP).
  CHROME_LAUNCH_URL="$CHROME_START_URL"
  local profile_restored=0
  if restore_profile_before_chrome; then
    profile_restored=1
  fi
  if has_sticky_vpn_before_chrome; then
    echo "[entrypoint] Sticky VPN country detected; launching Chrome on about:blank until VPN reconnects."
    CHROME_LAUNCH_URL="about:blank"
  elif (( profile_restored == 1 )); then
    CHROME_LAUNCH_URL="$CHROME_START_URL"
  elif [[ -n "${DATABASE_URL:-}${POSTGRES_URL:-}${UPSTASH_REDIS_REST_URL:-}${SESSION_STORE_URL:-}${SESSION_BACKUP_ENC:-}${SESSION_SEED_JSON:-}${META_AI_COOKIES_JSON:-}" ]]; then
    CHROME_LAUNCH_URL="about:blank"
  fi

  # 5. Start real Google Chrome
  start_browser "$CHROME_LAUNCH_URL"

  # 6. Start FastAPI on Heroku's public $PORT (serves /chat, /health, /debug, /screenshot, /reset + proxies noVNC)
  local port_hex
  port_hex="$(printf '%04X' "$PORT")"
  CDP_URL="http://127.0.0.1:${CDP_PORT}" \
  NOVNC_BACKEND="http://127.0.0.1:${NOVNC_PORT}" \
  METAAI_URL="$CHROME_START_URL" \
  CHROME_PROFILE_DIR="$CHROME_PROFILE" \
  PYTHONPATH="/app" \
    /opt/venv/bin/uvicorn server:app --host 0.0.0.0 --port "$PORT" >/tmp/api.log 2>&1 &
  API_PID=$!
  if ! wait_for_port "fastapi-uvicorn" "$API_PID" "$port_hex"; then
    tail -n 40 /tmp/api.log >&2 2>/dev/null || true
    exit 1
  fi

  echo "[entrypoint] Ready: FastAPI+noVNC on port ${PORT} (noVNC=127.0.0.1:${NOVNC_PORT}, CDP=127.0.0.1:${CDP_PORT}, res=${VNC_RESOLUTION}, js_max=${CHROME_JS_MAX_MB}MB, auth=${auth_enabled}, watchdog=${MEMORY_LIMIT_MB}MB)."

  local over_count=0 last_restart="$SECONDS" used_mb=0
  while true; do
    sleep 3 &
    wait $! 2>/dev/null || true

    if ! kill -0 "$XVNC_PID" 2>/dev/null; then
      echo "[entrypoint] FATAL: Xtigervnc stopped unexpectedly." >&2
      tail -n 40 /tmp/xvnc.log >&2 2>/dev/null || true
      exit 1
    fi
    if ! kill -0 "$WS_PID" 2>/dev/null; then
      echo "[entrypoint] FATAL: novnc-proxy stopped unexpectedly." >&2
      tail -n 40 /tmp/proxy.log >&2 2>/dev/null || true
      exit 1
    fi
    if ! kill -0 "$API_PID" 2>/dev/null; then
      echo "[entrypoint] FATAL: FastAPI server stopped unexpectedly." >&2
      tail -n 40 /tmp/api.log >&2 2>/dev/null || true
      exit 1
    fi
    if ! kill -0 "$OPENBOX_PID" 2>/dev/null; then
      echo "[entrypoint] Openbox exited; restarting."
      wait "$OPENBOX_PID" 2>/dev/null || true
      openbox >/tmp/openbox.log 2>&1 &
      OPENBOX_PID=$!
    fi
    if [[ -z "${BROWSER_PID:-}" ]] || ! kill -0 "$BROWSER_PID" 2>/dev/null; then
      echo "[entrypoint] Google Chrome exited; restarting in 2s..."
      tail -n 20 /tmp/chrome.log >&2 2>/dev/null || true
      stop_browser
      sleep 2
      if has_sticky_vpn_before_chrome; then
        start_browser "about:blank"
      else
        start_browser "$CHROME_START_URL"
      fi
      over_count=0
      last_restart="$SECONDS"
      continue
    fi

    if (( MEMORY_LIMIT_MB > 0 )) && (( SECONDS - last_restart >= 20 )); then
      used_mb="$(get_dyno_mem_mb)"
      [[ "$used_mb" =~ ^[0-9]+$ ]] || used_mb=0
      if (( used_mb >= MEMORY_LIMIT_MB )); then
        over_count=$((over_count + 1))
        if (( over_count >= 2 )); then
          echo "[watchdog] Dyno RSS+swap ${used_mb}MB >= ${MEMORY_LIMIT_MB}MB — saving session & restarting Google Chrome to prevent Heroku R15."
          save_session_best_effort
          stop_browser
          save_profile_best_effort
          sleep 1
          if has_sticky_vpn_before_chrome; then
            start_browser "about:blank"
          else
            start_browser "$CHROME_START_URL"
          fi
          over_count=0
          last_restart="$SECONDS"
        fi
      else
        over_count=0
      fi
    fi
  done
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  main "$@"
fi
