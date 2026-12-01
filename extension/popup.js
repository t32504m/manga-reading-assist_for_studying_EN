// popup.js - 設定とサーバー状態確認・起動/停止・保存メモ起動

const DEFAULT_BACKEND = "http://127.0.0.1:8000";

const $url = document.getElementById("url");
const $dot = document.getElementById("dot");
const $statusText = document.getElementById("statusText");
const $startBtn = document.getElementById("start_server");
const $stopBtn = document.getElementById("stop_server");
const $savedCount = document.getElementById("saved_count");
const $logDetails = document.getElementById("log_details");
const $logView = document.getElementById("log_view");
const $logMeta = document.getElementById("log_meta");
const $refreshLogs = document.getElementById("refresh_logs");
const $copyLogs = document.getElementById("copy_logs");
const $ocrEngine = document.getElementById("ocr_engine");

let pollTimer = null;

async function loadLogs() {
  if (!$logView) return;
  try {
    const resp = await chrome.runtime.sendMessage({ type: "POPUP_GET_LOGS", lines: 60 });
    const text = (resp?.text || "").trim();
    $logView.textContent = text || "（ログがまだありません）";
    $logView.scrollTop = $logView.scrollHeight;
    if ($logMeta) {
      $logMeta.textContent = resp?.source === "server" ? "稼働中ログ" : "直近ログ";
    }
  } catch (_) {
    if ($logMeta) $logMeta.textContent = "読込失敗";
  }
}

function clearPollTimer() {
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
}

function scheduleHealthPoll(ms = 750) {
  clearPollTimer();
  pollTimer = setTimeout(() => {
    healthCheck({ quiet: true });
  }, ms);
}

window.addEventListener("unload", clearPollTimer);

function normalize(url) {
  url = (url || "").trim().replace(/\/+$/, "");
  if (url && !/^https?:\/\//.test(url)) url = "http://" + url;
  return url || DEFAULT_BACKEND;
}

async function loadUrl() {
  const { backendUrl } = await chrome.storage.sync.get("backendUrl");
  $url.value = backendUrl || DEFAULT_BACKEND;
}

async function saveUrl() {
  const url = normalize($url.value);
  $url.value = url;
  await chrome.storage.sync.set({ backendUrl: url });
  return url;
}

async function loadSavedCount() {
  const { savedItems } = await chrome.storage.local.get("savedItems");
  $savedCount.textContent = String(Array.isArray(savedItems) ? savedItems.length : 0);
}

async function healthCheck({ quiet = false } = {}) {
  clearPollTimer();
  if (!quiet) {
    $dot.className = "";
    $statusText.textContent = "確認中...";
    $startBtn.style.display = "none";
    $stopBtn.style.display = "none";
  }

  let st = null;
  try {
    st = await chrome.runtime.sendMessage({ type: "POPUP_GET_STATUS" });
  } catch (_) {
    st = null;
  }

  const health = st?.health || null;
  const startup = st?.startup || null;
  const nativeStatus = st?.nativeStatus || null;

  if (health && health.status === "ok") {
    if (health.state === "error") {
      $dot.className = "ng";
      $statusText.textContent = `起動エラー: ${health.error || health.stage || "不明"}`;
      $startBtn.style.display = "inline-block";
      $stopBtn.textContent = "強制停止";
      $stopBtn.style.display = "inline-block";
      return;
    }
    if (health.ocr_ready) {
      $dot.className = "ok";
      const idleMin = health.idle_timeout_min;
      const idleInfo = idleMin > 0 ? `・自動終了${idleMin}分` : "・自動終了OFF";
      const ocrLabel = health.effective_ocr_engine === "rapidocr" ? "RapidOCR" : "Surya";
      $statusText.textContent = `稼働中 (${ocrLabel}${idleInfo})`;
      if ($ocrEngine && health.ocr_engine) {
        $ocrEngine.value = health.ocr_engine;
      }
      $startBtn.style.display = "none";
      $stopBtn.textContent = "停止";
      $stopBtn.style.display = "inline-block";
      return;
    }
    // 段階起動中 (starting / detect_ready)
    $dot.className = "loading";
    const sec = Math.max(0, Math.round(health.uptime_sec ?? 0));
    const stage = health.stage || "モデル読込中...";
    $statusText.textContent = `起動中 (${sec}s): ${stage}`;
    $startBtn.style.display = "none";
    $stopBtn.textContent = "強制停止";
    $stopBtn.style.display = "inline-block";
    if ($logDetails?.open) loadLogs();
    scheduleHealthPoll(750);
    return;
  }

  if (startup?.active || nativeStatus?.starting) {
    $dot.className = "loading";
    const elapsedSec = startup?.startedAt
      ? Math.max(0, Math.floor((Date.now() - startup.startedAt) / 1000))
      : 0;
    const stage = startup?.stage || "Python プロセス起動中...";
    $statusText.textContent = elapsedSec > 0 ? `起動中 (${elapsedSec}s): ${stage}` : `起動中: ${stage}`;
    $startBtn.style.display = "none";
    $stopBtn.textContent = "強制停止";
    $stopBtn.style.display = "inline-block";
    if ($logDetails?.open) loadLogs();
    scheduleHealthPoll(750);
    return;
  }

  $dot.className = "ng";
  $statusText.textContent = "停止中 (Alt+Qで自動起動)";
  $startBtn.style.display = "inline-block";
  $stopBtn.style.display = "none";
}

document.getElementById("analyze").addEventListener("click", async () => {
  await saveUrl();
  chrome.runtime.sendMessage({ type: "POPUP_ANALYZE" });
  window.close();
});

document.getElementById("select_region").addEventListener("click", async () => {
  await saveUrl();
  chrome.runtime.sendMessage({ type: "POPUP_SELECT_REGION" });
  window.close();
});

document.getElementById("clear").addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "POPUP_CLEAR" });
  window.close();
});

