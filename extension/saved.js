// saved.js - 保存した表現・既知にした単語の管理ページ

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
  let activeTab = "saved";
  let toastTimer = null;

  const $tabSaved = document.getElementById("tab-saved");
  const $tabKnown = document.getElementById("tab-known");
  const $panelSaved = document.getElementById("panel-saved");
  const $panelKnown = document.getElementById("panel-known");
  const $savedCount = document.getElementById("saved-count");
  const $knownCount = document.getElementById("known-count");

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

  function escapeHtml(str) {
    return String(str ?? "").replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
  }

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
    if (!("speechSynthesis" in window) || typeof SpeechSynthesisUtterance === "undefined") {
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

  function normalizeSavedItems(raw) {
    if (!Array.isArray(raw)) return [];
    return raw.filter((item) => item && typeof item === "object");
  }

  function normalizeKnownWords(raw) {
    if (!Array.isArray(raw)) return [];
    return raw.filter((w) => typeof w === "string" && w.trim().length > 0);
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

  function renderSavedList() {
    const filtered = getFilteredSavedItems();
    $copyTsvBtn.disabled = filtered.length === 0;
    $clearSavedBtn.disabled = savedItems.length === 0;

    if (savedItems.length === 0) {
      $savedSummary.textContent = "";
      $savedList.innerHTML = `<div class="empty-state">まだ保存された表現はありません。吹き出しポップアップの ★ ボタンから単語やセリフを保存できます。</div>`;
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

    $savedList.innerHTML = filtered.map(({ item, idx }) => {
      const kind = String(item.kind || "word");
      const meta = KIND_META[kind] || { label: kind, badgeClass: "kind-word", termClass: "" };
      const term = String(item.term || "");
      const ja = String(item.ja || "");
      const level = String(item.level || "").trim();
      const sentence = String(item.sentence || "").trim();
      const dateStr = formatSavedAt(item.savedAt);
      const id = String(item.id || "");

      return `
        <article class="card">
          <div class="card-top">
            <div class="card-heading">
              <span class="kind-badge ${escapeHtml(meta.badgeClass)}">${escapeHtml(meta.label)}</span>
              <span class="term-text ${escapeHtml(meta.termClass)}">${escapeHtml(term)}</span>
              ${term ? `<button type="button" class="speak-btn" data-speak="${escapeHtml(term)}" title="${escapeHtml(term)} を英語で読み上げ" aria-label="${escapeHtml(term)} を英語で読み上げ">🔊</button>` : ""}
              ${term ? `<button type="button" class="speak-btn" data-open-dict="${escapeHtml(term)}" title="${escapeHtml(term)} を辞書・派生語ツリーで開く" aria-label="${escapeHtml(term)} を辞書・派生語ツリーで開く">🌳</button>` : ""}
              ${level ? `<span class="level-badge">${escapeHtml(level)}</span>` : ""}
            </div>
            <div class="card-actions">
              ${dateStr ? `<span class="saved-at">${escapeHtml(dateStr)}</span>` : ""}
              <button type="button" class="delete-btn" data-delete-id="${escapeHtml(id)}" data-delete-idx="${idx}" title="この表現を削除" aria-label="この表現を削除">×</button>
            </div>
          </div>
          ${ja ? `<div class="ja-text">${escapeHtml(ja)}</div>` : ""}
          ${sentence ? `<div class="sentence-box">${escapeHtml(sentence)}</div>` : ""}
        </article>`;
    }).join("");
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

    $knownList.innerHTML = filtered.map((word) => `
      <span class="chip">
        <span>${escapeHtml(word)}</span>
        <button type="button" class="chip-remove" data-remove-known="${escapeHtml(word)}" title="${escapeHtml(word)} を既知リストから解除" aria-label="${escapeHtml(word)} を既知リストから解除">×</button>
      </span>
    `).join("");
  }

  function renderAll() {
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
      .map(({ item }) => [
        sanitizeTsvCell(item.term),
        sanitizeTsvCell(item.ja),
        sanitizeTsvCell(item.sentence),
      ].join("\t"))
      .join("\n");

    try {
      await navigator.clipboard.writeText(tsv);
      showToast(`${filtered.length} 件を TSV 形式でコピーしました`, "ok");
    } catch {
      const ta = document.createElement("textarea");
      ta.value = tsv;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const copied = document.execCommand("copy");
      ta.remove();
      if (copied) {
        showToast(`${filtered.length} 件を TSV 形式でコピーしました`, "ok");
      } else {
        showToast("クリップボードへのコピーに失敗しました", "error");
      }
    }
  }

  async function deleteSavedItem(id, idx) {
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

  async function loadStorage() {
    const data = await chrome.storage.local.get(["savedItems", "knownWords"]);
    savedItems = normalizeSavedItems(data.savedItems);
    knownWords = normalizeKnownWords(data.knownWords);
    renderAll();
  }

  // ---- イベント設定 ----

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

  $savedList.addEventListener("click", (e) => {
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
      deleteSavedItem(id, idx);
    }
  });

  $knownSearch.addEventListener("input", renderKnownList);
  $clearKnownBtn.addEventListener("click", clearAllKnown);

  $knownList.addEventListener("click", (e) => {
    const removeBtn = e.target.closest("[data-remove-known]");
    if (removeBtn) {
      removeKnownWord(removeBtn.getAttribute("data-remove-known"));
    }
  });

  chrome.storage.onChanged.addListener((changes, area) => {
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
      renderAll();
    }
  });

  loadStorage();
})();
