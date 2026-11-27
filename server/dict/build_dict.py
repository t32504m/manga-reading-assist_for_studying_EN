"""
タスク B: 統合オフライン英和辞書 SQLite ビルダー (server/data/dict.sqlite)

設計書 (`語彙フィルタ設計.md` §7) の正規化スキーマに基づき、
複数の無料オープンソース辞書・語彙レベル表を 1 本の SQLite DB へ統合する。

収録ソース:
  - Wiktionary (kaikki.org English JSONL.gz): 直接 EN->JA + フレーズ/句動詞/イディオム
  - JMdict (jmdict-simplified JSON.zip): 大規模 JA->EN 逆引き (common 優遇・ノイズ除去)
  - NGSL 1.01 (en-ja CSV): 基本 2,800 語の簡潔訳 + 頻度ランク
  - EJDict (server/data/ejdict.tsv): 記号ノイズを除去したフォールバック
  - 精選句動詞・慣用表現 (phrasal_verbs.tsv + idioms_curated.tsv)
  - CEFR-J Wordlist v1.5 (A1-B2) + Octanove C1-C2 Profile: レベル判定主軸

実行:
  server/venv/Scripts/python.exe server/dict/build_dict.py
"""

from __future__ import annotations

import argparse
import csv
import datetime
import gzip
import json
import re
import sqlite3
import time
import zipfile
from pathlib import Path
from typing import Iterator

SERVER_DIR = Path(__file__).resolve().parent.parent
SOURCES_DIR = SERVER_DIR / "dict_sources"
DATA_DIR = SERVER_DIR / "data"
DB_PATH = DATA_DIR / "dict.sqlite"

# デフォルトのソース優先度 (小さいほど優先。eval_dict.py で実測比較して調整可能)
PRIORITY = {
    "phrasal_curated": 5,
    "wiktionary": 10,
    "jmdict": 20,
    "ngsl": 25,
    "ejdict": 40,
}

# ============================================================
# POS 正規化ヘルパー (spaCy Universal POS 準拠)
# ============================================================

_KAIKKI_POS_MAP = {
    "noun": "NOUN",
    "verb": "VERB",
    "adj": "ADJ",
    "adv": "ADV",
    "prep": "ADP",
    "postp": "ADP",
    "conj": "CCONJ",
    "intj": "INTJ",
    "pron": "PRON",
    "det": "DET",
    "num": "NUM",
    "name": "PROPN",
    "phrase": "PHRASE",
    "prep_phrase": "PHRASE",
    "proverb": "PHRASE",
    "idiom": "PHRASE",
}

_CEFR_POS_MAP = {
    "noun": "NOUN",
    "verb": "VERB",
    "be-verb": "VERB",
    "do-verb": "VERB",
    "have-verb": "VERB",
    "modal auxiliary": "AUX",
    "adjective": "ADJ",
    "adverb": "ADV",
    "preposition": "ADP",
    "conjunction": "CCONJ",
    "interjection": "INTJ",
    "pronoun": "PRON",
    "determiner": "DET",
    "article": "DET",
    "number": "NUM",
}


def _norm_jmdict_pos(pos_tags: list[str]) -> str | None:
    for t in pos_tags:
        if t.startswith("v") or t == "aux-v":
            return "VERB"
        if t.startswith("adj"):
            return "ADJ"
        if t.startswith("adv"):
            return "ADV"
        if t == "int":
            return "INTJ"
        if t in ("conj",):
            return "CCONJ"
        if t in ("pn",):
            return "PRON"
        if t == "exp":
            return "PHRASE"
        if t.startswith("n"):
            return "NOUN"
    return None


def _has_japanese(s: str) -> bool:
    for ch in s:
        cp = ord(ch)
        if (0x3040 <= cp <= 0x30FF) or (0x4E00 <= cp <= 0x9FFF) or (0x3400 <= cp <= 0x4DBF):
            return True
    return False


def _clean_ejdict_gloss(raw: str) -> str:
    """EJDict の文法記号ノイズ (《...》, 〈...〉, 『』, +... 等) を読みやすく整形する。"""
    s = raw
    # 文法注記 《...》 を除去
    s = re.sub(r"《[^》]*》", "", s)
    # 対象注記 〈...〉 は中身が短ければ括弧を軽くするか除去 (〈C〉〈U〉などの加算記号は完全除去)
    s = re.sub(r"〈[CU複単形自他名動形副前接間]+〉", "", s)
    s = re.sub(r"〈([^〉]{1,12})〉", r"(\1)", s)
    # 『』の強調括弧を外す
    s = s.replace("『", "").replace("』", "")
    # 先頭の「…を」「…の」などの冗長記号を整える
    s = re.sub(r"\s+", " ", s)
    parts = []
    for p in s.split("/"):
        p = p.strip(" ,;・….")
        # 長すぎる場合は最初の2句に絞る
        sub = [x.strip() for x in re.split(r"[;,]", p) if x.strip()]
        if sub:
            joined = "、".join(sub[:3])
            if joined and joined not in parts:
                parts.append(joined)
        if len(parts) >= 2:
            break
    return " / ".join(parts)