document.getElementById("open_saved").addEventListener("click", () => {
  chrome.tabs.create({ url: chrome.runtime.getURL("saved.html") });
  window.close();
});

const $openDict = document.getElementById("open_dict");
if ($openDict) {
  $openDict.addEventListener("click", () => {
    chrome.tabs.create({ url: chrome.runtime.getURL("dict.html") });
    window.close();
  });
}

const $openOptions = document.getElementById("open_options");
if ($openOptions) {
  $openOptions.addEventListener("click", () => {
    chrome.runtime.openOptionsPage();
    window.close();
  });
}

document.getElementById("recheck").addEventListener("click", async () => {
  await saveUrl();
  healthCheck();
  if ($logDetails?.open) loadLogs();
});

if ($logDetails) {
  $logDetails.addEventListener("toggle", () => {
    if ($logDetails.open) loadLogs();
  });
}
if ($refreshLogs) {
  $refreshLogs.addEventListener("click", loadLogs);
}
if ($copyLogs) {
  $copyLogs.addEventListener("click", async () => {
    const txt = $logView?.textContent || "";
    if (!txt) return;
    try {
      await navigator.clipboard.writeText(txt);
      const prev = $copyLogs.textContent;
      $copyLogs.textContent = "コピー済";
      setTimeout(() => { $copyLogs.textContent = prev; }, 1200);
    } catch (_) {}
  });
}

$startBtn.addEventListener("click", () => {
  clearPollTimer();
  $startBtn.style.display = "none";
  $dot.className = "loading";
  $statusText.textContent = "起動を開始しています...";
  $stopBtn.textContent = "強制停止";
  $stopBtn.style.display = "inline-block";
  $stopBtn.disabled = false;

  chrome.runtime.sendMessage({ type: "POPUP_START_SERVER" }).then((resp) => {
    if (resp && !resp.ok && resp.error) {
      clearPollTimer();
      $dot.className = "ng";
      $statusText.textContent = resp.error;
      $startBtn.style.display = "inline-block";
      $stopBtn.style.display = "none";
    } else {
      healthCheck({ quiet: true });
    }
  }).catch(() => {});

  scheduleHealthPoll(350);
});

