// background.js - Service Worker (Manifest V3)
//
// 役割:
//   1. ホットキー (Alt+Q / Alt+S / Alt+W / Alt+D) ・ポップアップ操作の受付
//   2. バックエンド未起動時は Chrome Native Messaging 経由で自動起動 (黒い窓なし)
//   3. 画面キャプチャ → ローカルバックエンド通信 → 結果を content.js へ返却

const DEFAULT_BACKEND = "http://127.0.0.1:8000";
const NATIVE_HOST = "com.manga_assistant.launcher";
const STARTUP_TIMEOUT_MS = 90000;

let activeStartup = null;
const analyzingTabs = new Set();
const activeAskControllers = new Map();

async function getBackendUrl() {
  const { backendUrl } = await chrome.storage.sync.get("backendUrl");
  return (backendUrl || DEFAULT_BACKEND).replace(/\/+$/, "");
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function setStartupSession(data) {
  try {
    if (chrome.storage?.session) {
      await chrome.storage.session.set({ serverStartup: data });
    }
  } catch (_) {}
}

async function clearStartupSession() {
  try {
    if (chrome.storage?.session) {
      await chrome.storage.session.remove("serverStartup");
    }
  } catch (_) {}
}

async function getStartupSession() {
  try {
    if (chrome.storage?.session) {
      const { serverStartup } = await chrome.storage.session.get("serverStartup");
      return serverStartup || null;
    }
  } catch (_) {}
  return null;
}

async function ensureContentScript(tabId) {
  await chrome.scripting.executeScript({
    target: { tabId },
    files: ["content.js"],
  });
}

async function sendToTab(tabId, message) {
  try {
    return await chrome.tabs.sendMessage(tabId, message);
  } catch (e) {
    console.warn("sendMessage failed:", e);
  }
}

async function getActiveTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab;
}

// ============================================================
// Native Messaging によるバックエンド自動起動・停止
// ============================================================

async function checkHealth(backend, timeoutMs = 1000) {
  try {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    const res = await fetch(`${backend}/health`, { signal: ctrl.signal });
    clearTimeout(timer);
    if (!res.ok) return null;
    return await res.json();
  } catch (_) {
    return null;
  }
}

function sendNative(message) {
  return new Promise((resolve, reject) => {
    try {
      chrome.runtime.sendNativeMessage(NATIVE_HOST, message, (resp) => {
        if (chrome.runtime.lastError) {
          reject(new Error(chrome.runtime.lastError.message));
        } else {
          resolve(resp);
        }
      });
    } catch (e) {
      reject(e);
    }
  });
}

function _isStageReady(health, requireOcr) {
  if (!health || health.status !== "ok") return false;
  return requireOcr ? !!health.ocr_ready : !!(health.detect_ready ?? health.model_loaded);
}

async function _killAndFormatError(prefix) {
  const killResp = await sendNative({ action: "kill" }).catch(() => null);
  const tail = (killResp?.log_tail || "").trim();
  const tailLines = tail ? tail.split(/\r?\n/).slice(-3).join(" / ") : "";
  return tailLines ? `${prefix} (ログ末尾: ${tailLines})` : prefix;
}

