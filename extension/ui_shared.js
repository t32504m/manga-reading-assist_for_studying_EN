// ui_shared.js - saved.js / dict.js で共有する純粋 UI・音声読み上げユーティリティ
// Manifest V3 CSP 準拠 (インラインスクリプト・on* 属性なし)

(() => {
  "use strict";

  const CEFR_LEVEL_OPTIONS = [
    ["A1", "A1以上"],
    ["A2", "A2以上"],
    ["B1", "B1以上"],
    ["B2", "B2以上"],
    ["C1", "C1以上"],
    ["all", "すべて"],
  ];

  function escapeHtml(str) {
    return String(str ?? "").replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
  }

  function escapeRegExp(str) {
    return String(str ?? "").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function pickEnVoice(voices) {
    if (!Array.isArray(voices) || voices.length === 0) return null;
    const preferred = [
      (v) => /en[-_]US/i.test(v.lang || "") && /(Natural|Online|Google US English|Microsoft|Jenny|Aria|Guy|Zira|David)/i.test(v.name || ""),
      (v) => /en[-_]US/i.test(v.lang || ""),
      (v) => /^en([-_]|$)/i.test(v.lang || ""),
    ];
    for (const pred of preferred) {
      const hit = voices.find(pred);
      if (hit) return hit;
    }
    return null;
  }

  function speakEn(text, opts = {}) {
    const clean = String(text ?? "").trim();
    if (!clean) return false;
    const options = typeof opts === "number" ? { rate: opts } : (opts || {});
    if (!("speechSynthesis" in window) || typeof SpeechSynthesisUtterance === "undefined") {
      if (typeof options.onUnsupported === "function") options.onUnsupported();
      return false;
    }
    const synth = window.speechSynthesis;
    synth.cancel();
    const utter = new SpeechSynthesisUtterance(clean);
    utter.lang = "en-US";
    utter.rate = Number(options.rate) || 0.95;
    const voice = pickEnVoice(synth.getVoices());
    if (voice) utter.voice = voice;
    synth.speak(utter);
    return true;
  }

  function formatSavedAt(ts) {
    if (!ts || !Number.isFinite(Number(ts))) return "";
    const d = new Date(Number(ts));
    if (Number.isNaN(d.getTime())) return "";
    return d.toLocaleString("ja-JP", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function renderLevelOptionsHtml(selectedLevel = "B1") {
    return CEFR_LEVEL_OPTIONS
      .map(([v, label]) => `<option value="${v}"${selectedLevel === v ? " selected" : ""}>${label}</option>`)
      .join("");
  }

  function renderClickableWordsHtml(text, buildAttrsFn) {
    const src = String(text ?? "");
    const re = /[A-Za-z][A-Za-z'’\-]*/g;
    let out = "";
    let lastIndex = 0;
    let match;
    while ((match = re.exec(src)) !== null) {
      if (match.index > lastIndex) {
        out += escapeHtml(src.slice(lastIndex, match.index));
      }
      const w = match[0];
      const attrs = typeof buildAttrsFn === "function" ? String(buildAttrsFn(w) || "").trim() : "";
      out += `<span class="clickable-word"${attrs ? ` ${attrs}` : ""}>${escapeHtml(w)}</span>`;
      lastIndex = re.lastIndex;
    }
    if (lastIndex < src.length) {
      out += escapeHtml(src.slice(lastIndex));
    }
    return out;
  }

  function renderChunksInnerHtml(chunks, renderTextFn) {
    if (!Array.isArray(chunks) || chunks.length === 0) return "";
    const render = typeof renderTextFn === "function" ? renderTextFn : (s) => escapeHtml(s);
    return chunks
      .map(
        (ch) =>
          `<span style="display:inline-block;margin:1px 0">${render(ch.text)}` +
          (ch.role ? `<span style="font-size:10px;color:#7f8ea3;margin-left:3px">[${escapeHtml(ch.role)}]</span>` : "") +
          `</span>`
      )
      .join(` <span style="color:var(--accent);font-weight:700">/</span> `);
  }

  function renderGrammarItemsHtml(grammar, {
    itemClass = "grammar-item",
    descStyle = "color:#d3dbe7;margin-top:3px;line-height:1.5",
  } = {}) {
    if (!Array.isArray(grammar) || grammar.length === 0) return "";
    return grammar
      .map(
        (g) => `
        <div class="${escapeHtml(itemClass)}">
          <div><strong style="color:#9cc0ff">${escapeHtml(g.name)}</strong> <span style="color:var(--muted);font-family:monospace">「${escapeHtml(g.span)}」</span></div>
          <div style="${escapeHtml(descStyle)}">${escapeHtml(g.explanation)}</div>
        </div>`
      )
      .join("");
  }

  function buildAskPromptText({
    text = "",
    translation = "",
    context = "",
    question = "",
    intro = "以下の英語表現について教えてください。",
  } = {}) {
    const blocks = [];
    if (intro) blocks.push(intro);
    if (text) blocks.push(`【対象の英文】\n${text}`);
    if (context && context !== text) blocks.push(`【前後の文脈】\n${context}`);
    if (translation) blocks.push(`【参考訳】\n${translation}`);
    if (question) blocks.push(`【質問】\n${question}`);
    return blocks.join("\n\n");
  }

  window.MraUiShared = {
    CEFR_LEVEL_OPTIONS,
    escapeHtml,
    escapeRegExp,
    pickEnVoice,
    speakEn,
    formatSavedAt,
    renderLevelOptionsHtml,
    renderClickableWordsHtml,
    renderChunksInnerHtml,
    renderGrammarItemsHtml,
    buildAskPromptText,
  };
})();
