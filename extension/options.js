// options.js - 拡張機能・バックエンド (LLM / 翻訳 / 動作) 設定ページ

const DEFAULT_BACKEND = "http://127.0.0.1:8000";

const PRESETS = {
  openai: {
    baseUrl: "https://api.openai.com/v1",
    askModel: "gpt-4o-mini",
    vlmModel: "gpt-4o-mini",
  },
  gemini: {
    baseUrl: "https://generativelanguage.googleapis.com/v1beta/openai",
    askModel: "gemini-2.5-flash",
    vlmModel: "gemini-2.5-flash",
  },
  lmstudio: {
    baseUrl: "http://127.0.0.1:1234/v1",
    askModel: "local-model",
    vlmModel: "local-model",
  },
  openrouter: {
    baseUrl: "https://openrouter.ai/api/v1",
    askModel: "google/gemini-2.5-flash",
    vlmModel: "google/gemini-2.5-flash",
  },
  anthropic: {
    baseUrl: "https://api.anthropic.com/v1",
    askModel: "claude-sonnet-4-5",
    vlmModel: "claude-sonnet-4-5",
  },
  groq: {
    baseUrl: "https://api.groq.com/openai/v1",
    askModel: "llama-3.3-70b-versatile",
    vlmModel: "llama-3.3-70b-versatile",
  },
  deepseek: {
    baseUrl: "https://api.deepseek.com/v1",
    askModel: "deepseek-chat",
    vlmModel: "deepseek-chat",
  },
};

const els = {
  openDict: document.getElementById("btn_open_dict"),
  openSaved: document.getElementById("btn_open_saved"),
  backendUrl: document.getElementById("backend_url"),
  btnReconnect: document.getElementById("btn_reconnect"),
  btnStartServer: document.getElementById("btn_start_server"),
  srvStateBadge: document.getElementById("srv_state_badge"),
  srvDot: document.getElementById("srv_dot"),
  srvStatusText: document.getElementById("srv_status_text"),
  assetBadges: document.getElementById("asset_badges"),

  llmProvider: document.getElementById("llm_provider"),
  llmOllamaPanel: document.getElementById("llm_ollama_panel"),
  llmOpenaiPanel: document.getElementById("llm_openai_panel"),
  llmTestRow: document.getElementById("llm_test_row"),
  ollamaUrl: document.getElementById("ollama_url"),
  btnFetchOllama: document.getElementById("btn_fetch_ollama"),
  ollamaModelsStatus: document.getElementById("ollama_models_status"),
  ollamaAskSelect: document.getElementById("ollama_ask_select"),
  ollamaAskCustom: document.getElementById("ollama_ask_custom"),
  ollamaVlmSelect: document.getElementById("ollama_vlm_select"),
  ollamaVlmCustom: document.getElementById("ollama_vlm_custom"),
  ollamaKeepAlive: document.getElementById("ollama_keep_alive"),
  ollamaAutostart: document.getElementById("ollama_autostart"),

  openaiBaseUrl: document.getElementById("openai_base_url"),
  btnFetchOpenai: document.getElementById("btn_fetch_openai"),
  openaiModelsStatus: document.getElementById("openai_models_status"),
  openaiApiKey: document.getElementById("openai_api_key"),
  apiKeyBadge: document.getElementById("api_key_badge"),
  clearKeyWrap: document.getElementById("clear_key_wrap"),
  clearApiKey: document.getElementById("clear_api_key"),
  openaiAskModel: document.getElementById("openai_ask_model"),
  openaiVlmModel: document.getElementById("openai_vlm_model"),
  openaiModelsList: document.getElementById("openai_models_list"),
  btnTestLlm: document.getElementById("btn_test_llm"),
  llmTestResult: document.getElementById("llm_test_result"),

  trProvider: document.getElementById("translator_provider"),
  trPlamoPanel: document.getElementById("tr_plamo_panel"),
  trPlamoNotice: document.getElementById("tr_plamo_notice"),
  llamaServerUrl: document.getElementById("llama_server_url"),
  llamaAutostart: document.getElementById("llama_autostart"),
  plamoModelPath: document.getElementById("plamo_model_path"),
  llamaServerBin: document.getElementById("llama_server_bin"),
  trOllamaPanel: document.getElementById("tr_ollama_panel"),
  trOllamaSelect: document.getElementById("tr_ollama_select"),
  trOllamaCustom: document.getElementById("tr_ollama_custom"),
  trOpenaiPanel: document.getElementById("tr_openai_panel"),
  trOpenaiModel: document.getElementById("tr_openai_model"),

  idleTimeout: document.getElementById("idle_timeout"),
  ocrEngine: document.getElementById("ocr_engine"),
  minLevel: document.getElementById("min_level"),
  showBasicGrammar: document.getElementById("show_basic_grammar"),
  autoClear: document.getElementById("auto_clear"),
  autoReanalyze: document.getElementById("auto_reanalyze"),
  overlayTheme: document.getElementById("overlay_theme"),
  overlayThemePreview: document.getElementById("overlay_theme_preview"),

  saveStatus: document.getElementById("save_status"),
  btnResetDefaults: document.getElementById("btn_reset_defaults"),
  btnSave: document.getElementById("btn_save"),
};