function _startBackgroundMonitor(backend, host, port, idleTimeoutMin, needNativeStart, tabId, requireOcr) {
  let resolveDetect;
  let resolveOcr;
  const detectPromise = new Promise((r) => { resolveDetect = r; });
  const ocrPromise = new Promise((r) => { resolveOcr = r; });

  const state = {
    startedAt: Date.now(),
    stage: "Python プロセス起動中...",
    aborted: false,
    detectResolved: false,
    ocrResolved: false,
    detectTabIds: new Set(tabId && !requireOcr ? [tabId] : []),
    ocrTabIds: new Set(tabId && requireOcr ? [tabId] : []),
    detectPromise,
    ocrPromise,
    backend,
    host,
    port,
  };
  activeStartup = state;

  const finishDetect = (res) => {
    if (!state.detectResolved) {
      state.detectResolved = true;
      resolveDetect(res);
    }
  };
  const finishAll = (res) => {
    finishDetect(res);
    if (!state.ocrResolved) {
      state.ocrResolved = true;
      resolveOcr(res);
    }
    if (activeStartup === state) {
      activeStartup = null;
    }
    clearStartupSession();
  };
  const notify = async (stageText) => {
    state.stage = stageText;
    const elapsedSec = Math.max(0, Math.floor((Date.now() - state.startedAt) / 1000));
    await setStartupSession({
      active: true,
      startedAt: state.startedAt,
      stage: stageText,
      detectReady: state.detectResolved,
    });
    const toastMsg = `サーバー起動中 (${elapsedSec}s): ${stageText}`;
    const targets = new Set([
      ...(state.detectResolved ? [] : state.detectTabIds),
      ...(state.ocrResolved ? [] : state.ocrTabIds),
    ]);
    for (const tid of targets) {
      sendToTab(tid, { type: "MRA_STATUS", text: toastMsg });
    }
  };

  (async () => {
    await notify(needNativeStart ? "Python プロセスを起動中..." : "サーバーのモデル読込中...");
    if (needNativeStart) {
      try {
        const resp = await sendNative({ action: "start", host, port, idle_timeout_min: idleTimeoutMin });
        if (!resp || !resp.ok) {
          finishAll({ ok: false, error: resp?.error || "自動起動に失敗しました" });
          return;
        }
      } catch (e) {
        const em = String(e?.message || e);
        finishAll({
          ok: false,
          error:
            "サーバーに接続できません。自動起動を使うには install_autostart.bat を1回実行してください" +
            ` (または start_server.bat で手動起動 / ${em})`,
        });
        return;
      }
    }

    while (Date.now() - state.startedAt < STARTUP_TIMEOUT_MS) {
      if (state.aborted) {
        finishAll({ ok: false, error: "サーバー起動を中止しました" });
        return;
      }
      await sleep(400);
      if (state.aborted) {
        finishAll({ ok: false, error: "サーバー起動を中止しました" });
        return;
      }
      const cur = await checkHealth(backend, 1200);
      if (!cur) {
        await notify("Python プロセス起動中...");
        continue;
      }
      if (cur.state === "error") {
        const msg = await _killAndFormatError(`サーバー起動エラー: ${cur.error || cur.stage || "不明"}`);
        finishAll({ ok: false, error: msg });
        return;
      }
      if (_isStageReady(cur, false) && !state.detectResolved) {
        finishDetect({ ok: true, health: cur });
      }
      await notify(cur.stage || (cur.ocr_ready ? "準備完了" : "モデル読込中..."));
      if (_isStageReady(cur, true)) {
        finishAll({ ok: true, health: cur });
        return;
      }
    }

    const timeoutMsg = await _killAndFormatError(
      `サーバー起動がタイムアウト (${Math.round(STARTUP_TIMEOUT_MS / 1000)}秒) したため自動終了しました`,
    );
    finishAll({ ok: false, error: timeoutMsg });
  })();

  return state;
}

async function ensureBackendRunning(tabId, backend, { requireOcr = false } = {}) {
  const h = await checkHealth(backend, 900);
  if (_isStageReady(h, requireOcr)) {
    if (h?.ocr_ready) {
      await clearStartupSession();
    }
    return { ok: true, health: h };
  }

  let parsed;
  try {
    parsed = new URL(backend);
  } catch (_) {
    return { ok: false, error: `バックエンドURLが不正です: ${backend}` };
  }
  const host = parsed.hostname || "127.0.0.1";
  const port = parseInt(parsed.port || "8000", 10);

  if (activeStartup && !activeStartup.aborted) {
    if (tabId) {
      if (requireOcr) activeStartup.ocrTabIds.add(tabId);
      else if (!activeStartup.detectResolved) activeStartup.detectTabIds.add(tabId);
      const elapsedSec = Math.max(0, Math.floor((Date.now() - activeStartup.startedAt) / 1000));
      await sendToTab(tabId, { type: "MRA_STATUS", text: `サーバー起動中 (${elapsedSec}s): ${activeStartup.stage}` });
    }
    return await (requireOcr ? activeStartup.ocrPromise : activeStartup.detectPromise);
  }

  const { idleTimeoutMin } = await chrome.storage.sync.get("idleTimeoutMin");
  const idle = idleTimeoutMin !== undefined ? Number(idleTimeoutMin) : 10;
  const state = _startBackgroundMonitor(backend, host, port, idle, !h, tabId, requireOcr);
  return await (requireOcr ? state.ocrPromise : state.detectPromise);
}

