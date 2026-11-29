// saved.js - 保存した表現・既知語管理（単語クリック辞書・インライン解析・訳補完編集対応）

(() => {
  "use strict";

  const KIND_META = {
    word: { label: "単語", badgeClass: "kind-word", termClass: "" },
    idiom: { label: "イディオム", badgeClass: "kind-idiom", termClass: "is-expr" },
    phrasal: { label: "句動詞", badgeClass: "kind-phrasal", termClass: "is-expr" },
    collocation: { label: "コロケーション", badgeClass: "kind-collocation", termClass: "is-colloc" },
    sentence: { label: "セリフ", badgeClass: "kind-sentence", termClass: "" },
  };

  let savedItems = [];
  let knownWords = [];
  let savedIdSet = new Set();
  let knownWordSet = new Set();
  let activeTab = "saved";
  let toastTimer = null;

  let defaultMinLevel = "B1";
  let showBasicGrammar = null;

  // カード単位の状態 (再描画でも維持する)
  const cardLookupState = new Map();
  const cardEditState = new Map();
  const cardAnalysisState = new Map();
  const activeAskTimers = new Map();
  let askSeq = 0;

  const $tabSaved = document.getElementById("tab-saved");
  const $tabKnown = document.getElementById("tab-known");
  const $panelSaved = document.getElementById("panel-saved");
  const $panelKnown = document.getElementById("panel-known");
  const $savedCount = document.getElementById("saved-count");
  const $knownCount = document.getElementById("known-count");

  const $serverDot = document.getElementById("server-dot");
  const $serverText = document.getElementById("server-status-text");
  const $openDictBtn = document.getElementById("open-dict-btn");
  const $openOptionsBtn = document.getElementById("open-options-btn");

  const $savedSearch = document.getElementById("saved-search");
  const $savedKindFilter = document.getElementById("saved-kind-filter");
  const $copyTsvBtn = document.getElementById("copy-tsv-btn");
  const $clearSavedBtn = document.getElementById("clear-saved-btn");
  const $savedSummary = document.getElementById("saved-summary");
  const $savedList = document.getElementById("saved-list");

  const $knownSearch = document.getElementById("known-search");
  const $clearKnownBtn = document.getElementById("clear-known-btn");
  const $knownSummary = document.getElementById("known-summary");
  const $knownList = document.getElementById("known-list");

  const $toast = document.getElementById("toast");

  function updateConnectionPill({ mode, health }) {
    if (!$serverDot || !$serverText) return;
    if (mode === "http") {
      if (health?.ocr_ready) {
        $serverDot.className = "dot ok";
        $serverText.textContent = "サーバー稼働中";
      } else {
        $serverDot.className = "dot warn";
        $serverText.textContent = "接続中 (辞書・解析利用可)";
      }
    } else if (mode === "native") {
      $serverDot.className = "dot ok";
      $serverText.textContent = "⚡ 軽量直結モード (サーバー不要)";
    } else {
      $serverDot.className = "dot err";
      $serverText.textContent = "未接続 (閲覧・手動編集のみ)";
    }
  }

  const UI = window.MraUiShared;
  const { escapeHtml, formatSavedAt } = UI;

  const api = window.MraApiClient.createClient({ onStatusChange: updateConnectionPill });
  window.addEventListener("beforeunload", () => api.disconnect());

  function showToast(message, kind = "info", ms = 2500) {
    $toast.textContent = message;
    $toast.className = "toast show" + (kind === "ok" ? " ok" : kind === "error" ? " error" : "");
    clearTimeout(toastTimer);
    if (ms > 0) {
      toastTimer = setTimeout(() => {
        $toast.classList.remove("show");
      }, ms);
    }
  }

  function speakEn(text) {
    UI.speakEn(text, {
      rate: 0.95,
      onUnsupported: () => showToast("このブラウザは音声読み上げに対応していません", "error"),
    });
  }

  function normalizeSavedItems(raw) {
    if (!Array.isArray(raw)) return [];
    return raw.filter((item) => item && typeof item === "object");
  }

  function normalizeKnownWords(raw) {
    if (!Array.isArray(raw)) return [];
    return raw.filter((w) => typeof w === "string" && w.trim().length > 0);
  }

  function syncStateSets() {
    savedIdSet = new Set(savedItems.map((x) => String(x?.id || "")).filter(Boolean));
    knownWordSet = new Set(knownWords.map((w) => String(w).toLowerCase()));
  }

  function getCardKey(item, idx = 0) {
    if (item && item.id) return String(item.id);
    return `${item?.kind || "item"}:${item?.term || ""}:${item?.savedAt || idx}`;
  }

  function findSavedItemByKey(cardKey) {
    const idx = savedItems.findIndex((it, i) => getCardKey(it, i) === cardKey);
    if (idx < 0) return null;
    return { item: savedItems[idx], idx };
  }

  function findCardEl(cardKey) {
    const cards = $savedList.querySelectorAll("article.card[data-card-key]");
    for (const el of cards) {
      if (el.getAttribute("data-card-key") === cardKey) return el;
    }
    return null;
  }

  function renderClickableWords(text, cardKey, contextText) {
    const safeKey = escapeHtml(cardKey);
    const safeCtx = escapeHtml(contextText ?? String(text ?? ""));
    return UI.renderClickableWordsHtml(
      text,
      (w) => `data-lookup-word="${escapeHtml(w)}" data-card-key="${safeKey}" data-lookup-context="${safeCtx}" title="クリックで辞書引き"`
    );
  }

  function getFilteredSavedItems() {
    const query = $savedSearch.value.trim().toLowerCase();
    const kindFilter = $savedKindFilter.value;

    return savedItems
      .map((item, idx) => ({ item, idx }))
      .filter(({ item }) => {
        const kind = String(item.kind || "word");
        if (kindFilter === "expr") {
          if (kind !== "idiom" && kind !== "phrasal") return false;
        } else if (kindFilter !== "all" && kind !== kindFilter) {
          return false;
        }

        if (!query) return true;
        const term = String(item.term || "").toLowerCase();
        const ja = String(item.ja || "").toLowerCase();
        const sentence = String(item.sentence || "").toLowerCase();
        return term.includes(query) || ja.includes(query) || sentence.includes(query);
      });
  }

  function getFilteredKnownWords() {
    const query = $knownSearch.value.trim().toLowerCase();
    if (!query) return knownWords;
    return knownWords.filter((w) => w.toLowerCase().includes(query));
  }

  function renderTabs() {
    $savedCount.textContent = String(savedItems.length);
    $knownCount.textContent = String(knownWords.length);

    const isSaved = activeTab === "saved";
    $tabSaved.classList.toggle("active", isSaved);
    $tabSaved.setAttribute("aria-selected", String(isSaved));
    $panelSaved.hidden = !isSaved;

    $tabKnown.classList.toggle("active", !isSaved);
    $tabKnown.setAttribute("aria-selected", String(!isSaved));
    $panelKnown.hidden = isSaved;
  }

  function renderSubSaveBtnHtml(kind, term, ja, level, sentence) {
    const cleanTerm = String(term || "").trim();
    if (!cleanTerm) return "";
    const id = `${kind}:${cleanTerm.toLowerCase()}`;
    const saved = savedIdSet.has(id);
    return `<button type="button" class="card-btn" data-sub-save-id="${escapeHtml(id)}" data-sub-save-kind="${escapeHtml(kind)}" data-sub-save-term="${escapeHtml(cleanTerm)}" data-sub-save-ja="${escapeHtml(ja || "")}" data-sub-save-level="${escapeHtml(level || "")}" data-sub-save-sent="${escapeHtml(sentence || "")}" style="color:${saved ? "#f5c542" : "#9aa3b2"};border-color:${saved ? "#8a6d20" : "#3a4254"}" title="${saved ? "保存済み (クリックで解除)" : "単語帳に保存"}">${saved ? "★" : "☆"}</button>`;
  }

  function renderJaAreaHtml(cardKey, item) {
    const kind = String(item.kind || "word");
    const ja = String(item.ja || "").trim();
    if (ja) {
      return `<div class="ja-text">${escapeHtml(ja)}</div>`;
    }
    if (kind !== "sentence") {
      return `<div class="ja-row"><button type="button" class="card-btn" data-fetch-ja="${escapeHtml(cardKey)}">📖 辞書から訳を取得</button></div>`;
    }
    return `<div class="ja-row" style="font-size:12px;color:var(--text-dim)">訳メモ未登録（🔍 解析 から翻訳・反映、または ✎ で入力できます）</div>`;
  }

  function renderEditJaHtml(cardKey) {
    const st = cardEditState.get(cardKey);
    if (!st || !st.open) return "";
    return `
      <div class="ja-edit-box">
        <textarea class="ja-edit-textarea" rows="2" data-ja-input="${escapeHtml(cardKey)}" placeholder="日本語訳・メモを入力...">${escapeHtml(st.draft ?? "")}</textarea>
        <div class="ja-edit-actions">
          <button type="button" class="card-btn primary" data-save-edit-ja="${escapeHtml(cardKey)}">保存 (Ctrl+Enter)</button>
          <button type="button" class="card-btn" data-cancel-edit-ja="${escapeHtml(cardKey)}">キャンセル</button>
        </div>
      </div>`;
  }

  function renderCardLookupHtml(cardKey, item) {
    const st = cardLookupState.get(cardKey);
    if (!st || !st.open) return "";
    const closeBtn = `<button type="button" class="card-btn" data-close-lookup="${escapeHtml(cardKey)}" style="margin-left:auto" title="閉じる">×</button>`;
    if (st.loading) {
      return `<div class="lookup-strip"><div class="lookup-strip-header"><span style="color:var(--text-muted)">「${escapeHtml(st.word)}」を辞書検索中...</span>${closeBtn}</div></div>`;
    }
    if (st.error) {
      return `<div class="lookup-strip"><div class="lookup-strip-header"><span style="color:#f1948a">辞書エラー: ${escapeHtml(st.error)}</span>${closeBtn}</div></div>`;
    }
    const d = st.data || {};
    const headword = String(d.lemma || d.word || st.word || "").trim();
    const pos = d.pos ? (UI.renderPosBadgeHtml(d.pos) || `<span class="lookup-meta">${escapeHtml(d.pos)}</span>`) : "";
    const lv = d.level && d.level !== "unknown" ? `<span class="level-badge">${escapeHtml(d.level)}</span>` : "";
    const ja = String(d.ja || "").trim();
    const canApply =
      String(item.kind || "word") === "word" &&
      headword &&
      headword.toLowerCase() === String(item.term || "").trim().toLowerCase() &&
      ja &&
      ja !== String(item.ja || "").trim();
    const applyBtn = canApply
      ? `<button type="button" class="card-btn green" data-apply-ja="${escapeHtml(cardKey)}" data-apply-ja-val="${escapeHtml(ja)}" data-apply-level="${escapeHtml(d.level || "")}">💾 カードの訳に反映</button>`
      : "";

    return `
      <div class="lookup-strip">
        <div class="lookup-strip-header">
          <span class="lookup-headword">${escapeHtml(headword)}</span>
          ${headword ? `<button type="button" class="speak-btn" data-speak="${escapeHtml(headword)}" title="${escapeHtml(headword)} を読み上げ">🔊</button>` : ""}
          ${headword ? `<button type="button" class="card-btn" data-open-dict="${escapeHtml(headword)}" title="${escapeHtml(headword)} を辞書・派生語ツリーで開く">🌳</button>` : ""}
          ${headword ? renderSubSaveBtnHtml("word", headword, ja, d.level || "", st.context || "") : ""}
          ${pos}
          ${lv}
          ${applyBtn}
          ${closeBtn}
        </div>
        <div class="lookup-strip-ja">${ja ? escapeHtml(ja) : `<span style="color:var(--text-dim)">辞書に該当がありません</span>`}</div>
      </div>`;
  }

  function buildAskThreadHtml(history) {
    if (!Array.isArray(history) || history.length === 0) return "";
    return history
      .map((entry) => {
        if (entry.role === "user") {
          return `<div class="ask-bubble-user"><strong>Q:</strong> ${escapeHtml(entry.content)}</div>`;
        }
        return `<div class="ask-bubble-bot">${escapeHtml(entry.content)}</div>`;
      })
      .join("");
  }

  function renderCardAnalysisHtml(cardKey, item) {
    const st = cardAnalysisState.get(cardKey);
    if (!st || !st.open) return "";

    const levelVal = st.minLevel || defaultMinLevel;
    const levelSelectHtml = `<select class="analysis-level-select" data-analysis-level="${escapeHtml(cardKey)}" title="表示レベル">${UI.renderLevelOptionsHtml(levelVal)}</select>`;

    const hasChunks =
      (st.data?.chunks?.length || 0) >= 2 ||
      (st.data?.chunks || []).some((ch) => Boolean(ch.pattern));
    const chunkToggleHtml = hasChunks
      ? `<button type="button" class="card-btn${st.showChunks ? " active" : ""}" data-toggle-chunks="${escapeHtml(cardKey)}">チャンク区切り</button>`
      : "";

    const modeTitle = st.mode === "context" ? "🔍 文脈例文を解析" : "🔍 セリフ解析";
    const barHtml = `
      <div class="analysis-bar">
        <span class="analysis-bar-title">${modeTitle}</span>
        ${levelSelectHtml}
        ${chunkToggleHtml}
        <button type="button" class="card-btn" data-close-analysis="${escapeHtml(cardKey)}" style="margin-left:auto">× 閉じる</button>
      </div>`;

    if (st.loading) {
      return `<div class="analysis-drawer">${barHtml}<div style="color:var(--text-muted);font-size:12px">英文を解析中...</div></div>`;
    }
    if (st.error) {
      return `
        <div class="analysis-drawer">
          ${barHtml}
          <div style="color:#f1948a;font-size:12px">解析エラー: ${escapeHtml(st.error)}</div>
          <div style="color:var(--text-dim);font-size:11px;margin-top:4px">軽量直結モードを使う場合は配布フォルダの install_autostart.bat の実行、またはサーバー起動が必要です。</div>
        </div>`;
    }

    const d = st.data || {};
    const sections = [];

    if (st.showChunks && hasChunks) {
      const chunksStr = UI.renderChunksInnerHtml(d.chunks, (t) => renderClickableWords(t, cardKey, st.targetText));
      sections.push(`<div class="analysis-sec"><div class="analysis-chunks-box">${chunksStr}</div></div>`);
    }

    const exprs = d.expressions?.length ? d.expressions : d.phrasal_verbs || [];
    if (exprs.length) {
      const exprHtml = exprs
        .map((ex) => {
          const kind = ex.kind === "idiom" ? "idiom" : "phrasal";
          const badge = kind === "idiom" ? "イディオム" : "句動詞";
          return `
            <div class="analysis-expr-item">
              <span class="kind-badge kind-${kind}" style="font-size:10px;padding:1px 5px">${badge}</span>
              <span style="color:#f5c57a;font-weight:600">${escapeHtml(ex.phrase)}</span>
              <button type="button" class="speak-btn" data-speak="${escapeHtml(ex.phrase)}" title="${escapeHtml(ex.phrase)} を読み上げ">🔊</button>
              <button type="button" class="card-btn" data-open-dict="${escapeHtml(ex.phrase)}" title="${escapeHtml(ex.phrase)} を辞書・ツリーで開く">🌳</button>
              ${renderSubSaveBtnHtml(kind, ex.phrase, ex.ja || "", "", st.targetText)}
              ${ex.ja ? `<span style="color:var(--text-sub)">— ${escapeHtml(ex.ja)}</span>` : ""}
            </div>`;
        })
        .join("");
      sections.push(`<div class="analysis-sec"><div class="analysis-sec-title">イディオム・句動詞</div>${exprHtml}</div>`);
    }

    if (d.collocations?.length) {
      const colHtml = d.collocations
        .map(
          (col) => `
          <div class="analysis-expr-item">
            <span class="kind-badge kind-collocation" style="font-size:10px;padding:1px 5px">${escapeHtml(col.pattern || "連語")}</span>
            <span style="color:#bfe3c8;font-weight:600">${escapeHtml(col.collocation)}</span>
            <button type="button" class="speak-btn" data-speak="${escapeHtml(col.collocation)}" title="${escapeHtml(col.collocation)} を読み上げ">🔊</button>
            <button type="button" class="card-btn" data-open-dict="${escapeHtml(col.collocation)}" title="${escapeHtml(col.collocation)} を辞書・ツリーで開く">🌳</button>
            ${renderSubSaveBtnHtml("collocation", col.collocation, col.ja || "", "", st.targetText)}
            ${col.ja ? `<span style="color:var(--text-sub)">— ${escapeHtml(col.ja)}</span>` : ""}
          </div>`
        )
        .join("");
      sections.push(`<div class="analysis-sec"><div class="analysis-sec-title">コロケーション</div>${colHtml}</div>`);
    }

    const allWords = d.words || [];
    const visibleWords = allWords.filter((w) => !knownWordSet.has(String(w.lemma || w.word).toLowerCase()));
    const hiddenCount = allWords.length - visibleWords.length;
    if (visibleWords.length || hiddenCount > 0) {
      const rowsHtml = visibleWords
        .map((w) => {
          const lemma = w.lemma || w.word;
          const collocBadge = w.in_collocation
            ? ` <span style="font-size:10px;color:#8fd4a4;margin-left:4px" title="コロケーションの一部">🔗 ${escapeHtml(w.in_collocation)}</span>`
            : "";
          return `
            <tr>
              <td style="white-space:nowrap;font-weight:600;color:var(--text)">${escapeHtml(w.word)} <button type="button" class="speak-btn" data-speak="${escapeHtml(w.word)}" title="${escapeHtml(w.word)} を読み上げ">🔊</button></td>
              <td style="white-space:nowrap;color:var(--text-muted);font-size:11px">${UI.renderPosBadgeHtml(w.pos)}${escapeHtml(w.level || "")}</td>
              <td style="color:var(--text-sub)">${escapeHtml(w.ja || "")}${collocBadge}</td>
              <td style="white-space:nowrap;text-align:right">
                <button type="button" class="card-btn" data-open-dict="${escapeHtml(lemma)}" title="${escapeHtml(lemma)} を辞書・派生語ツリーで開く">🌳</button>
                ${renderSubSaveBtnHtml("word", lemma, w.ja || "", w.level || "", st.targetText)}
                <button type="button" class="card-btn" data-sub-known="${escapeHtml(lemma)}" title="既知語に登録">✓</button>
              </td>
            </tr>`;
        })
        .join("");
      const hiddenNote = hiddenCount > 0 ? `<div style="font-size:11px;color:var(--text-dim);margin-top:4px">既知単語 ${hiddenCount} 語を非表示中</div>` : "";
      sections.push(`
        <div class="analysis-sec">
          <div class="analysis-sec-title">単語</div>
          ${visibleWords.length ? `<table class="analysis-word-table">${rowsHtml}</table>` : `<div style="font-size:12px;color:var(--text-dim)">指定レベル以上の未知単語はありません。</div>`}
          ${hiddenNote}
        </div>`);
    }

    if (d.grammar?.length) {
      const gOpen = st.grammarOpen !== undefined ? st.grammarOpen : d.grammar.length <= 2;
      const gHtml = UI.renderGrammarItemsHtml(d.grammar, {
        itemClass: "analysis-grammar-item",
        descStyle: "color:var(--text-sub);margin-top:2px;line-height:1.45",
      });
      sections.push(`
        <details class="analysis-sec" data-analysis-grammar="${escapeHtml(cardKey)}"${gOpen ? " open" : ""}>
          <summary class="analysis-sec-title" style="cursor:pointer">文法ポイント (${d.grammar.length})</summary>
          ${gHtml}
        </details>`);
    }

    const heldCand = (d.held || []).filter((h) => h.category === "held_candidate");
    if (heldCand.length) {
      sections.push(`
        <details class="analysis-sec" style="font-size:11.5px;color:var(--text-muted)">
          <summary style="cursor:pointer">未判定候補 (${heldCand.length}) — クリックで辞書引き</summary>
          <div style="margin-top:4px;display:flex;gap:8px;flex-wrap:wrap">
            ${heldCand
              .map(
                (h) =>
                  `<span class="clickable-word" data-lookup-word="${escapeHtml(h.word)}" data-card-key="${escapeHtml(cardKey)}" data-lookup-context="${escapeHtml(st.targetText)}">${escapeHtml(h.word)}</span>`
              )
              .join("")}
          </div>
        </details>`);
    }

    if (sections.length === 0) {
      sections.push(`<div class="analysis-sec" style="font-size:12px;color:var(--text-dim)">このレベル条件で抽出された単語・表現・文法ポイントはありません（レベルを下げると表示される場合があります）。</div>`);
    }

    // 翻訳 & LLM質問
    const form = st.translateForm || "plain";
    const trHit = st.translationByForm?.[form] || null;
    let trOutHtml = `<div style="font-size:11.5px;color:var(--text-dim)">必要なときだけ翻訳・質問を実行します</div>`;
    if (st.translateLoading) {
      trOutHtml = `<div style="font-size:12px;color:var(--text-muted)">翻訳中...</div>`;
    } else if (st.translateError) {
      if (st.translateError.setupGuide) {
        trOutHtml = window.MraApiClient.renderLlmGuideHtml(st.translateError.message, st.translateError.setupGuide, escapeHtml, {
          btnClass: "card-btn",
          accentBtnClass: "card-btn accent",
        });
      } else {
        trOutHtml = `<div style="font-size:12px;color:#f1948a">翻訳エラー: ${escapeHtml(st.translateError.message)}</div>`;
      }
    } else if (trHit) {
      const trText = String(trHit.translation || "");
      const alreadyApplied = trText && trText === String(item.ja || "").trim();
      const applyBtnHtml = trText
        ? alreadyApplied
          ? `<span style="font-size:11px;color:#8fd4a4">✓ カードの訳に反映済み</span>`
          : `<button type="button" class="card-btn green" data-apply-ja="${escapeHtml(cardKey)}" data-apply-ja-val="${escapeHtml(trText)}">💾 カードの訳に反映</button>`
        : "";
      trOutHtml = `
        <div class="analysis-tr-out">${escapeHtml(trText)}</div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:5px">
          ${trHit.elapsed_ms ? `<span style="font-size:10.5px;color:var(--text-dim)">${escapeHtml(window.MraApiClient.formatTranslatorLabel(trHit.model))} (${trHit.elapsed_ms}ms)</span>` : ""}
          ${applyBtnHtml}
        </div>`;
    }

    const isAsking = Boolean(st.askReqId);
    const elapsedSec = isAsking ? Math.max(0, Math.floor((Date.now() - st.askStartedAt) / 1000)) : 0;
    let askThreadHtml = buildAskThreadHtml(st.askHistory || []);
    if (isAsking) {
      askThreadHtml += `
        <div class="ask-bubble-user"><strong>Q:</strong> ${escapeHtml(st.askingQuestion || "")}</div>
        <div style="margin-top:4px;color:#9cc0ff;font-size:11.5px;display:flex;align-items:center;gap:6px">
          <span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:#5c8be6;animation:mra-pulse 1s infinite;flex-shrink:0"></span>
          <span>回答生成中... (<span data-ask-pending-sec>${elapsedSec}</span>s)</span>
        </div>`;
    } else if (st.askError) {
      if (st.askError.setupGuide) {
        askThreadHtml += `<div style="margin-top:6px">${window.MraApiClient.renderLlmGuideHtml(st.askError.message, st.askError.setupGuide, escapeHtml, {
          btnClass: "card-btn",
          accentBtnClass: "card-btn accent",
        })}</div>`;
      } else {
        askThreadHtml += `<div style="margin-top:6px;color:#f1948a;font-size:12px">エラー: ${escapeHtml(st.askError.message)}</div>`;
      }
    }

    const askPanelHtml = st.askOpen
      ? `
        <div class="analysis-ask-panel">
          <div class="ask-status-bar">
            <span>${escapeHtml(st.llmStatusText || "LLM状態: 確認中...")}</span>
            <button type="button" class="card-btn" data-open-options="1">⚙ LLM設定</button>
          </div>
          <div class="ask-presets">
            <button type="button" class="card-btn" data-card-ask-preset="${escapeHtml(cardKey)}" data-preset-q="この表現のニュアンスと使い方を簡潔に解説してください。">ニュアンス</button>
            <button type="button" class="card-btn" data-card-ask-preset="${escapeHtml(cardKey)}" data-preset-q="このセリフの重要表現を使った短い自然な英語例文を日本語訳つきで2つ作ってください。">例文を作る</button>
            <button type="button" class="card-btn" data-card-ask-preset="${escapeHtml(cardKey)}" data-preset-q="この文の文法構造を初心者にも分かりやすく解説してください。">文法解説</button>
            <button type="button" class="card-btn" data-card-ask-copy="${escapeHtml(cardKey)}" style="margin-left:auto" title="英文・訳・質問をまとめてコピー">📋 コピー</button>
            <button type="button" class="card-btn" data-card-ask-clear="${escapeHtml(cardKey)}">クリア</button>
          </div>
          <div class="ask-input-row">
            <input type="text" class="ask-input" data-ask-input="${escapeHtml(cardKey)}" value="${escapeHtml(st.askInputDraft || "")}" placeholder="文法やニュアンスを質問 (深い質問は📋コピー)">
            <button type="button" class="card-btn ${isAsking ? "danger" : "primary"}" data-card-ask-send="${escapeHtml(cardKey)}">${isAsking ? "■ 停止" : "聞く"}</button>
          </div>
          <div class="ask-thread">${askThreadHtml}</div>
        </div>`
      : "";

    const trSectionHtml = `
      <div class="analysis-tr-box">
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
          <button type="button" class="card-btn green" data-card-translate="${escapeHtml(cardKey)}"${st.translateLoading ? " disabled" : ""}>🌐 翻訳</button>
          <button type="button" class="card-btn" data-card-tr-form="${escapeHtml(cardKey)}" title="常体/敬体を切替">${form === "plain" ? "常体" : "敬体"}</button>
          <button type="button" class="card-btn${st.askOpen ? " active" : ""}" data-card-ask-toggle="${escapeHtml(cardKey)}" style="margin-left:auto">💬 質問 (LLM)</button>
        </div>
        ${trOutHtml}
        ${askPanelHtml}
      </div>`;

    return `<div class="analysis-drawer">${sections.join("") ? barHtml + sections.join("") + trSectionHtml : barHtml + trSectionHtml}</div>`;
  }

  function renderSavedCardHtml(item, idx) {
    const kind = String(item.kind || "word");
    const meta = KIND_META[kind] || { label: kind, badgeClass: "kind-word", termClass: "" };
    const term = String(item.term || "");
    const level = String(item.level || "").trim();
    const sentence = String(item.sentence || "").trim();
    const dateStr = formatSavedAt(item.savedAt);
    const id = String(item.id || "");
    const cardKey = getCardKey(item, idx);

    const anSt = cardAnalysisState.get(cardKey);
    const isSentOpen = Boolean(anSt?.open && anSt.mode === "sentence");
    const isCtxOpen = Boolean(anSt?.open && anSt.mode === "context");
    const isEditOpen = Boolean(cardEditState.get(cardKey)?.open);

    const contextForTerm = kind === "sentence" ? term : sentence || term;
    const termHtml = term ? renderClickableWords(term, cardKey, contextForTerm) : "";

    const dictOrAnalyzeHeadingBtn =
      kind === "sentence"
        ? (term
            ? `<button type="button" class="card-btn primary${isSentOpen ? " active" : ""}" data-toggle-analyze="${escapeHtml(cardKey)}" data-analyze-mode="sentence" title="このセリフを文法・熟語・単語に分解">🔍 解析</button>`
            : "")
        : (term
            ? `<button type="button" class="speak-btn" data-open-dict="${escapeHtml(term)}" title="${escapeHtml(term)} を辞書・派生語ツリーで開く" aria-label="${escapeHtml(term)} を辞書・派生語ツリーで開く">🌳</button>`
            : "");

    const sentenceBoxHtml = sentence
      ? `
        <div class="sentence-box">
          <div class="sentence-box-row">
            <div class="sentence-box-text">${renderClickableWords(sentence, cardKey, sentence)}</div>
            <div class="sentence-box-actions">
              <button type="button" class="speak-btn" data-speak="${escapeHtml(sentence)}" title="例文を読み上げ">🔊</button>
              <button type="button" class="card-btn${isCtxOpen ? " active" : ""}" data-toggle-analyze="${escapeHtml(cardKey)}" data-analyze-mode="context">🔍 文脈を解析</button>
            </div>
          </div>
        </div>`
      : "";

    return `
      <article class="card" data-card-key="${escapeHtml(cardKey)}">
        <div class="card-top">
          <div class="card-heading">
            <span class="kind-badge ${escapeHtml(meta.badgeClass)}">${escapeHtml(meta.label)}</span>
            <span class="term-text ${escapeHtml(meta.termClass)}">${termHtml}</span>
            ${term ? `<button type="button" class="speak-btn" data-speak="${escapeHtml(term)}" title="${escapeHtml(term)} を英語で読み上げ" aria-label="${escapeHtml(term)} を英語で読み上げ">🔊</button>` : ""}
            ${dictOrAnalyzeHeadingBtn}
            ${level ? `<span class="level-badge">${escapeHtml(level)}</span>` : ""}
          </div>
          <div class="card-actions">
            ${dateStr ? `<span class="saved-at">${escapeHtml(dateStr)}</span>` : ""}
            <button type="button" class="card-btn${isEditOpen ? " active" : ""}" data-toggle-edit-ja="${escapeHtml(cardKey)}" title="日本語訳を編集">✎</button>
            <button type="button" class="delete-btn" data-delete-id="${escapeHtml(id)}" data-delete-idx="${idx}" data-delete-key="${escapeHtml(cardKey)}" title="この表現を削除" aria-label="この表現を削除">×</button>
          </div>
        </div>
        <div data-card-ja-area>${renderJaAreaHtml(cardKey, item)}</div>
        <div data-card-edit-ja>${renderEditJaHtml(cardKey)}</div>
        ${sentenceBoxHtml}
        <div data-card-lookup>${renderCardLookupHtml(cardKey, item)}</div>
        <div data-card-analysis>${renderCardAnalysisHtml(cardKey, item)}</div>
      </article>`;
  }

  function refreshCardSubtree(cardKey, slot = "all") {
    const found = findSavedItemByKey(cardKey);
    const cardEl = findCardEl(cardKey);
    if (!found || !cardEl) return;
    const { item } = found;

    if (slot === "lookup" || slot === "all") {
      const el = cardEl.querySelector("[data-card-lookup]");
      if (el) el.innerHTML = renderCardLookupHtml(cardKey, item);
    }
    if (slot === "edit" || slot === "all") {
      const el = cardEl.querySelector("[data-card-edit-ja]");
      if (el) el.innerHTML = renderEditJaHtml(cardKey);
      const editBtn = cardEl.querySelector("[data-toggle-edit-ja]");
      if (editBtn) editBtn.classList.toggle("active", Boolean(cardEditState.get(cardKey)?.open));
    }
    if (slot === "ja" || slot === "all") {
      const el = cardEl.querySelector("[data-card-ja-area]");
      if (el) el.innerHTML = renderJaAreaHtml(cardKey, item);
    }
    if (slot === "analysis" || slot === "all") {
      const el = cardEl.querySelector("[data-card-analysis]");
      if (el) el.innerHTML = renderCardAnalysisHtml(cardKey, item);
      const anSt = cardAnalysisState.get(cardKey);
      cardEl.querySelectorAll("[data-toggle-analyze]").forEach((btn) => {
        const m = btn.getAttribute("data-analyze-mode");
        btn.classList.toggle("active", Boolean(anSt?.open && anSt.mode === m));
      });
    }
  }

  function updateSubSaveButtonsInDom() {
    $savedList.querySelectorAll("[data-sub-save-id]").forEach((btn) => {
      const id = btn.getAttribute("data-sub-save-id") || "";
      const saved = savedIdSet.has(id);
      btn.textContent = saved ? "★" : "☆";
      btn.style.color = saved ? "#f5c542" : "#9aa3b2";
      btn.style.borderColor = saved ? "#8a6d20" : "#3a4254";
      btn.title = saved ? "保存済み (クリックで解除)" : "単語帳に保存";
    });
  }

  function renderSavedList() {
    const filtered = getFilteredSavedItems();
    $copyTsvBtn.disabled = filtered.length === 0;
    $clearSavedBtn.disabled = savedItems.length === 0;

    if (savedItems.length === 0) {
      $savedSummary.textContent = "";
      $savedList.innerHTML = `<div class="empty-state">まだ保存された表現はありません。吹き出しポップアップや Web ページ右クリックの ★ から単語やセリフを保存できます。</div>`;
      return;
    }

    $savedSummary.textContent =
      filtered.length === savedItems.length
        ? `${savedItems.length} 件表示`
        : `${savedItems.length} 件中 ${filtered.length} 件を表示`;

    if (filtered.length === 0) {
      $savedList.innerHTML = `<div class="empty-state">検索・フィルタ条件に一致する表現はありません。</div>`;
      return;
    }

    $savedList.innerHTML = filtered.map(({ item, idx }) => renderSavedCardHtml(item, idx)).join("");
  }

  function renderKnownList() {
    const filtered = getFilteredKnownWords();
    $clearKnownBtn.disabled = knownWords.length === 0;

    if (knownWords.length === 0) {
      $knownSummary.textContent = "";
      $knownList.innerHTML = `<div class="empty-state" style="width:100%">既知にして非表示にした単語はありません。</div>`;
      return;
    }

    $knownSummary.textContent =
      filtered.length === knownWords.length
        ? `${knownWords.length} 語`
        : `${knownWords.length} 語中 ${filtered.length} 語を表示`;

    if (filtered.length === 0) {
      $knownList.innerHTML = `<div class="empty-state" style="width:100%">条件に一致する既知単語はありません。</div>`;
      return;
    }

    $knownList.innerHTML = filtered
      .map(
        (word) => `
      <span class="chip">
        <span class="chip-word" data-open-dict="${escapeHtml(word)}" title="${escapeHtml(word)} を辞書・派生語ツリーで開く">${escapeHtml(word)}</span>
        <button type="button" class="chip-remove" data-remove-known="${escapeHtml(word)}" title="${escapeHtml(word)} を既知リストから解除" aria-label="${escapeHtml(word)} を既知リストから解除">×</button>
      </span>`
      )
      .join("");
  }

  function renderAll() {
    syncStateSets();
    renderTabs();
    renderSavedList();
    renderKnownList();
  }

  function sanitizeTsvCell(val) {
    return String(val ?? "").replace(/[\t\r\n]+/g, " ").trim();
  }

  async function copyFilteredTsv() {
    const filtered = getFilteredSavedItems();
    if (filtered.length === 0) {
      showToast("コピーする項目がありません", "info");
      return;
    }

    const tsv = filtered
      .map(({ item }) => [sanitizeTsvCell(item.term), sanitizeTsvCell(item.ja), sanitizeTsvCell(item.sentence)].join("\t"))
      .join("\n");

    const ok = await window.MraApiClient.copyToClipboard(tsv);
    if (ok) {
      showToast(`${filtered.length} 件を TSV 形式でコピーしました`, "ok");
    } else {
      showToast("クリップボードへのコピーに失敗しました", "error");
    }
  }

  function cleanupCardTimers(cardKey, notifyCancel = true) {
    const tid = activeAskTimers.get(cardKey);
    if (tid) {
      clearInterval(tid);
      activeAskTimers.delete(cardKey);
    }
    const st = cardAnalysisState.get(cardKey);
    if (st && st.askReqId) {
      const rid = st.askReqId;
      st.askReqId = null;
      if (notifyCancel) {
        api.call("cancel_ask", { request_id: rid }, { timeoutMs: 2500 }).catch(() => {});
      }
    }
  }

  async function updateSavedItemFields(cardKey, patch) {
    const found = findSavedItemByKey(cardKey);
    if (!found) return false;
    const { item, idx } = found;
    savedItems[idx] = { ...item, ...patch };
    syncStateSets();
    await chrome.storage.local.set({ savedItems });
    return true;
  }

  async function deleteSavedItem(id, idx, cardKey) {
    if (cardKey) cleanupCardTimers(cardKey, true);
    cardLookupState.delete(cardKey);
    cardEditState.delete(cardKey);
    cardAnalysisState.delete(cardKey);

    const next = id
      ? savedItems.filter((item) => String(item.id || "") !== id)
      : savedItems.filter((_, i) => i !== idx);
    savedItems = next;
    renderAll();
    await chrome.storage.local.set({ savedItems: next });
  }

  async function clearAllSaved() {
    if (savedItems.length === 0) return;
    if (!window.confirm(`保存した表現（${savedItems.length} 件）をすべて削除しますか？`)) {
      return;
    }
    for (const key of activeAskTimers.keys()) {
      cleanupCardTimers(key, true);
    }
    cardLookupState.clear();
    cardEditState.clear();
    cardAnalysisState.clear();
    savedItems = [];
    renderAll();
    await chrome.storage.local.set({ savedItems: [] });
    showToast("保存した表現をすべて削除しました", "ok");
  }

  async function removeKnownWord(word) {
    const next = knownWords.filter((w) => w !== word);
    knownWords = next;
    renderAll();
    await chrome.storage.local.set({ knownWords: next });
  }

  async function clearAllKnown() {
    if (knownWords.length === 0) return;
    if (!window.confirm(`既知にした単語（${knownWords.length} 語）をすべて解除しますか？`)) {
      return;
    }
    knownWords = [];
    renderAll();
    await chrome.storage.local.set({ knownWords: [] });
    showToast("既知にした単語をすべて解除しました", "ok");
  }

  async function lookupSingleWordInCard(cardKey, word, contextText) {
    const cleanWord = String(word || "").trim();
    if (!cleanWord) return;
    cardLookupState.set(cardKey, {
      open: true,
      loading: true,
      word: cleanWord,
      context: String(contextText || ""),
      data: null,
      error: null,
    });
    refreshCardSubtree(cardKey, "lookup");

    try {
      const r = await api.call(
        "dict_lookup",
        { word: cleanWord, context: String(contextText || "") },
        { timeoutMs: 8000 }
      );
      if (!r.ok) throw new Error(r.data?.detail || `HTTP ${r.status}`);
      const cur = cardLookupState.get(cardKey);
      if (!cur || !cur.open || cur.word !== cleanWord) return;
      cur.loading = false;
      cur.data = r.data;
      refreshCardSubtree(cardKey, "lookup");
    } catch (e) {
      const cur = cardLookupState.get(cardKey);
      if (!cur || !cur.open || cur.word !== cleanWord) return;
      cur.loading = false;
      cur.error = String(e?.message || e);
      refreshCardSubtree(cardKey, "lookup");
    }
  }

  async function fetchJaForCard(cardKey) {
    const found = findSavedItemByKey(cardKey);
    if (!found) return;
    const { item } = found;
    const term = String(item.term || "").trim();
    if (!term) return;

    const cardEl = findCardEl(cardKey);
    const btn = cardEl?.querySelector("[data-fetch-ja]");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "辞書検索中...";
    }

    try {
      const r = await api.call(
        "dict_lookup",
        { word: term, context: String(item.sentence || "") },
        { timeoutMs: 8000 }
      );
      if (!r.ok) throw new Error(r.data?.detail || `HTTP ${r.status}`);
      const d = r.data || {};
      const ja = String(d.ja || "").trim();
      if (!ja) {
        showToast("辞書に訳が見つかりませんでした（✎から手動入力できます）", "info", 2800);
        if (btn) {
          btn.disabled = false;
          btn.textContent = "📖 辞書から訳を取得";
        }
        return;
      }
      const patch = { ja };
      if (!item.level && d.level && d.level !== "unknown" && d.level !== "phrase") {
        patch.level = String(d.level).trim();
      }
      await updateSavedItemFields(cardKey, patch);
      refreshCardSubtree(cardKey, "ja");
      refreshCardSubtree(cardKey, "lookup");
      showToast(`訳を補完しました: ${ja.slice(0, 30)}`, "ok");
    } catch (e) {
      showToast(`辞書取得に失敗しました: ${e?.message || e}`, "error", 3200);
      if (btn) {
        btn.disabled = false;
        btn.textContent = "📖 辞書から訳を取得";
      }
    }
  }

  function toggleEditJa(cardKey) {
    const found = findSavedItemByKey(cardKey);
    if (!found) return;
    const cur = cardEditState.get(cardKey);
    if (cur && cur.open) {
      cardEditState.delete(cardKey);
      refreshCardSubtree(cardKey, "edit");
      return;
    }
    cardEditState.set(cardKey, { open: true, draft: String(found.item.ja || "") });
    refreshCardSubtree(cardKey, "edit");
    const ta = findCardEl(cardKey)?.querySelector("textarea[data-ja-input]");
    if (ta) {
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    }
  }

  async function saveEditJa(cardKey) {
    const cur = cardEditState.get(cardKey);
    const cardEl = findCardEl(cardKey);
    const ta = cardEl?.querySelector("textarea[data-ja-input]");
    const nextJa = (ta ? ta.value : cur?.draft || "").trim();
    cardEditState.delete(cardKey);
    await updateSavedItemFields(cardKey, { ja: nextJa });
    refreshCardSubtree(cardKey, "edit");
    refreshCardSubtree(cardKey, "ja");
    refreshCardSubtree(cardKey, "analysis");
    showToast(nextJa ? "日本語訳を保存しました" : "訳メモをクリアしました", "ok", 1800);
  }

  async function applyJaToCard(cardKey, jaText, levelText = "") {
    const found = findSavedItemByKey(cardKey);
    if (!found) return;
    const cleanJa = String(jaText || "").trim();
    if (!cleanJa) return;
    const patch = { ja: cleanJa };
    if (!found.item.level && levelText && levelText !== "unknown" && levelText !== "phrase") {
      patch.level = String(levelText).trim();
    }
    await updateSavedItemFields(cardKey, patch);
    refreshCardSubtree(cardKey, "ja");
    refreshCardSubtree(cardKey, "lookup");
    refreshCardSubtree(cardKey, "analysis");
    showToast("カードの日本語訳に反映しました", "ok", 2000);
  }

  function getOrCreateAnalysisState(cardKey, targetText, mode) {
    let st = cardAnalysisState.get(cardKey);
    if (!st) {
      st = {
        open: true,
        loading: false,
        targetText,
        mode,
        minLevel: defaultMinLevel,
        data: null,
        error: null,
        showChunks: false,
        grammarOpen: undefined,
        translateForm: "plain",
        translationByForm: {},
        translateLoading: false,
        translateError: null,
        askOpen: false,
        askHistory: [],
        askInputDraft: "",
        askReqId: null,
        askingQuestion: "",
        askStartedAt: 0,
        askError: null,
        llmStatusText: "LLM状態: 未確認",
      };
      cardAnalysisState.set(cardKey, st);
    }
    return st;
  }

  async function runCardAnalysis(cardKey, { targetText, mode, minLevel = null, force = false } = {}) {
    const st = getOrCreateAnalysisState(cardKey, targetText, mode);
    const nextText = String(targetText || st.targetText || "").trim();
    const nextLevel = minLevel || st.minLevel || defaultMinLevel;
    const textChanged = st.targetText !== nextText;
    const levelChanged = st.minLevel !== nextLevel;

    st.open = true;
    st.mode = mode || st.mode;
    st.targetText = nextText;
    st.minLevel = nextLevel;

    if (!force && !textChanged && !levelChanged && st.data && !st.error) {
      refreshCardSubtree(cardKey, "analysis");
      return;
    }

    if (textChanged) {
      cleanupCardTimers(cardKey, true);
      st.translationByForm = {};
      st.translateError = null;
      st.askHistory = [];
      st.askError = null;
      st.grammarOpen = undefined;
    }

    st.loading = true;
    st.error = null;
    refreshCardSubtree(cardKey, "analysis");

    try {
      const r = await api.call(
        "analyze_text",
        {
          text: nextText,
          min_level: nextLevel,
          show_basic_grammar: showBasicGrammar ? true : null,
        },
        { timeoutMs: 25000 }
      );
      if (!r.ok) throw new Error(r.data?.detail || `HTTP ${r.status}`);
      const cur = cardAnalysisState.get(cardKey);
      if (!cur || !cur.open || cur.targetText !== nextText || cur.minLevel !== nextLevel) return;
      cur.loading = false;
      cur.data = r.data;
      refreshCardSubtree(cardKey, "analysis");
    } catch (e) {
      const cur = cardAnalysisState.get(cardKey);
      if (!cur || !cur.open || cur.targetText !== nextText) return;
      cur.loading = false;
      cur.error = String(e?.message || e);
      refreshCardSubtree(cardKey, "analysis");
    }
  }

  function toggleCardAnalysis(cardKey, mode, targetText) {
    const st = cardAnalysisState.get(cardKey);
    if (st && st.open && st.mode === mode && st.targetText === targetText) {
      cleanupCardTimers(cardKey, true);
      st.open = false;
      refreshCardSubtree(cardKey, "analysis");
      return;
    }
    runCardAnalysis(cardKey, { targetText, mode });
  }

  async function runCardTranslation(cardKey) {
    const st = cardAnalysisState.get(cardKey);
    if (!st || !st.open || !st.targetText) return;
    const form = st.translateForm || "plain";
    if (st.translationByForm?.[form]) {
      refreshCardSubtree(cardKey, "analysis");
      return;
    }
    st.translateLoading = true;
    st.translateError = null;
    refreshCardSubtree(cardKey, "analysis");

    try {
      const r = await api.call(
        "translate",
        {
          text: st.targetText,
          context: "",
          form,
          target_lang: "ja",
        },
        { timeoutMs: 60000 }
      );
      const cur = cardAnalysisState.get(cardKey);
      if (!cur || !cur.open) return;
      cur.translateLoading = false;
      if (!r.ok) {
        cur.translateError = {
          message: r.data?.detail || `HTTP ${r.status}`,
          setupGuide: r.data?.setup_guide || null,
        };
      } else {
        cur.translationByForm[form] = r.data;
      }
      refreshCardSubtree(cardKey, "analysis");
    } catch (e) {
      const cur = cardAnalysisState.get(cardKey);
      if (!cur || !cur.open) return;
      cur.translateLoading = false;
      cur.translateError = { message: String(e?.message || e), setupGuide: null };
      refreshCardSubtree(cardKey, "analysis");
    }
  }

  async function refreshCardLlmStatus(cardKey) {
    const st = cardAnalysisState.get(cardKey);
    if (!st) return;
    st.llmStatusText = "LLM状態: 確認中...";
    refreshCardSubtree(cardKey, "analysis");
    try {
      const r = await api.call("llm_status", {}, { timeoutMs: 4000 });
      const cur = cardAnalysisState.get(cardKey);
      if (!cur || !cur.open || !cur.askOpen) return;
      if (!r.ok) {
        cur.llmStatusText = "LLM状態: 確認できませんでした";
      } else {
        const d = r.data || {};
        cur.llmStatusText = d.display_label
          ? `LLM: ${d.display_label}`
          : d.ready
            ? "LLM: 利用可能"
            : "LLM: 未設定";
      }
      refreshCardSubtree(cardKey, "analysis");
    } catch (_) {
      const cur = cardAnalysisState.get(cardKey);
      if (cur && cur.open && cur.askOpen) {
        cur.llmStatusText = "LLM状態: 未接続";
        refreshCardSubtree(cardKey, "analysis");
      }
    }
  }

  async function sendCardAsk(cardKey, rawQ) {
    const st = cardAnalysisState.get(cardKey);
    if (!st || !st.open) return;
    const q = String(rawQ || "").trim();
    if (!q || st.askReqId) return;

    const reqId = `sav_${Date.now()}_${++askSeq}`;
    st.askOpen = true;
    st.askReqId = reqId;
    st.askingQuestion = q;
    st.askStartedAt = Date.now();
    st.askError = null;
    st.askInputDraft = "";
    const historyToSend = (st.askHistory || []).slice(-6);
    refreshCardSubtree(cardKey, "analysis");

    const tid = setInterval(() => {
      const cur = cardAnalysisState.get(cardKey);
      if (!cur || cur.askReqId !== reqId) {
        clearInterval(tid);
        activeAskTimers.delete(cardKey);
        return;
      }
      const secEl = findCardEl(cardKey)?.querySelector("[data-ask-pending-sec]");
      if (secEl) {
        secEl.textContent = String(Math.max(0, Math.floor((Date.now() - cur.askStartedAt) / 1000)));
      }
    }, 500);
    activeAskTimers.set(cardKey, tid);

    const form = st.translateForm || "plain";
    const cachedTr = st.translationByForm?.[form]?.translation || findSavedItemByKey(cardKey)?.item?.ja || "";

    try {
      const r = await api.call(
        "ask",
        {
          request_id: reqId,
          text: st.targetText,
          question: q,
          context: "",
          translation: cachedTr,
          history: historyToSend,
        },
        { timeoutMs: 95000 }
      );
      const cur = cardAnalysisState.get(cardKey);
      if (!cur || cur.askReqId !== reqId) return;
      cleanupCardTimers(cardKey, false);

      if (!r.ok) {
        cur.askError = {
          message: r.data?.detail || `HTTP ${r.status}`,
          setupGuide: r.data?.setup_guide || null,
        };
      } else if (r.data?.cancelled) {
        cur.askError = { message: "回答を中断しました。", setupGuide: null };
      } else {
        cur.askHistory = [
          ...(cur.askHistory || []),
          { role: "user", content: q },
          { role: "assistant", content: String(r.data?.answer || "") },
        ].slice(-12);
      }
      refreshCardSubtree(cardKey, "analysis");
    } catch (e) {
      const cur = cardAnalysisState.get(cardKey);
      if (!cur || cur.askReqId !== reqId) return;
      cleanupCardTimers(cardKey, false);
      cur.askError = { message: String(e?.message || e), setupGuide: null };
      refreshCardSubtree(cardKey, "analysis");
    }
  }

  async function toggleSubSaveItem(btn) {
    const id = btn.getAttribute("data-sub-save-id") || "";
    const kind = btn.getAttribute("data-sub-save-kind") || "word";
    const term = btn.getAttribute("data-sub-save-term") || "";
    const ja = btn.getAttribute("data-sub-save-ja") || "";
    const level = btn.getAttribute("data-sub-save-level") || "";
    const sentence = btn.getAttribute("data-sub-save-sent") || "";
    if (!id || !term) return;

    const { savedItems: curList = [] } = await chrome.storage.local.get("savedItems");
    const nextList = normalizeSavedItems(curList).slice();
    const idx = nextList.findIndex((x) => x.id === id);
    if (idx >= 0) {
      nextList.splice(idx, 1);
      savedIdSet.delete(id);
      showToast(`保存を解除しました: ${term.slice(0, 28)}`, "info", 1400);
    } else {
      nextList.unshift({
        id,
        kind,
        term,
        ja,
        level: level && level !== "unknown" && level !== "phrase" ? level : "",
        sentence,
        savedAt: Date.now(),
      });
      savedIdSet.add(id);
      showToast(`★ 保存しました: ${term.slice(0, 28)}`, "ok", 1400);
    }
    savedItems = nextList;
    updateSubSaveButtonsInDom();
    await chrome.storage.local.set({ savedItems: nextList });
  }

  async function markSubKnown(word) {
    const key = String(word || "").trim().toLowerCase();
    if (!key) return;
    const { knownWords: curKnown = [] } = await chrome.storage.local.get("knownWords");
    const next = normalizeKnownWords(curKnown).slice();
    if (!next.some((w) => w.toLowerCase() === key)) {
      next.push(key);
      next.sort();
      knownWords = next;
      syncStateSets();
      await chrome.storage.local.set({ knownWords: next });
      showToast(`✓ 「${key}」を既知に登録しました`, "info", 1800);
    }
  }

  function preserveOpenDrafts() {
    $savedList.querySelectorAll("textarea[data-ja-input]").forEach((ta) => {
      const k = ta.getAttribute("data-ja-input") || "";
      const st = cardEditState.get(k);
      if (st) st.draft = ta.value;
    });
    $savedList.querySelectorAll("input[data-ask-input]").forEach((inp) => {
      const k = inp.getAttribute("data-ask-input") || "";
      const st = cardAnalysisState.get(k);
      if (st) st.askInputDraft = inp.value;
    });
  }

  function captureActiveInputFocus() {
    const el = document.activeElement;
    if (!el || !$savedList.contains(el)) return null;
    if (el.matches("textarea[data-ja-input]")) {
      return {
        attr: "data-ja-input",
        key: el.getAttribute("data-ja-input"),
        start: el.selectionStart,
        end: el.selectionEnd,
      };
    }
    if (el.matches("input[data-ask-input]")) {
      return {
        attr: "data-ask-input",
        key: el.getAttribute("data-ask-input"),
        start: el.selectionStart,
        end: el.selectionEnd,
      };
    }
    return null;
  }

  function restoreActiveInputFocus(info) {
    if (!info || !info.key) return;
    const cardEl = findCardEl(info.key);
    const target = cardEl?.querySelector(`[${info.attr}]`);
    if (target) {
      target.focus();
      if (typeof info.start === "number" && typeof info.end === "number") {
        try {
          target.setSelectionRange(info.start, info.end);
        } catch (_) {}
      }
    }
  }

  async function loadStorage() {
    const [localData, syncData] = await Promise.all([
      chrome.storage.local.get(["savedItems", "knownWords"]),
      chrome.storage.sync.get({ minLevel: "B1", showBasicGrammar: null }),
    ]);
    savedItems = normalizeSavedItems(localData.savedItems);
    knownWords = normalizeKnownWords(localData.knownWords);
    defaultMinLevel = syncData.minLevel || "B1";
    showBasicGrammar = syncData.showBasicGrammar ?? null;
    renderAll();
    api.refreshStatus();
  }

  // ---- イベント設定 ----

  $openDictBtn?.addEventListener("click", () => {
    chrome.tabs.create({ url: chrome.runtime.getURL("dict.html") });
  });
  $openOptionsBtn?.addEventListener("click", () => {
    chrome.runtime.openOptionsPage();
  });

  $tabSaved.addEventListener("click", () => {
    activeTab = "saved";
    renderTabs();
  });

  $tabKnown.addEventListener("click", () => {
    activeTab = "known";
    renderTabs();
  });

  $savedSearch.addEventListener("input", renderSavedList);
  $savedKindFilter.addEventListener("change", renderSavedList);
  $copyTsvBtn.addEventListener("click", copyFilteredTsv);
  $clearSavedBtn.addEventListener("click", clearAllSaved);

  $savedList.addEventListener("click", async (e) => {
    const openOpt = e.target.closest("[data-open-options]");
    if (openOpt) {
      chrome.runtime.openOptionsPage();
      return;
    }

    const copyCmd = e.target.closest("[data-copy-cmd]");
    if (copyCmd) {
      const cmd = copyCmd.getAttribute("data-copy-cmd") || "";
      if (await window.MraApiClient.copyToClipboard(cmd)) {
        const prev = copyCmd.textContent;
        copyCmd.textContent = "✓ コピー済";
        setTimeout(() => {
          copyCmd.textContent = prev;
        }, 1400);
      }
      return;
    }

    const speakBtn = e.target.closest("[data-speak]");
    if (speakBtn) {
      speakEn(speakBtn.getAttribute("data-speak"));
      return;
    }

    const dictBtn = e.target.closest("[data-open-dict]");
    if (dictBtn) {
      const w = dictBtn.getAttribute("data-open-dict") || "";
      chrome.tabs.create({ url: chrome.runtime.getURL(`dict.html?word=${encodeURIComponent(w)}`) });
      return;
    }

    const delBtn = e.target.closest("[data-delete-idx]");
    if (delBtn) {
      const id = delBtn.getAttribute("data-delete-id") || "";
      const idx = Number(delBtn.getAttribute("data-delete-idx"));
      const key = delBtn.getAttribute("data-delete-key") || "";
      deleteSavedItem(id, idx, key);
      return;
    }

    const wordEl = e.target.closest("[data-lookup-word]");
    if (wordEl) {
      const k = wordEl.getAttribute("data-card-key") || "";
      const w = wordEl.getAttribute("data-lookup-word") || "";
      const ctx = wordEl.getAttribute("data-lookup-context") || "";
      lookupSingleWordInCard(k, w, ctx);
      return;
    }

    const closeLookupBtn = e.target.closest("[data-close-lookup]");
    if (closeLookupBtn) {
      const k = closeLookupBtn.getAttribute("data-close-lookup") || "";
      cardLookupState.delete(k);
      refreshCardSubtree(k, "lookup");
      return;
    }

    const subSaveBtn = e.target.closest("[data-sub-save-id]");
    if (subSaveBtn) {
      await toggleSubSaveItem(subSaveBtn);
      return;
    }

    const subKnownBtn = e.target.closest("[data-sub-known]");
    if (subKnownBtn) {
      await markSubKnown(subKnownBtn.getAttribute("data-sub-known") || "");
      return;
    }

    const fetchJaBtn = e.target.closest("[data-fetch-ja]");
    if (fetchJaBtn) {
      fetchJaForCard(fetchJaBtn.getAttribute("data-fetch-ja") || "");
      return;
    }

    const toggleEditBtn = e.target.closest("[data-toggle-edit-ja]");
    if (toggleEditBtn) {
      toggleEditJa(toggleEditBtn.getAttribute("data-toggle-edit-ja") || "");
      return;
    }

    const saveEditBtn = e.target.closest("[data-save-edit-ja]");
    if (saveEditBtn) {
      await saveEditJa(saveEditBtn.getAttribute("data-save-edit-ja") || "");
      return;
    }

    const cancelEditBtn = e.target.closest("[data-cancel-edit-ja]");
    if (cancelEditBtn) {
      const k = cancelEditBtn.getAttribute("data-cancel-edit-ja") || "";
      cardEditState.delete(k);
      refreshCardSubtree(k, "edit");
      return;
    }

    const applyJaBtn = e.target.closest("[data-apply-ja]");
    if (applyJaBtn) {
      const k = applyJaBtn.getAttribute("data-apply-ja") || "";
      const val = applyJaBtn.getAttribute("data-apply-ja-val") || "";
      const lv = applyJaBtn.getAttribute("data-apply-level") || "";
      await applyJaToCard(k, val, lv);
      return;
    }

    const analyzeBtn = e.target.closest("[data-toggle-analyze]");
    if (analyzeBtn) {
      const k = analyzeBtn.getAttribute("data-toggle-analyze") || "";
      const mode = analyzeBtn.getAttribute("data-analyze-mode") || "sentence";
      const found = findSavedItemByKey(k);
      if (!found) return;
      const target = mode === "context" ? String(found.item.sentence || "") : String(found.item.term || "");
      if (target.trim()) {
        toggleCardAnalysis(k, mode, target.trim());
      }
      return;
    }

    const closeAnBtn = e.target.closest("[data-close-analysis]");
    if (closeAnBtn) {
      const k = closeAnBtn.getAttribute("data-close-analysis") || "";
      cleanupCardTimers(k, true);
      const st = cardAnalysisState.get(k);
      if (st) st.open = false;
      refreshCardSubtree(k, "analysis");
      return;
    }

    const chunksBtn = e.target.closest("[data-toggle-chunks]");
    if (chunksBtn) {
      const k = chunksBtn.getAttribute("data-toggle-chunks") || "";
      const st = cardAnalysisState.get(k);
      if (st) {
        st.showChunks = !st.showChunks;
        refreshCardSubtree(k, "analysis");
      }
      return;
    }

    const trBtn = e.target.closest("[data-card-translate]");
    if (trBtn) {
      runCardTranslation(trBtn.getAttribute("data-card-translate") || "");
      return;
    }

    const formBtn = e.target.closest("[data-card-tr-form]");
    if (formBtn) {
      const k = formBtn.getAttribute("data-card-tr-form") || "";
      const st = cardAnalysisState.get(k);
      if (st) {
        st.translateForm = st.translateForm === "plain" ? "polite" : "plain";
        st.translateError = null;
        refreshCardSubtree(k, "analysis");
      }
      return;
    }

    const askToggleBtn = e.target.closest("[data-card-ask-toggle]");
    if (askToggleBtn) {
      const k = askToggleBtn.getAttribute("data-card-ask-toggle") || "";
      const st = cardAnalysisState.get(k);
      if (st) {
        st.askOpen = !st.askOpen;
        refreshCardSubtree(k, "analysis");
        if (st.askOpen) {
          const inp = findCardEl(k)?.querySelector("input[data-ask-input]");
          if (inp) inp.focus();
          refreshCardLlmStatus(k);
        }
      }
      return;
    }

    const presetBtn = e.target.closest("[data-card-ask-preset]");
    if (presetBtn) {
      const k = presetBtn.getAttribute("data-card-ask-preset") || "";
      const q = presetBtn.getAttribute("data-preset-q") || "";
      sendCardAsk(k, q);
      return;
    }

    const askCopyBtn = e.target.closest("[data-card-ask-copy]");
    if (askCopyBtn) {
      const k = askCopyBtn.getAttribute("data-card-ask-copy") || "";
      const st = cardAnalysisState.get(k);
      if (!st) return;
      const inp = findCardEl(k)?.querySelector("input[data-ask-input]");
      const q = (inp?.value || st.askInputDraft || "").trim() || "この英文の文法構造・表現・ニュアンスを分かりやすく解説してください。";
      const form = st.translateForm || "plain";
      const refTr = st.translationByForm?.[form]?.translation || findSavedItemByKey(k)?.item?.ja || "";
      const promptText = UI.buildAskPromptText({
        text: st.targetText,
        translation: refTr,
        question: q,
      });
      if (await window.MraApiClient.copyToClipboard(promptText)) {
        showToast("📋 質問プロンプトをコピーしました", "ok", 2200);
      }
      return;
    }

    const askClearBtn = e.target.closest("[data-card-ask-clear]");
    if (askClearBtn) {
      const k = askClearBtn.getAttribute("data-card-ask-clear") || "";
      cleanupCardTimers(k, true);
      const st = cardAnalysisState.get(k);
      if (st) {
        st.askHistory = [];
        st.askError = null;
        st.askInputDraft = "";
        refreshCardSubtree(k, "analysis");
      }
      return;
    }

    const askSendBtn = e.target.closest("[data-card-ask-send]");
    if (askSendBtn) {
      const k = askSendBtn.getAttribute("data-card-ask-send") || "";
      const st = cardAnalysisState.get(k);
      if (!st) return;
      if (st.askReqId) {
        cleanupCardTimers(k, true);
        st.askError = { message: "回答を中断しました。", setupGuide: null };
        refreshCardSubtree(k, "analysis");
      } else {
        const inp = findCardEl(k)?.querySelector("input[data-ask-input]");
        sendCardAsk(k, inp ? inp.value : st.askInputDraft);
      }
    }
  });

  $savedList.addEventListener("change", (e) => {
    const lvSel = e.target.closest("select[data-analysis-level]");
    if (lvSel) {
      const k = lvSel.getAttribute("data-analysis-level") || "";
      const st = cardAnalysisState.get(k);
      if (st) {
        runCardAnalysis(k, { targetText: st.targetText, mode: st.mode, minLevel: lvSel.value, force: true });
      }
    }
  });

  $savedList.addEventListener("input", (e) => {
    const jaTa = e.target.closest("textarea[data-ja-input]");
    if (jaTa) {
      const k = jaTa.getAttribute("data-ja-input") || "";
      const st = cardEditState.get(k);
      if (st) st.draft = jaTa.value;
      return;
    }
    const askInp = e.target.closest("input[data-ask-input]");
    if (askInp) {
      const k = askInp.getAttribute("data-ask-input") || "";
      const st = cardAnalysisState.get(k);
      if (st) st.askInputDraft = askInp.value;
    }
  });

  $savedList.addEventListener("keydown", (e) => {
    const jaTa = e.target.closest("textarea[data-ja-input]");
    if (jaTa) {
      const k = jaTa.getAttribute("data-ja-input") || "";
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        saveEditJa(k);
      } else if (e.key === "Escape") {
        e.preventDefault();
        cardEditState.delete(k);
        refreshCardSubtree(k, "edit");
      }
      return;
    }
    const askInp = e.target.closest("input[data-ask-input]");
    if (askInp) {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        const k = askInp.getAttribute("data-ask-input") || "";
        sendCardAsk(k, askInp.value);
      }
    }
  });

  $savedList.addEventListener(
    "toggle",
    (e) => {
      const det = e.target;
      if (det && det.matches && det.matches("details[data-analysis-grammar]")) {
        const k = det.getAttribute("data-analysis-grammar") || "";
        const st = cardAnalysisState.get(k);
        if (st) st.grammarOpen = det.open;
      }
    },
    true
  );

  $knownSearch.addEventListener("input", renderKnownList);
  $clearKnownBtn.addEventListener("click", clearAllKnown);

  $knownList.addEventListener("click", (e) => {
    const dictWord = e.target.closest("[data-open-dict]");
    if (dictWord) {
      const w = dictWord.getAttribute("data-open-dict") || "";
      if (w) {
        chrome.tabs.create({ url: chrome.runtime.getURL(`dict.html?word=${encodeURIComponent(w)}`) });
      }
      return;
    }
    const removeBtn = e.target.closest("[data-remove-known]");
    if (removeBtn) {
      removeKnownWord(removeBtn.getAttribute("data-remove-known"));
    }
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === "sync") {
      if (changes.minLevel) defaultMinLevel = changes.minLevel.newValue || "B1";
      if (changes.showBasicGrammar) showBasicGrammar = changes.showBasicGrammar.newValue ?? null;
      return;
    }
    if (area !== "local") return;
    let changed = false;
    if (changes.savedItems) {
      savedItems = normalizeSavedItems(changes.savedItems.newValue);
      changed = true;
    }
    if (changes.knownWords) {
      knownWords = normalizeKnownWords(changes.knownWords.newValue);
      changed = true;
    }
    if (changed) {
      preserveOpenDrafts();
      const focusInfo = captureActiveInputFocus();
      renderAll();
      restoreActiveInputFocus(focusInfo);
    }
  });

  loadStorage();
})();