# ============================================================
# 各ソース Importer
# yield 形式: (headword, pos, ja_gloss, en_gloss, sense_order, source, priority, is_phrase)
# ============================================================

def import_curated_phrases() -> Iterator[tuple]:
    """精選句動詞 (phrasal_verbs.tsv) + 精選イディオム (idioms_curated.tsv)。"""
    prio = PRIORITY["phrasal_curated"]
    for fname, default_pos in [("phrasal_verbs.tsv", "VERB"), ("idioms_curated.tsv", "PHRASE")]:
        p = DATA_DIR / fname
        if not p.exists():
            continue
        with open(p, encoding="utf-8") as f:
            for idx, line in enumerate(f):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                hw = re.sub(r"\s+", " ", parts[0].strip().lower())
                ja = parts[1].strip()
                pos = parts[2].strip().upper() if len(parts) >= 3 and parts[2].strip() else default_pos
                if hw and ja:
                    yield (hw, pos, ja, None, idx % 10, "phrasal_curated", prio, 1 if " " in hw else 0)


def import_ngsl(csv_path: Path) -> tuple[list[tuple], list[tuple]]:
    """NGSL 1.01 CSV -> (entries_rows, cefr_rows)。"""
    entries: list[tuple] = []
    cefr_rows: list[tuple] = []
    if not csv_path.exists():
        return entries, cefr_rows

    prio = PRIORITY["ngsl"]
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        for row in reader:
            if len(row) < 5:
                continue
            rank_s, lemma, pos_raw, en_def, ja = (c.strip() for c in row[:5])
            if not lemma:
                continue
            hw = lemma.lower()
            pos = _CEFR_POS_MAP.get(pos_raw.lower(), None)
            try:
                rank = int(rank_s)
            except ValueError:
                rank = 9999
            if ja and _has_japanese(ja):
                entries.append((hw, pos, ja, en_def or None, 0, "ngsl", prio, 1 if " " in hw else 0))
            # CEFR フォールバック用 (上位 1000語=A1, 1001-2800語=A2)
            approx_cefr = "A1" if rank <= 1000 else "A2"
            cefr_rows.append((hw, pos or "ANY", approx_cefr, rank, "ngsl"))
    return entries, cefr_rows


def import_cefr_profiles(cefrj_path: Path, octanove_path: Path) -> list[tuple]:
    """CEFR-J v1.5 (A1-B2) + Octanove (C1-C2) を統合して cefr_rows を返す。"""
    rows: list[tuple] = []
    for path, src_name in [(cefrj_path, "cefrj"), (octanove_path, "octanove")]:
        if not path.exists():
            continue
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for r in reader:
                hw_raw = (r.get("headword") or "").strip()
                pos_raw = (r.get("pos") or "").strip().lower()
                cefr = (r.get("CEFR") or "").strip().upper()
                if not hw_raw or cefr not in ("A1", "A2", "B1", "B2", "C1", "C2"):
                    continue
                pos = _CEFR_POS_MAP.get(pos_raw, "ANY")
                # "a.m./A.M./am/AM" や "gray/grey" を展開
                for variant in hw_raw.split("/"):
                    v = variant.strip().lower()
                    if v:
                        rows.append((v, pos, cefr, None, src_name))
    return rows


_JMDICT_SKIP_MISC = {"arch", "obs", "obsc", "ok", "ik", "oK", "iK", "dated", "hist", "rare"}
_JMDICT_STRIP_PAREN = re.compile(r"\s*\([^)]*\)")
_JMDICT_CLEAN_ENG = re.compile(r"^[a-z][a-z'\-\s]{0,40}$")


def _clean_jmdict_gloss(text: str, pos: str | None) -> str | None:
    """JMdict の英語 gloss を逆引き用の綺麗な見出しへ正規化。長すぎる説明文は除外。"""
    s = _JMDICT_STRIP_PAREN.sub("", text).strip().lower()
    if not s:
        return None
    if pos == "VERB" and s.startswith("to "):
        s = s[3:].strip()
    elif s.startswith("to ") and len(s.split()) <= 3:
        s = s[3:].strip()
    # 先頭の冠詞を剥がす (ただし固定表現 "in the ..." 等は残す)
    if s.startswith(("a ", "an ", "the ")) and len(s.split()) <= 3:
        s = s.split(" ", 1)[1].strip()
    s = re.sub(r"\s+", " ", s).strip(" .!?,;:'\"")
    if not s or len(s) < 2:
        return None
    words = s.split()
    if len(words) > 4:
        return None
    if not _JMDICT_CLEAN_ENG.match(s):
        return None
    return s