async function stopServer() {
  if (activeStartup) {
    activeStartup.aborted = true;
  }
  await clearStartupSession();
  const backend = await getBackendUrl();
  let gracefulOk = false;
  try {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 1500);
    const res = await fetch(`${backend}/shutdown`, { method: "POST", signal: ctrl.signal });
    clearTimeout(timer);
    gracefulOk = res.ok;
  } catch (_) {}

  await sleep(400);
  const stillUp = await checkHealth(backend, 600);
  if (stillUp || !gracefulOk) {
    await sendNative({ action: "kill" }).catch(() => null);
  }
  try {
    const tab = await getActiveTab();
    if (tab?.id && /^https?:/.test(tab.url || "")) {
      await sendToTab(tab.id, { type: "MRA_CLEAR", silent: true });
    }
  } catch (_) {}
  return { ok: true };
}

async function getPopupStatus() {
  const backend = await getBackendUrl();
  const health = await checkHealth(backend, 1100);
  const sessionStartup = await getStartupSession();
  const startupInfo = activeStartup
    ? { active: true, startedAt: activeStartup.startedAt, stage: activeStartup.stage, detectReady: activeStartup.detectResolved }
    : (sessionStartup?.active ? sessionStartup : null);

  if (health) {
    if (health.ocr_ready || health.state === "error") {
      await clearStartupSession();
    }
    return { ok: true, health, startup: startupInfo, nativeStatus: null };
  }

  let host = "127.0.0.1";
  let port = 8000;
  try {
    const u = new URL(backend);
    host = u.hostname || host;
    port = parseInt(u.port || "8000", 10);
  } catch (_) {}
  const nativeStatus = await sendNative({ action: "status", host, port }).catch(() => null);
  return { ok: true, health: null, startup: startupInfo, nativeStatus };
}

async function getServerLogs(lines = 60) {
  const n = Math.max(1, Math.min(Number(lines) || 60, 200));
  const backend = await getBackendUrl();
  try {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 1500);
    const res = await fetch(`${backend}/logs?lines=${n}`, { signal: ctrl.signal });
    clearTimeout(timer);
    if (res.ok) {
      const data = await res.json();
      return { ok: true, text: data?.text || "", source: "server" };
    }
  } catch (_) {}

  let host = "127.0.0.1";
  let port = 8000;
  try {
    const u = new URL(backend);
    host = u.hostname || host;
    port = parseInt(u.port || "8000", 10);
  } catch (_) {}
  const st = await sendNative({ action: "status", host, port, log_lines: n }).catch(() => null);
  return { ok: !!st?.ok, text: st?.log_tail || "", source: "file" };
}

// ============================================================
// Phase 1: 吹き出し検出
// ============================================================

async function analyze(tab) {
  if (!tab || !tab.id) return;
  if (!/^https?:/.test(tab.url || "")) return;
  if (analyzingTabs.has(tab.id)) return;
  analyzingTabs.add(tab.id);

  try {
    await ensureContentScript(tab.id);

    const backend = await getBackendUrl();
    const ready = await ensureBackendRunning(tab.id, backend, { requireOcr: false });
    if (!ready.ok) {
      await sendToTab(tab.id, { type: "MRA_ERROR", text: ready.error });
      return;
    }

    // 前回のオーバーレイ・ポップアップ・トーストを消してからキャプチャ
    await sendToTab(tab.id, { type: "MRA_CLEAR", silent: true });
    await sleep(120);

    const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, { format: "png" });
    await sendToTab(tab.id, { type: "MRA_STATUS", text: "解析中..." });

    const stored = await chrome.storage.sync.get(["detectMode", "debugMode"]);
    const mode = stored.detectMode || "bubble";
    const debugMode = !!stored.debugMode;
    const confKey = `detectConf_${mode}`;
    const confData = await chrome.storage.sync.get(confKey);
    const conf = confData[confKey] !== undefined ? confData[confKey] : 0.35;

    const res = await fetch(`${backend}/analyze`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        image: dataUrl,
        include_crops: true,
        mode,
        conf,
      }),
    });
    if (!res.ok) {
      throw new Error(`バックエンドがエラーを返しました (HTTP ${res.status})`);
    }
    const result = await res.json();
    await sendToTab(tab.id, { type: "MRA_RESULT", result, debugMode });
  } catch (e) {
    const backend = await getBackendUrl();
    const msg = String(e).includes("Failed to fetch")
      ? `バックエンド (${backend}) に接続できません。`
      : String(e);
    await sendToTab(tab.id, { type: "MRA_ERROR", text: msg });
  } finally {
    analyzingTabs.delete(tab.id);
  }
}