$stopBtn.addEventListener("click", async () => {
  clearPollTimer();
  $stopBtn.disabled = true;
  $statusText.textContent = "停止処理中...";
  await chrome.runtime.sendMessage({ type: "POPUP_STOP_SERVER" });
  setTimeout(() => {
    $stopBtn.disabled = false;
    healthCheck();
  }, 500);
});

$url.addEventListener("change", async () => {
  await saveUrl();
  healthCheck();
});

// ---- 各種オプション ----

const $minLevel = document.getElementById("min_level");
chrome.storage.sync.get("minLevel").then(({ minLevel }) => {
  $minLevel.value = minLevel || "B1";
});
$minLevel.addEventListener("change", () => {
  chrome.storage.sync.set({ minLevel: $minLevel.value });
});

const $idleTimeout = document.getElementById("idle_timeout");
chrome.storage.sync.get("idleTimeoutMin").then(({ idleTimeoutMin }) => {
  $idleTimeout.value = String(idleTimeoutMin !== undefined ? idleTimeoutMin : 10);
});
$idleTimeout.addEventListener("change", async () => {
  const min = parseInt($idleTimeout.value, 10);
  await chrome.storage.sync.set({ idleTimeoutMin: isNaN(min) ? 10 : min });
  // 稼働中のサーバーへ即座に設定反映
  try {
    const url = normalize($url.value);
    await fetch(url + "/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ idle_timeout_min: isNaN(min) ? 10 : min }),
    });
    healthCheck();
  } catch (_) {}
});

const $autoClear = document.getElementById("auto_clear");
const $autoReanalyze = document.getElementById("auto_reanalyze");
chrome.storage.sync.get(["autoClearOnPageTurn", "autoReanalyzeOnPageTurn"]).then((st) => {
  const ac = st.autoClearOnPageTurn !== undefined ? !!st.autoClearOnPageTurn : true;
  const ar = st.autoReanalyzeOnPageTurn !== undefined ? !!st.autoReanalyzeOnPageTurn : true;
  $autoClear.checked = ac;
  $autoReanalyze.checked = ac && ar;
  $autoReanalyze.disabled = !ac;
});

if ($ocrEngine) {
  chrome.storage.sync.get("ocrEngine").then(({ ocrEngine }) => {
    if (ocrEngine) $ocrEngine.value = ocrEngine;
  });
  $ocrEngine.addEventListener("change", async () => {
    const eng = $ocrEngine.value || "auto";
    await chrome.storage.sync.set({ ocrEngine: eng });
    try {
      const url = normalize($url.value);
      await fetch(url + "/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ocr_engine: eng }),
      });
      healthCheck({ quiet: true });
    } catch (_) {}
  });
}

async function checkShortcuts() {
  if (!chrome.commands?.getAll) return;
  try {
    const cmds = await chrome.commands.getAll();
    const byName = new Map(cmds.map((c) => [c.name, c.shortcut || ""]));
    const setKbd = (btnId, cmdName) => {
      const span = document.querySelector(`#${btnId} .kbd`);
      if (span) span.textContent = byName.get(cmdName) || "未割当";
    };
    setKbd("analyze", "analyze-page");
    setKbd("select_region", "select-region");
    setKbd("clear", "clear-overlay");

    const analyzeKey = byName.get("analyze-page") || "";
    const $warn = document.getElementById("shortcut_warn");
    const $warnText = document.getElementById("shortcut_warn_text");
    if ($warn && $warnText) {
      if (!analyzeKey) {
        $warnText.textContent =
          "⚠ Alt+Q が他の拡張機能（旧バージョン等）と競合し未割当です。重複拡張を削除するかキーを設定してください。";
        $warn.style.display = "block";
      } else {
        $warn.style.display = "none";
      }
    }
  } catch (_) {}
}