let fetchedOllamaModels = [];
let serverRunning = false;

function normalizeUrl(url, fallback = DEFAULT_BACKEND) {
  let u = (url || "").trim().replace(/\/+$/, "");
  if (u && !/^https?:\/\//i.test(u)) u = "http://" + u;
  return u || fallback;
}

function setSaveStatus(text, cls = "") {
  els.saveStatus.textContent = text;
  els.saveStatus.className = cls;
}

function setTestResult(text, cls = "") {
  if (!text) {
    els.llmTestResult.className = "result-box";
    els.llmTestResult.textContent = "";
    return;
  }
  els.llmTestResult.className = `result-box show ${cls}`;
  els.llmTestResult.textContent = text;
}

function bindSelectWithCustom(selectEl, customEl) {
  selectEl.addEventListener("change", () => {
    const isCustom = selectEl.value === "__custom__";
    customEl.hidden = !isCustom;
    if (isCustom) customEl.focus();
  });
}

function populateOllamaSelect(selectEl, customEl, autoLabel, models, currentValue) {
  const val = String(currentValue || "").trim();
  const prevValues = new Set(models);

  selectEl.innerHTML = "";
  const optAuto = document.createElement("option");
  optAuto.value = "";
  optAuto.textContent = autoLabel;
  selectEl.appendChild(optAuto);

  if (val && !prevValues.has(val)) {
    const optSaved = document.createElement("option");
    optSaved.value = val;
    optSaved.textContent = `${val} (現在設定中)`;
    selectEl.appendChild(optSaved);
  }

  for (const m of models) {
    const opt = document.createElement("option");
    opt.value = m;
    opt.textContent = m;
    selectEl.appendChild(opt);
  }

  const optCustom = document.createElement("option");
  optCustom.value = "__custom__";
  optCustom.textContent = "手入力で指定...";
  selectEl.appendChild(optCustom);

  selectEl.value = val;
  customEl.hidden = true;
  if (!val) {
    customEl.value = "";
  }
}

function getOllamaSelectValue(selectEl, customEl) {
  if (selectEl.value === "__custom__") {
    return customEl.value.trim();
  }
  return selectEl.value.trim();
}

function updateVisibility() {
  const lp = els.llmProvider.value;
  els.llmOllamaPanel.hidden = lp !== "ollama";
  els.llmOpenaiPanel.hidden = lp !== "openai_compat";
  els.llmTestRow.hidden = lp === "disabled";
  if (lp === "disabled") setTestResult("");

  const tp = els.trProvider.value;
  els.trPlamoPanel.hidden = tp !== "plamo_local";
  els.trOllamaPanel.hidden = tp !== "ollama";
  els.trOpenaiPanel.hidden = tp !== "openai_compat";

  els.autoReanalyze.disabled = !els.autoClear.checked;
  if (!els.autoClear.checked) {
    els.autoReanalyze.checked = false;
  }
}

const PREVIEW_STYLES = {
  orange: { border: "2px solid rgba(255, 120, 0, .85)", bg: "rgba(255, 160, 60, .10)", shadow: "none" },
  mode_auto: { border: "2px solid rgba(255, 120, 0, .85)", bg: "rgba(255, 160, 60, .10)", shadow: "none" },
  blue: { border: "2px solid rgba(56, 189, 248, .88)", bg: "rgba(56, 189, 248, .12)", shadow: "none" },
  green: { border: "2px solid rgba(52, 211, 153, .85)", bg: "rgba(52, 211, 153, .10)", shadow: "none" },
  subtle_dotted: { border: "1.5px dashed rgba(128, 128, 128, .65)", bg: "transparent", shadow: "0 0 0 1px rgba(255, 255, 255, .32)" },
  ultra_minimal: { border: "1px dotted rgba(128, 128, 128, .35)", bg: "transparent", shadow: "none" },
};

function renderOverlayThemePreview(theme) {
  if (!els.overlayThemePreview) return;
  const st = PREVIEW_STYLES[theme] || PREVIEW_STYLES.orange;
  els.overlayThemePreview.querySelectorAll("[data-preview-box]").forEach((el) => {
    el.style.border = st.border;
    el.style.background = st.bg;
    el.style.boxShadow = st.shadow;
  });
}

function renderAssetBadges(assets, isOnline) {
  els.assetBadges.innerHTML = "";
  const items = [
    ["統合辞書 (dict.sqlite)", assets?.dict_ready],
    ["YOLO ONNX", assets?.yolo_onnx_ready],
    ["llama-server", assets?.plamo_bin_ready],
    ["PLaMo 3 GGUF", assets?.plamo_model_ready],
  ];
  for (const [label, ready] of items) {
    const span = document.createElement("span");
    if (!isOnline) {
      span.className = "badge";
      span.textContent = `${label}: 未確認`;
    } else if (ready) {
      span.className = "badge ok";
      span.textContent = `✓ ${label}`;
    } else {
      span.className = "badge warn";
      span.textContent = `未配置: ${label}`;
    }
    els.assetBadges.appendChild(span);
  }
  if (isOnline && assets?.effective_ocr_engine) {
    const span = document.createElement("span");
    span.className = "badge ok";
    const ocrText = assets.effective_ocr_engine === "rapidocr"
      ? "OCR: RapidOCR (CPU高速)"
      : `OCR: Surya (${assets.cuda_available ? "GPU" : "CPU"})`;
    span.textContent = ocrText;
    els.assetBadges.appendChild(span);
  }

  if (isOnline && assets && (!assets.plamo_bin_ready || !assets.plamo_model_ready)) {
    els.trPlamoNotice.innerHTML =
      "ローカルの PLaMo 3 環境が未配置です。配布フォルダの <code>setup.bat</code> を実行するか、" +
      "上の「翻訳プロバイダ」を Ollama / OpenAI 互換 API に切り替えて利用できます。";
  } else {
    els.trPlamoNotice.innerHTML =
      "初回翻訳時にローカルの <code>llama-server</code> と PLaMo 3 0.8B GGUF を自動起動します。";
  }
}

function applyApiKeyBadge(llmCfg) {
  const isSet = !!llmCfg?.openai_api_key_set;
  const hint = llmCfg?.openai_api_key_hint || "";
  if (isSet) {
    els.apiKeyBadge.className = "badge ok";
    els.apiKeyBadge.textContent = hint ? `設定済: ${hint}` : "設定済";
    els.clearKeyWrap.hidden = false;
  } else {
    els.apiKeyBadge.className = "badge";
    els.apiKeyBadge.textContent = "未設定";
    els.clearKeyWrap.hidden = true;
  }
  els.clearApiKey.checked = false;
  els.openaiApiKey.value = "";
}

function applyServerConfig(cfg) {
  if (!cfg) return;
  if (cfg.idle_timeout_min !== undefined) {
    const val = String(cfg.idle_timeout_min);
    if ([...els.idleTimeout.options].some((o) => o.value === val)) {
      els.idleTimeout.value = val;
    }
  }
  if (cfg.ocr_engine && els.ocrEngine) {
    els.ocrEngine.value = cfg.ocr_engine;
  }

  const llm = cfg.llm || {};
  els.llmProvider.value = llm.provider || "ollama";
  els.ollamaUrl.value = llm.ollama_url || "http://127.0.0.1:11434";
  els.ollamaAutostart.checked = llm.ollama_autostart !== undefined ? !!llm.ollama_autostart : true;
  els.ollamaKeepAlive.value = llm.ollama_keep_alive || "2m";

  populateOllamaSelect(
    els.ollamaAskSelect,
    els.ollamaAskCustom,
    "自動選択 (gemma4 > gemma3 > qwen3.5)",
    fetchedOllamaModels,
    llm.ask_model || "",
  );
  populateOllamaSelect(
    els.ollamaVlmSelect,
    els.ollamaVlmCustom,
    "自動選択 (視覚対応モデル: gemma4 / gemma3)",
    fetchedOllamaModels,
    llm.vlm_model || "",
  );

  els.openaiBaseUrl.value = llm.openai_base_url || "https://api.openai.com/v1";
  els.openaiAskModel.value = llm.openai_ask_model || "gpt-4o-mini";
  els.openaiVlmModel.value = llm.openai_vlm_model || "gpt-4o-mini";
  applyApiKeyBadge(llm);

  const tr = cfg.translator || {};
  els.trProvider.value = tr.provider || "plamo_local";
  els.llamaServerUrl.value = tr.llama_server_url || "http://127.0.0.1:8081";
  els.llamaAutostart.checked = tr.llama_autostart !== undefined ? !!tr.llama_autostart : true;
  els.plamoModelPath.value = tr.plamo_model_path || "";
  els.llamaServerBin.value = tr.llama_server_bin || "";

  const trModel = tr.llm_model || "";
  populateOllamaSelect(
    els.trOllamaSelect,
    els.trOllamaCustom,
    "質問用モデルと同じ (自動)",
    fetchedOllamaModels,
    tr.provider === "ollama" ? trModel : "",
  );
  els.trOpenaiModel.value = tr.provider === "openai_compat" ? trModel : "";

  updateVisibility();
}

async function fetchJson(url, options = {}, timeoutMs = 4000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(url, { ...options, signal: ctrl.signal });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, status: res.status, data };
  } finally {
    clearTimeout(timer);
  }
}