// ============================================================
// ドラッグ矩形選択 (枠外テキスト救済: Alt+S)
// ============================================================

async function startSelectRegion(tab) {
  if (!tab || !tab.id) return;
  if (!/^https?:/.test(tab.url || "")) return;
  try {
    await ensureContentScript(tab.id);
    await sendToTab(tab.id, { type: "MRA_START_SELECT" });
  } catch (e) {
    console.warn(e);
  }
}

async function waitUntilOcrReady(tabId, backend, regionId) {
  let h = await checkHealth(backend, 900);
  if (h?.ocr_ready) {
    return { ok: true, health: h };
  }

  const waitStartedAt = Date.now();
  let ensureDone = false;
  let ensureResult = null;
  let ensurePromise = null;

  if (!h) {
    await sendToTab(tabId, {
      type: "MRA_WORDS_STATUS",
      data: {
        region_id: regionId,
        state: "starting",
        stage: "サーバーを起動中...",
        uptime_sec: 0,
        ocr_ready: false,
      },
    });
    ensurePromise = ensureBackendRunning(tabId, backend, { requireOcr: true }).then((r) => {
      ensureDone = true;
      ensureResult = r;
      return r;
    });
  }

  while (Date.now() - waitStartedAt < STARTUP_TIMEOUT_MS) {
    if (ensureDone) {
      if (!ensureResult?.ok) {
        return { ok: false, error: ensureResult?.error || "サーバー起動に失敗しました" };
      }
      await sendToTab(tabId, {
        type: "MRA_WORDS_STATUS",
        data: { region_id: regionId, state: "ready", stage: "文字認識・解析中...", ocr_ready: true },
      });
      return { ok: true, health: ensureResult.health };
    }

    const cur = h || (await checkHealth(backend, 1200));
    h = null;
    const localSec = Math.max(0, Math.round((Date.now() - waitStartedAt) / 1000));
    if (!cur) {
      if (!ensurePromise) {
        return { ok: false, error: "バックエンドサーバーが停止しています。" };
      }
      await sendToTab(tabId, {
        type: "MRA_WORDS_STATUS",
        data: {
          region_id: regionId,
          state: "starting",
          stage: activeStartup?.stage || "Python プロセス起動中...",
          uptime_sec: localSec,
          ocr_ready: false,
        },
      });
      await sleep(500);
      continue;
    }

    if (cur.state === "error" || cur.error) {
      return { ok: false, error: `サーバー起動エラー: ${cur.error || cur.stage || "不明"}` };
    }
    if (cur.ocr_ready) {
      await sendToTab(tabId, {
        type: "MRA_WORDS_STATUS",
        data: { region_id: regionId, state: "ready", stage: "文字認識・解析中...", ocr_ready: true },
      });
      return { ok: true, health: cur };
    }

    await sendToTab(tabId, {
      type: "MRA_WORDS_STATUS",
      data: {
        region_id: regionId,
        state: cur.state || "detect_ready",
        stage: cur.stage || "OCR・辞書モデル読込中...",
        uptime_sec: Math.max(localSec, Math.round(cur.uptime_sec ?? 0)),
        ocr_ready: false,
      },
    });
    await sleep(500);
  }

  return {
    ok: false,
    error: `OCR モデルの準備待機がタイムアウトしました (${Math.round(STARTUP_TIMEOUT_MS / 1000)}秒)`,
  };
}

async function analyzeSelectedRect(tab, payload) {
  if (!tab || !tab.id) return;
  try {
    const backend = await getBackendUrl();
    const ready = await waitUntilOcrReady(tab.id, backend, payload.region_id);
    if (!ready.ok) {
      await sendToTab(tab.id, {
        type: "MRA_WORDS",
        data: { region_id: payload.region_id, text: "", words: [], phrasal_verbs: [], held: [], error: ready.error },
      });
      return;
    }

    await sleep(60);
    const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, { format: "png" });
    const st = await chrome.storage.sync.get(["minLevel", "showBasicGrammar"]);
    const minLevel = st.minLevel || "B1";

    const res = await fetch(`${backend}/words`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        crop: dataUrl,
        region_id: payload.region_id,
        min_level: minLevel,
        rect: payload.normRect,
        show_basic_grammar: st.showBasicGrammar ? true : null,
      }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    data.min_level = minLevel;
    await sendToTab(tab.id, { type: "MRA_WORDS", data });
  } catch (e) {
    await sendToTab(tab.id, {
      type: "MRA_WORDS",
      data: { region_id: payload.region_id, text: "", words: [], phrasal_verbs: [], held: [], error: String(e) },
    });
  }
}