const $openShortcuts = document.getElementById("open_shortcuts");
if ($openShortcuts) {
  $openShortcuts.addEventListener("click", () => {
    chrome.tabs.create({ url: "chrome://extensions/shortcuts" });
    window.close();
  });
}
$autoClear.addEventListener("change", () => {
  const ac = $autoClear.checked;
  $autoReanalyze.disabled = !ac;
  if (!ac) {
    $autoReanalyze.checked = false;
    chrome.storage.sync.set({ autoClearOnPageTurn: false, autoReanalyzeOnPageTurn: false });
  } else {
    chrome.storage.sync.set({ autoClearOnPageTurn: true });
  }
});
$autoReanalyze.addEventListener("change", () => {
  chrome.storage.sync.set({ autoReanalyzeOnPageTurn: $autoReanalyze.checked });
});

const $showBasicGrammar = document.getElementById("show_basic_grammar");
chrome.storage.sync.get("showBasicGrammar").then(({ showBasicGrammar }) => {
  $showBasicGrammar.checked = !!showBasicGrammar;
});
$showBasicGrammar.addEventListener("change", () => {
  chrome.storage.sync.set({ showBasicGrammar: $showBasicGrammar.checked });
});

const $debug = document.getElementById("debug");
chrome.storage.sync.get("debugMode").then(({ debugMode }) => {
  $debug.checked = !!debugMode;
});
$debug.addEventListener("change", () => {
  chrome.storage.sync.set({ debugMode: $debug.checked });
});

const $confThresh = document.getElementById("conf_thresh");
const $confVal = document.getElementById("conf_val");
const $overlayTheme = document.getElementById("overlay_theme");
let currentMode = "bubble";

if ($overlayTheme) {
  chrome.storage.sync.get("overlayBoxTheme").then(({ overlayBoxTheme }) => {
    $overlayTheme.value = overlayBoxTheme || "orange";
  });
  $overlayTheme.addEventListener("change", () => {
    chrome.storage.sync.set({ overlayBoxTheme: $overlayTheme.value || "orange" });
  });
}

function updateSliderUI(conf) {
  $confThresh.value = conf;
  $confVal.textContent = Number(conf).toFixed(2);
}

function loadConfForMode(mode) {
  const key = `detectConf_${mode}`;
  chrome.storage.sync.get(key).then((data) => {
    const conf = data[key] !== undefined ? data[key] : 0.35;
    updateSliderUI(conf);
  });
}

chrome.storage.sync.get("detectMode").then(({ detectMode }) => {
  currentMode = detectMode === "text" ? "text" : "bubble";
  document.getElementById(currentMode === "text" ? "mode_text" : "mode_bubble").checked = true;
  loadConfForMode(currentMode);
});

document.querySelectorAll('input[name="mode"]').forEach((radio) => {
  radio.addEventListener("change", (e) => {
    currentMode = e.target.value;
    chrome.storage.sync.set({ detectMode: currentMode });
    loadConfForMode(currentMode);
  });
});

$confThresh.addEventListener("input", (e) => {
  $confVal.textContent = Number(e.target.value).toFixed(2);
});
$confThresh.addEventListener("change", (e) => {
  const key = `detectConf_${currentMode}`;
  chrome.storage.sync.set({ [key]: parseFloat(e.target.value) });
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "sync" && changes.detectMode) {
    currentMode = changes.detectMode.newValue;
    document.getElementById(currentMode === "text" ? "mode_text" : "mode_bubble").checked = true;
    loadConfForMode(currentMode);
  }
  if (area === "sync" && changes.overlayBoxTheme && $overlayTheme) {
    $overlayTheme.value = changes.overlayBoxTheme.newValue || "orange";
  }
  if (area === "local" && changes.savedItems) {
    loadSavedCount();
  }
});

loadSavedCount();
checkShortcuts();
loadUrl().then(healthCheck);