async function refreshOllamaModels({ quiet = false } = {}) {
  const backend = normalizeUrl(els.backendUrl.value);
  const ollamaUrl = normalizeUrl(els.ollamaUrl.value, "http://127.0.0.1:11434");
  if (!quiet) {
    els.btnFetchOllama.disabled = true;
    els.ollamaModelsStatus.textContent = "Ollama からモデル一覧を取得中...";
  }
  const curAsk = getOllamaSelectValue(els.ollamaAskSelect, els.ollamaAskCustom);
  const curVlm = getOllamaSelectValue(els.ollamaVlmSelect, els.ollamaVlmCustom);
  const curTr = getOllamaSelectValue(els.trOllamaSelect, els.trOllamaCustom);

  try {
    const r = await fetchJson(`${backend}/llm/models`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ provider: "ollama", base_url: ollamaUrl }),
    }, 4500);
    if (r.ok && r.data?.ok) {
      fetchedOllamaModels = Array.isArray(r.data.models) ? r.data.models : [];
      populateOllamaSelect(
        els.ollamaAskSelect,
        els.ollamaAskCustom,
        "自動選択 (gemma4 > gemma3 > qwen3.5)",
        fetchedOllamaModels,
        curAsk,
      );
      populateOllamaSelect(
        els.ollamaVlmSelect,
        els.ollamaVlmCustom,
        "自動選択 (視覚対応モデル: gemma4 / gemma3)",
        fetchedOllamaModels,
        curVlm,
      );
      populateOllamaSelect(
        els.trOllamaSelect,
        els.trOllamaCustom,
        "質問用モデルと同じ (自動)",
        fetchedOllamaModels,
        curTr,
      );
      els.ollamaModelsStatus.textContent = fetchedOllamaModels.length
        ? `${fetchedOllamaModels.length} 件のモデルを取得しました。`
        : "Ollama は稼働中ですが導入済みモデルが 0 件です (`ollama pull gemma4:e4b` 等)。";
    } else if (!quiet) {
      els.ollamaModelsStatus.textContent = r.data?.error || "モデル一覧を取得できませんでした。";
    }
  } catch (e) {
    if (!quiet) {
      els.ollamaModelsStatus.textContent = `取得エラー: ${e?.message || e}`;
    }
  } finally {
    els.btnFetchOllama.disabled = false;
  }
}