async function clearOverlay(tab) {
  if (!tab || !tab.id) return;
  if (!/^https?:/.test(tab.url || "")) return;
  try {
    await ensureContentScript(tab.id);
    await sendToTab(tab.id, { type: "MRA_CLEAR" });
  } catch (e) {
    console.warn(e);
  }
}

async function toggleMode(tab) {
  if (!tab || !tab.id) tab = await getActiveTab();
  if (!tab || !tab.id) return;
  if (!/^https?:/.test(tab.url || "")) return;

  const { detectMode } = await chrome.storage.sync.get("detectMode");
  const newMode = (detectMode === "bubble" || !detectMode) ? "text" : "bubble";
  await chrome.storage.sync.set({ detectMode: newMode });

  const modeName = newMode === "text" ? "全テキスト (枠外含む)" : "吹き出しのみ";
  try {
    await ensureContentScript(tab.id);
    await sendToTab(tab.id, { type: "MRA_STATUS", text: `検出モード: [${modeName}]` });
  } catch (e) {
    console.warn(e);
  }
}

// ============================================================
// Phase 2: OCR + 単語解析 / オンデマンド翻訳 / 質問
// ============================================================

async function fetchWords(tabId, region, minLevelOverride) {
  if (!region.crop) {
    await sendToTab(tabId, {
      type: "MRA_WORDS",
      data: { region_id: region.id, text: "", words: [], phrasal_verbs: [], held: [] },
    });
    return;
  }
  try {
    const backend = await getBackendUrl();
    const ready = await waitUntilOcrReady(tabId, backend, region.id);
    if (!ready.ok) {
      await sendToTab(tabId, {
        type: "MRA_WORDS",
        data: { region_id: region.id, text: "", words: [], phrasal_verbs: [], held: [], error: ready.error },
      });
      return;
    }
    const st = await chrome.storage.sync.get(["minLevel", "showBasicGrammar"]);
    let minLevel = minLevelOverride;
    if (!minLevel) {
      minLevel = st.minLevel || "B1";
    }
    const res = await fetch(`${backend}/words`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        crop: region.crop,
        region_id: region.id,
        min_level: minLevel,
        show_basic_grammar: st.showBasicGrammar ? true : null,
      }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    data.min_level = minLevel;
    await sendToTab(tabId, { type: "MRA_WORDS", data });
  } catch (e) {
    await sendToTab(tabId, {
      type: "MRA_WORDS",
      data: { region_id: region.id, text: "", words: [], phrasal_verbs: [], held: [], error: String(e) },
    });
  }
}

async function fetchWordsVlm(tabId, payload) {
  if (!payload?.crop) return;
  try {
    const backend = await getBackendUrl();
    const ready = await waitUntilOcrReady(tabId, backend, payload.region_id);
    if (!ready.ok) {
      await sendToTab(tabId, {
        type: "MRA_VLM_ERROR",
        data: { region_id: payload.region_id, error: ready.error, setup_guide: null },
      });
      return;
    }
    const st = await chrome.storage.sync.get(["minLevel", "showBasicGrammar"]);
    const minLevel = payload.minLevel || st.minLevel || "B1";
    const res = await fetch(`${backend}/ocr_vlm`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        crop: payload.crop,
        region_id: payload.region_id,
        min_level: minLevel,
        rect: payload.rect || null,
        show_basic_grammar: st.showBasicGrammar ? true : null,
      }),
    });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      let setupGuide = null;
      try {
        const err = await res.json();
        if (err && err.detail) detail = err.detail;
        if (err && err.setup_guide) setupGuide = err.setup_guide;
      } catch (_) {}
      const wrapped = new Error(detail);
      wrapped.setupGuide = setupGuide;
      throw wrapped;
    }
    const data = await res.json();
    data.min_level = minLevel;
    await sendToTab(tabId, { type: "MRA_WORDS", data });
  } catch (e) {
    await sendToTab(tabId, {
      type: "MRA_VLM_ERROR",
      data: {
        region_id: payload.region_id,
        error: String(e?.message || e),
        setup_guide: e?.setupGuide || null,
      },
    });
  }
}

