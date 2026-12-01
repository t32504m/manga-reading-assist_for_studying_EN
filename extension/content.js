// content.js - ページに注入され、検出結果をオーバーレイ表示する
//
// 座標変換について(重要):
//   captureVisibleTab は「物理ピクセル」の画像を返す。
//   Windowsの表示スケール(125%/150%)やページズームがかかっていると
//   画像サイズ ≠ CSSピクセルのビューポートサイズ になる。
//   そこで devicePixelRatio を直接使わず、
//     scaleX = window.innerWidth  / image_w
//     scaleY = window.innerHeight / image_h
//   で実測比率に変換する。これでスケール設定が何であっても追従する。
//
// Phase 1 / Phase 2 の境界:
//   renderOverlay()     : Phase 1 — 吹き出し枠のオーバーレイ描画
//   openPopup()         : Phase 1 — ポップアップ外枠 + ローディング状態の表示
//   renderBubbleWords() : Phase 2 — ポップアップ本体(OCRテキスト・単語・句動詞)

(() => {
  // ---- 二重注入ガード ----
  if (window.__mraInjected) return;
  window.__mraInjected = true;

  const Z = 2147483600; // ほぼ最大のz-index

  let overlayEl = null;
  let debugEl = null;
  let popupEl = null;
  let toastEl = null;
  let toastTimer = null;
  let currentPopupRegion = null; // 現在開いているポップアップの代表テキスト領域
  let debugMode = false;
  let cropDebugEl = null;
  let boxEls = new Map();           // region_id -> 枠 DOM 要素
  let selectedRegions = [];         // 連結選択中の region 配列 (通常時は長さ1)
  let mergePickMode = false;        // 「＋連結」ボタンON中フラグ
  let regionOcrText = new Map();    // region_id -> OCRテキスト (連結・文脈用)
  let editedRegionIds = new Set();  // 手動編集済みの単一 region_id 集合
  let editedMergedTexts = new Map();// 手動編集済みの連結キー -> テキスト
  let wordsCache = new Map();       // `${activeKey}:${minLevel}` -> /words or /analyze_text 結果
  let translationCache = new Map(); // `${activeKey}:${form}` -> /translate 結果
  let translateForm = "plain";      // "plain" (常体) | "polite" (敬体)
  let currentMinLevel = "B1";       // 常時切替可能なレベル閾値
  let lastRenderedData = null;      // 現在ポップアップ表示中の解析結果 (翻訳/質問参照用)
  let askHistory = [];              // ポップアップ単位の質問履歴 (最大4往復 = 8件)
  let lastAskQuestion = "";         // 直近送信した質問テキスト
  let savedIdSet = new Set();       // 保存済みアイテムの id 集合 (★ハイライト用)
  let knownWordSet = new Set();     // 既知登録済み lemma 集合 (メイン単語欄から非表示)
  let autoClearOnPageTurn = true;   // ページめくり時に古い枠を自動消去
  let autoReanalyzeOnPageTurn = true;
  let sessionActive = false;        // このタブで連続解析セッションが有効か
  let urlWatchTimer = null;         // アクティブセッション中のみ動く軽量URL監視
  let lastOverlayUrl = "";
  let reanalyzeTimer = null;
  let selectOverlayEl = null;       // Alt+S ドラッグ矩形選択用オーバーレイ
  let customRegionSeq = 10000;      // ドラッグ選択領域用の連番 region_id
  let currentOverlayMode = "bubble";// "bubble" | "text"
  let overlayBoxTheme = "orange";   // 検出枠の色・スタイルプリセット
  let activeAskRequestId = null;    // 実行中の LLM 質問 request_id
  let askTimerId = null;            // 質問中の経過秒タイマー
  let askSeq = 0;

  function ensureAnimStyle() {
    if (document.getElementById("mra-anim-style")) return;
    const style = document.createElement("style");
    style.id = "mra-anim-style";
    style.textContent = "@keyframes mra-pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.4;transform:scale(.85)}}";
    (document.head || document.documentElement).appendChild(style);
  }

  chrome.storage?.sync?.get(["minLevel", "autoClearOnPageTurn", "autoReanalyzeOnPageTurn", "overlayBoxTheme"]).then((st) => {
    if (st.minLevel) currentMinLevel = st.minLevel;
    if (st.autoClearOnPageTurn !== undefined) autoClearOnPageTurn = !!st.autoClearOnPageTurn;
    if (st.autoReanalyzeOnPageTurn !== undefined) autoReanalyzeOnPageTurn = !!st.autoReanalyzeOnPageTurn;
    if (st.overlayBoxTheme) overlayBoxTheme = st.overlayBoxTheme;
  }).catch(() => {});

  chrome.storage?.local?.get(["savedItems", "knownWords"]).then((st) => {
    if (Array.isArray(st.savedItems)) {
      savedIdSet = new Set(st.savedItems.map((x) => x.id));
    }
    if (Array.isArray(st.knownWords)) {
      knownWordSet = new Set(st.knownWords.map((w) => String(w).toLowerCase()));
    }
  }).catch(() => {});

  chrome.storage?.onChanged?.addListener((changes, area) => {
    if (area === "sync") {
      if (changes.minLevel) currentMinLevel = changes.minLevel.newValue || "B1";
      if (changes.autoClearOnPageTurn) autoClearOnPageTurn = !!changes.autoClearOnPageTurn.newValue;
      if (changes.autoReanalyzeOnPageTurn) autoReanalyzeOnPageTurn = !!changes.autoReanalyzeOnPageTurn.newValue;
      if (changes.showBasicGrammar) wordsCache.clear();
      if (changes.overlayBoxTheme) {
        overlayBoxTheme = changes.overlayBoxTheme.newValue || "orange";
        updateBoxHighlights();
      }
    } else if (area === "local") {
      if (changes.savedItems) {
        const arr = changes.savedItems.newValue || [];
        savedIdSet = new Set(arr.map((x) => x.id));
      }
      if (changes.knownWords) {
        const arr = changes.knownWords.newValue || [];
        knownWordSet = new Set(arr.map((w) => String(w).toLowerCase()));
      }
    }
  });

  // ---------- ユーティリティ ----------

  function escapeHtml(str) {
    return String(str).replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
  }

  function formatTranslatorLabel(model) {
    const m = String(model || "").trim();
    if (!m || m.toLowerCase().includes("plamo")) return "PLaMo 3";
    return m;
  }

  function pickEnVoice(voices) {
    if (!Array.isArray(voices) || voices.length === 0) return null;
    const isEnUS = (v) => /^en[-_]US$/i.test(v.lang || "");
    const isEn = (v) => /^en([-_]|$)/i.test(v.lang || "");
    return (
      voices.find((v) => isEnUS(v) && /Google US English|Natural/i.test(v.name || "")) ||
      voices.find((v) => isEnUS(v)) ||
      voices.find((v) => isEn(v)) ||
      null
    );
  }

  function speakEn(text) {
    const clean = String(text ?? "").trim();
    if (!clean) return;
    if (typeof window === "undefined" || !("speechSynthesis" in window) || typeof SpeechSynthesisUtterance === "undefined") {
      showToast("このブラウザは音声読み上げに対応していません", "error");
      return;
    }
    const synth = window.speechSynthesis;
    synth.cancel();
    const utter = new SpeechSynthesisUtterance(clean);
    utter.lang = "en-US";
    utter.rate = 0.95;
    const voice = pickEnVoice(synth.getVoices());
    if (voice) utter.voice = voice;
    synth.speak(utter);
  }

  function renderSpeakBtn(text, title = "英語で読み上げ") {
    return `<button type="button" data-mra-speak="${escapeHtml(text)}" title="${escapeHtml(title)}" aria-label="${escapeHtml(title)}" style="display:inline-flex;align-items:center;justify-content:center;padding:1px 5px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#9aa3b2;font-size:11px;line-height:1.2;cursor:pointer;vertical-align:middle">🔊</button>`;
  }

  function makeSaveId(kind, term) {
    return `${kind}:${String(term || "").trim().toLowerCase()}`;
  }

  function renderSaveBtn(kind, term, ja, level, sentence, label = "") {
    const id = makeSaveId(kind, term);
    const saved = savedIdSet.has(id);
    const color = saved ? "#f5c542" : "#7e8a9c";
    const border = saved ? "#8a6d20" : "#3a4254";
    const icon = saved ? "★" : "☆";
    return `<button type="button" data-mra-save-id="${escapeHtml(id)}" data-mra-save-kind="${escapeHtml(kind)}" data-mra-save-term="${escapeHtml(term)}" data-mra-save-ja="${escapeHtml(ja || "")}" data-mra-save-level="${escapeHtml(level || "")}" data-mra-save-sent="${escapeHtml(sentence || "")}" title="${saved ? "保存済み (クリックで解除)" : "メモ帳に保存"}" style="display:inline-flex;align-items:center;justify-content:center;padding:1px 5px;border:1px solid ${border};border-radius:4px;background:#161b24;color:${color};font-size:11px;line-height:1.2;cursor:pointer;vertical-align:middle">${icon}${label ? " " + escapeHtml(label) : ""}</button>`;
  }

  function renderKnownBtn(lemma) {
    return `<button type="button" data-mra-known="${escapeHtml(lemma)}" title="知っている単語として今後メイン欄から非表示" style="display:inline-flex;align-items:center;justify-content:center;padding:1px 5px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#7e8a9c;font-size:10px;line-height:1.2;cursor:pointer;vertical-align:middle">✓</button>`;
  }

  const POS_SHORT_META = {
    NOUN:   { short: "名", full: "名詞",   color: "#9cc0ff", bg: "#1c2a42", border: "#30486e" },
    PROPN:  { short: "固", full: "固有名詞", color: "#9cc0ff", bg: "#1c2a42", border: "#30486e" },
    VERB:   { short: "動", full: "動詞",   color: "#f5c57a", bg: "#332818", border: "#5e4925" },
    AUX:    { short: "助", full: "助動詞", color: "#f5c57a", bg: "#332818", border: "#5e4925" },
    ADJ:    { short: "形", full: "形容詞", color: "#8fd4a4", bg: "#1c3125", border: "#2f5740" },
    ADV:    { short: "副", full: "副詞",   color: "#c9a6ff", bg: "#2b203d", border: "#503b73" },
    ADP:    { short: "前", full: "前置詞", color: "#b6c2d4", bg: "#252d3b", border: "#3d4a5e" },
    PREP:   { short: "前", full: "前置詞", color: "#b6c2d4", bg: "#252d3b", border: "#3d4a5e" },
    CONJ:   { short: "接", full: "接続詞", color: "#b6c2d4", bg: "#252d3b", border: "#3d4a5e" },
    CCONJ:  { short: "接", full: "接続詞", color: "#b6c2d4", bg: "#252d3b", border: "#3d4a5e" },
    SCONJ:  { short: "接", full: "接続詞", color: "#b6c2d4", bg: "#252d3b", border: "#3d4a5e" },
    PRON:   { short: "代", full: "代名詞", color: "#b6c2d4", bg: "#252d3b", border: "#3d4a5e" },
    DET:    { short: "限", full: "限定詞", color: "#b6c2d4", bg: "#252d3b", border: "#3d4a5e" },
    INTJ:   { short: "感", full: "間投詞", color: "#f0a6b8", bg: "#38212a", border: "#663a4b" },
    NUM:    { short: "数", full: "数詞",   color: "#b6c2d4", bg: "#252d3b", border: "#3d4a5e" },
    PART:   { short: "小", full: "小詞",   color: "#b6c2d4", bg: "#252d3b", border: "#3d4a5e" },
    PHRASE: { short: "句", full: "熟語・句", color: "#f5c57a", bg: "#332818", border: "#5e4925" },
  };

  function renderPosBadge(pos) {
    const key = String(pos ?? "").trim().toUpperCase();
    const meta = POS_SHORT_META[key];
    if (!meta) return "";
    return `<span title="${escapeHtml(meta.full)} (${escapeHtml(key)})" style="display:inline-block;font-size:10px;font-weight:700;line-height:1.25;padding:0 4px;border-radius:3px;margin-right:4px;vertical-align:middle;color:${meta.color};background:${meta.bg};border:1px solid ${meta.border}">${meta.short}</span>`;
  }

  function renderDictBtn(word) {
    return `<button type="button" data-mra-open-dict="${escapeHtml(word)}" title="辞書・派生語ツリーで開く" aria-label="辞書・派生語ツリーで開く" style="display:inline-flex;align-items:center;justify-content:center;padding:1px 5px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#9cc0ff;font-size:10px;line-height:1.2;cursor:pointer;vertical-align:middle">🌳</button>`;
  }

  function isShortLexicalText(text) {
    const clean = String(text || "").replace(/\s+/g, " ").trim();
    if (!clean || clean.length > 45 || /[.!?]$/.test(clean)) return false;
    const words = clean.split(/\s+/).filter(Boolean);
    return words.length >= 1 && words.length <= 4;
  }

  async function toggleSaveItem(item, btnEl) {
    const { savedItems = [] } = await chrome.storage.local.get("savedItems");
    const idx = savedItems.findIndex((x) => x.id === item.id);
    let nowSaved;
    if (idx >= 0) {
      savedItems.splice(idx, 1);
      savedIdSet.delete(item.id);
      nowSaved = false;
      showToast(`保存を解除しました: ${item.term.slice(0, 30)}`, "info", 1400);
    } else {
      savedItems.unshift({ ...item, savedAt: Date.now() });
      savedIdSet.add(item.id);
      nowSaved = true;
      showToast(`★ 保存しました: ${item.term.slice(0, 30)}`, "ok", 1400);
    }
    await chrome.storage.local.set({ savedItems });
    if (btnEl) {
      const label = btnEl.textContent.replace(/^[★☆]\s*/, "").trim();
      btnEl.textContent = (nowSaved ? "★" : "☆") + (label ? " " + label : "");
      btnEl.style.color = nowSaved ? "#f5c542" : "#7e8a9c";
      btnEl.style.borderColor = nowSaved ? "#8a6d20" : "#3a4254";
      btnEl.title = nowSaved ? "保存済み (クリックで解除)" : "メモ帳に保存";
    }
  }

  async function markWordKnown(lemma, rowEl) {
    const key = String(lemma || "").trim().toLowerCase();
    if (!key) return;
    const { knownWords = [] } = await chrome.storage.local.get("knownWords");
    if (!knownWords.includes(key)) {
      knownWords.push(key);
      knownWords.sort();
      knownWordSet.add(key);
      await chrome.storage.local.set({ knownWords });
    }
    if (rowEl) rowEl.remove();
    showToast(`✓ 「${key}」を既知に登録しました (保存一覧から解除可)`, "info", 1800);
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

  function renderLlmGuideHtml(errorMsg, guide, { showBackBtn = false } = {}) {
    const g = guide || {};
    const title = g.title || "LLM 機能を使うには初期設定が必要です";
    const summary = g.summary || "";
    const ollamaSteps = Array.isArray(g.ollama_steps) ? g.ollama_steps : [];
    const apiSteps = Array.isArray(g.api_steps) ? g.api_steps : [];
    const cmds = Array.isArray(g.commands) ? g.commands : [];
    const errLine = errorMsg && errorMsg !== summary
      ? `<div style="font-size:10px;color:#f5a69e;margin-bottom:4px;word-break:break-word">詳細: ${escapeHtml(errorMsg)}</div>`
      : "";
    const cmdHtml = cmds.length
      ? `<div style="display:flex;gap:4px;flex-wrap:wrap;margin:4px 0">${cmds.map((c) =>
          `<button type="button" data-mra-copy-cmd="${escapeHtml(c)}" title="コマンドをコピー" style="padding:2px 6px;border:1px solid #3a4254;border-radius:4px;background:#10141c;color:#9cc0ff;font-size:10px;cursor:pointer">📋 ${escapeHtml(c)}</button>`
        ).join("")}</div>`
      : "";
    const olHtml = ollamaSteps.length
      ? `<div style="margin-top:5px"><strong style="color:#d6e0f0">方法A: Ollama (無料・ローカル)</strong><div style="color:#b6c0d0;margin-top:2px">${ollamaSteps.map((s) => `<div>${escapeHtml(s)}</div>`).join("")}</div>${cmdHtml}</div>`
      : "";
    const apHtml = apiSteps.length
      ? `<div style="margin-top:5px"><strong style="color:#d6e0f0">方法B: 外部 API (OpenAI / Gemini / Claude 等)</strong><div style="color:#b6c0d0;margin-top:2px">${apiSteps.map((s) => `<div>${escapeHtml(s)}</div>`).join("")}</div></div>`
      : "";
    const backHtml = showBackBtn
      ? `<button type="button" data-mra-vlm-back style="padding:4px 8px;border:1px solid #3a4254;border-radius:5px;background:#161b24;color:#c0c8d8;font-size:11px;cursor:pointer">← 元の解析に戻る</button>`
      : "";

    return `
      <div style="margin-top:4px;padding:8px 9px;border-radius:6px;background:rgba(232,118,45,0.12);border:1px solid rgba(232,118,45,0.42);color:#eef2f7;font-size:11px;line-height:1.5">
        <div style="font-weight:bold;color:#ffcaa0;margin-bottom:3px">⚠ ${escapeHtml(title)}</div>
        ${errLine}
        ${summary ? `<div style="color:#d6dce6;margin-bottom:4px">${escapeHtml(summary)}</div>` : ""}
        ${olHtml}
        ${apHtml}
        <div style="margin-top:7px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">
          <button type="button" data-mra-open-options style="padding:4px 10px;border:0;border-radius:5px;background:#e8762d;color:#fff;font-size:11px;font-weight:bold;cursor:pointer">⚙ LLM・API設定を開く</button>
          ${backHtml}
        </div>
      </div>`;
  }

  // 要素を handle のドラッグで移動可能にする
  function makeDraggable(el, handle) {
    handle.style.cursor = "move";
    handle.addEventListener("mousedown", (e) => {
      if (e.target.closest("[data-mra-close]")) return; // 閉じるボタンは除外
      e.preventDefault();
      const rect = el.getBoundingClientRect();
      const offX = e.clientX - rect.left;
      const offY = e.clientY - rect.top;
      el.style.right = "auto";
      const move = (ev) => {
        let nl = ev.clientX - offX;
        let nt = ev.clientY - offY;
        nl = Math.max(0, Math.min(nl, window.innerWidth - 40));
        nt = Math.max(0, Math.min(nt, window.innerHeight - 24));
        el.style.left = `${nl}px`;
        el.style.top = `${nt}px`;
      };
      const up = () => {
        document.removeEventListener("mousemove", move, true);
        document.removeEventListener("mouseup", up, true);
      };
      document.addEventListener("mousemove", move, true);
      document.addEventListener("mouseup", up, true);
    }, true);
  }

  // ---------- toast ----------

  function showToast(text, kind = "info", ms = 2500) {
    if (!toastEl) {
      toastEl = document.createElement("div");
      Object.assign(toastEl.style, {
        position: "fixed", top: "12px", right: "12px", zIndex: Z + 2,
        padding: "8px 14px", borderRadius: "6px", fontSize: "13px",
        fontFamily: "system-ui, sans-serif", color: "#fff",
        boxShadow: "0 2px 8px rgba(0,0,0,.35)", pointerEvents: "none",
        transition: "opacity .2s", maxWidth: "320px", lineHeight: "1.5",
      });
      document.documentElement.appendChild(toastEl);
    }
    toastEl.style.background =
      kind === "error" ? "#c0392b" : kind === "ok" ? "#27733b" : "#2c3e50";
    toastEl.textContent = text;
    toastEl.style.opacity = "1";
    clearTimeout(toastTimer);
    if (ms > 0) {
      toastTimer = setTimeout(() => (toastEl.style.opacity = "0"), ms);
    }
  }

  // ============================================================
  // Phase 1: 吹き出し検出結果のオーバーレイ描画
  // ============================================================

  function stopUrlWatcher() {
    if (urlWatchTimer) {
      clearInterval(urlWatchTimer);
      urlWatchTimer = null;
    }
  }

  function startUrlWatcher() {
    stopUrlWatcher();
    lastOverlayUrl = location.href;
    // セッション有効中のみ 600ms 間隔で URL 変化 (SPA ページめくり) を監視
    urlWatchTimer = setInterval(() => {
      if (!sessionActive) {
        stopUrlWatcher();
        return;
      }
      if (location.href !== lastOverlayUrl) {
        lastOverlayUrl = location.href;
        handlePageTurn("url");
      }
    }, 600);
  }

  function clearOverlayVisuals() {
    cancelSelectOverlay();
    overlayEl?.remove(); overlayEl = null;
    debugEl?.remove(); debugEl = null;
    cropDebugEl?.remove(); cropDebugEl = null;
    boxEls.clear();
    regionOcrText.clear();
    editedRegionIds.clear();
    editedMergedTexts.clear();
    wordsCache.clear();
    translationCache.clear();
    closePopup();
  }

  function handlePageTurn(_reason) {
    if (!sessionActive || !autoClearOnPageTurn) return;
    clearOverlayVisuals();
    if (autoReanalyzeOnPageTurn) {
      clearTimeout(reanalyzeTimer);
      reanalyzeTimer = setTimeout(() => {
        if (!sessionActive) return;
        chrome.runtime.sendMessage({ type: "MRA_AUTO_REANALYZE" }).catch(() => {});
      }, 600);
    } else {
      sessionActive = false;
      stopUrlWatcher();
    }
  }

  function cancelSelectOverlay() {
    if (selectOverlayEl) {
      selectOverlayEl.remove();
      selectOverlayEl = null;
    }
  }

  function clearAll({ endSession = true } = {}) {
    clearOverlayVisuals();
    if (endSession) {
      sessionActive = false;
      stopUrlWatcher();
      clearTimeout(reanalyzeTimer);
    }
  }

  function stopActiveAsk({ notifyBackend = true, showStoppedMsg = true } = {}) {
    if (askTimerId) {
      clearInterval(askTimerId);
      askTimerId = null;
    }
    const reqId = activeAskRequestId;
    activeAskRequestId = null;
    if (popupEl) {
      const askSend = popupEl.querySelector("[data-mra-ask-send]");
      if (askSend) {
        askSend.textContent = "聞く";
        askSend.style.background = "#3b6cc9";
        askSend.title = "";
      }
      popupEl.querySelectorAll("[data-mra-ask-preset]").forEach((b) => {
        b.disabled = false;
        b.style.opacity = "1";
      });
      if (showStoppedMsg) {
        const askOut = popupEl.querySelector("[data-mra-ask-out]");
        if (askOut) {
          askOut.innerHTML =
            buildAskThreadHtml(askHistory) +
            `<div style="margin-top:${askHistory.length ? 6 : 0}px;color:#9aa3b2;font-size:11px">回答の生成を停止しました</div>`;
          askOut.scrollTop = askOut.scrollHeight;
        }
      }
    }
    if (notifyBackend && reqId) {
      chrome.runtime.sendMessage({ type: "MRA_ASK_CANCEL", request_id: reqId }).catch(() => {});
    }
  }

  function closePopup() {
    stopActiveAsk({ notifyBackend: true, showStoppedMsg: false });
    popupEl?.remove(); popupEl = null;
    currentPopupRegion = null;
    selectedRegions = [];
    mergePickMode = false;
    lastRenderedData = null;
    askHistory = [];
    lastAskQuestion = "";
    updateBoxHighlights();
  }

  function getActiveKey() {
    if (selectedRegions.length > 1) {
      return "merged:" + selectedRegions.map((r) => r.id).join("+");
    }
    return String(currentPopupRegion?.id ?? "");
  }

  const BOX_THEMES = {
    orange: {
      border: "2px solid rgba(255, 120, 0, .85)",
      bg: "rgba(255, 160, 60, .07)",
      hoverBorder: "2px solid rgba(255, 120, 0, .95)",
      hoverBg: "rgba(255, 160, 60, .22)",
      selBorder: "2px solid rgba(255, 160, 40, 1)",
      selBg: "rgba(255, 160, 60, .18)",
      shadow: "none",
    },
    blue: {
      border: "2px solid rgba(56, 189, 248, .88)",
      bg: "rgba(56, 189, 248, .08)",
      hoverBorder: "2px solid rgba(56, 189, 248, 1)",
      hoverBg: "rgba(56, 189, 248, .24)",
      selBorder: "2px solid rgba(125, 211, 252, 1)",
      selBg: "rgba(56, 189, 248, .22)",
      shadow: "none",
    },
    green: {
      border: "2px solid rgba(52, 211, 153, .85)",
      bg: "rgba(52, 211, 153, .07)",
      hoverBorder: "2px solid rgba(52, 211, 153, 1)",
      hoverBg: "rgba(52, 211, 153, .22)",
      selBorder: "2px solid rgba(110, 231, 183, 1)",
      selBg: "rgba(52, 211, 153, .18)",
      shadow: "none",
    },
    subtle_dotted: {
      border: "1.5px dashed rgba(128, 128, 128, .58)",
      bg: "transparent",
      hoverBorder: "1.5px dashed rgba(128, 128, 128, .92)",
      hoverBg: "rgba(128, 128, 128, .13)",
      selBorder: "2px solid rgba(150, 150, 150, .95)",
      selBg: "rgba(128, 128, 128, .15)",
      shadow: "0 0 0 1px rgba(255, 255, 255, .32)",
    },
    ultra_minimal: {
      border: "1px dotted rgba(128, 128, 128, .28)",
      bg: "transparent",
      hoverBorder: "1.5px solid rgba(255, 120, 0, .78)",
      hoverBg: "rgba(255, 160, 60, .14)",
      selBorder: "2px solid rgba(255, 140, 40, .95)",
      selBg: "rgba(255, 160, 60, .14)",
      shadow: "none",
    },
  };

  function getBoxPalette() {
    if (overlayBoxTheme === "mode_auto") {
      return currentOverlayMode === "text" ? BOX_THEMES.blue : BOX_THEMES.orange;
    }
    return BOX_THEMES[overlayBoxTheme] || BOX_THEMES.orange;
  }

  function updateBoxHighlights() {
    const pal = getBoxPalette();

    const orderMap = new Map(selectedRegions.map((r, idx) => [r.id, idx + 1]));
    for (const [id, box] of boxEls.entries()) {
      const ord = orderMap.get(id);
      const badge = box.querySelector("[data-mra-order]");
      if (ord !== undefined && selectedRegions.length > 1) {
        box.style.border = "2px solid rgba(72, 168, 255, .95)";
        box.style.background = "rgba(72, 168, 255, .18)";
        box.style.boxShadow = "none";
        if (badge) {
          badge.textContent = String(ord);
          badge.style.display = "flex";
        }
      } else if (ord === 1) {
        box.style.border = pal.selBorder;
        box.style.background = pal.selBg;
        box.style.boxShadow = pal.shadow;
        if (badge) badge.style.display = "none";
      } else {
        box.style.border = pal.border;
        box.style.background = pal.bg;
        box.style.boxShadow = pal.shadow;
        if (badge) badge.style.display = "none";
      }
    }
  }

  function joinRegionTexts(texts) {
    let acc = "";
    for (const raw of texts) {
      const t = (raw || "").trim();
      if (!t) continue;
      if (!acc) {
        acc = t;
      } else if (acc.endsWith("-")) {
        acc = acc.slice(0, -1) + t;
      } else {
        acc += " " + t;
      }
    }
    return acc;
  }

  function renderOverlay(result) {
    clearAll({ endSession: false });
    sessionActive = true;
    currentOverlayMode = result?.mode === "text" ? "text" : "bubble";
    const isTextMode = currentOverlayMode === "text";

    const scaleX = window.innerWidth / result.width;
    const scaleY = window.innerHeight / result.height;

    overlayEl = document.createElement("div");
    overlayEl.id = "mra-overlay";
    Object.assign(overlayEl.style, {
      position: "fixed", inset: "0", zIndex: Z,
      pointerEvents: "none",
    });

    // クリック単位はテキスト領域 (region)。連結吹き出しでもテキストごとに分かれる。
    const pad = 3; // ハイライトを少し広げてクリックしやすくする
    const initPal = getBoxPalette();

    for (const r of result.regions) {
      const bx = r.x1, by = r.y1, bw = r.x2 - r.x1, bh = r.y2 - r.y1;
      const box = document.createElement("div");
      Object.assign(box.style, {
        position: "fixed",
        left: `${bx * scaleX - pad}px`,
        top: `${by * scaleY - pad}px`,
        width: `${bw * scaleX + pad * 2}px`,
        height: `${bh * scaleY + pad * 2}px`,
        border: initPal.border,
        borderRadius: "6px",
        background: initPal.bg,
        boxShadow: initPal.shadow,
        cursor: "pointer",
        pointerEvents: "auto",
        boxSizing: "border-box",
        transition: "background .12s, border-color .12s",
      });
      box.dataset.mraBox = "true";
      box.title = "クリックで解析 / Shift+クリックで複数枠を連結";

      const badge = document.createElement("span");
      badge.dataset.mraOrder = "1";
      Object.assign(badge.style, {
        position: "absolute", top: "-8px", left: "-8px",
        width: "18px", height: "18px", borderRadius: "50%",
        background: "#2d8cff", color: "#fff", fontSize: "11px",
        fontWeight: "bold", display: "none", alignItems: "center",
        justifyContent: "center", boxShadow: "0 1px 4px rgba(0,0,0,.4)",
        pointerEvents: "none", fontFamily: "system-ui, sans-serif",
      });
      box.appendChild(badge);

      box.addEventListener("mouseenter", () => {
        if (!selectedRegions.some((s) => s.id === r.id)) {
          const pal = getBoxPalette();
          box.style.border = pal.hoverBorder;
          box.style.background = pal.hoverBg;
        }
      });
      box.addEventListener("mouseleave", () => {
        updateBoxHighlights();
      });
      box.addEventListener("click", (ev) => {
        ev.stopPropagation();
        if (popupEl && (ev.shiftKey || mergePickMode)) {
          toggleMergeRegion(r);
        } else {
          openPopup(r, box.getBoundingClientRect());
        }
      });
      boxEls.set(r.id, box);
      overlayEl.appendChild(box);
    }
    document.documentElement.appendChild(overlayEl);
    startUrlWatcher();

    const n = result.regions.length;
    if (n > 0) {
      const msg = isTextMode
        ? `[全テキスト] ${n} 個検出 (吹き出し外・ナレーション含む)`
        : `[吹き出しのみ] ${n} 個検出 (枠外文字は Alt+D で全テキストへ)`;
      showToast(msg, "ok");
    } else {
      showToast(
        isTextMode ? "[全テキスト] テキストが見つかりませんでした" : "[吹き出しのみ] 見つかりませんでした (Alt+D で全テキスト可)",
        "info",
      );
    }
  }

  // ============================================================
  // ドラッグ矩形選択 (Alt+S: 枠外テキスト救済・常駐ゼロ)
  // ============================================================

  function startSelectRegionMode() {
    cancelSelectOverlay();
    closePopup();

    const veil = document.createElement("div");
    Object.assign(veil.style, {
      position: "fixed", inset: "0", zIndex: Z + 3,
      background: "rgba(10, 14, 22, 0.25)",
      cursor: "crosshair", userSelect: "none",
    });

    const hint = document.createElement("div");
    Object.assign(hint.style, {
      position: "fixed", top: "14px", left: "50%", transform: "translateX(-50%)",
      padding: "6px 14px", borderRadius: "6px", background: "#1f2530",
      color: "#e8eaed", fontSize: "12px", fontFamily: "system-ui, sans-serif",
      boxShadow: "0 4px 16px rgba(0,0,0,.45)", pointerEvents: "none",
    });
    hint.textContent = "解析したい文字の範囲をドラッグで囲ってください (Esc / 右クリックでキャンセル)";
    veil.appendChild(hint);

    const rectEl = document.createElement("div");
    Object.assign(rectEl.style, {
      position: "fixed", display: "none", pointerEvents: "none",
      border: "2px solid #ff8c32", background: "rgba(255, 140, 50, 0.16)",
      borderRadius: "4px", boxSizing: "border-box",
    });
    veil.appendChild(rectEl);

    let startX = 0, startY = 0, dragging = false;

    veil.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      cancelSelectOverlay();
    });

    veil.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      dragging = true;
      startX = e.clientX;
      startY = e.clientY;
      Object.assign(rectEl.style, {
        display: "block", left: `${startX}px`, top: `${startY}px`, width: "0px", height: "0px",
      });
    });

    veil.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const x = Math.min(startX, e.clientX);
      const y = Math.min(startY, e.clientY);
      const w = Math.abs(e.clientX - startX);
      const h = Math.abs(e.clientY - startY);
      Object.assign(rectEl.style, {
        left: `${x}px`, top: `${y}px`, width: `${w}px`, height: `${h}px`,
      });
    });

    veil.addEventListener("mouseup", (e) => {
      if (!dragging) return;
      dragging = false;
      const x = Math.min(startX, e.clientX);
      const y = Math.min(startY, e.clientY);
      const w = Math.abs(e.clientX - startX);
      const h = Math.abs(e.clientY - startY);
      cancelSelectOverlay();
      if (w < 12 || h < 12) {
        showToast("範囲が小さすぎます。ドラッグで囲ってください", "info", 1500);
        return;
      }

      const vw = window.innerWidth || 1;
      const vh = window.innerHeight || 1;
      const normRect = { x: x / vw, y: y / vh, w: w / vw, h: h / vh };
      const customId = ++customRegionSeq;
      const fakeRegion = { id: customId, x1: x, y1: y, x2: x + w, y2: y + h, isCustomRect: true, normRect };
      const anchorRect = { left: x, top: y, right: x + w, bottom: y + h, width: w, height: h };

      openPopupForCustomRect(fakeRegion, anchorRect);
    });

    document.documentElement.appendChild(veil);
    selectOverlayEl = veil;
  }

  function openPopupForCustomRect(region, anchorRect) {
    openPopup(region, anchorRect);
    const body = popupEl?.querySelector("[data-mra-body]");
    if (body) body.innerHTML = `<div style="color:#9aa3b2">選択範囲をOCR解析中...</div>`;
    chrome.runtime.sendMessage({
      type: "MRA_SELECT_RECT",
      payload: { region_id: region.id, normRect: region.normRect },
    });
  }

  function openPopupForSelection(rawText) {
    const cleanText = String(rawText || "").replace(/\s+/g, " ").trim();
    if (!cleanText) return;
    let anchorRect = {
      left: Math.max(20, window.innerWidth - 440),
      top: 24,
      right: Math.max(40, window.innerWidth - 20),
      bottom: 24,
      width: 0,
      height: 0,
    };
    try {
      const sel = window.getSelection();
      if (sel && sel.rangeCount > 0) {
        const rect = sel.getRangeAt(0).getBoundingClientRect();
        if (rect && (rect.width > 0 || rect.height > 0)) {
          anchorRect = rect;
        }
      }
    } catch (_) {}

    const selId = ++customRegionSeq;
    const fakeRegion = { id: selId, isWebSelection: true, selectionText: cleanText };
    regionOcrText.set(selId, cleanText);
    openPopup(fakeRegion, anchorRect);
    const body = popupEl?.querySelector("[data-mra-body]");
    if (body && body.textContent === "再解析中...") {
      body.textContent = "選択テキストを解析中...";
    }
  }

  // ---------- デバッグパネル ----------
  // 「実際にキャプチャされた画像 + 検出枠」を表示する。
  // 問題発生時に「入力(キャプチャ)側か検出器側か」を切り分けるためのもの。
  function showDebugPanel(dataUrl) {
    debugEl?.remove();
    debugEl = document.createElement("div");
    Object.assign(debugEl.style, {
      position: "fixed", left: "12px", bottom: "12px", zIndex: Z + 2,
      background: "#1f2530", color: "#e8eaed", borderRadius: "10px",
      padding: "10px", boxShadow: "0 6px 24px rgba(0,0,0,.45)",
      fontFamily: "system-ui, sans-serif", fontSize: "12px",
      pointerEvents: "auto",
    });
    debugEl.innerHTML = `
      <div style="display:flex;gap:10px;align-items:center;margin-bottom:8px">
        <strong>デバッグ: キャプチャ画像と検出結果</strong>
        <a data-save download="mra-debug.png"
           style="color:#f0a050;cursor:pointer;text-decoration:underline">保存</a>
        <span data-close style="cursor:pointer;margin-left:auto;font-size:16px">×</span>
      </div>
      <img style="max-width:44vw;max-height:55vh;display:block;border-radius:6px">`;
    debugEl.querySelector("img").src = dataUrl;
    debugEl.querySelector("[data-save]").href = dataUrl;
    debugEl.querySelector("[data-close]")
      .addEventListener("click", () => { debugEl?.remove(); debugEl = null; });
    document.documentElement.appendChild(debugEl);
  }

  // ---------- OCR 入力画像デバッグパネル ----------
  // debugMode ON でテキスト領域をクリックすると、OCR に渡した切り抜き画像を表示する。
  function showCropDebug(region, anchorRect) {
    cropDebugEl?.remove();

    const el = document.createElement("div");
    Object.assign(el.style, {
      position: "fixed", zIndex: Z + 1, left: "-9999px", top: "0",
      background: "#1f2530", color: "#e8eaed", borderRadius: "10px",
      padding: "10px", fontFamily: "system-ui, sans-serif", fontSize: "12px",
      boxShadow: "0 6px 24px rgba(0,0,0,.45)", pointerEvents: "auto", maxWidth: "300px",
    });

    const header = document.createElement("div");
    Object.assign(header.style, {
      display: "flex", justifyContent: "space-between",
      alignItems: "center", marginBottom: "6px",
    });

    const title = document.createElement("span");
    Object.assign(title.style, { color: "#f0a050", fontWeight: "bold", fontSize: "11px" });
    title.textContent = `OCR入力 #${region.id}`;

    const closeBtn = document.createElement("span");
    Object.assign(closeBtn.style, { cursor: "pointer", fontSize: "16px",
      padding: "0 2px", marginLeft: "12px" });
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", () => { cropDebugEl?.remove(); cropDebugEl = null; });

    header.appendChild(title);
    header.appendChild(closeBtn);
    el.appendChild(header);

    const img = new Image();
    Object.assign(img.style, {
      maxWidth: "280px", maxHeight: "200px",
      display: "block", borderRadius: "4px", border: "1px solid #3a4254",
    });
    img.src = region.crop;
    el.appendChild(img);

    document.documentElement.appendChild(el);
    cropDebugEl = el;

    const positionPanel = () => {
      if (!cropDebugEl) return;
      const cw = el.offsetWidth || 300;
      const ch = el.offsetHeight || 220;
      let left = anchorRect.left;
      let top = anchorRect.bottom + 8;
      if (left + cw > window.innerWidth - 8) left = window.innerWidth - cw - 8;
      if (left < 8) left = 8;
      if (top + ch > window.innerHeight - 8) top = anchorRect.top - ch - 8;
      if (top < 8) top = 8;
      el.style.left = `${left}px`;
      el.style.top = `${top}px`;
    };

    if (img.complete) positionPanel();
    else img.addEventListener("load", positionPanel, { once: true });
  }

  // ---------- ポップアップ外枠 ----------
  // Phase 1: ポップアップの DOM を構築し、ローディング状態を表示する。
  // Phase 2 のデータは background からの MRA_WORDS メッセージで renderBubbleWords() に届く。

  function updatePopupHeader() {
    if (!popupEl) return;
    const titleEl = popupEl.querySelector("[data-mra-title]");
    const mergeBtn = popupEl.querySelector("[data-mra-merge-btn]");
    const swapBtn = popupEl.querySelector("[data-mra-swap-btn]");
    const unmergeBtn = popupEl.querySelector("[data-mra-unmerge-btn]");
    const isMerged = selectedRegions.length > 1;
    const isWebSel = !!currentPopupRegion?.isWebSelection;
    if (titleEl) {
      if (isWebSel) {
        titleEl.textContent = "選択テキスト";
      } else {
        titleEl.textContent = isMerged
          ? `連結 ${selectedRegions.map((r) => `#${r.id}`).join(" + ")}`
          : `テキスト #${currentPopupRegion?.id ?? ""}`;
      }
    }
    if (mergeBtn) {
      if (isWebSel) {
        mergeBtn.style.display = "none";
      } else {
        mergeBtn.style.display = "";
        mergeBtn.style.background = mergePickMode ? "#2d8cff" : "#161b24";
        mergeBtn.style.color = mergePickMode ? "#fff" : "#9aa3b2";
        mergeBtn.style.borderColor = mergePickMode ? "#2d8cff" : "#3a4254";
        mergeBtn.textContent = mergePickMode ? "枠を選択中..." : "+連結";
      }
    }
    if (swapBtn) swapBtn.style.display = isMerged ? "inline-block" : "none";
    if (unmergeBtn) unmergeBtn.style.display = isMerged ? "inline-block" : "none";
  }

  function triggerSelectedAnalysis() {
    if (!popupEl || selectedRegions.length === 0) return;
    stopActiveAsk({ notifyBackend: true, showStoppedMsg: false });
    currentPopupRegion = selectedRegions[0];
    askHistory = [];
    lastAskQuestion = "";
    updatePopupHeader();
    updateBoxHighlights();

    const body = popupEl.querySelector("[data-mra-body]");
    if (selectedRegions.length === 1) {
      const r = selectedRegions[0];
      if (r.isCustomRect || r.isWebSelection || editedRegionIds.has(r.id)) {
        const hit = wordsCache.get(`${r.id}:${currentMinLevel}`);
        if (hit) {
          renderBubbleWords(hit);
        } else if (regionOcrText.has(r.id)) {
          if (body) body.innerHTML = `<div style="color:#9aa3b2">再解析中...</div>`;
          chrome.runtime.sendMessage({
            type: "MRA_ANALYZE_TEXT",
            payload: { region_id: r.id, text: regionOcrText.get(r.id), minLevel: currentMinLevel },
          });
        }
        return;
      }
      const hit = wordsCache.get(`${r.id}:${currentMinLevel}`);
      if (hit) {
        renderBubbleWords(hit);
      } else {
        if (body) body.innerHTML = `<div style="color:#9aa3b2">取得中...</div>`;
        chrome.runtime.sendMessage({ type: "MRA_FETCH_WORDS", region: r, minLevel: currentMinLevel });
      }
      return;
    }

    // 連結モード: 未 OCR の枠があれば先に OCR 取得を要求して待機
    const missing = selectedRegions.filter((r) => !regionOcrText.has(r.id));
    if (missing.length > 0) {
      if (body) body.innerHTML = `<div style="color:#9aa3b2">連結枠をOCR取得中... (${selectedRegions.length - missing.length}/${selectedRegions.length})</div>`;
      for (const r of missing) {
        chrome.runtime.sendMessage({ type: "MRA_FETCH_WORDS", region: r, minLevel: currentMinLevel });
      }
      return;
    }

    // 全枠の OCR テキストが揃っているので 1 文に結合して即再解析
    const mergedIds = selectedRegions.map((r) => r.id);
    const mergedKey = `merged:${mergedIds.join("+")}`;
    const combined = editedMergedTexts.get(mergedKey) || joinRegionTexts(selectedRegions.map((r) => regionOcrText.get(r.id) || ""));
    const cacheKey = `${mergedKey}:${currentMinLevel}`;
    const hit = wordsCache.get(cacheKey);
    if (hit) {
      renderBubbleWords(hit);
      return;
    }
    if (body) body.innerHTML = `<div style="color:#9aa3b2">連結テキストを解析中...</div>`;
    chrome.runtime.sendMessage({
      type: "MRA_ANALYZE_TEXT",
      payload: {
        region_id: selectedRegions[0].id,
        merged_ids: mergedIds,
        text: combined,
        minLevel: currentMinLevel,
      },
    });
  }

  function toggleMergeRegion(region) {
    const idx = selectedRegions.findIndex((r) => r.id === region.id);
    if (idx >= 0) {
      if (selectedRegions.length > 1) {
        selectedRegions.splice(idx, 1);
      }
    } else {
      selectedRegions.push(region);
    }
    mergePickMode = false;
    triggerSelectedAnalysis();
  }

  function openPopup(region, anchorRect) {
    closePopup();
    currentPopupRegion = region;
    selectedRegions = [region];
    mergePickMode = false;
    updateBoxHighlights();

    if (debugMode && region.crop) showCropDebug(region, anchorRect);

    popupEl = document.createElement("div");
    Object.assign(popupEl.style, {
      position: "fixed", zIndex: Z + 1,
      minWidth: "280px", maxWidth: "420px",
      maxHeight: "80vh", overflowY: "auto",
      background: "#1f2530", color: "#e8eaed",
      borderRadius: "10px", padding: "12px 14px",
      fontFamily: "system-ui, sans-serif", fontSize: "13px",
      boxShadow: "0 6px 24px rgba(0,0,0,.45)", lineHeight: "1.6",
    });
    popupEl.innerHTML = `
      <div data-mra-header style="display:flex;justify-content:space-between;align-items:center;gap:5px;margin-bottom:8px;user-select:none">
        <strong data-mra-title style="font-size:14px;white-space:nowrap">テキスト #${region.id}</strong>
        <button type="button" data-mra-merge-btn title="他の枠をクリックして1文に連結 (Shift+クリックでも可)" style="padding:2px 6px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#9aa3b2;font-size:10px;cursor:pointer">+連結</button>
        <button type="button" data-mra-swap-btn title="連結の順番を反転" style="display:none;padding:2px 5px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#9aa3b2;font-size:10px;cursor:pointer">↔</button>
        <button type="button" data-mra-unmerge-btn title="連結を解除して単一枠に戻す" style="display:none;padding:2px 5px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#9aa3b2;font-size:10px;cursor:pointer">解除</button>
        <select data-mra-level title="表示レベル下限を切替" style="margin-left:auto;padding:2px 4px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#c0c8d8;font-size:11px;cursor:pointer">
          ${["ALL","A1","A2","B1","B2","C1","C2"].map((lv) =>
            `<option value="${lv}" ${lv === currentMinLevel ? "selected" : ""}>${lv === "ALL" ? "全語" : lv + "+"}</option>`
          ).join("")}
        </select>
        <span data-mra-close style="cursor:pointer;padding:0 4px;font-size:16px">×</span>
      </div>
      <div data-mra-body style="color:#9aa3b2;min-height:32px">取得中...</div>`;
    popupEl.querySelector("[data-mra-close]").addEventListener("click", closePopup);

    const stopDown = (el) => el && el.addEventListener("mousedown", (e) => e.stopPropagation());
    const mergeBtn = popupEl.querySelector("[data-mra-merge-btn]");
    const swapBtn = popupEl.querySelector("[data-mra-swap-btn]");
    const unmergeBtn = popupEl.querySelector("[data-mra-unmerge-btn]");
    const lvSel = popupEl.querySelector("[data-mra-level]");
    [mergeBtn, swapBtn, unmergeBtn, lvSel].forEach(stopDown);

    mergeBtn.addEventListener("click", () => {
      mergePickMode = !mergePickMode;
      updatePopupHeader();
      if (mergePickMode) {
        showToast("連結したい別のオレンジ枠をクリックしてください", "info", 2200);
      }
    });
    swapBtn.addEventListener("click", () => {
      if (selectedRegions.length > 1) {
        selectedRegions.reverse();
        triggerSelectedAnalysis();
      }
    });
    unmergeBtn.addEventListener("click", () => {
      if (selectedRegions.length > 1) {
        selectedRegions = [selectedRegions[0]];
        mergePickMode = false;
        triggerSelectedAnalysis();
      }
    });

    lvSel.addEventListener("change", (e) => {
      currentMinLevel = e.target.value;
      chrome.storage?.sync?.set({ minLevel: currentMinLevel }).catch(() => {});
      triggerSelectedAnalysis();
    });
    makeDraggable(popupEl, popupEl.querySelector("[data-mra-header]"));

    // 吹き出しの右側に出す。はみ出すなら左側へ
    document.documentElement.appendChild(popupEl);
    const pw = popupEl.offsetWidth, ph = popupEl.offsetHeight;
    let left = anchorRect.right + 8;
    if (left + pw > window.innerWidth - 8) left = anchorRect.left - pw - 8;
    if (left < 8) left = 8;
    let top = anchorRect.top;
    if (top + ph > window.innerHeight - 8) top = window.innerHeight - ph - 8;
    if (top < 8) top = 8;
    popupEl.style.left = `${left}px`;
    popupEl.style.top = `${top}px`;

    triggerSelectedAnalysis();
  }

  // OCRテキストを1語ずつクリック可能なspanへ分割 (UI逃げ道②: 任意の語を即辞書引き)
  function renderClickableText(text) {
    const src = String(text ?? "");
    const re = /[A-Za-z][A-Za-z'’\-]*/g;
    let out = "";
    let lastIndex = 0;
    let match;
    while ((match = re.exec(src)) !== null) {
      if (match.index > lastIndex) {
        out += escapeHtml(src.slice(lastIndex, match.index));
      }
      const word = match[0];
      const safeWord = escapeHtml(word);
      out += `<span data-mra-word="${safeWord}" style="cursor:pointer;border-bottom:1px dotted rgba(160,180,210,0.4)" title="クリックで辞書引き">${safeWord}</span>`;
      lastIndex = re.lastIndex;
    }
    if (lastIndex < src.length) {
      out += escapeHtml(src.slice(lastIndex));
    }
    return out;
  }

  // 同じページで既に OCR 済みの近傍テキストを文脈文字列として組み立てる (選択中の連結枠は除外)
  function buildNearbyContext(regionId) {
    const exclude = new Set(selectedRegions.map((r) => r.id));
    exclude.add(regionId);
    const entries = [...regionOcrText.entries()]
      .filter(([id, t]) => !exclude.has(id) && t)
      .sort((a, b) => a[0] - b[0]);
    if (entries.length === 0) return "";
    const prev = entries.filter(([id]) => id < regionId).slice(-2);
    const next = entries.filter(([id]) => id > regionId).slice(0, 1);
    return [...prev, ...next].map(([, t]) => t).join("\n");
  }

  // ============================================================
  // Phase 2: ポップアップ本体の描画
  // ============================================================

  function renderWordsStatus(data) {
    if (!popupEl || data.region_id !== currentPopupRegion?.id) return;
    const body = popupEl.querySelector("[data-mra-body]");
    if (!body) return;
    ensureAnimStyle();
    if (!data.ocr_ready) {
      const sec = Math.max(0, Math.round(data.uptime_sec ?? 0));
      const stage = escapeHtml(data.stage || "OCR・辞書モデル読込中...");
      body.innerHTML =
        `<div style="padding:4px 0">` +
        `<div style="display:flex;align-items:center;gap:6px;color:#f5c57a;font-weight:600;font-size:12px">` +
        `<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#f1c40f;animation:mra-pulse 1s infinite ease-in-out;flex-shrink:0"></span>` +
        `<span>起動準備中 (${sec}s経過)</span>` +
        `</div>` +
        `<div style="font-size:11px;color:#c0c8d8;margin-top:4px">${stage}</div>` +
        `<div style="font-size:10px;color:#7e8a9c;margin-top:3px">初回は OCR 読込のため通常 15〜25 秒ほどかかります。完了次第自動で表示されます。</div>` +
        `</div>`;
    } else {
      body.innerHTML = `<div style="color:#9aa3b2;font-size:12px">${escapeHtml(data.stage || "文字認識・解析中...")}</div>`;
    }
  }

  function renderBubbleWords(data) {
    if (activeAskRequestId) {
      stopActiveAsk({ notifyBackend: true, showStoppedMsg: false });
    }
    if (data && data.region_id !== undefined && !data.error) {
      const lv = data.min_level || currentMinLevel;
      if (Array.isArray(data.merged_ids) && data.merged_ids.length > 1) {
        wordsCache.set(`merged:${data.merged_ids.join("+")}:${lv}`, data);
      } else {
        wordsCache.set(`${data.region_id}:${lv}`, data);
        if (data.text !== undefined) {
          regionOcrText.set(data.region_id, data.text);
        }
        // 連結モードで他枠の OCR 到着を待っていた場合、揃い次第自動で統合解析を発火
        if (selectedRegions.length > 1 && selectedRegions.some((r) => r.id === data.region_id)) {
          if (selectedRegions.every((r) => regionOcrText.has(r.id))) {
            triggerSelectedAnalysis();
          }
          return;
        }
      }
    }
    if (!popupEl || data.region_id !== currentPopupRegion?.id) return;
    if (selectedRegions.length > 1 && (!Array.isArray(data.merged_ids) || data.merged_ids.join("+") !== selectedRegions.map((r) => r.id).join("+"))) {
      return;
    }

    lastRenderedData = data;
    const body = popupEl.querySelector("[data-mra-body]");
    if (!body) return;

    const parts = [];

    const buildEditorHtml = (initialText) => `
      <div data-mra-edit-box style="display:none;margin-top:6px">
        <textarea data-mra-edit-input rows="3" style="width:100%;box-sizing:border-box;padding:5px 7px;border:1px solid #4a5a75;border-radius:5px;background:#10141c;color:#e8eaed;font-size:12px;line-height:1.45;resize:vertical;font-family:inherit;outline:none">${escapeHtml(initialText || "")}</textarea>
        <div style="display:flex;gap:6px;margin-top:4px;align-items:center">
          <button type="button" data-mra-edit-apply style="padding:3px 10px;border:0;border-radius:4px;background:#2d6cdf;color:#fff;font-size:11px;cursor:pointer">再解析 (Ctrl+Enter)</button>
          <button type="button" data-mra-edit-cancel style="padding:3px 8px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#9aa3b2;font-size:11px;cursor:pointer">キャンセル</button>
        </div>
      </div>`;

    const hasCrop = selectedRegions.length === 1 && !!currentPopupRegion?.crop;
    const vlmBtn = hasCrop
      ? `<button type="button" data-mra-vlm-btn title="VLM (Gemma等) で高精度再読取 — 装飾文字・コマなし向け" style="padding:1px 6px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#9cc0ff;font-size:10px;cursor:pointer">🤖 VLM</button>`
      : "";

    if (data.text) {
      const PATTERN_META = {
        SV:   { name: "第1文型", color: "#b6c2d4", bg: "#252d3b", border: "#3d4a5e" },
        SVC:  { name: "第2文型", color: "#8fd4a4", bg: "#1f3328", border: "#315b43" },
        SVO:  { name: "第3文型", color: "#9cc0ff", bg: "#1e2c44", border: "#34507e" },
        SVOO: { name: "第4文型", color: "#f5c57a", bg: "#342b1c", border: "#6b542c" },
        SVOC: { name: "第5文型", color: "#c9a6ff", bg: "#2d2240", border: "#553f7a" },
      };
      const renderChunkPatternBadge = (pattern, elements) => {
        if (!pattern) return "";
        const base = String(pattern).replace(/^\(S\)/, "S");
        const meta = PATTERN_META[base] || PATTERN_META.SV;
        const isImp = String(pattern).startsWith("(S)");
        const label = `${pattern} (${isImp ? "命令文・" : ""}${meta.name})`;
        const elemParts = [];
        if (elements && typeof elements === "object") {
          for (const k of ["S", "V", "O", "O1", "O2", "C"]) {
            if (elements[k]) elemParts.push(`${k}=${elements[k]}`);
          }
        }
        const title = elemParts.length ? `${label}: ${elemParts.join(" / ")}` : label;
        return `<span title="${escapeHtml(title)}" style="display:inline-block;font-size:9px;font-weight:bold;padding:0 4px;border-radius:4px;margin-left:3px;color:${meta.color};background:${meta.bg};border:1px solid ${meta.border}">[${escapeHtml(pattern)}]</span>`;
      };
      const hasChunks = (data.chunks?.length || 0) >= 2 || (data.chunks || []).some((ch) => Boolean(ch.pattern));
      const chunkBtn = hasChunks
        ? `<button data-mra-chunk-toggle style="padding:1px 6px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#9aa3b2;font-size:10px;cursor:pointer">チャンク区切り</button>`
        : "";
      const chunksHtml = hasChunks
        ? `<div data-mra-chunks-box style="display:none;margin-top:6px;padding:6px 8px;border-radius:6px;background:#161b24;border:1px solid #2e3748;font-size:12px;line-height:1.7">` +
          data.chunks.map((ch) =>
            `<span style="display:inline-block;margin:1px 0">` +
            `<span style="color:#e8eaed">${renderClickableText(ch.text)}</span>` +
            (ch.role ? `<span style="font-size:9px;color:#7f8ea3;margin-left:3px">[${escapeHtml(ch.role)}]</span>` : "") +
            renderChunkPatternBadge(ch.pattern, ch.elements) +
            `</span>`
          ).join(` <span style="color:#e8762d;font-weight:bold">/</span> `) +
          `</div>`
        : "";
      const metaBadges = [];
      if (data.ocr_engine && String(data.ocr_engine).startsWith("vlm:")) {
        metaBadges.push(`<span style="color:#9cc0ff">VLM読取 (${escapeHtml(String(data.ocr_engine).slice(4))}, ${data.vlm_elapsed_ms || 0}ms)</span>`);
      }
      if (Array.isArray(data.ocr_repairs) && data.ocr_repairs.length > 0) {
        metaBadges.push(`<span style="color:#82b390">自動補正: ${data.ocr_repairs.map((r) => `${escapeHtml(r.from)} → ${escapeHtml(r.to)}`).join(", ")}</span>`);
      }
      const repairsHtml = metaBadges.length
        ? `<div style="margin-top:3px;font-size:10px;display:flex;gap:8px;flex-wrap:wrap">${metaBadges.join("")}</div>`
        : "";

      const cachedTrForSave = translationCache.get(`${getActiveKey()}:${translateForm}`);
      parts.push(`
        <div style="margin-bottom:8px">
          <div style="display:flex;align-items:center;gap:5px;margin-bottom:3px;flex-wrap:wrap">
            <span style="font-size:11px;color:#6b7584">テキスト <span style="font-size:10px;color:#556070">(クリックで即辞書)</span></span>
            ${renderSpeakBtn(data.text, "セリフ全文を読み上げ")}
            ${isShortLexicalText(data.text) ? renderDictBtn(data.text) : ""}
            ${renderSaveBtn("sentence", data.text, cachedTrForSave?.translation || "", "", "", "")}
            <span style="margin-left:auto;display:inline-flex;gap:4px;align-items:center">
              ${vlmBtn}
              <button type="button" data-mra-edit-btn title="OCRテキストを修正して再解析" style="padding:1px 6px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#9aa3b2;font-size:10px;cursor:pointer">✎ 編集</button>
              ${chunkBtn}
            </span>
          </div>
          <div data-mra-ocr-text style="font-size:13px;line-height:1.6">${renderClickableText(data.text)}</div>
          ${repairsHtml}
          ${buildEditorHtml(data.text)}
          ${chunksHtml}
          <div data-mra-lookup-box style="display:none;margin-top:6px;padding:6px 8px;border-radius:6px;background:#161b24;border:1px solid #3a4254;font-size:12px"></div>
        </div>`);
    }

    const visibleWords = (data.words || []).filter((w) => !knownWordSet.has(String(w.lemma || w.word).toLowerCase()));
    if (visibleWords.length) {
      const rows = visibleWords.map((w) => {
        const lemma = w.lemma || w.word;
        const collocBadge = w.in_collocation
          ? ` <span style="font-size:10px;color:#8fd4a4;margin-left:4px;white-space:nowrap" title="下のコロケーションの一部として使われています">🔗 ${escapeHtml(w.in_collocation)}</span>`
          : "";
        return `
        <tr data-mra-word-row="${escapeHtml(lemma)}">
          <td style="padding:2px 6px 2px 0;color:#e8eaed;white-space:nowrap">${escapeHtml(w.word)} ${renderSpeakBtn(w.word, `${w.word} を読み上げ`)}</td>
          <td style="padding:2px 6px 2px 0;color:#9aa3b2;font-size:11px;white-space:nowrap">${renderPosBadge(w.pos)}${escapeHtml(w.level)}</td>
          <td style="padding:2px 4px 2px 0;color:#c0c8d8">${escapeHtml(w.ja)}${collocBadge}</td>
          <td style="padding:2px 0;white-space:nowrap;text-align:right">${renderDictBtn(lemma)} ${renderSaveBtn("word", lemma, w.ja, w.level, data.text || "")} ${renderKnownBtn(lemma)}</td>
        </tr>`;
      }).join("");
      parts.push(`
        <div style="margin-bottom:8px">
          <div style="font-size:11px;color:#6b7584;margin-bottom:3px">単語</div>
          <table style="border-collapse:collapse;width:100%">${rows}</table>
        </div>`);
    }

    const exprs = data.expressions?.length ? data.expressions : (data.phrasal_verbs || []);
    if (exprs.length) {
      const items = exprs.map((ex) => {
        const kind = ex.kind === "idiom" ? "idiom" : "phrasal";
        const badge = kind === "idiom" ? "イディオム" : "句動詞";
        return `<div style="margin-bottom:3px;display:flex;align-items:baseline;gap:4px;flex-wrap:wrap"><span style="font-size:10px;padding:1px 4px;border-radius:3px;background:#2a3342;color:#9ab4d6">${badge}</span>` +
          `<span style="color:#f5c57a">${escapeHtml(ex.phrase)}</span>` +
          `${renderSpeakBtn(ex.phrase, `${ex.phrase} を読み上げ`)}` +
          `${renderDictBtn(ex.phrase)}` +
          `${renderSaveBtn(kind, ex.phrase, ex.ja || "", "", data.text || "")}` +
          (ex.ja ? `<span style="color:#c0c8d8">— ${escapeHtml(ex.ja)}</span>` : "") +
          `</div>`;
      }).join("");
      parts.push(`
        <div style="margin-bottom:8px">
          <div style="font-size:11px;color:#6b7584;margin-bottom:3px">イディオム・句動詞</div>
          ${items}
        </div>`);
    }

    if (data.collocations?.length) {
      const items = data.collocations.map((col) =>
        `<div style="margin-bottom:3px;display:flex;align-items:baseline;gap:4px;flex-wrap:wrap"><span style="font-size:10px;padding:1px 4px;border-radius:3px;background:#26342c;color:#8fd4a4">${escapeHtml(col.pattern || "連語")}</span>` +
        `<span style="color:#bfe3c8">${escapeHtml(col.collocation)}</span>` +
        `${renderSpeakBtn(col.collocation, `${col.collocation} を読み上げ`)}` +
        `${renderDictBtn(col.collocation)}` +
        `${renderSaveBtn("collocation", col.collocation, col.ja || "", "", data.text || "")}` +
        (col.ja ? `<span style="color:#c0c8d8">— ${escapeHtml(col.ja)}</span>` : "") +
        `</div>`
      ).join("");
      parts.push(`
        <div style="margin-bottom:8px">
          <div style="font-size:11px;color:#6b7584;margin-bottom:3px">コロケーション</div>
          ${items}
        </div>`);
    }

    if (data.grammar?.length) {
      const items = data.grammar.map((g) =>
        `<div style="margin-bottom:5px;padding:5px 7px;border-radius:5px;background:#161b24;border-left:2px solid #5c8be6">` +
        `<div style="font-size:11px"><strong style="color:#9cc0ff">${escapeHtml(g.name)}</strong> ` +
        `<span style="color:#9aa3b2;font-family:monospace">「${escapeHtml(g.span)}」</span></div>` +
        `<div style="font-size:11px;color:#c0c8d8;margin-top:2px;line-height:1.45">${escapeHtml(g.explanation)}</div>` +
        `</div>`
      ).join("");
      parts.push(`
        <details style="margin-bottom:6px" ${data.grammar.length <= 2 ? "open" : ""}>
          <summary style="font-size:11px;color:#6b7584;cursor:pointer;margin-bottom:4px">文法ポイント (${data.grammar.length})</summary>
          ${items}
        </details>`);
    }

    // 2層保留 UI: held_candidate は折りたたみ、held_noise は debugMode 時のみ
    const heldCand = (data.held || []).filter((h) => h.category === "held_candidate");
    const heldNoise = (data.held || []).filter((h) => h.category === "held_noise");
    if (heldCand.length > 0 || (debugMode && heldNoise.length > 0)) {
      const candHtml = heldCand.length
        ? `<details style="font-size:11px;color:#9aa3b2"><summary style="cursor:pointer">未判定候補 (${heldCand.length})</summary><div style="margin-top:4px">${heldCand.map((h) => `<span data-mra-word="${escapeHtml(h.word)}" style="cursor:pointer;margin-right:8px;text-decoration:underline">${escapeHtml(h.word)}</span>`).join("")}</div></details>`
        : "";
      const noiseHtml = (debugMode && heldNoise.length)
        ? `<details style="font-size:11px;color:#6b7584;margin-top:4px"><summary style="cursor:pointer">除外ノイズ [debug] (${heldNoise.length})</summary><div style="margin-top:4px">${heldNoise.map((h) => `${escapeHtml(h.word)}(${escapeHtml(h.reason)})`).join(", ")}</div></details>`
        : "";
      parts.push(`<div>${candHtml}${noiseHtml}</div>`);
    }

    if (data.text) {
      const activeKey = getActiveKey();
      const cacheKey = `${activeKey}:${translateForm}`;
      const cachedTr = translationCache.get(cacheKey);
      const trContent = cachedTr
        ? `<div style="font-size:13px;line-height:1.5;color:#bfe3c8">${escapeHtml(cachedTr.translation)}</div>` +
          (cachedTr.elapsed_ms ? `<div style="font-size:10px;color:#6b7584;margin-top:2px">${escapeHtml(formatTranslatorLabel(cachedTr.model))} (${cachedTr.elapsed_ms}ms)</div>` : "")
        : `<div style="font-size:11px;color:#6b7584">必要なときだけ翻訳・質問を実行します</div>`;

      parts.push(`
        <div data-mra-translate-box>
          <div style="display:flex;align-items:center;gap:6px;margin-bottom:4px;flex-wrap:wrap">
            <button data-mra-translate-btn style="padding:3px 10px;border:0;border-radius:5px;background:#2f6f4f;color:#fff;font-size:12px;cursor:pointer">${selectedRegions.length > 1 ? "連結全文を翻訳" : "翻訳"}</button>
            <button data-mra-form-btn style="padding:3px 7px;border:1px solid #3a4254;border-radius:5px;background:#161b24;color:#9aa3b2;font-size:11px;cursor:pointer" title="常体/敬体を切替">${translateForm === "plain" ? "常体" : "敬体"}</button>
            <button data-mra-ask-toggle style="margin-left:auto;padding:3px 8px;border:1px solid #3a4254;border-radius:5px;background:#161b24;color:#9cc0ff;font-size:11px;cursor:pointer" title="設定中の LLM にニュアンスや文法を質問">質問 (LLM)</button>
          </div>
          <div data-mra-translate-out>${trContent}</div>
          <div data-mra-ask-panel style="display:none;margin-top:8px;padding:8px;border-radius:6px;background:#161b24;border:1px solid #323c4e">
            <div data-mra-llm-bar style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px;padding-bottom:5px;border-bottom:1px solid #262f40;font-size:10px">
              <span data-mra-llm-status style="color:#9aa3b2">LLM状態: 確認中...</span>
              <button type="button" data-mra-open-options style="padding:1px 6px;border:1px solid #3a4254;border-radius:4px;background:#1f2530;color:#9cc0ff;font-size:10px;cursor:pointer">⚙ LLM設定</button>
            </div>
            <div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;margin-bottom:6px">
              <button type="button" data-mra-ask-preset="この表現のニュアンスと使い方を簡潔に解説してください。" style="padding:2px 6px;border:1px solid #3a4254;border-radius:4px;background:#1f2530;color:#c0c8d8;font-size:10px;cursor:pointer">ニュアンス</button>
              <button type="button" data-mra-ask-preset="このセリフの重要表現を使った短い自然な英語例文を日本語訳つきで2つ作ってください。" style="padding:2px 6px;border:1px solid #3a4254;border-radius:4px;background:#1f2530;color:#c0c8d8;font-size:10px;cursor:pointer">例文を作る</button>
              <button type="button" data-mra-ask-preset="この文の文法構造を初心者にも分かりやすく解説してください。" style="padding:2px 6px;border:1px solid #3a4254;border-radius:4px;background:#1f2530;color:#c0c8d8;font-size:10px;cursor:pointer">文法解説</button>
              <button type="button" data-mra-ask-copy style="margin-left:auto;padding:2px 6px;border:1px solid #3b5882;border-radius:4px;background:#1a2538;color:#9cc0ff;font-size:10px;cursor:pointer" title="セリフ・文脈・質問をまとめてコピー（外部の高性能LLMへ貼り付け用）">📋 コピー</button>
              <button type="button" data-mra-ask-clear style="padding:2px 6px;border:1px solid #3a4254;border-radius:4px;background:#1f2530;color:#8e99aa;font-size:10px;cursor:pointer" title="質問履歴をクリア">クリア</button>
            </div>
            <div style="display:flex;gap:4px">
              <input type="text" data-mra-ask-input placeholder="軽い質問・例文作成 (深い質問は📋コピー)" style="flex:1;padding:5px 7px;border:1px solid #3a4254;border-radius:5px;background:#10141c;color:#e8eaed;font-size:12px;outline:none">
              <button type="button" data-mra-ask-send style="padding:4px 9px;border:0;border-radius:5px;background:#3b6cc9;color:#fff;font-size:11px;cursor:pointer;white-space:nowrap">聞く</button>
            </div>
            <div data-mra-ask-out style="margin-top:6px;max-height:220px;overflow-y:auto;font-size:12px;line-height:1.55;color:#d6dce6;white-space:pre-wrap"></div>
          </div>
        </div>`);
    }

    const bindTextEditor = (rootBody) => {
      const editBtn = rootBody.querySelector("[data-mra-edit-btn]");
      const editBox = rootBody.querySelector("[data-mra-edit-box]");
      const editInput = rootBody.querySelector("[data-mra-edit-input]");
      const editApply = rootBody.querySelector("[data-mra-edit-apply]");
      const editCancel = rootBody.querySelector("[data-mra-edit-cancel]");
      if (!editBtn || !editBox || !editInput || !editApply) return;

      editBtn.addEventListener("click", () => {
        const open = editBox.style.display === "none";
        editBox.style.display = open ? "block" : "none";
        editBtn.style.color = open ? "#9cc0ff" : "#9aa3b2";
        editBtn.style.borderColor = open ? "#5c8be6" : "#3a4254";
        if (open) {
          editInput.focus();
          editInput.select();
        }
      });

      const applyEditedText = () => {
        const nextText = (editInput.value || "").trim();
        if (!nextText || !currentPopupRegion) return;
        const activeKey = getActiveKey();
        for (const k of [...wordsCache.keys()]) {
          if (k.startsWith(`${activeKey}:`)) wordsCache.delete(k);
        }
        translationCache.delete(`${activeKey}:plain`);
        translationCache.delete(`${activeKey}:polite`);
        askHistory = [];
        lastAskQuestion = "";

        const isMerged = selectedRegions.length > 1;
        if (isMerged) {
          editedMergedTexts.set(activeKey, nextText);
        } else {
          regionOcrText.set(currentPopupRegion.id, nextText);
          editedRegionIds.add(currentPopupRegion.id);
        }
        rootBody.innerHTML = `<div style="color:#9aa3b2">再解析中...</div>`;
        chrome.runtime.sendMessage({
          type: "MRA_ANALYZE_TEXT",
          payload: {
            region_id: currentPopupRegion.id,
            merged_ids: isMerged ? selectedRegions.map((r) => r.id) : undefined,
            text: nextText,
            minLevel: currentMinLevel,
          },
        });
      };

      editApply.addEventListener("click", applyEditedText);
      if (editCancel) {
        editCancel.addEventListener("click", () => {
          editBox.style.display = "none";
          editBtn.style.color = "#9aa3b2";
          editBtn.style.borderColor = "#3a4254";
        });
      }
      editInput.addEventListener("keydown", (e) => {
        e.stopPropagation();
        if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
          e.preventDefault();
          applyEditedText();
        } else if (e.key === "Escape") {
          e.preventDefault();
          editBox.style.display = "none";
          editBtn.style.color = "#9aa3b2";
          editBtn.style.borderColor = "#3a4254";
        }
      });
      editInput.addEventListener("keyup", (e) => e.stopPropagation());
      editInput.addEventListener("keypress", (e) => e.stopPropagation());

      const vlmBtnEl = rootBody.querySelector("[data-mra-vlm-btn]");
      if (vlmBtnEl && currentPopupRegion?.crop) {
        vlmBtnEl.addEventListener("click", () => {
          const activeKey = getActiveKey();
          for (const k of [...wordsCache.keys()]) {
            if (k.startsWith(`${activeKey}:`)) wordsCache.delete(k);
          }
          translationCache.delete(`${activeKey}:plain`);
          translationCache.delete(`${activeKey}:polite`);
          askHistory = [];
          lastAskQuestion = "";
          editedRegionIds.add(currentPopupRegion.id);
          rootBody.innerHTML = `<div style="color:#9cc0ff">VLM で高精度再読取中...</div>`;
          chrome.runtime.sendMessage({
            type: "MRA_OCR_VLM",
            payload: {
              region_id: currentPopupRegion.id,
              crop: currentPopupRegion.crop,
              minLevel: currentMinLevel,
            },
          });
        });
      }
    };

    if (parts.length === 0) {
      body.innerHTML =
        `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">` +
        `<span style="color:#6b7584;font-size:12px">テキストを取得できませんでした</span>` +
        `<span style="display:inline-flex;gap:4px">${vlmBtn}<button type="button" data-mra-edit-btn style="padding:1px 6px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#9aa3b2;font-size:10px;cursor:pointer">✎ 手入力で解析</button></span>` +
        `</div>` +
        buildEditorHtml("") +
        `<div style="margin-top:6px;font-size:11px;color:#4a5568">` +
        `位置: (${Math.round(currentPopupRegion.x1)}, ${Math.round(currentPopupRegion.y1)}) ` +
        `/ サイズ: ${Math.round(currentPopupRegion.x2 - currentPopupRegion.x1)}` +
        `×${Math.round(currentPopupRegion.y2 - currentPopupRegion.y1)}</div>`;
      bindTextEditor(body);
    } else {
      body.style.color = "";
      body.innerHTML = parts.join(
        `<hr style="border:0;border-top:1px solid #3a4254;margin:6px 0">`
      );
      bindTextEditor(body);

      // チャンク区切りトグルボタン
      const chunkBtn = body.querySelector("[data-mra-chunk-toggle]");
      const chunkBox = body.querySelector("[data-mra-chunks-box]");
      if (chunkBtn && chunkBox) {
        chunkBtn.addEventListener("click", () => {
          const open = chunkBox.style.display === "none";
          chunkBox.style.display = open ? "block" : "none";
          chunkBtn.style.color = open ? "#f5c57a" : "#9aa3b2";
          chunkBtn.style.borderColor = open ? "#f5c57a" : "#3a4254";
        });
      }

      // 音声読み上げ・★保存・✓既知登録・OCR語クリック即対訳のイベント委譲
      body._mraData = data;
      ensureBodyClickBound(body);

      // オンデマンド翻訳 & 質問(LLM)ボタンのイベント接続
      const trBtn = body.querySelector("[data-mra-translate-btn]");
      const formBtn = body.querySelector("[data-mra-form-btn]");
      const trOut = body.querySelector("[data-mra-translate-out]");
      const askToggle = body.querySelector("[data-mra-ask-toggle]");
      const askPanel = body.querySelector("[data-mra-ask-panel]");
      const askInput = body.querySelector("[data-mra-ask-input]");
      const askSend = body.querySelector("[data-mra-ask-send]");
      const askCopy = body.querySelector("[data-mra-ask-copy]");
      const askClear = body.querySelector("[data-mra-ask-clear]");
      const askOut = body.querySelector("[data-mra-ask-out]");

      if (formBtn) {
        formBtn.addEventListener("click", () => {
          translateForm = translateForm === "plain" ? "polite" : "plain";
          formBtn.textContent = translateForm === "plain" ? "常体" : "敬体";
          const cachedForm = translationCache.get(`${getActiveKey()}:${translateForm}`);
          if (cachedForm && trOut) {
            trOut.innerHTML =
              `<div style="font-size:13px;line-height:1.5;color:#bfe3c8">${escapeHtml(cachedForm.translation)}</div>` +
              (cachedForm.elapsed_ms ? `<div style="font-size:10px;color:#6b7584;margin-top:2px">${escapeHtml(formatTranslatorLabel(cachedForm.model))} (${cachedForm.elapsed_ms}ms)</div>` : "");
          }
        });
      }

      if (trBtn && trOut) {
        trBtn.addEventListener("click", () => {
          const key = `${getActiveKey()}:${translateForm}`;
          const hit = translationCache.get(key);
          if (hit) {
            renderTranslation({ ...hit, region_id: data.region_id, form: translateForm });
            return;
          }
          trBtn.disabled = true;
          trBtn.style.opacity = "0.6";
          trOut.innerHTML = `<div style="font-size:12px;color:#9aa3b2">翻訳中...</div>`;
          chrome.runtime.sendMessage({
            type: "MRA_TRANSLATE",
            payload: {
              region_id: data.region_id,
              text: data.text,
              context: buildNearbyContext(data.region_id),
              form: translateForm,
            },
          });
        });
      }

      if (askToggle && askPanel) {
        askToggle.addEventListener("click", () => {
          const open = askPanel.style.display === "none";
          askPanel.style.display = open ? "block" : "none";
          askToggle.style.borderColor = open ? "#5c8be6" : "#3a4254";
          if (open) {
            if (askInput) askInput.focus();
            const llmSt = body.querySelector("[data-mra-llm-status]");
            if (llmSt) llmSt.textContent = "LLM状態: 確認中...";
            chrome.runtime.sendMessage({ type: "MRA_GET_LLM_STATUS" }, (st) => {
              if (!askPanel.isConnected) return;
              if (chrome.runtime.lastError || !st) {
                if (llmSt) llmSt.textContent = "LLM状態: 確認できませんでした";
                return;
              }
              if (llmSt) {
                llmSt.textContent = st.display_label || (st.ready ? "LLM 利用可" : "LLM 未設定");
                llmSt.style.color = st.ready ? "#8fd4a4" : "#ffcaa0";
              }
              if (!st.ready && st.setup_guide && askHistory.length === 0 && !activeAskRequestId && askOut) {
                askOut.innerHTML = renderLlmGuideHtml(st.error || "", st.setup_guide);
              }
            });
          }
        });
      }

      const sendAsk = (questionText) => {
        if (!askOut || !askSend || activeAskRequestId) return;
        ensureAnimStyle();
        const q = (questionText || "").trim() || "この英文の表現・文法・ニュアンスのポイントを簡潔に解説してください。";
        const historyToSend = askHistory.slice(-8);
        const reqId = `ask_${Date.now()}_${++askSeq}`;
        activeAskRequestId = reqId;
        lastAskQuestion = q;
        if (askInput) askInput.value = "";

        askSend.textContent = "■ 停止";
        askSend.style.background = "#b83b3b";
        askSend.title = "回答の生成を停止";
        askSend.disabled = false;
        askSend.style.opacity = "1";
        body.querySelectorAll("[data-mra-ask-preset]").forEach((b) => {
          b.disabled = true;
          b.style.opacity = "0.5";
        });

        const startedAt = Date.now();
        const renderPending = () => {
          if (!askOut || activeAskRequestId !== reqId) return;
          const sec = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
          const extraNote = sec >= 10
            ? `<div style="font-size:10px;color:#7e8a9c;margin-left:14px">初回モデル読込中は少し時間がかかります</div>`
            : "";
          const pendingHtml =
            buildAskBubbleHtml("user", q, askHistory.length === 0) +
            `<div style="margin-top:4px;color:#9cc0ff;font-size:11px;display:flex;align-items:center;gap:6px">` +
            `<span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:#5c8be6;animation:mra-pulse 1s infinite ease-in-out;flex-shrink:0"></span>` +
            `<span>回答生成中... (${sec}s)</span>` +
            `</div>${extraNote}`;
          askOut.innerHTML = buildAskThreadHtml(askHistory) + pendingHtml;
          askOut.scrollTop = askOut.scrollHeight;
        };

        renderPending();
        if (askTimerId) clearInterval(askTimerId);
        askTimerId = setInterval(renderPending, 500);

        const cachedTr = translationCache.get(`${getActiveKey()}:${translateForm}`);
        chrome.runtime.sendMessage({
          type: "MRA_ASK",
          payload: {
            region_id: data.region_id,
            request_id: reqId,
            text: data.text,
            question: q,
            context: buildNearbyContext(data.region_id),
            translation: cachedTr?.translation || "",
            history: historyToSend,
          },
        });
      };

      if (askCopy) {
        askCopy.addEventListener("click", async () => {
          const q = (askInput?.value || "").trim()
            || lastAskQuestion
            || "この英文の文法構造・表現・ニュアンスを分かりやすく解説してください。";
          const cachedTr = translationCache.get(`${getActiveKey()}:${translateForm}`);
          const nearby = buildNearbyContext(data.region_id);
          const blocks = [
            "以下の英語（漫画のセリフ）について教えてください。",
            `【対象の英文】\n${data.text || ""}`,
          ];
          if (cachedTr?.translation) {
            blocks.push(`【参考訳】\n${cachedTr.translation}`);
          }
          if (nearby) {
            blocks.push(`【前後のセリフ（文脈）】\n${nearby}`);
          }
          blocks.push(`【質問】\n${q}`);
          const promptText = blocks.join("\n\n");
          if (await copyToClipboard(promptText)) {
            showToast("📋 質問プロンプトをコピーしました (外部LLMに貼り付けできます)", "ok", 2200);
          }
        });
      }

      if (askClear) {
        askClear.addEventListener("click", () => {
          stopActiveAsk({ notifyBackend: true, showStoppedMsg: false });
          askHistory = [];
          lastAskQuestion = "";
          if (askOut) askOut.innerHTML = "";
          if (askInput) askInput.focus();
        });
      }

      if (askInput) {
        // 入力中のキー操作が漫画サイトのページめくり等に伝播するのを防ぐ
        askInput.addEventListener("keydown", (e) => {
          e.stopPropagation();
          if (e.key === "Enter" && !e.isComposing) {
            e.preventDefault();
            sendAsk(askInput.value);
          } else if (e.key === "Escape") {
            askInput.blur();
          }
        });
        askInput.addEventListener("keyup", (e) => e.stopPropagation());
        askInput.addEventListener("keypress", (e) => e.stopPropagation());
      }
      if (askSend && askInput) {
        askSend.addEventListener("click", () => {
          if (activeAskRequestId) {
            stopActiveAsk({ notifyBackend: true, showStoppedMsg: true });
          } else {
            sendAsk(askInput.value);
          }
        });
      }
      body.querySelectorAll("[data-mra-ask-preset]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const q = btn.dataset.mraAskPreset || "";
          if (askInput) askInput.value = q;
          sendAsk(q);
        });
      });
    }
  }

  function renderLookupResult(data) {
    if (!popupEl || data.region_id !== currentPopupRegion?.id) return;
    const box = popupEl.querySelector("[data-mra-lookup-box]");
    if (!box) return;
    box.style.display = "block";
    if (data.error) {
      box.innerHTML = `<span style="color:#f1948a">辞書エラー: ${escapeHtml(data.error)}</span>`;
      return;
    }
    const headword = data.lemma || data.word || "";
    const speak = headword ? ` ${renderSpeakBtn(headword, `${headword} を読み上げ`)}` : "";
    const dictBtn = headword ? ` ${renderDictBtn(headword)}` : "";
    const save = headword ? ` ${renderSaveBtn("word", headword, data.ja || "", data.level || "", lastRenderedData?.text || "")}` : "";
    const lv = data.level ? ` <span style="color:#9aa3b2;font-size:10px">[${escapeHtml(data.level)}]</span>` : "";
    const pos = data.pos ? ` ${renderPosBadge(data.pos) || `<span style="color:#7f8ea3;font-size:10px">${escapeHtml(data.pos)}</span>`}` : "";
    const ja = data.ja
      ? `<div style="color:#e8eaed;margin-top:2px">${escapeHtml(data.ja)}</div>`
      : `<div style="color:#6b7584;margin-top:2px">辞書に該当がありません</div>`;
    box.innerHTML = `<div><strong style="color:#f5c57a">${escapeHtml(headword)}</strong>${speak}${dictBtn}${save}${pos}${lv}</div>${ja}`;
  }

  function renderTranslation(data) {
    if (data && data.region_id !== undefined && !data.error && data.translation !== undefined) {
      translationCache.set(`${getActiveKey()}:${translateForm}`, data);
    }
    if (!popupEl || data.region_id !== currentPopupRegion?.id) return;
    const trBtn = popupEl.querySelector("[data-mra-translate-btn]");
    const trOut = popupEl.querySelector("[data-mra-translate-out]");
    if (trBtn) {
      trBtn.disabled = false;
      trBtn.style.opacity = "1";
    }
    if (!trOut) return;
    if (data.error) {
      if (data.setup_guide) {
        trOut.innerHTML = renderLlmGuideHtml(data.error, data.setup_guide);
      } else {
        trOut.innerHTML =
          `<div style="font-size:12px;color:#f1948a">翻訳エラー: ${escapeHtml(data.error)}</div>` +
          `<div style="margin-top:4px"><button type="button" data-mra-open-options style="padding:3px 8px;border:1px solid #3a4254;border-radius:4px;background:#161b24;color:#9cc0ff;font-size:11px;cursor:pointer">⚙ 翻訳・LLM設定を開く</button></div>`;
      }
      return;
    }
    trOut.innerHTML =
      `<div style="font-size:13px;line-height:1.5;color:#bfe3c8">${escapeHtml(data.translation || "")}</div>` +
      (data.elapsed_ms ? `<div style="font-size:10px;color:#6b7584;margin-top:2px">${escapeHtml(formatTranslatorLabel(data.model))} (${data.elapsed_ms}ms)</div>` : "");
  }

  function buildAskBubbleHtml(role, content, isFirst = false) {
    const topMargin = isFirst ? "0" : "6px";
    if (role === "user") {
      return `<div style="margin-top:${topMargin};padding:4px 7px;border-radius:5px;background:rgba(92,139,230,0.16);border-left:2px solid #5c8be6;color:#b8d4ff;font-size:11px"><span style="font-weight:bold;margin-right:4px">Q:</span>${escapeHtml(content)}</div>`;
    }
    return `<div style="margin-top:3px;padding:5px 7px;border-radius:5px;background:rgba(255,255,255,0.06);color:#eef2f7;font-size:12px">${escapeHtml(content)}</div>`;
  }

  function buildAskThreadHtml(history) {
    if (!Array.isArray(history) || history.length === 0) return "";
    return history.map((item, idx) => buildAskBubbleHtml(item.role, item.content, idx === 0)).join("");
  }

  function renderAskResult(data) {
    if (!popupEl || data.region_id !== currentPopupRegion?.id) return;
    if (data.request_id && activeAskRequestId !== data.request_id) return;

    if (askTimerId) {
      clearInterval(askTimerId);
      askTimerId = null;
    }
    activeAskRequestId = null;

    const askSend = popupEl.querySelector("[data-mra-ask-send]");
    const askOut = popupEl.querySelector("[data-mra-ask-out]");
    if (askSend) {
      askSend.textContent = "聞く";
      askSend.style.background = "#3b6cc9";
      askSend.title = "";
      askSend.disabled = false;
      askSend.style.opacity = "1";
    }
    popupEl.querySelectorAll("[data-mra-ask-preset]").forEach((b) => {
      b.disabled = false;
      b.style.opacity = "1";
    });

    if (!askOut) return;
    if (data.cancelled) {
      askOut.innerHTML =
        buildAskThreadHtml(askHistory) +
        `<div style="margin-top:${askHistory.length ? 6 : 0}px;color:#9aa3b2;font-size:11px">回答の生成を停止しました</div>`;
      askOut.scrollTop = askOut.scrollHeight;
      return;
    }
    if (data.error) {
      askOut.innerHTML =
        buildAskThreadHtml(askHistory) +
        renderLlmGuideHtml(data.error, data.setup_guide);
      askOut.scrollTop = askOut.scrollHeight;
      return;
    }
    const q = (data.question || lastAskQuestion || "").trim();
    const a = (data.answer || "").trim();
    if (q) askHistory.push({ role: "user", content: q });
    if (a) askHistory.push({ role: "assistant", content: a });
    if (askHistory.length > 8) {
      askHistory = askHistory.slice(-8);
    }
    const meta = data.model ? `<div style="font-size:10px;color:#6b7584;margin-top:4px">${escapeHtml(data.model)} (${data.elapsed_ms || 0}ms)</div>` : "";
    askOut.innerHTML = buildAskThreadHtml(askHistory) + meta;
    askOut.scrollTop = askOut.scrollHeight;
  }

  // ============================================================
  // 失効処理・イベントリスナー
  // ============================================================

  // スクロール/リサイズするとキャプチャ時の画面とズレるため、
  // オーバーレイを半透明にして再解析を促す(消しはしない)
  let staleTimer = null;
  function markStale() {
    if (!overlayEl) return;
    clearTimeout(staleTimer);
    staleTimer = setTimeout(() => {
      if (!overlayEl) return;
      overlayEl.style.opacity = "0.25";
      showToast("画面が動きました。Alt+Q で再解析してください");
    }, 150);
  }
  window.addEventListener("scroll", markStale, { passive: true });
  window.addEventListener("resize", markStale);

  // Escで選択オーバーレイ→ポップアップ→オーバーレイの順に閉じる
  // capture フェーズで購読し、ビューアが stopPropagation() してもページめくりと Alt ショートカットを検知する
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (selectOverlayEl) cancelSelectOverlay();
      else if (popupEl) closePopup();
      else if (overlayEl || sessionActive) {
        clearAll({ endSession: true });
        chrome.runtime.sendMessage({ type: "MRA_SESSION_ENDED" }).catch(() => {});
      }
      return;
    }
    const tag = (e.target && e.target.tagName) || "";
    const inInput = tag === "INPUT" || tag === "TEXTAREA" || e.target?.isContentEditable;
    if (!inInput && e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
      if (e.code === "KeyQ" || e.code === "KeyW" || e.code === "KeyD" || e.code === "KeyS") {
        chrome.runtime.sendMessage({ type: "MRA_PAGE_HOTKEY", code: e.code }).catch(() => {});
      }
    }
    if (!sessionActive || !autoClearOnPageTurn) return;
    if (inInput) return;
    if (e.key === "ArrowLeft" || e.key === "ArrowRight" || e.key === "PageUp" || e.key === "PageDown") {
      handlePageTurn("key");
    }
  }, { capture: true });
  window.addEventListener("popstate", () => handlePageTurn("popstate"));
  window.addEventListener("hashchange", () => handlePageTurn("hashchange"));

  // ポップアップ外クリックで閉じる
  document.addEventListener("mousedown", (e) => {
    if (!popupEl) return;
    if (popupEl.contains(e.target)) return;
    if (e.target.closest("[data-mra-box]")) return;
    closePopup();
  }, { capture: true });

  function ensureBodyClickBound(body) {
    if (!body || body.dataset.mraClickBound) return;
    body.dataset.mraClickBound = "1";
    body.addEventListener("click", (ev) => {
      const openOpt = ev.target.closest("[data-mra-open-options]");
      if (openOpt) {
        ev.stopPropagation();
        chrome.runtime.sendMessage({ type: "MRA_OPEN_OPTIONS" });
        return;
      }
      const copyCmdBtn = ev.target.closest("[data-mra-copy-cmd]");
      if (copyCmdBtn) {
        ev.stopPropagation();
        const cmd = copyCmdBtn.dataset.mraCopyCmd || "";
        copyToClipboard(cmd).then((ok) => {
          if (ok) showToast(`📋 コマンドをコピーしました: ${cmd}`, "ok", 1800);
        });
        return;
      }
      const backBtn = ev.target.closest("[data-mra-vlm-back]");
      if (backBtn) {
        ev.stopPropagation();
        if (lastRenderedData) renderBubbleWords(lastRenderedData);
        return;
      }
      const speakBtn = ev.target.closest("[data-mra-speak]");
      if (speakBtn) {
        ev.stopPropagation();
        speakEn(speakBtn.dataset.mraSpeak);
        return;
      }
      const saveBtn = ev.target.closest("[data-mra-save-id]");
      if (saveBtn) {
        ev.stopPropagation();
        let ja = saveBtn.dataset.mraSaveJa || "";
        if (saveBtn.dataset.mraSaveKind === "sentence" && !ja) {
          const tr = translationCache.get(`${getActiveKey()}:${translateForm}`);
          if (tr?.translation) ja = tr.translation;
        }
        toggleSaveItem({
          id: saveBtn.dataset.mraSaveId,
          kind: saveBtn.dataset.mraSaveKind,
          term: saveBtn.dataset.mraSaveTerm,
          ja,
          level: saveBtn.dataset.mraSaveLevel || "",
          sentence: saveBtn.dataset.mraSaveSent || "",
        }, saveBtn);
        return;
      }
      const knownBtn = ev.target.closest("[data-mra-known]");
      if (knownBtn) {
        ev.stopPropagation();
        const row = knownBtn.closest("tr");
        markWordKnown(knownBtn.dataset.mraKnown, row);
        return;
      }
      const dictBtn = ev.target.closest("[data-mra-open-dict]");
      if (dictBtn) {
        ev.stopPropagation();
        chrome.runtime.sendMessage({ type: "MRA_OPEN_DICT", word: dictBtn.dataset.mraOpenDict });
        return;
      }
      const span = ev.target.closest("[data-mra-word]");
      if (!span) return;
      const word = span.dataset.mraWord;
      const regionData = body._mraData;
      const box = body.querySelector("[data-mra-lookup-box]");
      if (box) {
        box.style.display = "block";
        box.innerHTML = `<span style="color:#9aa3b2">${escapeHtml(word)} を検索中...</span>`;
      }
      chrome.runtime.sendMessage({
        type: "MRA_LOOKUP",
        payload: {
          region_id: regionData?.region_id,
          word,
          context: regionData?.text || "",
        },
      });
    });
  }

  function renderVlmError(data) {
    if (!popupEl || (data?.region_id !== undefined && data.region_id !== currentPopupRegion?.id)) return;
    const body = popupEl.querySelector("[data-mra-body]");
    if (!body) return;
    ensureBodyClickBound(body);
    body.innerHTML = renderLlmGuideHtml(data?.error || "", data?.setup_guide || null, {
      showBackBtn: !!lastRenderedData,
    });
  }

  // ---------- background からのメッセージ ----------
  chrome.runtime.onMessage.addListener((msg) => {
    switch (msg.type) {
      case "MRA_STATUS": showToast(msg.text, "info", 0); break;
      case "MRA_TOAST":  showToast(msg.text, msg.kind || "ok", msg.ms ?? 2400); break;
      case "MRA_ERROR":  showToast(msg.text, "error", 6000); break;
      case "MRA_RESULT": debugMode = !!msg.debugMode; renderOverlay(msg.result); break;
      case "MRA_START_SELECT": startSelectRegionMode(); break;
      case "MRA_ANALYZE_SELECTION": openPopupForSelection(msg.text); break;
      case "MRA_WORDS_STATUS": renderWordsStatus(msg.data); break;
      case "MRA_WORDS":  renderBubbleWords(msg.data); break;
      case "MRA_VLM_ERROR": renderVlmError(msg.data); break;
      case "MRA_LOOKUP_RESULT": renderLookupResult(msg.data); break;
      case "MRA_TRANSLATION": renderTranslation(msg.data); break;
      case "MRA_ASK_RESULT": renderAskResult(msg.data); break;
      case "MRA_CLEAR":
        clearAll({ endSession: !msg.keepSession });
        if (msg.silent) {
          if (toastEl) toastEl.style.opacity = "0";
        } else {
          showToast("クリアしました", "info", 1200);
        }
        break;
    }
  });
})();
