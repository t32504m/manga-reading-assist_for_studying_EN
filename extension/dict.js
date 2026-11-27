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

  let backendUrl = "http://127.0.0.1:8000";
  let currentEntry = null;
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

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function escapeRegExp(s) {
    return String(s ?? "").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function pickEnVoice(voices) {
    if (!voices || !voices.length) return null;
    const preferred = [
      (v) => /en-US/i.test(v.lang) && /(Natural|Online|Google US English|Microsoft|Jenny|Aria|Guy|Zira|David)/i.test(v.name),
      (v) => /en-US/i.test(v.lang),
      (v) => /^en(-|_|$)/i.test(v.lang),
    ];
    for (const pred of preferred) {
      const hit = voices.find(pred);
      if (hit) return hit;
    }
    return null;
  }

  function speakEn(text, rate = 0.95) {
    const clean = String(text || "").trim();
    if (!clean || !window.speechSynthesis) return;
    const synth = window.speechSynthesis;
    synth.cancel();
    const utter = new SpeechSynthesisUtterance(clean);
    utter.lang = "en-US";
    utter.rate = rate;
    const voice = pickEnVoice(synth.getVoices());
    if (voice) utter.voice = voice;
    synth.speak(utter);
  }

  async function syncStorageState() {
    const data = await chrome.storage.local.get({
      savedItems: [],
      knownWords: [],
      dictHistory: [],
    });
    savedIdSet = new Set((data.savedItems || []).map((x) => x.id));
    knownWordSet = new Set((data.knownWords || []).map((w) => String(w).toLowerCase()));
    lookupHistory = Array.isArray(data.dictHistory) ? data.dictHistory : [];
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
    try {
      const cfg = await chrome.storage.sync.get({ backendUrl: "http://127.0.0.1:8000" });
      backendUrl = String(cfg.backendUrl || "http://127.0.0.1:8000").replace(/\/+$/, "");
      const res = await fetch(`${backendUrl}/health`, { signal: AbortSignal.timeout(2500) });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (data.ocr_ready) {
        $serverDot.className = "dot ok";
        $serverText.textContent = "サーバー稼働中";
      } else {
        $serverDot.className = "dot warn";
        $serverText.textContent = "辞書利用可 (OCR準備中)";
      }
      $startServerBtn.style.display = "none";
      return true;
    } catch (_) {
      $serverDot.className = "dot err";
      $serverText.textContent = "サーバー未起動";
      $startServerBtn.style.display = "inline-block";
      return false;
    }
  }

  async function toggleSaveItem(kind, term, ja, level) {
    const cleanTerm = String(term || "").trim().toLowerCase();
    if (!cleanTerm) return;
    const id = `${kind}:${cleanTerm}`;
    const { savedItems = [] } = await chrome.storage.local.get("savedItems");
    const idx = savedItems.findIndex((x) => x.id === id);
    if (idx >= 0) {
      savedItems.splice(idx, 1);
      savedIdSet.delete(id);
    } else {
      savedItems.unshift({
        id,
        kind,
        term: cleanTerm,
        ja: String(ja || ""),
        level: level && level !== "unknown" ? String(level) : "",
        sentence: "",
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
      btn.textContent = saved ? (isMain ? "★ 保存済み" : "★") : (isMain ? "☆ 保存" : "☆");
      btn.style.color = saved ? "#f5c542" : "#9aa3b2";
      btn.style.borderColor = saved ? "#8a6d20" : "#46536b";
    });
  }

  function updateKnownButtonsInDom() {
    document.querySelectorAll("[data-dict-known]").forEach((btn) => {
      const w = String(btn.dataset.dictKnown || "").toLowerCase();
      const known = knownWordSet.has(w);
      btn.textContent = known ? "✓ 既知登録済み" : "✓ 既知にする";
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

  async function fetchSuggest(query) {
    const q = String(query || "").trim();
    if (q.length < 2) {
      hideSuggest();
      return;
    }
    try {
      const res = await fetch(`${backendUrl}/dict/suggest?q=${encodeURIComponent(q)}&limit=10`);
      if (!res.ok) return;
      const data = await res.json();
      if ($input.value.trim().toLowerCase() === q.toLowerCase()) {
        renderSuggest(data.items || []);
      }
    } catch (_) {
      // サーバー未起動時は静かに無視
    }
  }

  function renderTreeNodeHtml(node, isRoot = false) {
    if (!node) return "";
    const posTag = node.pos ? `<span class="pos-badge" style="margin:0">${escapeHtml(POS_JA[node.pos] || node.pos)}</span>` : "";
    const cefrTag = node.cefr ? `<span class="cefr-badge cefr-${escapeHtml(node.cefr)}" style="padding:0 6px;font-size:10px">${escapeHtml(node.cefr)}</span>` : "";
    const ipaTag = node.ipa ? `<span class="tree-ipa">${escapeHtml(node.ipa)}</span>` : "";
    const gloss = node.ja || node.en || "";
    const rareTag = node.is_rare ? `<span class="rare-tag">稀</span>` : "";
    const cls = `tree-node${node.is_target ? " is-target" : ""}`;

    const boxHtml = `
      <div class="${cls}" data-tree-word="${escapeHtml(node.word)}" title="クリックで「${escapeHtml(node.word)}」の辞書ページへ移動">
        <span class="tree-rel">${escapeHtml(node.relation || (isRoot ? "中心語" : "関連語"))}</span>
        <span class="tree-word">${escapeHtml(node.word)}</span>
        <button type="button" class="btn mini" data-speak="${escapeHtml(node.word)}" title="${escapeHtml(node.word)} を読み上げ">🔊</button>
        ${posTag}${cefrTag}${ipaTag}
        ${gloss ? `<span class="tree-gloss">${escapeHtml(gloss)}</span>` : ""}
        ${rareTag}
      </div>`;

    const children = Array.isArray(node.children) ? node.children : [];
    const childHtml = children.length
      ? `<ul class="tree-children">${children.map((ch) => `<li class="tree-branch">${renderTreeNodeHtml(ch, false)}</li>`).join("")}</ul>`
      : "";
    return boxHtml + childHtml;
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
            <span class="phrase-text ${escapeHtml(item.kind)}">${escapeHtml(item.phrase)}</span>
            <button type="button" class="btn mini" data-speak="${escapeHtml(item.phrase)}" title="読み上げ">🔊</button>
            ${item.ja ? `<span class="phrase-meaning">${escapeHtml(item.ja)}</span>` : ""}
            ${item.en ? `<span class="phrase-en">${escapeHtml(item.en)}</span>` : ""}
          </div>
          <button type="button" class="btn mini" data-dict-save-id="${escapeHtml(saveId)}" data-dict-save-kind="${escapeHtml(item.kind)}" data-dict-save-term="${escapeHtml(item.phrase)}" data-dict-save-ja="${escapeHtml(item.ja || item.en || "")}" style="color:${saved ? "#f5c542" : "#9aa3b2"};border-color:${saved ? "#8a6d20" : "#46536b"}">${saved ? "★" : "☆"}</button>
        </div>`;
      })
      .join("");
  }

  function renderEntry(data) {
    currentEntry = data;
    stopActiveExampleRequest({ notifyBackend: true, clearUi: false });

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
              <span style="font-size:11px;color:var(--dim)">ノードをクリックで辞書表示</span>
            </div>
            <div class="tree-root-wrap">${renderTreeNodeHtml(data.suggested_tree.tree, true)}</div>
          </div>`
        : "";

      $content.innerHTML = `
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
      <div class="card">
        <div class="entry-header">
          <div>
            <div class="entry-word-line">
              <span class="headword">${escapeHtml(data.word)}</span>
              ${cefr ? `<span class="cefr-badge cefr-${escapeHtml(cefr)}">${escapeHtml(cefr)}</span>` : ""}
            </div>
            <div class="pron-row">
              ${ipaPills.join("") || `<span style="font-size:11px;color:var(--dim)">発音記号: 収録なし</span>`}
              <button type="button" class="btn mini" data-speak="${escapeHtml(data.word)}" data-speak-rate="0.95">🔊 通常</button>
              <button type="button" class="btn mini" data-speak="${escapeHtml(data.word)}" data-speak-rate="0.72">🐢 ゆっくり</button>
            </div>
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
          <span style="font-size:11px;color:var(--dim)">ノードをクリックするとその単語へ移動します</span>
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

  function renderLlmGuideHtml(errorMsg, guide) {
    const g = guide || {};
    const title = g.title || "LLM 機能を使うには初期設定が必要です";
    const summary = g.summary || "";
    const ollamaSteps = Array.isArray(g.ollama_steps) ? g.ollama_steps : [];
    const apiSteps = Array.isArray(g.api_steps) ? g.api_steps : [];
    const cmds = Array.isArray(g.commands) ? g.commands : [];
    const errLine = errorMsg && errorMsg !== summary
      ? `<div style="font-size:11px;color:#f5a69e;margin-bottom:6px">詳細: ${escapeHtml(errorMsg)}</div>`
      : "";
    const cmdHtml = cmds.length
      ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin:6px 0">${cmds.map((c) =>
          `<button type="button" class="btn mini" data-copy-cmd="${escapeHtml(c)}" title="コマンドをコピー">📋 ${escapeHtml(c)}</button>`
        ).join("")}</div>`
      : "";
    const olHtml = ollamaSteps.length
      ? `<div style="margin-top:6px"><strong style="color:#d4deee">方法A: Ollama (無料・ローカル)</strong><ul style="margin:3px 0 0;padding-left:18px;color:var(--muted)">${ollamaSteps.map((s) => `<li>${escapeHtml(s)}</li>`).join("")}</ul>${cmdHtml}</div>`
      : "";
    const apHtml = apiSteps.length
      ? `<div style="margin-top:6px"><strong style="color:#d4deee">方法B: 外部 API (OpenAI / Gemini / Claude 等)</strong><ul style="margin:3px 0 0;padding-left:18px;color:var(--muted)">${apiSteps.map((s) => `<li>${escapeHtml(s)}</li>`).join("")}</ul></div>`
      : "";

    return `
      <div style="padding:10px 12px;border-radius:8px;background:rgba(232,118,45,0.1);border:1px solid rgba(232,118,45,0.4);color:#e8eaed;font-size:12px;line-height:1.55">
        <div style="font-weight:700;color:#ffcaa0;margin-bottom:4px">⚠ ${escapeHtml(title)}</div>
        ${errLine}
        ${summary ? `<div style="color:#d3dbe7;margin-bottom:4px">${escapeHtml(summary)}</div>` : ""}
        ${olHtml}
        ${apHtml}
        <div style="margin-top:9px;display:flex;gap:8px;flex-wrap:wrap">
          <button type="button" class="btn accent mini" data-open-options="1">⚙ LLM・API設定を開く</button>
        </div>
      </div>`;
  }

  async function refreshLlmStatus() {
    const badge = document.getElementById("llm_status_badge");
    const out = document.getElementById("examples_output");
    try {
      const res = await fetch(`${backendUrl}/llm/status`, { signal: AbortSignal.timeout(2500) });
      if (!res.ok) return;
      const data = await res.json();
      if (badge) {
        badge.textContent = data.display_label || (data.ready ? "利用可" : "未設定");
        badge.style.color = data.ready ? "#8fd4a4" : "#f7dc6f";
        badge.style.borderColor = data.ready ? "#2f6c49" : "#8f502b";
      }
      if (!data.ready && data.setup_guide && out && !activeExRequestId) {
        out.innerHTML = renderLlmGuideHtml("", data.setup_guide);
      }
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
      fetch(`${backendUrl}/ask/cancel`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ request_id: reqId }),
      }).catch(() => {});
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
      const res = await fetch(`${backendUrl}/dict/examples`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          word: currentEntry.word,
          pos: posList[0] || "",
          family_words: familyWords,
          style,
          request_id: reqId,
        }),
      });
      const data = await res.json();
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
      if (!res.ok) {
        out.innerHTML = renderLlmGuideHtml(data.detail || `HTTP ${res.status}`, data.setup_guide);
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

  async function loadWord(rawWord, { pushUrl = true } = {}) {
    const w = String(rawWord || "").trim();
    if (!w) return;
    hideSuggest();
    $input.value = w;
    if (pushUrl) {
      const nextUrl = `${location.pathname}?word=${encodeURIComponent(w)}`;
      history.pushState({ word: w }, "", nextUrl);
    }
    $content.innerHTML = `<div class="card empty-state">「${escapeHtml(w)}」を検索中...</div>`;

    try {
      const res = await fetch(`${backendUrl}/dict/entry?word=${encodeURIComponent(w)}`);
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${res.status}`);
      }
      const data = await res.json();
      renderEntry(data);
      if (data.found) {
        pushHistory(data.word);
      }
    } catch (e) {
      $content.innerHTML = `
        <div class="card">
          <div class="msg-warn">
            サーバーに接続できません (${escapeHtml(e.message || e)})。右上の「サーバー起動」を押すか、` +
            `<code>start_server.bat</code> を起動してから再検索してください。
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

  $input.addEventListener("input", () => {
    clearTimeout(suggestTimer);
    const val = $input.value.trim();
    if (val.length < 2) {
      hideSuggest();
      return;
    }
    suggestTimer = setTimeout(() => fetchSuggest(val), 180);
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
        saveBtn.dataset.dictSaveLevel || ""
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
      loadWord(jumpBtn.dataset.jumpWord);
      return;
    }

    const treeNode = e.target.closest("[data-tree-word]");
    if (treeNode) {
      loadWord(treeNode.dataset.treeWord);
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

  window.addEventListener("popstate", (e) => {
    const params = new URLSearchParams(location.search);
    const w = e.state?.word || params.get("word") || "";
    if (w) loadWord(w, { pushUrl: false });
  });

  chrome.storage.onChanged.addListener((changes, area) => {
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