async function lookupWord(tabId, payload) {
  try {
    const backend = await getBackendUrl();
    const res = await fetch(`${backend}/lookup`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ word: payload.word, context: payload.context || "" }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    data.region_id = payload.region_id;
    await sendToTab(tabId, { type: "MRA_LOOKUP_RESULT", data });
  } catch (e) {
    await sendToTab(tabId, {
      type: "MRA_LOOKUP_RESULT",
      data: { region_id: payload.region_id, word: payload.word, error: String(e) },
    });
  }
}

async function analyzeCombinedText(tabId, payload) {
  try {
    const backend = await getBackendUrl();
    const ready = await waitUntilOcrReady(tabId, backend, payload.region_id);
    if (!ready.ok) {
      await sendToTab(tabId, {
        type: "MRA_WORDS",
        data: { region_id: payload.region_id, text: payload.text || "", words: [], phrasal_verbs: [], held: [], error: ready.error },
      });
      return;
    }
    const st = await chrome.storage.sync.get(["minLevel", "showBasicGrammar"]);
    let minLevel = payload.minLevel;
    if (!minLevel) {
      minLevel = st.minLevel || "B1";
    }
    const res = await fetch(`${backend}/analyze_text`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text: payload.text,
        min_level: minLevel,
        region_id: payload.region_id,
        show_basic_grammar: st.showBasicGrammar ? true : null,
      }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    data.min_level = minLevel;
    data.merged_ids = payload.merged_ids;
    await sendToTab(tabId, { type: "MRA_WORDS", data });
  } catch (e) {
    await sendToTab(tabId, {
      type: "MRA_WORDS",
      data: { region_id: payload.region_id, text: payload.text || "", words: [], phrasal_verbs: [], held: [], error: String(e) },
    });
  }
}

async function askQuestion(tabId, payload) {
  const question = payload.question || "";
  const requestId = payload.request_id || `ask_${Date.now()}`;
  const ctrl = new AbortController();
  activeAskControllers.set(requestId, ctrl);
  try {
    const backend = await getBackendUrl();
    const res = await fetch(`${backend}/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        region_id: payload.region_id,
        request_id: requestId,
        text: payload.text,
        question,
        context: payload.context || "",
        translation: payload.translation || "",
        history: payload.history || [],
      }),
      signal: ctrl.signal,
    });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      let setupGuide = null;
      try {
        const err = await res.json();
        if (err && err.detail) detail = err.detail;
        if (err && err.setup_guide) setupGuide = err.setup_guide;
      } catch (_) {}
      const wrapped = new Error(detail);
      wrapped.setupGuide = setupGuide;
      throw wrapped;
    }
    const data = await res.json();
    data.question = question;
    data.request_id = data.request_id || requestId;
    await sendToTab(tabId, { type: "MRA_ASK_RESULT", data });
  } catch (e) {
    if (ctrl.signal.aborted || e?.name === "AbortError") {
      await sendToTab(tabId, {
        type: "MRA_ASK_RESULT",
        data: { region_id: payload.region_id, request_id: requestId, question, cancelled: true },
      });
    } else {
      await sendToTab(tabId, {
        type: "MRA_ASK_RESULT",
        data: {
          region_id: payload.region_id,
          request_id: requestId,
          question,
          error: String(e?.message || e),
          setup_guide: e?.setupGuide || null,
        },
      });
    }
  } finally {
    if (activeAskControllers.get(requestId) === ctrl) {
      activeAskControllers.delete(requestId);
    }
  }
}

async function cancelAsk(requestId) {
  if (!requestId) return;
  const ctrl = activeAskControllers.get(requestId);
  if (ctrl) {
    activeAskControllers.delete(requestId);
    try { ctrl.abort(); } catch (_) {}
  }
  try {
    const backend = await getBackendUrl();
    const ac = new AbortController();
    const timer = setTimeout(() => ac.abort(), 1500);
    await fetch(`${backend}/ask/cancel`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ request_id: requestId }),
      signal: ac.signal,
    });
    clearTimeout(timer);
  } catch (_) {}
}

async function fetchTranslation(tabId, payload) {
  try {
    const backend = await getBackendUrl();
    const res = await fetch(`${backend}/translate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        region_id: payload.region_id,
        text: payload.text,
        context: payload.context || "",
        form: payload.form || "plain",
      }),
    });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      let setupGuide = null;
      try {
        const err = await res.json();
        if (err && err.detail) detail = err.detail;
        if (err && err.setup_guide) setupGuide = err.setup_guide;
      } catch (_) {}
      const wrapped = new Error(detail);
      wrapped.setupGuide = setupGuide;
      throw wrapped;
    }
    const data = await res.json();
    await sendToTab(tabId, { type: "MRA_TRANSLATION", data });
  } catch (e) {
    await sendToTab(tabId, {
      type: "MRA_TRANSLATION",
      data: { region_id: payload.region_id, error: String(e?.message || e), setup_guide: e?.setupGuide || null },
    });
  }
}