async function refreshOpenaiModels() {
  const backend = normalizeUrl(els.backendUrl.value);
  const baseUrl = normalizeUrl(els.openaiBaseUrl.value, "https://api.openai.com/v1");
  const typedKey = els.openaiApiKey.value.trim();

  els.btnFetchOpenai.disabled = true;
  els.openaiModelsStatus.textContent = "モデル一覧を取得中...";
  try {
    const r = await fetchJson(`${backend}/llm/models`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        provider: "openai_compat",
        base_url: baseUrl,
        api_key: typedKey || null,
      }),
    }, 8000);
    if (r.ok && r.data?.ok) {
      const models = Array.isArray(r.data.models) ? r.data.models : [];
      els.openaiModelsList.innerHTML = "";
      for (const m of models) {
        const opt = document.createElement("option");
        opt.value = m;
        els.openaiModelsList.appendChild(opt);
      }
      els.openaiModelsStatus.textContent = `${models.length} 件のモデル候補を取得しました（入力欄から選択可）。`;
    } else {
      els.openaiModelsStatus.textContent = r.data?.error || "モデル一覧を取得できませんでした。";
    }
  } catch (e) {
    els.openaiModelsStatus.textContent = `取得エラー: ${e?.message || e}`;
  } finally {
    els.btnFetchOpenai.disabled = false;
  }
}

