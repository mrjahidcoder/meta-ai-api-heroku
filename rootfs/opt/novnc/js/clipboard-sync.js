(function () {
  "use strict";

  const API_URL = "/api/clipboard";
  const REQUEST_TIMEOUT_MS = 2000;
  const FRESH_PUSH_MS = 400;
  const XK_CONTROL_L = 0xffe3;
  const XK_SHIFT_L = 0xffe1;
  const XK_V_LOWER = 0x0076;
  const XK_V_UPPER = 0x0056;

  let authHeader = null; // Kept in memory only, cleared on password prompt / 401
  let authRequired = false;
  let lastSynced = null;
  let lastPullAt = 0;
  let pushInFlight = null;
  let pullTimer = null;
  let permissionDenied = false;
  let readPermState = "unknown"; // granted | prompt | denied | unsupported | unknown
  let ctrlHeld = false;
  let shiftHeld = false;
  let recentModAt = 0;

  function encodeAuth(pass) {
    const trimmed = String(pass || "").slice(0, 64);
    if (!trimmed) return null;
    const bytes = new TextEncoder().encode(trimmed);
    let bin = "";
    for (let i = 0; i < bytes.length; i++) {
      bin += String.fromCharCode(bytes[i]);
    }
    return btoa(bin);
  }

  function isConnected() {
    const rfbReady = Boolean(
      window.UI &&
        UI.rfb &&
        (UI.rfb_state === "normal" || UI.rfb._rfb_state === "normal")
    );
    if (!rfbReady) return false;
    return authRequired ? Boolean(authHeader) : true;
  }

  function isModalOpen() {
    return Boolean(window.$ && $(".modal.in, .modal.show").length > 0);
  }

  function setStatus(text, isError) {
    const el = document.getElementById("clipboardStatus");
    if (el) {
      el.textContent = text;
      el.className = isError ? "text-danger small" : "text-muted small";
    }
    const btn = document.getElementById("clipboardModalButton");
    if (btn) {
      btn.setAttribute("title", "Clipboard (UTF-8) — " + text);
    }
  }

  async function apiFetch(method, bodyObj) {
    if (authRequired && !authHeader) return { ok: false, status: 0, data: null };
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), REQUEST_TIMEOUT_MS);
    try {
      const headers = { "X-Clipboard-Sync": "1" };
      if (authHeader) {
        headers["X-Clipboard-Auth"] = authHeader;
      }
      const opts = { method, headers, cache: "no-store", signal: ctrl.signal };
      if (bodyObj !== undefined) {
        headers["Content-Type"] = "application/json; charset=utf-8";
        opts.body = JSON.stringify(bodyObj);
      }
      const res = await fetch(API_URL, opts);
      let data = null;
      try {
        data = await res.json();
      } catch (_) {
        data = null;
      }
      if (res.status === 401) {
        authHeader = null;
        authRequired = true;
      }
      return { ok: res.ok, status: res.status, data };
    } catch (_) {
      return { ok: false, status: 0, data: null };
    } finally {
      clearTimeout(timer);
    }
  }

  async function pushText(text) {
    if (!isConnected()) return false;
    const res = await apiFetch("POST", { text });
    if (res.ok) {
      lastSynced = text;
      lastPullAt = Date.now();
      const box = document.getElementById("clipboard_content");
      if (box && document.activeElement !== box) {
        box.value = text;
      }
      setStatus("Auto-sync active (UTF-8).", false);
      return true;
    }
    if (res.status === 413) {
      setStatus("Text too large (max 256 KB).", true);
    }
    return false;
  }

  function syncLocalToRemote() {
    if (!isConnected()) return Promise.resolve(false);
    if (!navigator.clipboard || typeof navigator.clipboard.readText !== "function") {
      setStatus("Use this box to paste UTF-8 text (browser blocks direct read).", false);
      return Promise.resolve(false);
    }
    if (pushInFlight) return pushInFlight;

    pushInFlight = (async () => {
      let text;
      try {
        text = await navigator.clipboard.readText();
        permissionDenied = false;
      } catch (err) {
        if (err && (err.name === "NotAllowedError" || err.name === "SecurityError")) {
          permissionDenied = true;
          setStatus("Allow clipboard permission in browser for instant Ctrl+V (or use this box).", false);
        }
        return false;
      }
      if (typeof text !== "string") return false;
      if (text === lastSynced) {
        lastPullAt = Date.now();
        return true;
      }
      return pushText(text);
    })().finally(() => {
      pushInFlight = null;
    });

    return pushInFlight;
  }

  async function syncRemoteToLocal(opts) {
    const updateBox = Boolean(opts && opts.updateBox);
    if (!isConnected()) return "";
    if (pushInFlight && !updateBox) return "";

    const res = await apiFetch("GET");
    if (!res.ok || !res.data || typeof res.data.text !== "string") return "";
    const text = res.data.text;

    const box = document.getElementById("clipboard_content");
    if (box && (updateBox || document.activeElement !== box)) {
      box.value = text;
    }

    if (text !== "" && text !== lastSynced) {
      lastSynced = text;
      if (
        navigator.clipboard &&
        typeof navigator.clipboard.writeText === "function" &&
        document.hasFocus()
      ) {
        try {
          await navigator.clipboard.writeText(text);
          setStatus("Synced from Chrome to PC (UTF-8).", false);
        } catch (_) {
          setStatus("Copied inside Chrome — open this box and click Copy to PC.", false);
        }
      }
    }
    return text;
  }

  function schedulePull(delayMs) {
    if (!isConnected()) return;
    if (pullTimer) clearTimeout(pullTimer);
    pullTimer = setTimeout(() => {
      pullTimer = null;
      syncRemoteToLocal();
    }, delayMs);
  }

  function sendPasteKeys(wantShift) {
    if (!isConnected() || typeof UI.rfb.sendKey !== "function") return;
    const needCtrl = !ctrlHeld;
    const needShift = wantShift && !shiftHeld;
    if (needCtrl) UI.rfb.sendKey(XK_CONTROL_L, true);
    if (needShift) UI.rfb.sendKey(XK_SHIFT_L, true);
    const vSym = wantShift ? XK_V_UPPER : XK_V_LOWER;
    UI.rfb.sendKey(vSym, true);
    UI.rfb.sendKey(vSym, false);
    if (needShift) UI.rfb.sendKey(XK_SHIFT_L, false);
    if (needCtrl) UI.rfb.sendKey(XK_CONTROL_L, false);
  }

  function isKey(e, letter, code) {
    return e.code === code || (typeof e.key === "string" && e.key.toLowerCase() === letter);
  }

  function capturePasswordInput() {
    const input = document.getElementById("vnc_password");
    if (input && input.value) {
      authHeader = encodeAuth(input.value);
    }
  }

  function bindModalHandlers() {
    if (!window.$) return;

    $("#SubmitClipboardButton")
      .off("click")
      .on("click", async function () {
        const box = document.getElementById("clipboard_content");
        const text = box ? box.value : "";
        const ok = await pushText(text);
        if (ok) {
          $("#clipboardModal").modal("hide");
        } else {
          setStatus("Failed to sync clipboard. Check connection.", true);
        }
      });

    $("#ClearClipboardButton")
      .off("click")
      .on("click", async function () {
        const box = document.getElementById("clipboard_content");
        if (box) {
          box.value = "";
          box.focus();
        }
        await pushText("");
      });

    $("#CopyClipboardButton")
      .off("click")
      .on("click", async function () {
        const box = document.getElementById("clipboard_content");
        const text = box ? box.value : "";
        if (!text) return;
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(text);
            setStatus("Copied to PC clipboard (UTF-8).", false);
            return;
          }
        } catch (_) {}
        if (box) {
          box.focus();
          box.select();
          try {
            document.execCommand("copy");
            setStatus("Copied to PC clipboard.", false);
          } catch (_) {
            setStatus("Select the text above and press Ctrl+C.", false);
          }
        }
      });

    $("#clipboardModal")
      .off("shown.bs.modal.utf8")
      .on("shown.bs.modal.utf8", function () {
        syncRemoteToLocal({ updateBox: true });
      });
  }

  function init() {
    if (!window.UI || !window.$) return;

    const submitPassBtn = document.getElementById("SubmitPasswordButton");
    if (submitPassBtn) {
      submitPassBtn.addEventListener("click", capturePasswordInput, true);
    }
    const passInput = document.getElementById("vnc_password");
    if (passInput) {
      passInput.addEventListener(
        "keydown",
        function (e) {
          if (e.key === "Enter" || e.keyCode === 13) capturePasswordInput();
        },
        true
      );
    }
    if (UI.password) {
      authHeader = encodeAuth(UI.password);
    }

    if (UI.rfbPasswordRequiredCallbacks) {
      UI.rfbPasswordRequiredCallbacks.add(function () {
        authHeader = null;
        authRequired = true;
        lastSynced = null;
      });
    }

    if (navigator.permissions && typeof navigator.permissions.query === "function") {
      navigator.permissions
        .query({ name: "clipboard-read" })
        .then(function (status) {
          readPermState = status.state;
          permissionDenied = status.state === "denied";
          status.onchange = function () {
            readPermState = status.state;
            permissionDenied = status.state === "denied";
          };
        })
        .catch(function () {
          readPermState = "unsupported";
        });
    } else {
      readPermState = "unsupported";
    }

    if (UI.rfbUpdateStateCallbacks) {
      UI.rfbUpdateStateCallbacks.add(function (_rfb, state) {
        if (state === "normal") {
          setTimeout(function () {
            if (UI.rfb && typeof UI.rfb.set_onClipboard === "function") {
              UI.rfb.set_onClipboard(function () {});
            }
            bindModalHandlers();
            if (readPermState === "granted") {
              syncLocalToRemote();
            }
          }, 0);
        } else if (state === "disconnected" || state === "failed") {
          lastSynced = null;
          ctrlHeld = false;
          shiftHeld = false;
        }
      });
    }

    bindModalHandlers();

    // Sync PC -> remote silently when granted (avoids Firefox paste popup on every click)
    window.addEventListener("focus", function () {
      if (isConnected() && !isModalOpen() && readPermState === "granted") {
        syncLocalToRemote();
      }
    });

    const canvas = document.getElementById("rfbScreen");
    if (canvas) {
      canvas.addEventListener("pointerdown", function (e) {
        if (!isConnected() || isModalOpen()) return;
        const isRightClick = e.button === 2;
        if (readPermState === "granted" || (isRightClick && readPermState !== "unsupported" && !permissionDenied)) {
          syncLocalToRemote();
        }
      });
      canvas.addEventListener("mouseup", function () {
        if (isConnected() && !isModalOpen()) {
          schedulePull(180);
        }
      });
    }

    window.addEventListener("blur", function () {
      ctrlHeld = false;
      shiftHeld = false;
    });

    // Capture Ctrl/Cmd+V for instant pre-sync, works even on Bangla keyboard layout
    window.addEventListener(
      "keydown",
      function (e) {
        if (e.key === "Control") ctrlHeld = true;
        if (e.key === "Shift") shiftHeld = true;
        if (e.ctrlKey || e.metaKey) recentModAt = Date.now();

        if (!isConnected() || isModalOpen()) return;
        const mod = (e.ctrlKey || e.metaKey) && !e.altKey;
        if (!mod || e.repeat) return;

        if (isKey(e, "v", "KeyV")) {
          if (
            navigator.clipboard &&
            typeof navigator.clipboard.readText === "function" &&
            !permissionDenied &&
            Date.now() - lastPullAt >= FRESH_PUSH_MS
          ) {
            e.preventDefault();
            e.stopImmediatePropagation();
            const wantShift = Boolean(e.shiftKey);
            syncLocalToRemote().finally(function () {
              sendPasteKeys(wantShift);
            });
          } else if (e.metaKey && !e.ctrlKey) {
            // Map Cmd+V on macOS to Ctrl+V for remote Linux Chrome
            e.preventDefault();
            e.stopImmediatePropagation();
            sendPasteKeys(Boolean(e.shiftKey));
          }
        }
      },
      true
    );

    // Pull remote -> PC after Ctrl/Cmd+C or Ctrl/Cmd+X inside Chrome
    window.addEventListener(
      "keyup",
      function (e) {
        if (e.key === "Control") ctrlHeld = false;
        if (e.key === "Shift") shiftHeld = false;

        if (!isConnected() || isModalOpen()) return;
        const hadMod = e.ctrlKey || e.metaKey || Date.now() - recentModAt < 350;
        if (hadMod && (isKey(e, "c", "KeyC") || isKey(e, "x", "KeyX"))) {
          schedulePull(100);
        }
      },
      true
    );
  }

  if (window.$) {
    $(document).ready(init);
  } else {
    window.addEventListener("DOMContentLoaded", init);
  }
})();