// ============================================================
// イベントリスナー
// ============================================================

chrome.commands.onCommand.addListener((command, tab) => {
  if (command === "analyze-page") analyze(tab);
  if (command === "clear-overlay") clearOverlay(tab);
  if (command === "toggle-mode") toggleMode(tab);
  if (command === "select-region") startSelectRegion(tab);
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    if (msg.type === "POPUP_ANALYZE") { analyze(await getActiveTab()); sendResponse(true); return; }
    if (msg.type === "POPUP_SELECT_REGION") { startSelectRegion(await getActiveTab()); sendResponse(true); return; }
    if (msg.type === "POPUP_CLEAR") { clearOverlay(await getActiveTab()); sendResponse(true); return; }
    if (msg.type === "POPUP_GET_STATUS") {
      sendResponse(await getPopupStatus());
      return;
    }
    if (msg.type === "POPUP_GET_LOGS") {
      sendResponse(await getServerLogs(msg.lines));
      return;
    }
    if (msg.type === "POPUP_START_SERVER") {
      const backend = await getBackendUrl();
      const r = await ensureBackendRunning(null, backend, { requireOcr: true });
      sendResponse(r);
      return;
    }
    if (msg.type === "POPUP_STOP_SERVER") {
      sendResponse(await stopServer());
      return;
    }
    if (msg.type === "MRA_AUTO_REANALYZE" && sender.tab) {
      analyze(sender.tab);
      sendResponse(true);
      return;
    }
    if (msg.type === "MRA_SELECT_RECT" && sender.tab) {
      analyzeSelectedRect(sender.tab, msg.payload);
      sendResponse(true);
      return;
    }
    if (msg.type === "MRA_FETCH_WORDS") fetchWords(sender.tab.id, msg.region, msg.minLevel);
    if (msg.type === "MRA_OCR_VLM") fetchWordsVlm(sender.tab.id, msg.payload);
    if (msg.type === "MRA_ANALYZE_TEXT") analyzeCombinedText(sender.tab.id, msg.payload);
    if (msg.type === "MRA_LOOKUP") lookupWord(sender.tab.id, msg.payload);
    if (msg.type === "MRA_TRANSLATE") fetchTranslation(sender.tab.id, msg.payload);
    if (msg.type === "MRA_ASK") askQuestion(sender.tab.id, msg.payload);
    if (msg.type === "MRA_ASK_CANCEL") {
      cancelAsk(msg.request_id);
      sendResponse(true);
      return;
    }
    if (msg.type === "MRA_OPEN_DICT") {
      const w = String(msg.word || "").trim();
      const url = chrome.runtime.getURL("dict.html") + (w ? `?word=${encodeURIComponent(w)}` : "");
      chrome.tabs.create({ url });
      sendResponse(true);
      return;
    }
    if (msg.type === "MRA_OPEN_OPTIONS") {
      chrome.runtime.openOptionsPage();
      sendResponse(true);
      return;
    }
    if (msg.type === "MRA_GET_LLM_STATUS") {
      try {
        const backend = await getBackendUrl();
        const ac = new AbortController();
        const timer = setTimeout(() => ac.abort(), 2500);
        const res = await fetch(`${backend}/llm/status`, { signal: ac.signal });
        clearTimeout(timer);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        sendResponse(await res.json());
      } catch (e) {
        sendResponse({ ready: false, error: String(e?.message || e) });
      }
      return;
    }
    sendResponse(true);
  })();
  return true;
});