async function connectAndLoadServer() {
  const backend = normalizeUrl(els.backendUrl.value);
  els.backendUrl.value = backend;
  els.srvDot.className = "dot loading";
  els.srvStatusText.textContent = "バックエンドへ接続中...";
  els.srvStateBadge.className = "badge";
  els.srvStateBadge.textContent = "確認中...";

  try {
    const r = await fetchJson(`${backend}/config`, { method: "GET" }, 2500);
    if (!r.ok || !r.data?.ok) {
      throw new Error(`HTTP ${r.status}`);
    }
    serverRunning = true;
    els.srvDot.className = "dot ok";
    els.srvStatusText.textContent = `接続OK (${backend})`;
    els.srvStateBadge.className = "badge ok";
    els.srvStateBadge.textContent = "稼働中";
    els.btnStartServer.hidden = true;

    applyServerConfig(r.data.config);
    renderAssetBadges(r.data.assets, true);

    if ((r.data.config?.llm?.provider || "ollama") === "ollama") {
      await refreshOllamaModels({ quiet: true });
    }
    return true;
  } catch (_) {
    serverRunning = false;
    els.srvDot.className = "dot ng";
    els.srvStatusText.textContent = "ローカルサーバーが停止中です。LLM設定の反映やモデル取得には起動が必要です。";
    els.srvStateBadge.className = "badge err";
    els.srvStateBadge.textContent = "停止中";
    els.btnStartServer.hidden = false;
    renderAssetBadges(null, false);
    return false;
  }
}