def import_jmdict(zip_path: Path) -> Iterator[tuple]:
    """jmdict-simplified JSON.zip から EN->JA 逆引き行を yield する。"""
    if not zip_path.exists():
        return
    prio = PRIORITY["jmdict"]
    with zipfile.ZipFile(zip_path) as zf:
        json_name = [n for n in zf.namelist() if n.endswith(".json")][0]
        with zf.open(json_name) as f:
            data = json.load(f)

    for w in data.get("words", []):
        kanji_list = w.get("kanji") or []
        kana_list = w.get("kana") or []
        if not kanji_list and not kana_list:
            continue

        kanji_common = [k["text"] for k in kanji_list if k.get("common")]
        kana_common = [k["text"] for k in kana_list if k.get("common")]
        is_common = bool(kanji_common or kana_common)

        for s_idx, sense in enumerate(w.get("sense") or []):
            misc = set(sense.get("misc") or [])
            if misc & _JMDICT_SKIP_MISC:
                continue
            # 稀語・非commonかつ第4語義以降などは逆引きノイズになりやすいので制限
            if not is_common and s_idx >= 3:
                continue

            usually_kana = "uk" in misc
            if usually_kana or not kanji_list:
                ja_term = kana_common[0] if kana_common else kana_list[0]["text"]
            else:
                ja_term = kanji_common[0] if kanji_common else kanji_list[0]["text"]

            if not ja_term or not _has_japanese(ja_term):
                continue

            pos = _norm_jmdict_pos(sense.get("partOfSpeech") or [])
            glosses = sense.get("gloss") or []

            for g_idx, g in enumerate(glosses):
                if g.get("lang") not in (None, "eng"):
                    continue
                if g.get("type") in ("expl", "lit"):
                    continue
                hw = _clean_jmdict_gloss(g.get("text") or "", pos)
                if not hw:
                    continue
                # スコアリング: common 語・第1語義・第1gloss・短い一致を最優先
                # common=0, non-common=100; sense*10 + gloss*3 + 語数ペナルティ
                base_order = (0 if is_common else 100) + s_idx * 10 + g_idx * 3
                if len(hw.split()) > 1:
                    base_order += 5
                yield (hw, pos, ja_term, None, base_order, "jmdict", prio, 1 if " " in hw else 0)


_WIKT_ENG_CLEAN = re.compile(r"^[a-z][a-z0-9'\-\s]{0,60}$")
_WIKT_REL_CLEAN = re.compile(r"^[a-z][a-z\-]{1,44}$")
_RARE_TAGS = {"rare", "archaic", "obsolete", "historical", "dated"}
_US_IPA_TAGS = {"us", "general-american"}
_UK_IPA_TAGS = {"uk", "received-pronunciation", "british"}


