// api_client.js - dict.html / saved.html 共用の HTTP ↔ 軽量 Native Messaging Bridge クライアント

(() => {
  "use strict";

  const DEFAULT_BACKEND_URL = "http://127.0.0.1:8000";
  const NATIVE_HOST = "com.manga_assistant.launcher";

  function formatErrorDetail(detail, fallback = "通信エラー") {
    if (typeof detail === "string") return detail || fallback;
    if (Array.isArray(detail)) {
      const parts = detail
        .map((it) => {
          if (typeof it === "string") return it;
          if (it && typeof it === "object") {
            const loc = Array.isArray(it.loc) ? it.loc.join(".") : "";
            const msg = it.msg || it.message || JSON.stringify(it);
            return loc ? `${loc}: ${msg}` : msg;
          }
          return String(it ?? "");
        })
        .filter(Boolean);
      return parts.join("; ") || fallback;
    }
    if (detail && typeof detail === "object") {
      return detail.message || detail.msg || JSON.stringify(detail);
    }
    return fallback;
  }

  function defaultEscapeHtml(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
  }

  function formatTranslatorLabel(model) {
    const m = String(model || "").trim();
    if (!m || m.toLowerCase().includes("plamo")) return "PLaMo 3";
    return m;
  }

  async function copyToClipboard(text) {
    const t = String(text || "");
    if (!t) return false;
    try {
      await navigator.clipboard.writeText(t);
      return true;
    } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = t;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      ta.remove();
      return ok;
    }
  }

  function renderLlmGuideHtml(errorMsg, guide, escapeFn = defaultEscapeHtml, opts = {}) {
    const esc = typeof escapeFn === "function" ? escapeFn : defaultEscapeHtml;
    const btnClass = opts.btnClass || "btn mini";
    const accentBtnClass = opts.accentBtnClass || "btn accent mini";
    const g = guide || {};
    const title = g.title || "LLM 機能を使うには初期設定が必要です";
    const summary = g.summary || "";
    const ollamaSteps = Array.isArray(g.ollama_steps) ? g.ollama_steps : [];
    const apiSteps = Array.isArray(g.api_steps) ? g.api_steps : [];
    const cmds = Array.isArray(g.commands) ? g.commands : [];
    const errLine = errorMsg && errorMsg !== summary
      ? `<div style="font-size:11px;color:#f5a69e;margin-bottom:6px;word-break:break-word">詳細: ${esc(errorMsg)}</div>`
      : "";
    const cmdHtml = cmds.length
      ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin:6px 0">${cmds.map((c) =>
          `<button type="button" class="${esc(btnClass)}" data-copy-cmd="${esc(c)}" title="コマンドをコピー">📋 ${esc(c)}</button>`
        ).join("")}</div>`
      : "";
    const olHtml = ollamaSteps.length
      ? `<div style="margin-top:6px"><strong style="color:#d4deee">方法A: Ollama (無料・ローカル)</strong><ul style="margin:3px 0 0;padding-left:18px;color:#9aa3b2">${ollamaSteps.map((s) => `<li>${esc(s)}</li>`).join("")}</ul>${cmdHtml}</div>`
      : "";
    const apHtml = apiSteps.length
      ? `<div style="margin-top:6px"><strong style="color:#d4deee">方法B: 外部 API (OpenAI / Gemini / Claude 等)</strong><ul style="margin:3px 0 0;padding-left:18px;color:#9aa3b2">${apiSteps.map((s) => `<li>${esc(s)}</li>`).join("")}</ul></div>`
      : "";

    return `
      <div style="padding:10px 12px;border-radius:8px;background:rgba(232,118,45,0.1);border:1px solid rgba(232,118,45,0.4);color:#e8eaed;font-size:12px;line-height:1.55">
        <div style="font-weight:700;color:#ffcaa0;margin-bottom:4px">⚠ ${esc(title)}</div>
        ${errLine}
        ${summary ? `<div style="color:#d3dbe7;margin-bottom:4px">${esc(summary)}</div>` : ""}
        ${olHtml}
        ${apHtml}
        <div style="margin-top:9px;display:flex;gap:8px;flex-wrap:wrap">
          <button type="button" class="${esc(accentBtnClass)}" data-open-options="1">⚙ LLM・API設定を開く</button>
        </div>
      </div>`;
  }

  function createClient(opts = {}) {
    const onStatusChange = typeof opts.onStatusChange === "function" ? opts.onStatusChange : null;

    let backendUrl = DEFAULT_BACKEND_URL;
    let transportMode = "offline"; // "http" | "native" | "offline"
    let lastHealth = null;
    let bridgePort = null;
    let bridgeInitPromise = null;
    let bridgeSeq = 0;
    const bridgePending = new Map();

    function notifyStatus() {
      if (onStatusChange) {
        try {
          onStatusChange({ mode: transportMode, backendUrl, health: lastHealth });
        } catch (_) {}
      }
    }

    function _clearBridge(errMsg, markOffline = false) {
      const port = bridgePort;
      bridgePort = null;
      bridgeInitPromise = null;
      if (port) {
        try { port.disconnect(); } catch (_) {}
      }
      for (const [, p] of bridgePending.entries()) {
        clearTimeout(p.timer);
        p.reject(new Error(errMsg || "Native Bridge 接続が終了しました"));
      }
      bridgePending.clear();
      if (markOffline && transportMode === "native") {
        transportMode = "offline";
        lastHealth = null;
        notifyStatus();
      }
    }

    function ensureNativeBridge() {
      if (bridgePort) return Promise.resolve(bridgePort);
      if (bridgeInitPromise) return bridgeInitPromise;
      if (!chrome.runtime?.connectNative) {
        return Promise.resolve(null);
      }
      bridgeInitPromise = new Promise((resolve) => {
        let port;
        try {
          port = chrome.runtime.connectNative(NATIVE_HOST);
        } catch (_) {
          bridgeInitPromise = null;
          resolve(null);
          return;
        }
        const initId = ++bridgeSeq;
        const initTimer = setTimeout(() => {
          bridgePending.delete(initId);
          _clearBridge("Native Bridge handshake timeout");
          resolve(null);
        }, 3000);

        bridgePending.set(initId, {
          resolve: (resp) => {
            clearTimeout(initTimer);
            if (resp && resp.ok) {
              bridgePort = port;
              resolve(port);
            } else {
              _clearBridge("bridge_init failed");
              resolve(null);
            }
          },
          reject: () => {
            clearTimeout(initTimer);
            resolve(null);
          },
          timer: initTimer,
        });

        port.onMessage.addListener((msg) => {
          const id = msg?.id;
          if (id !== undefined && bridgePending.has(id)) {
            const entry = bridgePending.get(id);
            bridgePending.delete(id);
            clearTimeout(entry.timer);
            entry.resolve(msg);
          }
        });

        port.onDisconnect.addListener(() => {
          const msg = chrome.runtime.lastError?.message || "disconnected";
          _clearBridge(msg, true);
        });

        try {
          port.postMessage({ id: initId, action: "bridge_init" });
        } catch (_) {
          clearTimeout(initTimer);
          _clearBridge("postMessage failed");
          resolve(null);
        }
      });
      return bridgeInitPromise;
    }

    async function bridgeCall(action, payload = {}, timeoutMs = 15000) {
      const port = await ensureNativeBridge();
      if (!port) {
        throw new Error("軽量辞書ブリッジ (install_autostart.bat) に接続できません");
      }
      const id = ++bridgeSeq;
      return await new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          bridgePending.delete(id);
          reject(new Error(`ブリッジ応答タイムアウト (${action})`));
        }, timeoutMs);
        bridgePending.set(id, {
          resolve: (resp) => {
            clearTimeout(timer);
            if (resp && resp.ok) {
              resolve({ ok: true, status: 200, data: resp.data });
            } else {
              resolve({
                ok: false,
                status: 503,
                data: {
                  detail: resp?.error || "Bridge error",
                  setup_guide: resp?.setup_guide || null,
                },
              });
            }
          },
          reject: (err) => {
            clearTimeout(timer);
            reject(err);
          },
          timer,
        });
        try {
          port.postMessage({ id, action, ...payload });
        } catch (e) {
          clearTimeout(timer);
          bridgePending.delete(id);
          _clearBridge(String(e?.message || e), true);
          reject(e);
        }
      });
    }

    async function refreshStatus() {
      try {
        const cfg = await chrome.storage.sync.get({ backendUrl: DEFAULT_BACKEND_URL });
        backendUrl = String(cfg.backendUrl || DEFAULT_BACKEND_URL)
          .replace(/\/+$/, "")
          .replace(/^http:\/\/localhost\b/i, "http://127.0.0.1");
        const res = await fetch(`${backendUrl}/health`, { signal: AbortSignal.timeout(1200) });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const health = await res.json();
        transportMode = "http";
        lastHealth = health;
        notifyStatus();
        return { mode: transportMode, backendUrl, health };
      } catch (_) {
        try {
          const pingRes = await bridgeCall("ping", {}, 3000);
          if (pingRes && pingRes.ok) {
            transportMode = "native";
            lastHealth = null;
            notifyStatus();
            return { mode: transportMode, backendUrl, health: null };
          }
        } catch (_) {}
        transportMode = "offline";
        lastHealth = null;
        notifyStatus();
        return { mode: transportMode, backendUrl, health: null };
      }
    }

    function _buildHttpRequest(kind, payload, timeoutMs) {
      const opt = { signal: AbortSignal.timeout(timeoutMs) };
      const jsonPost = (path, bodyObj) => ({
        url: `${backendUrl}${path}`,
        opt: {
          ...opt,
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(bodyObj),
        },
      });

      if (kind === "dict_suggest") {
        return {
          url: `${backendUrl}/dict/suggest?q=${encodeURIComponent(payload.q || "")}&limit=${encodeURIComponent(payload.limit || 10)}`,
          opt,
        };
      }
      if (kind === "dict_entry") {
        return {
          url: `${backendUrl}/dict/entry?word=${encodeURIComponent(payload.word || "")}`,
          opt,
        };
      }
      if (kind === "llm_status") {
        return { url: `${backendUrl}/llm/status`, opt };
      }
      if (kind === "dict_lookup") {
        return jsonPost("/lookup", {
          word: payload.word || "",
          context: payload.context || "",
        });
      }
      if (kind === "analyze_text") {
        return jsonPost("/analyze_text", {
          text: payload.text || "",
          min_level: payload.min_level || "B1",
          region_id: payload.region_id ?? 0,
          show_basic_grammar: payload.show_basic_grammar ?? null,
        });
      }
      if (kind === "translate") {
        return jsonPost("/translate", {
          region_id: payload.region_id ?? 0,
          text: payload.text || "",
          context: payload.context || "",
          form: payload.form || "plain",
          target_lang: payload.target_lang || "ja",
        });
      }
      if (kind === "ask") {
        return jsonPost("/ask", {
          region_id: payload.region_id ?? 0,
          request_id: payload.request_id || "",
          text: payload.text || "",
          question: payload.question || "",
          context: payload.context || "",
          translation: payload.translation || "",
          history: payload.history || [],
        });
      }
      if (kind === "cancel_ask") {
        return jsonPost("/ask/cancel", { request_id: payload.request_id || "" });
      }
      if (kind === "dict_examples") {
        return jsonPost("/dict/examples", payload);
      }
      return null;
    }

    async function call(kind, payload = {}, { timeoutMs = 15000 } = {}) {
      if (transportMode === "http") {
        const req = _buildHttpRequest(kind, payload, timeoutMs);
        if (req) {
          try {
            const res = await fetch(req.url, req.opt);
            const data = await res.json().catch(() => ({}));
            if (!res.ok && data && typeof data === "object" && data.detail !== undefined && typeof data.detail !== "string") {
              data.detail = formatErrorDetail(data.detail, `HTTP ${res.status}`);
            }
            return { ok: res.ok, status: res.status, data };
          } catch (_) {
            // HTTP が落ちていた場合のみ Native Bridge へフォールバック
          }
        }
      }
      const r = await bridgeCall(kind, payload, timeoutMs);
      if (transportMode !== "native") {
        transportMode = "native";
        lastHealth = null;
        notifyStatus();
      }
      return r;
    }

    return {
      getMode: () => transportMode,
      getBackendUrl: () => backendUrl,
      refreshStatus,
      call,
      disconnect: () => _clearBridge("disconnected", false),
    };
  }

  window.MraApiClient = {
    createClient,
    formatTranslatorLabel,
    renderLlmGuideHtml,
    copyToClipboard,
  };
})();