async function loadInitialState() {
  const st = await chrome.storage.sync.get([
    "backendUrl",
    "idleTimeoutMin",
    "ocrEngine",
    "minLevel",
    "showBasicGrammar",
    "autoClearOnPageTurn",
    "autoReanalyzeOnPageTurn",
    "overlayBoxTheme",
  ]);
  els.backendUrl.value = normalizeUrl(st.backendUrl);
  if (st.idleTimeoutMin !== undefined) {
    els.idleTimeout.value = String(st.idleTimeoutMin);
  }
  if (els.ocrEngine) {
    els.ocrEngine.value = st.ocrEngine || "auto";
  }
  els.minLevel.value = st.minLevel || "B1";
  els.showBasicGrammar.checked = !!st.showBasicGrammar;
  const ac = st.autoClearOnPageTurn !== undefined ? !!st.autoClearOnPageTurn : true;
  const ar = st.autoReanalyzeOnPageTurn !== undefined ? !!st.autoReanalyzeOnPageTurn : true;
  els.autoClear.checked = ac;
  els.autoReanalyze.checked = ac && ar;
  if (els.overlayTheme) {
    els.overlayTheme.value = st.overlayBoxTheme || "orange";
    renderOverlayThemePreview(els.overlayTheme.value);
  }
  updateVisibility();

  await connectAndLoadServer();
}

async function saveAllSettings() {
  const backend = normalizeUrl(els.backendUrl.value);
  els.backendUrl.value = backend;
  const idleMin = parseInt(els.idleTimeout.value, 10);
  const idleVal = Number.isNaN(idleMin) ? 10 : idleMin;
  const ac = els.autoClear.checked;
  const ar = ac && els.autoReanalyze.checked;

  els.btnSave.disabled = true;
  setSaveStatus("設定を保存中...");

  const ocrVal = els.ocrEngine ? (els.ocrEngine.value || "auto") : "auto";
  await chrome.storage.sync.set({
    backendUrl: backend,
    idleTimeoutMin: idleVal,
    ocrEngine: ocrVal,
    minLevel: els.minLevel.value || "B1",
    showBasicGrammar: els.showBasicGrammar.checked,
    autoClearOnPageTurn: ac,
    autoReanalyzeOnPageTurn: ar,
    overlayBoxTheme: els.overlayTheme ? (els.overlayTheme.value || "orange") : "orange",
  });

  const trProvider = els.trProvider.value;
  let trLlmModel = "";
  if (trProvider === "ollama") {
    trLlmModel = getOllamaSelectValue(els.trOllamaSelect, els.trOllamaCustom);
  } else if (trProvider === "openai_compat") {
    trLlmModel = els.trOpenaiModel.value.trim();
  }

  const typedKey = els.openaiApiKey.value.trim();
  const payload = {
    idle_timeout_min: idleVal,
    ocr_engine: ocrVal,
    llm: {
      provider: els.llmProvider.value,
      ollama_url: normalizeUrl(els.ollamaUrl.value, "http://127.0.0.1:11434"),
      ollama_autostart: els.ollamaAutostart.checked,
      ollama_keep_alive: els.ollamaKeepAlive.value || "2m",
      ask_model: getOllamaSelectValue(els.ollamaAskSelect, els.ollamaAskCustom),
      vlm_model: getOllamaSelectValue(els.ollamaVlmSelect, els.ollamaVlmCustom),
      openai_base_url: normalizeUrl(els.openaiBaseUrl.value, "https://api.openai.com/v1"),
      openai_api_key: typedKey || null,
      openai_ask_model: els.openaiAskModel.value.trim() || "gpt-4o-mini",
      openai_vlm_model: els.openaiVlmModel.value.trim() || "gpt-4o-mini",
      clear_openai_api_key: els.clearApiKey.checked,
    },
    translator: {
      provider: trProvider,
      plamo_model_path: els.plamoModelPath.value.trim(),
      llama_server_bin: els.llamaServerBin.value.trim(),
      llama_server_url: normalizeUrl(els.llamaServerUrl.value, "http://127.0.0.1:8081"),
      llama_autostart: els.llamaAutostart.checked,
      llm_model: trLlmModel,
    },
  };

  try {
    const r = await fetchJson(`${backend}/config`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }, 4000);
    if (!r.ok || !r.data?.ok) {
      const msg = r.data?.detail || `HTTP ${r.status}`;
      setSaveStatus(`サーバー保存エラー: ${msg}`, "err");
      return;
    }
    applyServerConfig(r.data.config);
    setSaveStatus("設定を保存してローカルサーバー (config.json) へ反映しました。", "ok");
  } catch (_) {
    setSaveStatus(
      "拡張機能側の表示・動作設定を保存しました。LLM / 翻訳設定をサーバーへ反映するにはサーバーを起動してから再度「設定を保存」を押してください。",
      "warn",
    );
  } finally {
    els.btnSave.disabled = false;
  }
}