def import_wiktionary(
    jsonl_gz_path: Path,
) -> tuple[
    Iterator[tuple],
    list[tuple],
    dict[str, dict[str, str]],
    set[tuple[str, str, str]],
    dict[tuple[str, str], tuple[str, int]],
]:
    """
    kaikki.org English JSONL.gz から:
      1) 日本語訳付きエントリ (entries)
      2) イディオム/句動詞/口語フレーズカタログ (phrase_catalog)
      3) IPA 発音情報 (pronunciations)
      4) 派生語・関連語リンク (word_relations)
      5) 英語単体見出し定義 (en_words: 日本語訳が無い語や派生語ツリー用)
    を抽出する。
    """
    entries_rows: list[tuple] = []
    phrase_catalog: list[tuple] = []
    pron_map: dict[str, dict[str, str]] = {}
    relations_set: set[tuple[str, str, str]] = set()
    en_words_map: dict[tuple[str, str], tuple[str, int]] = {}
    if not jsonl_gz_path.exists():
        return iter(entries_rows), phrase_catalog, pron_map, relations_set, en_words_map

    prio = PRIORITY["wiktionary"]
    count_lines = 0
    count_ja = 0

    with gzip.open(jsonl_gz_path, "rt", encoding="utf-8", errors="ignore") as f:
        for line in f:
            count_lines += 1
            if count_lines % 200000 == 0:
                print(f"  [wiktionary] {count_lines:,} 行処理済 (ja訳ヒット: {count_ja:,})")
            try:
                obj = json.loads(line)
            except Exception:
                continue

            if obj.get("lang_code") != "en":
                continue

            raw_word = (obj.get("word") or "").strip()
            if not raw_word or len(raw_word) > 60:
                continue
            hw = re.sub(r"\s+", " ", raw_word.lower())
            if not _WIKT_ENG_CLEAN.match(hw):
                continue

            raw_pos = (obj.get("pos") or "").lower()
            pos = _KAIKKI_POS_MAP.get(raw_pos)
            is_phrase = 1 if " " in hw else 0
            word_count = len(hw.split())

            # 発音 (IPA) を収集 (単体語・3語以下の複合語)
            if word_count <= 3:
                for snd in obj.get("sounds") or []:
                    ipa = (snd.get("ipa") or "").strip()
                    if not ipa or len(ipa) > 64:
                        continue
                    tags_snd = {str(t).lower() for t in (snd.get("tags") or [])}
                    entry_p = pron_map.setdefault(hw, {})
                    if not entry_p.get("ipa"):
                        entry_p["ipa"] = ipa
                    if tags_snd & _US_IPA_TAGS and not entry_p.get("ipa_us"):
                        entry_p["ipa_us"] = ipa
                    elif tags_snd & _UK_IPA_TAGS and not entry_p.get("ipa_uk"):
                        entry_p["ipa_uk"] = ipa

            # 派生語・関連語リンクを収集 (単体語のみ)
            if not is_phrase and _WIKT_REL_CLEAN.match(hw):
                for rel_key in ("derived", "related"):
                    for d in obj.get(rel_key) or []:
                        rw = re.sub(r"\s+", " ", (d.get("word") or "").strip().lower())
                        if rw and rw != hw and _WIKT_REL_CLEAN.match(rw):
                            relations_set.add((hw, rw, rel_key))

            # 英語の代表定義を取得 (通常語義を稀/古語より優先)
            senses = obj.get("senses") or []
            en_gloss_normal = None
            en_gloss_any = None
            en_gloss_any_rare = 0
            is_idiomatic = raw_pos in ("phrase", "idiom", "proverb", "prep_phrase")
            for s in senses:
                tags = {str(t).lower() for t in (s.get("tags") or [])}
                if "idiomatic" in tags or "slang" in tags or "colloquial" in tags:
                    is_idiomatic = True
                if not is_phrase and _WIKT_REL_CLEAN.match(hw):
                    for rel_key in ("derived", "related"):
                        for d in s.get(rel_key) or []:
                            rw = re.sub(r"\s+", " ", (d.get("word") or "").strip().lower())
                            if rw and rw != hw and _WIKT_REL_CLEAN.match(rw):
                                relations_set.add((hw, rw, rel_key))
                gl = s.get("glosses") or []
                if gl and isinstance(gl[0], str):
                    g0 = gl[0].strip()
                    # "Alternative form of..." / "plural of..." などの活用参照はスキップ
                    if not re.match(r"^(plural|past|present|third-person|alternative|misspelling|obsolete|archaic)\b", g0, re.I):
                        g_short = g0[:180]
                        is_rare_sense = 1 if (tags & _RARE_TAGS) else 0
                        if not en_gloss_any:
                            en_gloss_any = g_short
                            en_gloss_any_rare = is_rare_sense
                        if not is_rare_sense and not en_gloss_normal:
                            en_gloss_normal = g_short

            en_gloss = en_gloss_normal or en_gloss_any
            en_is_rare = 0 if en_gloss_normal else en_gloss_any_rare

            if not is_phrase and en_gloss and re.fullmatch(r"[a-z][a-z'\-]{0,44}", hw):
                en_key = (hw, pos or "OTHER")
                if en_key not in en_words_map or (en_words_map[en_key][1] == 1 and en_is_rare == 0):
                    en_words_map[en_key] = (en_gloss, en_is_rare)

            # 日本語訳を収集 (トップレベル translations + 各 sense の translations)
            ja_items: list[tuple[int, str]] = []
            seen_ja: set[str] = set()

            def _collect_tr(tr_list, order_base: int):
                for ti, tr in enumerate(tr_list or []):
                    if tr.get("lang_code") == "ja" or tr.get("lang") == "Japanese":
                        w_ja = (tr.get("word") or "").strip()
                        if w_ja and _has_japanese(w_ja) and w_ja not in seen_ja:
                            seen_ja.add(w_ja)
                            ja_items.append((order_base + ti, w_ja))

            _collect_tr(obj.get("translations"), 0)
            for si, s in enumerate(senses[:5]):
                _collect_tr(s.get("translations"), (si + 1) * 10)

            if ja_items:
                count_ja += 1
                # 1見出しあたり最大8語義まで保持してDB膨張を抑える
                for s_ord, ja in ja_items[:8]:
                    entries_rows.append((hw, pos, ja, en_gloss, s_ord, "wiktionary", prio, is_phrase))
            if is_phrase and 2 <= word_count <= 5 and en_gloss and (is_idiomatic or raw_pos == "verb"):
                # 日本語訳の有無にかかわらず、英語の句動詞・イディオムなら英語定義付きでカタログに保持
                phrase_catalog.append((hw, pos or "PHRASE", en_gloss, "idiom" if is_idiomatic else "phrasal"))

    print(
        f"  [wiktionary] 完了: {count_lines:,} 行 / ja訳見出し {count_ja:,} / "
        f"フレーズ {len(phrase_catalog):,} / IPA {len(pron_map):,} / 関連 {len(relations_set):,} / 英見出し {len(en_words_map):,}"
    )
    return iter(entries_rows), phrase_catalog, pron_map, relations_set, en_words_map


def import_ejdict(tsv_path: Path) -> Iterator[tuple]:
    """既存 EJDict (server/data/ejdict.tsv) を記号クリーニングして取り込む。"""
    if not tsv_path.exists():
        return
    prio = PRIORITY["ejdict"]
    with open(tsv_path, encoding="utf-8") as f:
        for line in f:
            parts = line.strip().split("\t")
            if len(parts) < 2:
                continue
            hw = re.sub(r"\s+", " ", parts[0].strip().lower())
            ja = _clean_ejdict_gloss(parts[1])
            if hw and ja:
                yield (hw, None, ja, None, 0, "ejdict", prio, 1 if " " in hw else 0)


# ============================================================
# DB 構築メイン
# ============================================================

