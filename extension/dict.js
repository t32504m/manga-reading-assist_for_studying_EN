(() => {
  const $input = document.getElementById("search_input");
  const $form = document.getElementById("search_form");
  const $suggest = document.getElementById("suggest_list");
  const $historyRow = document.getElementById("history_row");
  const $sampleRow = document.getElementById("sample_row");
  const $content = document.getElementById("content_area");
  const $serverDot = document.getElementById("server_dot");
  const $serverText = document.getElementById("server_status_text");
  const $startServerBtn = document.getElementById("start_server_btn");

  const POS_JA = {
    VERB: "動詞",
    NOUN: "名詞",
    ADJ: "形容詞",
    ADV: "副詞",
    PREP: "前置詞",
    ADP: "前置詞",
    CONJ: "接続詞",
    PRON: "代名詞",
    DET: "限定詞",
    INTJ: "間投詞",
    PHRASE: "熟語・句",
    OTHER: "その他",
  };

  function updateServerStatusUi({ mode, health }) {
    if (mode === "http") {
      if (health?.ocr_ready) {
        $serverDot.className = "dot ok";
        $serverText.textContent = "サーバー稼働中";
      } else {
        $serverDot.className = "dot warn";
        $serverText.textContent = "辞書利用可 (OCR準備中)";
      }
      $startServerBtn.style.display = "none";
    } else if (mode === "native") {
      $serverDot.className = "dot ok";
      $serverText.textContent = "⚡ 軽量直結モード (サーバー起動不要)";
      $startServerBtn.style.display = "none";
    } else {
      $serverDot.className = "dot err";
      $serverText.textContent = "未接続 (install_autostart.bat またはサーバー起動が必要)";
      $startServerBtn.style.display = "inline-block";
    }
  }

  const api = window.MraApiClient.createClient({ onStatusChange: updateServerStatusUi });
  window.addEventListener("beforeunload", () => api.disconnect());

  let currentEntry = null;
  let currentSentenceState = null;
  let lastSentenceReturnText = null;
  let defaultMinLevel = "B1";
  let showBasicGrammar = null;

  let currentPhraseTab = "all";
  let suggestItems = [];
  let activeSuggestIdx = -1;
  let suggestTimer = null;
  let savedIdSet = new Set();
  let knownWordSet = new Set();
  let lookupHistory = [];

  // LLM 例文生成の進行・キャンセル管理
  let activeExRequestId = null;
  let activeExTimer = null;
  let activeExSeq = 0;

  // 高速再表示キャッシュ (セッション内)
  const entryCache = new Map();
  const ENTRY_CACHE_MAX = 64;
  let cachedLlmStatus = null;
  let cachedLlmStatusAt = 0;
  const LLM_STATUS_CACHE_MS = 30000;

  const UI = window.MraUiShared;
  const { escapeHtml, escapeRegExp } = UI;

  function apiCall(kind, payload = {}, opts = {}) {
    return api.call(kind, payload, opts);
  }

  function speakEn(text, rate = 0.95) {
    UI.speakEn(text, { rate });
  }

  async function syncStorageState() {
    const [data, syncData] = await Promise.all([
      chrome.storage.local.get({
        savedItems: [],
        knownWords: [],
        dictHistory: [],
      }),
      chrome.storage.sync.get({ minLevel: "B1", showBasicGrammar: null }),
    ]);
    savedIdSet = new Set((data.savedItems || []).map((x) => x.id));
    knownWordSet = new Set((data.knownWords || []).map((w) => String(w).toLowerCase()));
    lookupHistory = Array.isArray(data.dictHistory) ? data.dictHistory : [];
    defaultMinLevel = syncData.minLevel || "B1";
    showBasicGrammar = syncData.showBasicGrammar ?? null;
    renderHistoryRow();
  }

  async function pushHistory(word) {
    const w = String(word || "").trim().toLowerCase();
    if (!w) return;
    const next = [w, ...lookupHistory.filter((x) => x !== w)].slice(0, 12);
    lookupHistory = next;
    await chrome.storage.local.set({ dictHistory: next });
    renderHistoryRow();
  }

  function renderHistoryRow() {
    if (!lookupHistory.length) {
      $historyRow.innerHTML = "";
      $historyRow.style.display = "none";
      return;
    }
    $historyRow.style.display = "flex";
    $historyRow.innerHTML =
      `<span>履歴:</span>` +
      lookupHistory
        .map((w) => `<button type="button" class="chip-btn" data-hist-word="${escapeHtml(w)}">${escapeHtml(w)}</button>`)
        .join("");
  }

  async function refreshServerStatus() {
    const r = await api.refreshStatus();
    return r.mode !== "offline";
  }

  async function toggleSaveItem(kind, term, ja, level, sentence = "") {
    const trimmed = String(term || "").trim();
    const cleanKey = trimmed.toLowerCase();
    if (!cleanKey) return;
    const id = `${kind}:${cleanKey}`;
    const storedTerm = kind === "sentence" ? trimmed : cleanKey;
    const storedSent = kind === "sentence" ? "" : String(sentence || "").trim();
    const { savedItems = [] } = await chrome.storage.local.get("savedItems");
    const idx = savedItems.findIndex((x) => x.id === id);
    if (idx >= 0) {
      savedItems.splice(idx, 1);
      savedIdSet.delete(id);
    } else {
      savedItems.unshift({
        id,
        kind,
        term: storedTerm,
        ja: String(ja || ""),
        level: level && level !== "unknown" && level !== "phrase" ? String(level) : "",
        sentence: storedSent,
        savedAt: Date.now(),
      });
      savedIdSet.add(id);
    }
    await chrome.storage.local.set({ savedItems });
    updateSaveButtonsInDom();
  }

  async function toggleKnownWord(word) {
    const key = String(word || "").trim().toLowerCase();
    if (!key) return;
    const { knownWords = [] } = await chrome.storage.local.get("knownWords");
    const set = new Set(knownWords.map((w) => String(w).toLowerCase()));
    if (set.has(key)) {
      set.delete(key);
    } else {
      set.add(key);
    }
    const next = Array.from(set).sort();
    knownWordSet = new Set(next);
    await chrome.storage.local.set({ knownWords: next });
    updateKnownButtonsInDom();
  }

  function updateSaveButtonsInDom() {
    document.querySelectorAll("[data-dict-save-id]").forEach((btn) => {
      const id = btn.dataset.dictSaveId;
      const saved = savedIdSet.has(id);
      const isMain = btn.dataset.dictSaveMain === "1";
      const isSent = btn.dataset.dictSaveKind === "sentence";
      btn.textContent = saved ? (isMain ? "★ 保存済み" : "★") : (isMain ? (isSent ? "☆ セリフ保存" : "☆ 保存") : "☆");
      btn.style.color = saved ? "#f5c542" : "#9aa3b2";
      btn.style.borderColor = saved ? "#8a6d20" : "#46536b";
    });
  }

  function updateKnownButtonsInDom() {
    document.querySelectorAll("[data-dict-known]").forEach((btn) => {
      const w = String(btn.dataset.dictKnown || "").toLowerCase();
      const known = knownWordSet.has(w);
      const isShort = btn.dataset.dictKnownShort === "1";
      btn.textContent = known ? (isShort ? "✓ 既知済" : "✓ 既知登録済み") : (isShort ? "✓ 既知" : "✓ 既知にする");
      btn.style.borderColor = known ? "#3fb950" : "#46536b";
      btn.style.color = known ? "#8fd4a4" : "#9aa3b2";
    });
  }

  function hideSuggest() {
    $suggest.style.display = "none";
    $suggest.innerHTML = "";
    suggestItems = [];
    activeSuggestIdx = -1;
  }

  function renderSuggest(items) {
    suggestItems = items || [];
    activeSuggestIdx = -1;
    if (!suggestItems.length) {
      hideSuggest();
      return;
    }
    $suggest.innerHTML = suggestItems
      .map(
        (it, idx) => `
      <div class="suggest-item" data-sug-idx="${idx}" data-sug-word="${escapeHtml(it.word)}">
        <span class="suggest-word">${escapeHtml(it.word)}</span>
        ${it.cefr && it.cefr !== "unknown" ? `<span class="cefr-badge cefr-${escapeHtml(it.cefr)}">${escapeHtml(it.cefr)}</span>` : ""}
        <span class="suggest-ja">${escapeHtml(it.ja || "")}</span>
      </div>`
      )
      .join("");
    $suggest.style.display = "block";
  }

  function isLikelySentence(raw) {
    const clean = String(raw || "").replace(/\s+/g, " ").trim();
    if (!clean) return false;
    const words = clean.split(/\s+/).filter(Boolean);
    if (words.length >= 5) return true;
    if (clean.length > 55 && words.length >= 3) return true;
    if (words.length >= 3 && /[.!?]$/.test(clean)) return true;
    if (words.length >= 3 && /[,;?!]/.test(clean)) return true;
    return false;
  }

  async function fetchSuggest(query) {
    const q = String(query || "").trim();
    if (q.length < 2 || isLikelySentence(q)) {
      hideSuggest();
      return;
    }
    try {
      const r = await apiCall("dict_suggest", { q, limit: 10 }, { timeoutMs: 4000 });
      if (!r.ok) return;
      if ($input.value.trim().toLowerCase() === q.toLowerCase()) {
        renderSuggest(r.data?.items || []);
      }
    } catch (_) {
      // 未接続時は静かに無視
    }
  }

  function countTreeDescendants(node) {
    const ch = Array.isArray(node?.children) ? node.children : [];
    return ch.reduce((acc, c) => acc + 1 + countTreeDescendants(c), 0);
  }

  function renderTreeNodeHtml(node, isRoot = false, depth = 0) {
    if (!node) return "";
    const posTag = node.pos ? `<span class="pos-badge" style="margin:0">${escapeHtml(POS_JA[node.pos] || node.pos)}</span>` : "";
    const cefrTag = node.cefr ? `<span class="cefr-badge cefr-${escapeHtml(node.cefr)}" style="padding:0 6px;font-size:10px">${escapeHtml(node.cefr)}</span>` : "";
    const ipaTag = node.ipa ? `<span class="tree-ipa">${escapeHtml(node.ipa)}</span>` : "";
    const gloss = node.ja || node.en || "";
    const rareTag = node.is_rare ? `<span class="rare-tag">稀</span>` : "";
    const cls = `tree-node${node.is_target ? " is-target" : ""}`;
    const children = Array.isArray(node.children) ? node.children : [];
    const descCount = children.length ? countTreeDescendants(node) : 0;
    const startCollapsed = depth >= 1 && children.length > 0;
    const toggleBtnHtml = children.length
      ? `<button type="button" class="tree-toggle-btn" data-tree-toggle="1" data-tree-depth="${depth}" aria-expanded="${!startCollapsed}" title="子単語を折りたたむ / 展開">${startCollapsed ? "▸" : "▾"}</button>`
      : "";
    const collapsedBadgeHtml = children.length
      ? `<span class="tree-collapsed-badge">+${descCount}語</span>`
      : "";

    const boxHtml = `
      <div class="${cls}" data-tree-word="${escapeHtml(node.word)}" title="クリックで「${escapeHtml(node.word)}」の辞書ページへ移動">
        ${toggleBtnHtml}
        <span class="tree-rel">${escapeHtml(node.relation || (isRoot ? "中心語" : "関連語"))}</span>
        <span class="tree-word">${escapeHtml(node.word)}</span>
        <button type="button" class="btn mini" data-speak="${escapeHtml(node.word)}" title="${escapeHtml(node.word)} を読み上げ">🔊</button>
        ${posTag}${cefrTag}${ipaTag}
        ${gloss ? `<span class="tree-gloss">${escapeHtml(gloss)}</span>` : ""}
        ${rareTag}
        ${collapsedBadgeHtml}
      </div>`;

    const childHtml = children.length
      ? `<ul class="tree-children">${children
          .map((ch) => {
            const chCollapsed = Array.isArray(ch.children) && ch.children.length > 0;
            return `<li class="tree-branch${chCollapsed ? " is-collapsed" : ""}">${renderTreeNodeHtml(ch, false, depth + 1)}</li>`;
          })
          .join("")}</ul>`
      : "";
    return boxHtml + childHtml;
  }

  function renderTreeControlHtml(tree) {
    const hasChildren = (tree?.children || []).length > 0;
    const hint = `<span style="font-size:11px;color:var(--dim)">ノードをクリックするとその単語へ移動します</span>`;
    if (!hasChildren) return hint;
    return `
      <span style="display:inline-flex;gap:6px;align-items:center;flex-wrap:wrap">
        <button type="button" class="btn mini" data-tree-fold-children="1" title="中心語の子単語以下を折りたたむ">▾ 子単語を畳む</button>
        <button type="button" class="btn mini" data-tree-expand-all="1" title="ツリーをすべて展開">▸ すべて展開</button>
        ${hint}
      </span>`;
  }

  function collectFamilyWords(node, out = []) {
    if (!node) return out;
    if (node.word && !out.includes(node.word)) out.push(node.word);
    (node.children || []).forEach((ch) => collectFamilyWords(ch, out));
    return out;
  }

  function renderPhrasesBody(phrases, activeTab) {
    const pv = phrases?.phrasal_verbs || [];
    const idm = phrases?.idioms || [];
    const col = phrases?.collocations || [];

    const rows = [];
    if (activeTab === "all" || activeTab === "phrasal") {
      pv.forEach((x) => rows.push({ ...x, kind: "phrasal", kindLabel: "句動詞" }));
    }
    if (activeTab === "all" || activeTab === "idiom") {
      idm.forEach((x) => rows.push({ ...x, kind: "idiom", kindLabel: "イディオム" }));
    }
    if (activeTab === "all" || activeTab === "collocation") {
      col.forEach((x) => rows.push({ ...x, kind: "collocation", kindLabel: "連語・複合" }));
    }

    if (!rows.length) {
      return `<div style="color:var(--dim);font-size:12px;padding:6px 0">該当する表現は収録されていません。</div>`;
    }

    return rows
      .map((item) => {
        const saveId = `${item.kind}:${item.phrase.toLowerCase()}`;
        const saved = savedIdSet.has(saveId);
        return `
        <div class="phrase-item">
          <div class="phrase-left">
            <span class="pos-badge" style="margin:0">${escapeHtml(item.kindLabel)}</span>
            <span class="phrase-text ${escapeHtml(item.kind)} clickable-word" data-jump-word="${escapeHtml(item.phrase)}" title="「${escapeHtml(item.phrase)}」を検索">${escapeHtml(item.phrase)}</span>
            <button type="button" class="btn mini" data-speak="${escapeHtml(item.phrase)}" title="読み上げ">🔊</button>
            ${item.ja ? `<span class="phrase-meaning">${escapeHtml(item.ja)}</span>` : ""}
            ${item.en ? `<span class="phrase-en">${escapeHtml(item.en)}</span>` : ""}
          </div>
          <button type="button" class="btn mini" data-dict-save-id="${escapeHtml(saveId)}" data-dict-save-kind="${escapeHtml(item.kind)}" data-dict-save-term="${escapeHtml(item.phrase)}" data-dict-save-ja="${escapeHtml(item.ja || item.en || "")}" style="color:${saved ? "#f5c542" : "#9aa3b2"};border-color:${saved ? "#8a6d20" : "#46536b"}">${saved ? "★" : "☆"}</button>
        </div>`;
      })
      .join("");
  }

  function renderBackToSentenceBanner() {
    if (!lastSentenceReturnText) return "";
    const preview = lastSentenceReturnText.length > 68
      ? `${lastSentenceReturnText.slice(0, 68)}...`
      : lastSentenceReturnText;
    return `
      <div class="back-sentence-bar">
        <span>📝 元の文章: <strong>${escapeHtml(preview)}</strong></span>
        <button type="button" class="btn mini primary" id="back_to_sentence_btn">← 文章解析に戻る</button>
      </div>`;
  }

  function renderVerbFormsHtml(vf) {
    if (!vf || !vf.past) return "";
    const word = (txt) => {
      const speakText = String(txt).split("/")[0].trim();
      return `<span class="vf-word" data-speak="${escapeHtml(speakText)}" title="クリックで発音">${escapeHtml(txt)}</span>`;
    };
    const sep = `<span class="vf-sep">·</span>`;
    const lbl = (t) => `<span class="vf-lbl">${t}</span>`;
    const parts = [];
    if (vf.past === vf.past_participle) {
      parts.push(`${lbl("過去/分")} ${word(vf.past)}`);
    } else {
      parts.push(`${lbl("過去")} ${word(vf.past)}`);
      parts.push(`${lbl("過分")} ${word(vf.past_participle)}`);
    }
    if (vf.present_participle) parts.push(`${lbl("-ing")} ${word(vf.present_participle)}`);
    if (vf.third_person) parts.push(`${lbl("三単")} ${word(vf.third_person)}`);
    return `<span class="verb-forms-pill" title="動詞の活用形 (クリックで発音)">${parts.join(sep)}</span>`;
  }

  function renderEntry(data) {
    currentEntry = data;
    currentSentenceState = null;
    stopActiveExampleRequest({ notifyBackend: true, clearUi: false });

    const backBannerHtml = renderBackToSentenceBanner();

    if (!data.found) {
      const sugs = data.suggestions || [];
      const sugHtml = sugs.length
        ? `<div class="chips-row" style="margin-top:8px"><span>もしかして:</span>${sugs
            .map(
              (s) =>
                `<button type="button" class="chip-btn" data-jump-word="${escapeHtml(s.word)}">${escapeHtml(s.word)}${s.ja ? ` (${escapeHtml(s.ja.slice(0, 18))})` : ""}</button>`
            )
            .join("")}</div>`
        : `<div style="font-size:12px;color:var(--muted);margin-top:6px">近い見出し語は見つかりませんでした。別のスペルで検索してください。</div>`;

      const refTreeHtml = data.suggested_tree?.tree
        ? `<div class="card">
            <div class="card-title">
              <span>🌳 近い語「${escapeHtml(data.suggested_tree.root)}」の派生語ファミリーツリー</span>
              ${renderTreeControlHtml(data.suggested_tree.tree)}
            </div>
            <div class="tree-root-wrap">${renderTreeNodeHtml(data.suggested_tree.tree, true, 0)}</div>
          </div>`
        : "";

      $content.innerHTML = `
        ${backBannerHtml}
        <div class="card">
          <div class="msg-warn">「<strong>${escapeHtml(data.word)}</strong>」は辞書に見つかりませんでした。</div>
          ${sugHtml}
        </div>
        ${refTreeHtml}`;
      return;
    }

    const cefr = data.cefr && data.cefr !== "unknown" ? data.cefr : "";
    const pron = data.pronunciation || {};
    const ipaPills = [];
    if (pron.ipa_us) ipaPills.push(`<span class="ipa-pill"><span class="ipa-tag">US</span>${escapeHtml(pron.ipa_us)}</span>`);
    if (pron.ipa_uk && pron.ipa_uk !== pron.ipa_us) {
      ipaPills.push(`<span class="ipa-pill"><span class="ipa-tag">UK</span>${escapeHtml(pron.ipa_uk)}</span>`);
    }
    if (!ipaPills.length && pron.ipa) {
      ipaPills.push(`<span class="ipa-pill"><span class="ipa-tag">IPA</span>${escapeHtml(pron.ipa)}</span>`);
    }

    const mainSaveId = `word:${data.word.toLowerCase()}`;
    const isSaved = savedIdSet.has(mainSaveId);
    const isKnown = knownWordSet.has(data.word.toLowerCase());

    let subWordChipsHtml = "";
    if (String(data.word || "").includes(" ")) {
      const tokens = Array.from(
        new Set(
          (data.word.match(/[A-Za-z][A-Za-z'-]*/g) || [])
            .map((t) => t.toLowerCase())
            .filter((t) => t.length >= 2)
        )
      );
      if (tokens.length > 0) {
        subWordChipsHtml = `
          <div class="sub-word-chips">
            <span>構成語の辞書・ツリー:</span>
            ${tokens
              .map((t) => `<button type="button" class="chip-btn" data-jump-word="${escapeHtml(t)}"${lastSentenceReturnText ? ' data-from-sentence="1"' : ""}>${escapeHtml(t)}</button>`)
              .join("")}
          </div>`;
      }
    }

    // 意味セクション (品詞別)
    const meaningsEntries = Object.entries(data.meanings_by_pos || {});
    const meaningsHtml = meaningsEntries.length
      ? meaningsEntries
          .map(([pos, list]) => {
            const label = POS_JA[pos] ? `${POS_JA[pos]} (${pos})` : pos;
            const lis = list
              .map(
                (s) => `
              <li>
                ${s.ja ? `<span class="sense-ja">${escapeHtml(s.ja)}</span>` : `<span class="sense-ja" style="color:var(--muted)">(日本語訳未収録)</span>`}
                ${s.en ? `<span class="sense-en">${escapeHtml(s.en)}</span>` : ""}
                ${s.is_rare ? `<span class="rare-tag">稀・古語</span>` : ""}
              </li>`
              )
              .join("");
            return `<div class="pos-group"><span class="pos-badge">${escapeHtml(label)}</span><ul class="sense-list">${lis}</ul></div>`;
          })
          .join("")
      : `<div style="color:var(--muted);font-size:13px">定義情報が見つかりませんでした。</div>`;

    // 派生語ファミリーツリー
    const family = data.family || {};
    const treeHtml = family.tree
      ? renderTreeNodeHtml(family.tree, true)
      : `<div style="color:var(--muted);font-size:12px">派生語リンクはありません。</div>`;

    // フレーズタブ数
    const pvCnt = (data.phrases?.phrasal_verbs || []).length;
    const idmCnt = (data.phrases?.idioms || []).length;
    const colCnt = (data.phrases?.collocations || []).length;
    const totalPh = pvCnt + idmCnt + colCnt;
    currentPhraseTab = "all";

    const familyWords = collectFamilyWords(family.tree);
    const canCompare = familyWords.filter((w) => w !== data.word).length > 0;

    $content.innerHTML = `
      ${backBannerHtml}
      <div class="card">
        <div class="entry-header">
          <div>
            <div class="entry-word-line">
              <span class="headword">${escapeHtml(data.word)}</span>
              ${cefr ? `<span class="cefr-badge cefr-${escapeHtml(cefr)}">${escapeHtml(cefr)}</span>` : ""}
              ${renderVerbFormsHtml(data.verb_forms)}
            </div>
            <div class="pron-row">
              ${ipaPills.join("") || `<span style="font-size:11px;color:var(--dim)">発音記号: 収録なし</span>`}
              <button type="button" class="btn mini" data-speak="${escapeHtml(data.word)}" data-speak-rate="0.95">🔊 通常</button>
              <button type="button" class="btn mini" data-speak="${escapeHtml(data.word)}" data-speak-rate="0.72">🐢 ゆっくり</button>
            </div>
            ${subWordChipsHtml}
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <button type="button" class="btn mini" data-dict-save-main="1" data-dict-save-id="${escapeHtml(mainSaveId)}" data-dict-save-kind="word" data-dict-save-term="${escapeHtml(data.word)}" data-dict-save-ja="${escapeHtml(data.summary_ja || "")}" data-dict-save-level="${escapeHtml(cefr)}" style="color:${isSaved ? "#f5c542" : "#9aa3b2"};border-color:${isSaved ? "#8a6d20" : "#46536b"}">${isSaved ? "★ 保存済み" : "☆ 保存"}</button>
            <button type="button" class="btn mini" data-dict-known="${escapeHtml(data.word)}" style="color:${isKnown ? "#8fd4a4" : "#9aa3b2"};border-color:${isKnown ? "#3fb950" : "#46536b"}">${isKnown ? "✓ 既知登録済み" : "✓ 既知にする"}</button>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-title"><span>📚 意味・定義（品詞別）</span></div>
        ${meaningsHtml}
      </div>

      <div class="card">
        <div class="card-title">
          <span>🌳 派生語・関連語ファミリーツリー（中心: ${escapeHtml(family.root || data.word)} / ${family.node_count || 1} 語）</span>
          ${renderTreeControlHtml(family.tree)}
        </div>
        <div class="tree-root-wrap">${treeHtml}</div>
      </div>

      <div class="card">
        <div class="card-title">
          <span>🔗 関連するコロケーション・イディオム・句動詞 (${totalPh})</span>
        </div>
        <div class="tab-bar" id="phrase_tabs">
          <button type="button" class="tab-btn active" data-ph-tab="all">すべて (${totalPh})</button>
          <button type="button" class="tab-btn" data-ph-tab="phrasal">句動詞 (${pvCnt})</button>
          <button type="button" class="tab-btn" data-ph-tab="idiom">イディオム (${idmCnt})</button>
          <button type="button" class="tab-btn" data-ph-tab="collocation">コロケーション (${colCnt})</button>
        </div>
        <div id="phrase_list_body">${renderPhrasesBody(data.phrases, "all")}</div>
      </div>

      <div class="card">
        <div class="card-title">
          <span style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <span>✨ LLM で例文・使い分けを作成</span>
            <span class="badge" id="llm_status_badge" style="font-size:11px;padding:1px 8px;border:1px solid var(--border);border-radius:999px;background:var(--panel-sub);color:var(--muted)">確認中...</span>
          </span>
          <button type="button" class="btn mini" data-open-options="1">⚙ LLM・API設定</button>
        </div>
        <div class="llm-controls">
          <select class="llm-select" id="example_style">
            <option value="standard">標準・実用例文 (3文)</option>
            <option value="casual">漫画・日常会話調 (3文)</option>
            ${canCompare ? `<option value="compare">派生語と並べて使い分け (${escapeHtml((familyWords.slice(0, 3)).join(", "))})</option>` : ""}
          </select>
          <button type="button" class="btn primary" id="gen_examples_btn">✨ 例文を作成</button>
        </div>
        <div id="examples_output" style="font-size:12px;color:var(--dim)">
          ボタンを押すと、設定された LLM でこの単語の自然な例文とニュアンス解説を作成します。
        </div>
      </div>
    `;
    refreshLlmStatus();
  }

  function copyToClipboard(text) {
    return window.MraApiClient.copyToClipboard(text);
  }

  function renderLlmGuideHtml(errorMsg, guide) {
    return window.MraApiClient.renderLlmGuideHtml(errorMsg, guide, escapeHtml, {
      btnClass: "btn mini",
      accentBtnClass: "btn accent mini",
    });
  }

  function applyLlmStatusUi(data) {
    const badge = document.getElementById("llm_status_badge");
    const out = document.getElementById("examples_output");
    if (badge) {
      badge.textContent = data.display_label || (data.ready ? "利用可" : "未設定");
      badge.style.color = data.ready ? "#8fd4a4" : "#f7dc6f";
      badge.style.borderColor = data.ready ? "#2f6c49" : "#8f502b";
    }
    if (!data.ready && data.setup_guide && out && !activeExRequestId) {
      out.innerHTML = renderLlmGuideHtml("", data.setup_guide);
    }
  }

  async function refreshLlmStatus(force = false) {
    if (!force && cachedLlmStatus && Date.now() - cachedLlmStatusAt < LLM_STATUS_CACHE_MS) {
      applyLlmStatusUi(cachedLlmStatus);
      return;
    }
    const badge = document.getElementById("llm_status_badge");
    try {
      const r = await apiCall("llm_status", {}, { timeoutMs: 3500 });
      if (!r.ok) return;
      const data = r.data || {};
      cachedLlmStatus = data;
      cachedLlmStatusAt = Date.now();
      applyLlmStatusUi(data);
    } catch (_) {
      if (badge) badge.textContent = "状態未確認";
    }
  }

  function highlightFocusWord(sentence, focus) {
    const clean = String(sentence || "");
    const f = String(focus || "").trim();
    if (!f || f.length < 2) return escapeHtml(clean);
    const re = new RegExp(`(${escapeRegExp(f)}[a-z']*)`, "ig");
    const parts = clean.split(re);
    return parts
      .map((part, i) => (i % 2 === 1 ? `<span class="focus-mark">${escapeHtml(part)}</span>` : escapeHtml(part)))
      .join("");
  }

  function stopActiveExampleRequest({ notifyBackend = true, clearUi = false } = {}) {
    if (activeExTimer) {
      clearInterval(activeExTimer);
      activeExTimer = null;
    }
    const reqId = activeExRequestId;
    activeExRequestId = null;
    if (notifyBackend && reqId) {
      apiCall("cancel_ask", { request_id: reqId }, { timeoutMs: 3000 }).catch(() => {});
    }
    const btn = document.getElementById("gen_examples_btn");
    if (btn) {
      btn.textContent = "✨ 例文を作成";
      btn.className = "btn primary";
    }
    const out = document.getElementById("examples_output");
    if (clearUi && out) {
      out.innerHTML = `<span style="color:var(--muted)">■ 例文の生成を中断しました。</span>`;
    }
  }

  async function requestExamples() {
    if (!currentEntry || !currentEntry.found) return;
    if (activeExRequestId) {
      stopActiveExampleRequest({ notifyBackend: true, clearUi: true });
      return;
    }

    const styleEl = document.getElementById("example_style");
    const btn = document.getElementById("gen_examples_btn");
    const out = document.getElementById("examples_output");
    if (!btn || !out) return;

    const style = styleEl ? styleEl.value : "standard";
    const familyWords = collectFamilyWords(currentEntry.family?.tree);
    const posList = Object.keys(currentEntry.meanings_by_pos || {});
    const reqId = `dex_${Date.now()}_${++activeExSeq}`;
    activeExRequestId = reqId;

    btn.textContent = "■ 停止";
    btn.className = "btn danger";

    const startedAt = Date.now();
    const renderWait = () => {
      const sec = Math.floor((Date.now() - startedAt) / 1000);
      const targetOut = document.getElementById("examples_output");
      if (targetOut && activeExRequestId === reqId) {
        targetOut.innerHTML = `<span style="color:#9cc0ff">● LLM が例文を作成中... (${sec}s経過 / 停止ボタンで中断)</span>`;
      }
    };
    renderWait();
    activeExTimer = setInterval(renderWait, 1000);

    try {
      const r = await apiCall("dict_examples", {
        word: currentEntry.word,
        pos: posList[0] || "",
        family_words: familyWords,
        style,
        request_id: reqId,
      }, { timeoutMs: 95000 });
      const data = r.data || {};
      if (activeExRequestId !== reqId) return;

      clearInterval(activeExTimer);
      activeExTimer = null;
      activeExRequestId = null;
      btn.textContent = "✨ 例文を作成";
      btn.className = "btn primary";

      if (data.cancelled) {
        out.innerHTML = `<span style="color:var(--muted)">■ 例文の生成を中断しました。</span>`;
        return;
      }
      if (!r.ok) {
        out.innerHTML = renderLlmGuideHtml(data.detail || `HTTP ${r.status}`, data.setup_guide);
        return;
      }

      const exs = Array.isArray(data.examples) ? data.examples : [];
      let html = exs
        .map(
          (ex) => `
        <div class="example-card">
          <div class="example-en">
            <span>${highlightFocusWord(ex.en, ex.focus_word || currentEntry.word)}</span>
            <button type="button" class="btn mini" data-speak="${escapeHtml(ex.en)}" title="例文を読み上げ">🔊</button>
          </div>
          ${ex.ja ? `<div class="example-ja">${escapeHtml(ex.ja)}</div>` : ""}
        </div>`
        )
        .join("");

      if (data.note) {
        html += `<div class="note-box">💡 ${escapeHtml(data.note)}</div>`;
      }
      if (!html && data.raw) {
        html = `<pre style="white-space:pre-wrap;color:var(--text);margin:0">${escapeHtml(data.raw)}</pre>`;
      }
      html += `<div style="font-size:10px;color:var(--dim);margin-top:6px">モデル: ${escapeHtml(data.model || "")} (${data.elapsed_ms || 0}ms)</div>`;
      out.innerHTML = html;
    } catch (e) {
      if (activeExRequestId !== reqId) return;
      stopActiveExampleRequest({ notifyBackend: false, clearUi: false });
      out.innerHTML = `<div class="msg-warn">例文生成に失敗しました: ${escapeHtml(e.message || e)}</div>`;
    }
  }

  function renderSentenceClickableWords(src) {
    return UI.renderClickableWordsHtml(
      src,
      (w) => `data-jump-word="${escapeHtml(w)}" data-from-sentence="1" title="クリックで辞書・派生語ツリーを開く"`
    );
  }

  function renderSentenceTrOutHtml() {
    if (!currentSentenceState) return "";
    const st = currentSentenceState;
    const form = st.translateForm || "plain";
    if (st.translateLoading) {
      return `<div style="font-size:12px;color:var(--muted);margin-top:8px">翻訳中...</div>`;
    }
    if (st.translateError) {
      if (st.translateError.setupGuide) {
        return `<div style="margin-top:8px">${renderLlmGuideHtml(st.translateError.message, st.translateError.setupGuide)}</div>`;
      }
      return `<div class="msg-warn" style="margin-top:8px">翻訳エラー: ${escapeHtml(st.translateError.message)}</div>`;
    }
    const hit = st.translationByForm?.[form];
    if (!hit) return "";
    return `
      <div style="margin-top:8px;font-size:14px;line-height:1.6;color:#bfe3c8">${escapeHtml(hit.translation || "")}</div>
      ${hit.elapsed_ms ? `<div style="font-size:10.5px;color:var(--dim);margin-top:3px">${escapeHtml(window.MraApiClient.formatTranslatorLabel(hit.model))} (${hit.elapsed_ms}ms)</div>` : ""}`;
  }

  function renderSentenceAnalysis(text, data, { minLevel = defaultMinLevel, fallbackSuggestions = [] } = {}) {
    currentEntry = null;
    stopActiveExampleRequest({ notifyBackend: true, clearUi: false });

    const prevTr = currentSentenceState && currentSentenceState.text === text ? currentSentenceState : null;
    currentSentenceState = {
      text,
      minLevel,
      data,
      translateForm: prevTr?.translateForm || "plain",
      translationByForm: prevTr?.translationByForm || {},
      translateLoading: false,
      translateError: null,
    };

    const form = currentSentenceState.translateForm;
    const cachedJa = currentSentenceState.translationByForm?.[form]?.translation || "";
    const sentSaveId = `sentence:${text.trim().toLowerCase()}`;
    const isSentSaved = savedIdSet.has(sentSaveId);

    const levelSelectHtml = `<select class="llm-select" id="sent_level_select" style="padding:3px 8px;font-size:11px">${UI.renderLevelOptionsHtml(minLevel)}</select>`;

    const cards = [];
    cards.push(`
      <div class="card">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <span class="sentence-mode-badge">📝 文章解析モード</span>
            <span style="font-size:11px;color:var(--muted)">各単語・抽出表現をクリックすると辞書・派生語ツリーへ移動します</span>
          </div>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            ${levelSelectHtml}
            <button type="button" class="btn mini" data-speak="${escapeHtml(text)}" data-speak-rate="0.95">🔊 読み上げ</button>
            <button type="button" class="btn mini" id="sent_save_sentence_btn" data-dict-save-main="1" data-dict-save-id="${escapeHtml(sentSaveId)}" data-dict-save-kind="sentence" data-dict-save-term="${escapeHtml(text)}" data-dict-save-ja="${escapeHtml(cachedJa)}" style="color:${isSentSaved ? "#f5c542" : "#9aa3b2"};border-color:${isSentSaved ? "#8a6d20" : "#46536b"}">${isSentSaved ? "★ 保存済み" : "☆ セリフ保存"}</button>
          </div>
        </div>
        <div class="sentence-main-text">${renderSentenceClickableWords(text)}</div>
        <div class="sent-tr-box">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            <button type="button" class="btn mini primary" id="sent_translate_btn">🌐 翻訳</button>
            <button type="button" class="btn mini" id="sent_form_btn" title="常体/敬体を切替">${form === "plain" ? "常体" : "敬体"}</button>
          </div>
          <div id="sent_tr_out">${renderSentenceTrOutHtml()}</div>
        </div>
      </div>`);

    const exprs = data.expressions?.length ? data.expressions : data.phrasal_verbs || [];
    if (exprs.length) {
      const exprRows = exprs
        .map((ex) => {
          const kind = ex.kind === "idiom" ? "idiom" : "phrasal";
          const label = kind === "idiom" ? "イディオム" : "句動詞";
          const saveId = `${kind}:${ex.phrase.toLowerCase()}`;
          const saved = savedIdSet.has(saveId);
          return `
            <div class="phrase-item">
              <div class="phrase-left">
                <span class="pos-badge" style="margin:0">${label}</span>
                <span class="phrase-text ${kind} clickable-word" data-jump-word="${escapeHtml(ex.phrase)}" data-from-sentence="1" title="「${escapeHtml(ex.phrase)}」を辞書・ツリーで開く">${escapeHtml(ex.phrase)}</span>
                <button type="button" class="btn mini" data-speak="${escapeHtml(ex.phrase)}" title="読み上げ">🔊</button>
                <button type="button" class="btn mini" data-jump-word="${escapeHtml(ex.phrase)}" data-from-sentence="1" title="辞書・派生語ツリーで開く">🌳</button>
                ${ex.ja ? `<span class="phrase-meaning">${escapeHtml(ex.ja)}</span>` : ""}
              </div>
              <button type="button" class="btn mini" data-dict-save-id="${escapeHtml(saveId)}" data-dict-save-kind="${kind}" data-dict-save-term="${escapeHtml(ex.phrase)}" data-dict-save-ja="${escapeHtml(ex.ja || "")}" data-dict-save-sent="${escapeHtml(text)}" style="color:${saved ? "#f5c542" : "#9aa3b2"};border-color:${saved ? "#8a6d20" : "#46536b"}">${saved ? "★" : "☆"}</button>
            </div>`;
        })
        .join("");
      cards.push(`
        <div class="card">
          <div class="card-title"><span>🔗 抽出されたイディオム・句動詞 (${exprs.length})</span><span style="font-size:11px;color:var(--dim)">表現名や🌳から辞書へ移動できます</span></div>
          ${exprRows}
        </div>`);
    }

    if (data.collocations?.length) {
      const colRows = data.collocations
        .map((col) => {
          const saveId = `collocation:${col.collocation.toLowerCase()}`;
          const saved = savedIdSet.has(saveId);
          return `
            <div class="phrase-item">
              <div class="phrase-left">
                <span class="pos-badge" style="margin:0;background:#26342c;color:#8fd4a4">${escapeHtml(col.pattern || "連語")}</span>
                <span class="phrase-text clickable-word" data-jump-word="${escapeHtml(col.collocation)}" data-from-sentence="1" title="「${escapeHtml(col.collocation)}」を辞書・ツリーで開く">${escapeHtml(col.collocation)}</span>
                <button type="button" class="btn mini" data-speak="${escapeHtml(col.collocation)}" title="読み上げ">🔊</button>
                <button type="button" class="btn mini" data-jump-word="${escapeHtml(col.collocation)}" data-from-sentence="1" title="辞書・派生語ツリーで開く">🌳</button>
                ${col.ja ? `<span class="phrase-meaning">${escapeHtml(col.ja)}</span>` : ""}
              </div>
              <button type="button" class="btn mini" data-dict-save-id="${escapeHtml(saveId)}" data-dict-save-kind="collocation" data-dict-save-term="${escapeHtml(col.collocation)}" data-dict-save-ja="${escapeHtml(col.ja || "")}" data-dict-save-sent="${escapeHtml(text)}" style="color:${saved ? "#f5c542" : "#9aa3b2"};border-color:${saved ? "#8a6d20" : "#46536b"}">${saved ? "★" : "☆"}</button>
            </div>`;
        })
        .join("");
      cards.push(`
        <div class="card">
          <div class="card-title"><span>🧩 コロケーション (${data.collocations.length})</span></div>
          ${colRows}
        </div>`);
    }

    const allWords = data.words || [];
    const visibleWords = allWords.filter((w) => !knownWordSet.has(String(w.lemma || w.word).toLowerCase()));
    const hiddenCount = allWords.length - visibleWords.length;
    if (visibleWords.length || hiddenCount > 0) {
      const wordRows = visibleWords
        .map((w) => {
          const lemma = w.lemma || w.word;
          const saveId = `word:${lemma.toLowerCase()}`;
          const saved = savedIdSet.has(saveId);
          const collocBadge = w.in_collocation
            ? ` <span style="font-size:10.5px;color:#8fd4a4;margin-left:4px" title="コロケーションの一部">🔗 ${escapeHtml(w.in_collocation)}</span>`
            : "";
          return `
            <tr>
              <td style="white-space:nowrap;font-weight:700">
                <span class="clickable-word" data-jump-word="${escapeHtml(lemma)}" data-from-sentence="1" style="color:var(--yellow)">${escapeHtml(w.word)}</span>
                <button type="button" class="btn mini" data-speak="${escapeHtml(w.word)}" title="読み上げ" style="margin-left:4px">🔊</button>
              </td>
              <td style="white-space:nowrap">${UI.renderPosBadgeHtml(w.pos)}<span class="cefr-badge cefr-${escapeHtml(w.level || "")}">${escapeHtml(w.level || "-")}</span></td>
              <td style="color:#d3dbe7">${escapeHtml(w.ja || "")}${collocBadge}</td>
              <td style="white-space:nowrap;text-align:right">
                <button type="button" class="btn mini" data-jump-word="${escapeHtml(lemma)}" data-from-sentence="1" title="${escapeHtml(lemma)} の辞書・派生語ツリーを開く">🌳 ツリー</button>
                <button type="button" class="btn mini" data-dict-save-id="${escapeHtml(saveId)}" data-dict-save-kind="word" data-dict-save-term="${escapeHtml(lemma)}" data-dict-save-ja="${escapeHtml(w.ja || "")}" data-dict-save-level="${escapeHtml(w.level || "")}" data-dict-save-sent="${escapeHtml(text)}" style="color:${saved ? "#f5c542" : "#9aa3b2"};border-color:${saved ? "#8a6d20" : "#46536b"}">${saved ? "★" : "☆"}</button>
                <button type="button" class="btn mini" data-dict-known="${escapeHtml(lemma)}" data-dict-known-short="1" title="既知に登録">✓ 既知</button>
              </td>
            </tr>`;
        })
        .join("");
      cards.push(`
        <div class="card">
          <div class="card-title"><span>📚 抽出された単語 (${visibleWords.length})</span>${hiddenCount > 0 ? `<span style="font-size:11px;color:var(--dim)">既知単語 ${hiddenCount} 語を除外</span>` : ""}</div>
          ${visibleWords.length ? `<table class="dict-word-table">${wordRows}</table>` : `<div style="font-size:12px;color:var(--muted)">指定レベル以上の未知単語はありません（上のレベル切替で「すべて」も選べます）。</div>`}
        </div>`);
    }

    if ((data.chunks?.length || 0) >= 2 || (data.chunks || []).some((ch) => Boolean(ch.pattern))) {
      const chHtml = UI.renderChunksInnerHtml(data.chunks, renderSentenceClickableWords);
      cards.push(`
        <div class="card">
          <div class="card-title"><span>✂ チャンク区切り</span></div>
          <div class="chunk-box">${chHtml}</div>
        </div>`);
    }

    if (data.grammar?.length) {
      const gHtml = UI.renderGrammarItemsHtml(data.grammar, {
        itemClass: "grammar-item",
        descStyle: "color:#d3dbe7;margin-top:3px;line-height:1.5",
      });
      cards.push(`
        <div class="card">
          <div class="card-title"><span>📐 文法ポイント (${data.grammar.length})</span></div>
          ${gHtml}
        </div>`);
    }

    if (fallbackSuggestions.length > 0) {
      cards.push(`
        <div class="card">
          <div class="card-title"><span>💡 近い見出し語候補</span></div>
          <div class="chips-row" style="margin-top:0">
            ${fallbackSuggestions
              .map(
                (s) =>
                  `<button type="button" class="chip-btn" data-jump-word="${escapeHtml(s.word)}" data-from-sentence="1">${escapeHtml(s.word)}${s.ja ? ` (${escapeHtml(s.ja.slice(0, 18))})` : ""}</button>`
              )
              .join("")}
          </div>
        </div>`);
    }

    $content.innerHTML = cards.join("");
  }

  async function loadSentenceAnalysis(text, { minLevel = null, fallbackSuggestions = [] } = {}) {
    const cleanText = String(text || "").replace(/\s+/g, " ").trim();
    if (!cleanText) return;
    const lv = minLevel || defaultMinLevel || "B1";
    $content.innerHTML = `<div class="card empty-state">文章「${escapeHtml(cleanText.slice(0, 60))}${cleanText.length > 60 ? "..." : ""}」を解析中...</div>`;
    try {
      const r = await apiCall(
        "analyze_text",
        {
          text: cleanText,
          min_level: lv,
          show_basic_grammar: showBasicGrammar ? true : null,
        },
        { timeoutMs: 25000 }
      );
      if (!r.ok) {
        throw new Error(r.data?.detail || `HTTP ${r.status}`);
      }
      renderSentenceAnalysis(r.data?.text || cleanText, r.data, { minLevel: lv, fallbackSuggestions });
    } catch (e) {
      $content.innerHTML = `
        <div class="card">
          <div class="msg-warn">
            文章解析に接続できません (${escapeHtml(e.message || e)})。<br>` +
            `初回のみ配布フォルダの <code>install_autostart.bat</code> を実行してブラウザと接続するか、右上の「サーバー起動」からバックエンドを起動してください。
          </div>
        </div>`;
      refreshServerStatus();
    }
  }

  async function translateCurrentSentence() {
    if (!currentSentenceState || currentSentenceState.translateLoading) return;
    const st = currentSentenceState;
    const form = st.translateForm || "plain";
    const outEl = document.getElementById("sent_tr_out");
    const trBtn = document.getElementById("sent_translate_btn");

    if (st.translationByForm?.[form]) {
      if (outEl) outEl.innerHTML = renderSentenceTrOutHtml();
      return;
    }

    st.translateLoading = true;
    st.translateError = null;
    if (trBtn) trBtn.disabled = true;
    if (outEl) outEl.innerHTML = renderSentenceTrOutHtml();

    try {
      const r = await apiCall(
        "translate",
        { text: st.text, context: "", form, target_lang: "ja" },
        { timeoutMs: 60000 }
      );
      if (currentSentenceState !== st) return;
      st.translateLoading = false;
      if (trBtn) trBtn.disabled = false;
      if (!r.ok) {
        st.translateError = {
          message: r.data?.detail || `HTTP ${r.status}`,
          setupGuide: r.data?.setup_guide || null,
        };
      } else {
        st.translationByForm[form] = r.data;
        const saveBtn = document.getElementById("sent_save_sentence_btn");
        if (saveBtn && r.data?.translation) {
          saveBtn.dataset.dictSaveJa = String(r.data.translation);
        }
      }
      const curOut = document.getElementById("sent_tr_out");
      if (curOut) curOut.innerHTML = renderSentenceTrOutHtml();
    } catch (e) {
      if (currentSentenceState !== st) return;
      st.translateLoading = false;
      if (trBtn) trBtn.disabled = false;
      st.translateError = { message: String(e?.message || e), setupGuide: null };
      const curOut = document.getElementById("sent_tr_out");
      if (curOut) curOut.innerHTML = renderSentenceTrOutHtml();
    }
  }

  async function loadWord(rawWord, { pushUrl = true, minLevel = null, fromSentence = false, forceSentence = false } = {}) {
    const w = String(rawWord || "").replace(/\s+/g, " ").trim();
    if (!w) return;
    hideSuggest();
    stopActiveExampleRequest({ notifyBackend: true, clearUi: false });

    const treatAsSentence = forceSentence || isLikelySentence(w);
    if (treatAsSentence) {
      lastSentenceReturnText = null;
    } else if (!fromSentence) {
      lastSentenceReturnText = null;
    }

    $input.value = w;
    if (pushUrl) {
      const nextUrl = `${location.pathname}?word=${encodeURIComponent(w)}`;
      history.pushState({ word: w }, "", nextUrl);
    }

    if (treatAsSentence) {
      await loadSentenceAnalysis(w, { minLevel });
      return;
    }

    const cacheKey = w.toLowerCase();
    const cached = entryCache.get(cacheKey);
    if (cached) {
      if (!cached.found && w.split(/\s+/).filter(Boolean).length >= 2) {
        await loadSentenceAnalysis(w, { minLevel, fallbackSuggestions: cached.suggestions || [] });
        return;
      }
      renderEntry(cached);
      if (cached.found) {
        pushHistory(cached.word);
      }
      return;
    }

    $content.innerHTML = `<div class="card empty-state">「${escapeHtml(w)}」を検索中...</div>`;

    try {
      const r = await apiCall("dict_entry", { word: w }, { timeoutMs: 12000 });
      if (!r.ok) {
        throw new Error(r.data?.detail || `HTTP ${r.status}`);
      }
      const data = r.data;
      if (data && data.found) {
        if (entryCache.size >= ENTRY_CACHE_MAX) {
          entryCache.delete(entryCache.keys().next().value);
        }
        entryCache.set(cacheKey, data);
      }
      if (!data.found && w.split(/\s+/).filter(Boolean).length >= 2) {
        await loadSentenceAnalysis(w, { minLevel, fallbackSuggestions: data.suggestions || [] });
        return;
      }
      renderEntry(data);
      if (data.found) {
        pushHistory(data.word);
      }
    } catch (e) {
      $content.innerHTML = `
        <div class="card">
          <div class="msg-warn">
            辞書に接続できません (${escapeHtml(e.message || e)})。<br>` +
            `初回のみ配布フォルダの <code>install_autostart.bat</code> を実行してブラウザと接続するか、右上の「サーバー起動」からバックエンドを起動してください。
          </div>
        </div>`;
      refreshServerStatus();
    }
  }

  // ---- イベント設定 ----
  document.getElementById("open_saved_btn").addEventListener("click", () => {
    chrome.tabs.create({ url: chrome.runtime.getURL("saved.html") });
  });
  document.getElementById("open_options_btn").addEventListener("click", () => {
    chrome.runtime.openOptionsPage();
  });

  $startServerBtn.addEventListener("click", async () => {
    $startServerBtn.disabled = true;
    $serverDot.className = "dot warn";
    $serverText.textContent = "サーバー起動中...";
    try {
      await chrome.runtime.sendMessage({ type: "POPUP_START_SERVER" });
      await refreshServerStatus();
      if ($input.value.trim()) loadWord($input.value.trim(), { pushUrl: false });
    } finally {
      $startServerBtn.disabled = false;
    }
  });

  $form.addEventListener("submit", (e) => {
    e.preventDefault();
    if (activeSuggestIdx >= 0 && suggestItems[activeSuggestIdx]) {
      loadWord(suggestItems[activeSuggestIdx].word);
    } else if ($input.value.trim()) {
      loadWord($input.value.trim());
    }
  });

  function scheduleSuggest(val) {
    clearTimeout(suggestTimer);
    const q = String(val || "").trim();
    if (q.length < 2 || isLikelySentence(q)) {
      hideSuggest();
      return;
    }
    suggestTimer = setTimeout(() => fetchSuggest(q), 180);
  }

  $input.addEventListener("input", () => {
    scheduleSuggest($input.value);
  });

  $input.addEventListener("keydown", (e) => {
    if ($suggest.style.display === "none" || !suggestItems.length) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      activeSuggestIdx = (activeSuggestIdx + 1) % suggestItems.length;
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      activeSuggestIdx = activeSuggestIdx <= 0 ? suggestItems.length - 1 : activeSuggestIdx - 1;
    } else if (e.key === "Escape") {
      hideSuggest();
      return;
    } else {
      return;
    }
    $suggest.querySelectorAll(".suggest-item").forEach((el, idx) => {
      el.classList.toggle("active", idx === activeSuggestIdx);
    });
  });

  // ページ内のどこにいてもクリックせずそのまま入力・Ctrl+V 貼り付けで検索できるようにする
  document.addEventListener("keydown", (e) => {
    if (e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
    const active = document.activeElement;
    if (active === $input) return;
    if (active && (/^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName) || active.isContentEditable)) return;

    if (e.key === "/") {
      e.preventDefault();
      $input.focus();
      $input.select();
      return;
    }
    if (e.key === "Backspace") {
      e.preventDefault();
      $input.focus();
      $input.value = $input.value.slice(0, -1);
      scheduleSuggest($input.value);
      return;
    }
    if (e.key.length === 1 && /^[a-zA-Z0-9'\-]$/.test(e.key)) {
      e.preventDefault();
      $input.focus();
      $input.value = e.key;
      $input.setSelectionRange(1, 1);
      scheduleSuggest($input.value);
    }
  });

  document.addEventListener("paste", (e) => {
    const active = document.activeElement;
    if (active === $input) return;
    if (active && (/^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName) || active.isContentEditable)) return;
    const raw = e.clipboardData?.getData("text") || "";
    const cleaned = raw.replace(/\s+/g, " ").trim().slice(0, 400);
    if (cleaned) {
      e.preventDefault();
      $input.focus();
      $input.value = cleaned;
      loadWord(cleaned);
    }
  });

  $suggest.addEventListener("mousedown", (e) => {
    const item = e.target.closest("[data-sug-word]");
    if (item) {
      e.preventDefault();
      loadWord(item.dataset.sugWord);
    }
  });

  document.addEventListener("click", (e) => {
    if (!e.target.closest("#search_form")) {
      hideSuggest();
    }
  });

  $sampleRow.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-sample]");
    if (btn) loadWord(btn.dataset.sample);
  });

  $historyRow.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-hist-word]");
    if (btn) loadWord(btn.dataset.histWord);
  });

  $content.addEventListener("click", (e) => {
    if (e.target.closest("#back_to_sentence_btn") && lastSentenceReturnText) {
      loadWord(lastSentenceReturnText, { forceSentence: true });
      return;
    }

    if (e.target.closest("#sent_translate_btn")) {
      translateCurrentSentence();
      return;
    }

    if (e.target.closest("#sent_form_btn") && currentSentenceState) {
      const st = currentSentenceState;
      st.translateForm = st.translateForm === "plain" ? "polite" : "plain";
      st.translateError = null;
      const formBtn = document.getElementById("sent_form_btn");
      if (formBtn) formBtn.textContent = st.translateForm === "plain" ? "常体" : "敬体";
      const outEl = document.getElementById("sent_tr_out");
      if (outEl) outEl.innerHTML = renderSentenceTrOutHtml();
      const saveBtn = document.getElementById("sent_save_sentence_btn");
      const cached = st.translationByForm?.[st.translateForm];
      if (saveBtn && cached?.translation) {
        saveBtn.dataset.dictSaveJa = String(cached.translation);
      }
      return;
    }

    const speakBtn = e.target.closest("[data-speak]");
    if (speakBtn) {
      e.stopPropagation();
      const rate = Number(speakBtn.dataset.speakRate) || 0.95;
      speakEn(speakBtn.dataset.speak, rate);
      return;
    }

    const saveBtn = e.target.closest("[data-dict-save-id]");
    if (saveBtn) {
      e.stopPropagation();
      toggleSaveItem(
        saveBtn.dataset.dictSaveKind,
        saveBtn.dataset.dictSaveTerm,
        saveBtn.dataset.dictSaveJa,
        saveBtn.dataset.dictSaveLevel || "",
        saveBtn.dataset.dictSaveSent || ""
      );
      return;
    }

    const knownBtn = e.target.closest("[data-dict-known]");
    if (knownBtn) {
      e.stopPropagation();
      toggleKnownWord(knownBtn.dataset.dictKnown);
      return;
    }

    const jumpBtn = e.target.closest("[data-jump-word]");
    if (jumpBtn) {
      const fromSent = Boolean(jumpBtn.dataset.fromSentence);
      if (fromSent && currentSentenceState?.text) {
        lastSentenceReturnText = currentSentenceState.text;
      }
      loadWord(jumpBtn.dataset.jumpWord, { fromSentence: fromSent || Boolean(lastSentenceReturnText) });
      return;
    }

    const setBranchCollapsed = (btn, collapsed) => {
      const container = btn.closest(".tree-branch, .tree-root-wrap");
      if (!container) return;
      container.classList.toggle("is-collapsed", collapsed);
      btn.textContent = collapsed ? "▸" : "▾";
      btn.setAttribute("aria-expanded", String(!collapsed));
    };

    const treeToggleBtn = e.target.closest("[data-tree-toggle]");
    if (treeToggleBtn) {
      e.stopPropagation();
      const container = treeToggleBtn.closest(".tree-branch, .tree-root-wrap");
      const nextCollapsed = !(container && container.classList.contains("is-collapsed"));
      setBranchCollapsed(treeToggleBtn, nextCollapsed);
      return;
    }

    const foldChildrenBtn = e.target.closest("[data-tree-fold-children]");
    if (foldChildrenBtn) {
      const card = foldChildrenBtn.closest(".card");
      const btns = Array.from(card?.querySelectorAll("[data-tree-toggle]") || []);
      const childBtns = btns.filter((b) => Number(b.dataset.treeDepth || 0) >= 1);
      if (childBtns.length > 0) {
        btns.filter((b) => Number(b.dataset.treeDepth || 0) === 0).forEach((b) => setBranchCollapsed(b, false));
        childBtns.forEach((b) => setBranchCollapsed(b, true));
      } else {
        btns.forEach((b) => setBranchCollapsed(b, true));
      }
      return;
    }

    const expandAllBtn = e.target.closest("[data-tree-expand-all]");
    if (expandAllBtn) {
      const card = expandAllBtn.closest(".card");
      card?.querySelectorAll("[data-tree-toggle]").forEach((b) => setBranchCollapsed(b, false));
      return;
    }

    const treeNode = e.target.closest("[data-tree-word]");
    if (treeNode) {
      loadWord(treeNode.dataset.treeWord, { fromSentence: Boolean(lastSentenceReturnText) });
      return;
    }

    const tabBtn = e.target.closest("[data-ph-tab]");
    if (tabBtn && currentEntry?.phrases) {
      currentPhraseTab = tabBtn.dataset.phTab;
      document.querySelectorAll("[data-ph-tab]").forEach((b) => {
        b.classList.toggle("active", b === tabBtn);
      });
      const body = document.getElementById("phrase_list_body");
      if (body) body.innerHTML = renderPhrasesBody(currentEntry.phrases, currentPhraseTab);
      return;
    }

    if (e.target.closest("[data-open-options]")) {
      chrome.runtime.openOptionsPage();
      return;
    }

    const copyBtn = e.target.closest("[data-copy-cmd]");
    if (copyBtn) {
      const cmd = copyBtn.dataset.copyCmd || "";
      copyToClipboard(cmd).then((ok) => {
        if (ok) {
          const prev = copyBtn.textContent;
          copyBtn.textContent = "✓ コピー済";
          setTimeout(() => { copyBtn.textContent = prev; }, 1400);
        }
      });
      return;
    }

    if (e.target.closest("#gen_examples_btn")) {
      requestExamples();
    }
  });

  $content.addEventListener("change", (e) => {
    const lvSel = e.target.closest("#sent_level_select");
    if (lvSel && currentSentenceState?.text) {
      loadSentenceAnalysis(currentSentenceState.text, { minLevel: lvSel.value });
    }
  });

  window.addEventListener("popstate", (e) => {
    const params = new URLSearchParams(location.search);
    const w = e.state?.word || params.get("word") || "";
    if (w) loadWord(w, { pushUrl: false });
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === "sync") {
      if (changes.minLevel) defaultMinLevel = changes.minLevel.newValue || "B1";
      if (changes.showBasicGrammar) showBasicGrammar = changes.showBasicGrammar.newValue ?? null;
      return;
    }
    if (area !== "local") return;
    if (changes.savedItems) {
      savedIdSet = new Set((changes.savedItems.newValue || []).map((x) => x.id));
      updateSaveButtonsInDom();
    }
    if (changes.knownWords) {
      knownWordSet = new Set((changes.knownWords.newValue || []).map((w) => String(w).toLowerCase()));
      updateKnownButtonsInDom();
    }
  });

  chrome.runtime.onMessage.addListener((msg) => {
    if (msg?.type === "MRA_DICT_LOAD_WORD" && msg.word) {
      loadWord(msg.word);
    }
  });

  (async () => {
    await syncStorageState();
    await refreshServerStatus();
    const params = new URLSearchParams(location.search);
    const initialWord = (params.get("word") || "").trim();
    if (initialWord) {
      loadWord(initialWord, { pushUrl: false });
    }
  })();
})();