async function runConnectionTest() {
  const provider = els.llmProvider.value;
  if (provider === "disabled") return;
  const backend = normalizeUrl(els.backendUrl.value);
  if (!serverRunning) {
    setTestResult("ローカルサーバーが停止中のため接続テストを実行できません。先にサーバーを起動してください。", "warn");
    return;
  }

  let body;
  if (provider === "ollama") {
    body = {
      provider: "ollama",
      base_url: normalizeUrl(els.ollamaUrl.value, "http://127.0.0.1:11434"),
      model: getOllamaSelectValue(els.ollamaAskSelect, els.ollamaAskCustom) || null,
    };
  } else {
    const typedKey = els.openaiApiKey.value.trim();
    body = {
      provider: "openai_compat",
      base_url: normalizeUrl(els.openaiBaseUrl.value, "https://api.openai.com/v1"),
      api_key: typedKey || null,
      model: els.openaiAskModel.value.trim() || "gpt-4o-mini",
    };
  }

  els.btnTestLlm.disabled = true;
  setTestResult("接続テスト中...", "");
  try {
    const r = await fetchJson(`${backend}/llm/test`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }, 25000);
    if (r.ok && r.data?.ok) {
      setTestResult(
        `接続成功: model=${r.data.model} (${r.data.elapsed_ms}ms) 応答: "${r.data.reply || "OK"}"`,
        "ok",
      );
    } else {
      setTestResult(`接続失敗: ${r.data?.error || r.data?.detail || `HTTP ${r.status}`}`, "err");
    }
  } catch (e) {
    setTestResult(`接続テスト失敗: ${e?.message || e}`, "err");
  } finally {
    els.btnTestLlm.disabled = false;
  }
}

if (els.openDict) {
  els.openDict.addEventListener("click", () => {
    chrome.tabs.create({ url: chrome.runtime.getURL("dict.html") });
  });
}

els.openSaved.addEventListener("click", () => {
  chrome.tabs.create({ url: chrome.runtime.getURL("saved.html") });
});

document.querySelectorAll("[data-copy-cmd]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const cmd = btn.dataset.copyCmd || "";
    if (!cmd) return;
    try {
      await navigator.clipboard.writeText(cmd);
      setSaveStatus(`コマンドをコピーしました: ${cmd}`, "ok");
    } catch (_) {
      setSaveStatus(`コピーできませんでした: ${cmd}`, "warn");
    }
  });
});

els.btnReconnect.addEventListener("click", connectAndLoadServer);