SCHEMA_SQL = """
PRAGMA journal_mode = OFF;
PRAGMA synchronous = OFF;
PRAGMA temp_store = MEMORY;

DROP TABLE IF EXISTS entries;
DROP TABLE IF EXISTS cefr_levels;
DROP TABLE IF EXISTS phrase_catalog;
DROP TABLE IF EXISTS sources;
DROP TABLE IF EXISTS pronunciations;
DROP TABLE IF EXISTS word_relations;
DROP TABLE IF EXISTS en_words;
DROP TABLE IF EXISTS common_phrases;

CREATE TABLE entries (
    id          INTEGER PRIMARY KEY,
    headword    TEXT NOT NULL,
    pos         TEXT,
    ja_gloss    TEXT NOT NULL,
    en_gloss    TEXT,
    sense_order INTEGER NOT NULL DEFAULT 0,
    source      TEXT NOT NULL,
    priority    INTEGER NOT NULL,
    is_phrase   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE cefr_levels (
    headword    TEXT NOT NULL,
    pos         TEXT NOT NULL,
    cefr        TEXT NOT NULL,
    ngsl_rank   INTEGER,
    source      TEXT NOT NULL,
    PRIMARY KEY (headword, pos)
);

CREATE TABLE phrase_catalog (
    phrase      TEXT PRIMARY KEY,
    pos         TEXT,
    en_gloss    TEXT NOT NULL,
    kind        TEXT NOT NULL
);

CREATE TABLE sources (
    source      TEXT PRIMARY KEY,
    version     TEXT,
    license     TEXT,
    url         TEXT,
    imported_at TEXT
);

CREATE TABLE pronunciations (
    headword    TEXT PRIMARY KEY,
    ipa_us      TEXT,
    ipa_uk      TEXT,
    ipa         TEXT
);

CREATE TABLE word_relations (
    headword    TEXT NOT NULL,
    related     TEXT NOT NULL,
    rel_type    TEXT NOT NULL,
    PRIMARY KEY (headword, related, rel_type)
);

CREATE TABLE en_words (
    headword    TEXT NOT NULL,
    pos         TEXT NOT NULL,
    en_gloss    TEXT NOT NULL,
    is_rare     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (headword, pos)
);

CREATE TABLE common_phrases (
    phrase      TEXT PRIMARY KEY,
    pos         TEXT NOT NULL,
    ja_gloss    TEXT NOT NULL,
    source      TEXT NOT NULL
);
"""

INDEX_SQL = """
CREATE INDEX idx_entries_headword     ON entries(headword);
CREATE INDEX idx_entries_headword_pos ON entries(headword, pos);
CREATE INDEX idx_entries_phrase       ON entries(is_phrase, headword);
CREATE INDEX idx_entries_source       ON entries(source);
CREATE INDEX idx_cefr_headword        ON cefr_levels(headword);
CREATE INDEX idx_rel_headword         ON word_relations(headword);
CREATE INDEX idx_rel_related          ON word_relations(related);
CREATE INDEX idx_en_words_hw          ON en_words(headword);
"""


_MINING_STOP = {
    "the", "a", "an", "to", "of", "and", "or", "but", "in", "on", "at", "by", "for", "from", "with", "as",
    "into", "about", "out", "up", "down", "off", "over", "under", "is", "are", "was", "were", "be", "been",
    "being", "it", "its", "this", "that", "these", "those", "i", "you", "he", "she", "we", "they", "me",
    "him", "her", "us", "them", "my", "your", "his", "our", "their", "not", "no", "so", "if", "do", "does",
    "did", "have", "has", "had", "will", "would", "can", "could", "may", "might", "must", "shall", "should",
}
_MINING_EDGE_BAD = {
    "the", "a", "an", "to", "of", "and", "or", "but", "that", "which", "who", "is", "are", "was", "were",
    "my", "your", "his", "her", "its", "our", "their", "this", "these", "those", "i", "you", "he", "she",
    "we", "they", "it", "me", "him", "us", "them", "not", "do", "does", "did", "have", "has", "had",
}
_ENCYC_RE = re.compile(
    r"(?:^=|B\.C\.|A\.D\.|世紀|山脈|列島|海峡|半島|の王|大統領|米国|英国|ローマ|キリスト|カトリック|連盟|独立戦争|"
    r"科の|属の|県|市の|州|王朝|帝国|共和国|条約|戦争|事件|公園|大学|駅|空港|美術館|博物館)"
)
_NON_IDIOM_EN = (
    "ellipsis of ", "alternative ", "abbreviation of ", "initialism of ", "used to ",
    "clipping of ", "plural of ", "misspelling of ", "obsolete ", "archaic ", "used other than figuratively",
)
_LEADING_PREP_JMDICT = {
    "in", "on", "at", "by", "for", "out", "under", "off", "beyond", "behind", "without", "from", "against", "within",
}