els.btnStartServer.addEventListener("click", async () => {
  els.btnStartServer.disabled = true;
  els.srvDot.className = "dot loading";
  els.srvStatusText.textContent = "サーバーを起動しています (初回は数十秒かかることがあります)...";
  try {
    await chrome.storage.sync.set({ backendUrl: normalizeUrl(els.backendUrl.value) });
    const resp = await chrome.runtime.sendMessage({ type: "POPUP_START_SERVER" });
    if (resp && !resp.ok && resp.error) {
      els.srvDot.className = "dot ng";
      els.srvStatusText.textContent = resp.error;
    } else {
      await connectAndLoadServer();
    }
  } catch (e) {
    els.srvDot.className = "dot ng";
    els.srvStatusText.textContent = `起動エラー: ${e?.message || e}`;
  } finally {
    els.btnStartServer.disabled = false;
  }
});

els.llmProvider.addEventListener("change", updateVisibility);
els.trProvider.addEventListener("change", updateVisibility);
els.autoClear.addEventListener("change", updateVisibility);
if (els.overlayTheme) {
  els.overlayTheme.addEventListener("change", () => {
    renderOverlayThemePreview(els.overlayTheme.value);
  });
}

bindSelectWithCustom(els.ollamaAskSelect, els.ollamaAskCustom);
bindSelectWithCustom(els.ollamaVlmSelect, els.ollamaVlmCustom);
bindSelectWithCustom(els.trOllamaSelect, els.trOllamaCustom);

document.querySelectorAll("[data-preset]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const p = PRESETS[btn.dataset.preset];
    if (!p) return;
    els.openaiBaseUrl.value = p.baseUrl;
    els.openaiAskModel.value = p.askModel;
    els.openaiVlmModel.value = p.vlmModel;
    setTestResult("");
  });
});

els.btnFetchOllama.addEventListener("click", () => refreshOllamaModels({ quiet: false }));
els.btnFetchOpenai.addEventListener("click", refreshOpenaiModels);
els.btnTestLlm.addEventListener("click", runConnectionTest);
els.btnSave.addEventListener("click", saveAllSettings);

els.btnResetDefaults.addEventListener("click", () => {
  els.backendUrl.value = DEFAULT_BACKEND;
  els.llmProvider.value = "ollama";
  els.ollamaUrl.value = "http://127.0.0.1:11434";
  els.ollamaAutostart.checked = true;
  els.ollamaKeepAlive.value = "2m";
  populateOllamaSelect(
    els.ollamaAskSelect,
    els.ollamaAskCustom,
    "自動選択 (gemma4 > gemma3 > qwen3.5)",
    fetchedOllamaModels,
    "",
  );
  populateOllamaSelect(
    els.ollamaVlmSelect,
    els.ollamaVlmCustom,
    "自動選択 (視覚対応モデル: gemma4 / gemma3)",
    fetchedOllamaModels,
    "",
  );
  els.openaiBaseUrl.value = "https://api.openai.com/v1";
  els.openaiAskModel.value = "gpt-4o-mini";
  els.openaiVlmModel.value = "gpt-4o-mini";
  els.openaiApiKey.value = "";
  els.clearApiKey.checked = false;

  els.trProvider.value = "plamo_local";
  els.llamaServerUrl.value = "http://127.0.0.1:8081";
  els.llamaAutostart.checked = true;
  els.plamoModelPath.value = "";
  els.llamaServerBin.value = "";
  populateOllamaSelect(
    els.trOllamaSelect,
    els.trOllamaCustom,
    "質問用モデルと同じ (自動)",
    fetchedOllamaModels,
    "",
  );
  els.trOpenaiModel.value = "";

  els.idleTimeout.value = "10";
  if (els.ocrEngine) els.ocrEngine.value = "auto";
  els.minLevel.value = "B1";
  els.showBasicGrammar.checked = false;
  els.autoClear.checked = true;
  els.autoReanalyze.checked = true;
  if (els.overlayTheme) {
    els.overlayTheme.value = "orange";
    renderOverlayThemePreview("orange");
  }

  updateVisibility();
  setTestResult("");
  setSaveStatus("フォームを初期値に戻しました。「設定を保存」を押すと確定します。", "warn");
});

loadInitialState();