def mine_common_phrases(cur: sqlite3.Cursor) -> list[tuple[str, str, str, str]]:
    """
    手作業追加ではなく、Wiktionary・JMdict・EJDict・wordfreq から
    一般的かつ百科事典ノイズを除いた常用熟語/コロケーション (2〜4語) を自動抽出する。
    """
    try:
        from wordfreq import zipf_frequency
    except Exception:
        print("  [common_phrases] wordfreq が見つからないためスキップ")
        return []

    def _is_clean(hw: str, ja: str | None, min_z: float) -> bool:
        ws = hw.split()
        if not (2 <= len(ws) <= 4):
            return False
        if any(not re.fullmatch(r"[a-z][a-z'\-]*", w) for w in ws):
            return False
        if ws[-1] in _MINING_EDGE_BAD or (ws[-1] in _MINING_STOP and len(ws) == 2):
            return False
        if ws[0] in _MINING_EDGE_BAD and not (len(ws) >= 4 and ws[0] in ("a", "an")):
            return False
        content = [w for w in ws if w not in _MINING_STOP]
        if not content:
            return False
        if min(zipf_frequency(w, "en") for w in content) < min_z:
            return False
        if not ja:
            return False
        ja_s = ja.strip()
        if len(ja_s) < 2 or len(ja_s) > 45 or _ENCYC_RE.search(ja_s):
            return False
        return True

    mined: dict[str, tuple[str, str, str]] = {}

    # (A) Wiktionary phrase_catalog の非動詞イディオム + 対訳あり
    for ph, pos, en_g, ja in cur.execute("""
        SELECT pc.phrase, pc.pos, pc.en_gloss,
               (SELECT e.ja_gloss FROM entries e
                WHERE e.headword = pc.phrase
                ORDER BY e.priority, e.sense_order LIMIT 1)
        FROM phrase_catalog pc
        WHERE pc.kind = 'idiom' AND COALESCE(pc.pos, '') != 'VERB'
    """).fetchall():
        if en_g and en_g.lower().startswith(_NON_IDIOM_EN):
            continue
        if _is_clean(ph, ja, 2.6):
            mined[ph] = (pos or "PHRASE", ja.strip(), "catalog_idiom")

    # (B) Wiktionary の非名詞フレーズ (PHRASE/ADV/ADJ/INTJ/ADP)
    for hw, pos, ja in cur.execute("""
        SELECT headword, pos, ja_gloss
        FROM entries
        WHERE is_phrase = 1 AND source = 'wiktionary' AND pos IN ('PHRASE', 'ADV', 'ADJ', 'INTJ', 'ADP')
        GROUP BY headword
    """).fetchall():
        if hw not in mined and _is_clean(hw, ja, 2.6):
            mined[hw] = (pos or "PHRASE", ja.strip(), "wiktionary_phrase")

    # (C) 複数辞書ソース合意 (2辞書以上に載っている慣用複合語、固有名詞・純動詞除外)
    for hw, poss in cur.execute("""
        SELECT headword, GROUP_CONCAT(DISTINCT COALESCE(pos, ''))
        FROM entries
        WHERE is_phrase = 1 AND source IN ('wiktionary', 'jmdict', 'ejdict')
        GROUP BY headword
        HAVING COUNT(DISTINCT source) >= 2
    """).fetchall():
        if hw in mined or "PROPN" in (poss or ""):
            continue
        r = cur.execute("""
            SELECT ja_gloss, pos
            FROM entries
            WHERE headword = ? AND source IN ('wiktionary', 'jmdict', 'ejdict')
            ORDER BY priority, sense_order LIMIT 1
        """, (hw,)).fetchone()
        if r and r[1] != "VERB" and _is_clean(hw, r[0], 3.0):
            mined[hw] = (r[1] or "PHRASE", r[0].strip(), "consensus_phrase")

    # (D) JMdict 常用フレーズ (sense_order < 100, 非名詞, 3語以上または前置詞始まり)
    for hw, pos, ja in cur.execute("""
        SELECT headword, pos, ja_gloss
        FROM entries
        WHERE is_phrase = 1 AND source = 'jmdict' AND sense_order < 100
          AND pos IN ('PHRASE', 'ADV', 'ADJ', 'INTJ')
        GROUP BY headword
    """).fetchall():
        if hw not in mined and _is_clean(hw, ja, 3.2):
            ws = hw.split()
            if len(ws) >= 3 or ws[0] in _LEADING_PREP_JMDICT:
                mined[hw] = (pos or "PHRASE", ja.strip(), "jmdict_common")

    return [(ph, pos, ja, src) for ph, (pos, ja, src) in mined.items()]


def build(skip_wiktionary: bool = False) -> None:
    t0 = time.perf_counter()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_db = DB_PATH.with_suffix(".sqlite.tmp")
    if tmp_db.exists():
        tmp_db.unlink()

    conn = sqlite3.connect(str(tmp_db))
    conn.executescript(SCHEMA_SQL)
    cur = conn.cursor()

    now_iso = datetime.datetime.now().isoformat(timespec="seconds")
    source_meta: list[tuple] = []

    # 1. 精選フレーズ・句動詞
    print("[1/6] 精選フレーズ (phrasal_verbs.tsv / idioms_curated.tsv) を投入中...")
    curated = list(import_curated_phrases())
    cur.executemany(
        "INSERT INTO entries(headword,pos,ja_gloss,en_gloss,sense_order,source,priority,is_phrase) VALUES (?,?,?,?,?,?,?,?)",
        curated,
    )
    print(f"  -> {len(curated):,} 行")
    source_meta.append(("phrasal_curated", "local", "project", "", now_iso))

    # 2. CEFR-J + Octanove + NGSL
    print("[2/6] CEFR-J / Octanove / NGSL を投入中...")
    cefr_rows = import_cefr_profiles(
        SOURCES_DIR / "cefrj-vocabulary-profile-1.5.csv",
        SOURCES_DIR / "octanove-vocabulary-profile-c1c2-1.0.csv",
    )
    ngsl_entries, ngsl_cefr = import_ngsl(SOURCES_DIR / "NGSL-1.01_en_ja.csv")

    # CEFR-J/Octanove を優先し、未登録の (headword, pos) だけ NGSL で補完
    cefr_rank_order = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6}
    cefr_map: dict[tuple[str, str], tuple[str, int | None, str]] = {}
    for hw, pos, cefr, rank, src in cefr_rows:
        key = (hw, pos)
        if key not in cefr_map or cefr_rank_order[cefr] < cefr_rank_order[cefr_map[key][0]]:
            cefr_map[key] = (cefr, rank, src)
    for hw, pos, cefr, rank, src in ngsl_cefr:
        key = (hw, pos)
        if key in cefr_map:
            # 既存 CEFR-J に ngsl_rank だけ追記
            old_c, _, old_s = cefr_map[key]
            cefr_map[key] = (old_c, rank, old_s)
        else:
            cefr_map[key] = (cefr, rank, src)
        # ANY キーも登録しておくと POS ミスマッチ時のフォールバックが効く
        any_key = (hw, "ANY")
        if any_key not in cefr_map:
            cefr_map[any_key] = (cefr, rank, src)

    # CEFR-J の各 headword にも最小レベルの ANY フォールバックを張る
    hw_min: dict[str, tuple[str, int | None, str]] = {}
    for (hw, pos), val in list(cefr_map.items()):
        if hw not in hw_min or cefr_rank_order[val[0]] < cefr_rank_order[hw_min[hw][0]]:
            hw_min[hw] = val
    for hw, val in hw_min.items():
        if (hw, "ANY") not in cefr_map:
            cefr_map[(hw, "ANY")] = val

    cur.executemany(
        "INSERT OR REPLACE INTO cefr_levels(headword,pos,cefr,ngsl_rank,source) VALUES (?,?,?,?,?)",
        [(hw, pos, v[0], v[1], v[2]) for (hw, pos), v in cefr_map.items()],
    )
    cur.executemany(
        "INSERT INTO entries(headword,pos,ja_gloss,en_gloss,sense_order,source,priority,is_phrase) VALUES (?,?,?,?,?,?,?,?)",
        ngsl_entries,
    )
    print(f"  -> CEFRエントリ {len(cefr_map):,} 行 / NGSL対訳 {len(ngsl_entries):,} 行")
    source_meta.append(("cefrj", "1.5+octanove1.0", "CC BY-SA / Research", "https://github.com/openlanguageprofiles/olp-en-cefrj", now_iso))
    source_meta.append(("ngsl", "1.01", "CC BY-SA 4.0", "https://github.com/koba-ninkigumi/ngsl", now_iso))

    # 3. JMdict 逆引き
    jm_zips = sorted(p for p in SOURCES_DIR.glob("jmdict-eng-*.json.zip") if "common" not in p.name and "examples" not in p.name)
    if jm_zips:
        jm_path = jm_zips[-1]
        print(f"[3/6] JMdict 逆引きを投入中 ({jm_path.name})...")
        jm_rows = list(import_jmdict(jm_path))
        cur.executemany(
            "INSERT INTO entries(headword,pos,ja_gloss,en_gloss,sense_order,source,priority,is_phrase) VALUES (?,?,?,?,?,?,?,?)",
            jm_rows,
        )
        print(f"  -> {len(jm_rows):,} 行")
        source_meta.append(("jmdict", jm_path.name, "CC BY-SA 4.0 (EDRDG)", "https://github.com/scriptin/jmdict-simplified", now_iso))
    else:
        print("[3/6] JMdict 未取得のためスキップ")

    # 4. Wiktionary (kaikki.org)
    kaikki_path = SOURCES_DIR / "kaikki.org-dictionary-English.jsonl.gz"
    pron_map: dict[str, dict[str, str]] = {}
    relations_set: set[tuple[str, str, str]] = set()
    en_words_map: dict[tuple[str, str], tuple[str, int]] = {}
    if not skip_wiktionary and kaikki_path.exists():
        print(f"[4/6] Wiktionary (kaikki.org) を投入中 ({kaikki_path.name})...")
        wikt_iter, phrase_cat, pron_map, relations_set, en_words_map = import_wiktionary(kaikki_path)
        wikt_rows = list(wikt_iter)
        cur.executemany(
            "INSERT INTO entries(headword,pos,ja_gloss,en_gloss,sense_order,source,priority,is_phrase) VALUES (?,?,?,?,?,?,?,?)",
            wikt_rows,
        )
        cur.executemany(
            "INSERT OR IGNORE INTO phrase_catalog(phrase,pos,en_gloss,kind) VALUES (?,?,?,?)",
            phrase_cat,
        )
        if pron_map:
            cur.executemany(
                "INSERT OR IGNORE INTO pronunciations(headword,ipa_us,ipa_uk,ipa) VALUES (?,?,?,?)",
                [(hw, p.get("ipa_us"), p.get("ipa_uk"), p.get("ipa")) for hw, p in pron_map.items()],
            )
        if en_words_map:
            cur.executemany(
                "INSERT OR IGNORE INTO en_words(headword,pos,en_gloss,is_rare) VALUES (?,?,?,?)",
                [(hw, pos, g, r) for (hw, pos), (g, r) in en_words_map.items()],
            )
        print(f"  -> Wiktionary 対訳 {len(wikt_rows):,} 行 / 英語フレーズカタログ {len(phrase_cat):,} 行")
        source_meta.append(("wiktionary", "kaikki-en", "CC BY-SA 4.0", "https://kaikki.org/dictionary/English/", now_iso))
    else:
        print("[4/6] Wiktionary スキップ")

    # 5. EJDict (クリーニング済みフォールバック)
    ej_path = DATA_DIR / "ejdict.tsv"
    if ej_path.exists():
        print(f"[5/6] EJDict (記号クリーニング済) を投入中 ({ej_path.name})...")
        ej_rows = list(import_ejdict(ej_path))
        cur.executemany(
            "INSERT INTO entries(headword,pos,ja_gloss,en_gloss,sense_order,source,priority,is_phrase) VALUES (?,?,?,?,?,?,?,?)",
            ej_rows,
        )
        print(f"  -> {len(ej_rows):,} 行")
        source_meta.append(("ejdict", "ejdict-hand", "Public Domain", "https://github.com/kujirahand/EJDict", now_iso))

    # 6. 重複排除・関連語枝刈り・常用熟語自動マイニング・インデックス作成
    print("[6/6] 重複整理・関連語・常用熟語抽出・インデックス構築中...")
    cur.execute("""
        DELETE FROM entries
        WHERE id NOT IN (
            SELECT MIN(id)
            FROM entries
            GROUP BY headword, COALESCE(pos, ''), ja_gloss, source
        )
    """)
    if relations_set:
        valid_words = {r[0] for r in cur.execute("SELECT DISTINCT headword FROM entries WHERE is_phrase=0").fetchall()}
        valid_words.update(hw for hw, _ in en_words_map.keys())
        pruned_rels = [(h, r, t) for (h, r, t) in relations_set if h in valid_words and r in valid_words]
        cur.executemany(
            "INSERT OR IGNORE INTO word_relations(headword,related,rel_type) VALUES (?,?,?)",
            pruned_rels,
        )
        print(f"  -> word_relations 投入: {len(pruned_rels):,} / {len(relations_set):,}")

    cur.executemany(
        "INSERT OR REPLACE INTO sources(source,version,license,url,imported_at) VALUES (?,?,?,?,?)",
        source_meta,
    )
    conn.executescript(INDEX_SQL)

    # INDEX_SQL 作成後に高速マイニングを実行
    mined_phrases = mine_common_phrases(cur)
    if mined_phrases:
        cur.executemany(
            "INSERT OR IGNORE INTO common_phrases(phrase,pos,ja_gloss,source) VALUES (?,?,?,?)",
            mined_phrases,
        )
        print(f"  -> common_phrases 自動抽出: {len(mined_phrases):,} 件")

    conn.commit()

    # 統計出力
    total = cur.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    distinct_hw = cur.execute("SELECT COUNT(DISTINCT headword) FROM entries").fetchone()[0]
    distinct_ph = cur.execute("SELECT COUNT(DISTINCT headword) FROM entries WHERE is_phrase=1").fetchone()[0]
    by_src = cur.execute("SELECT source, COUNT(*), COUNT(DISTINCT headword) FROM entries GROUP BY source ORDER BY MIN(priority)").fetchall()
    cefr_cnt = cur.execute("SELECT COUNT(DISTINCT headword) FROM cefr_levels").fetchone()[0]
    cp_cnt = cur.execute("SELECT COUNT(*) FROM common_phrases").fetchone()[0]
    pron_cnt = cur.execute("SELECT COUNT(*) FROM pronunciations").fetchone()[0]
    rel_cnt = cur.execute("SELECT COUNT(*) FROM word_relations").fetchone()[0]
    en_cnt = cur.execute("SELECT COUNT(*) FROM en_words").fetchone()[0]
    conn.close()

    tmp_db.replace(DB_PATH)
    dt = time.perf_counter() - t0
    size_mb = DB_PATH.stat().st_size / 1024 / 1024
    print(f"\n[build完了] {DB_PATH} ({size_mb:.1f} MB, {dt:.1f}s)")
    print(f"  総エントリ: {total:,} / ユニーク見出し: {distinct_hw:,} (うちフレーズ: {distinct_ph:,})")
    print(f"  CEFR見出し: {cefr_cnt:,} / 常用熟語(自動抽出): {cp_cnt:,} / IPA発音: {pron_cnt:,} / 関連語: {rel_cnt:,} / 英見出し補完: {en_cnt:,}")
    for src, cnt, dh in by_src:
        print(f"    - {src:16s}: {cnt:8,} 行 / {dh:7,} 見出し")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-wiktionary", action="store_true")
    args = ap.parse_args()
    build(skip_wiktionary=args.skip_wiktionary)
