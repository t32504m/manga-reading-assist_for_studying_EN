"""
統合オフライン辞書クライアント (server/data/dict.sqlite)

特徴:
  - 複数ソース (Wiktionary / JMdict / NGSL / EJDict / 精選フレーズ) の
    アンサンブル合意 + POS整合 + 日本語頻度 (wordfreq ja) による決定的ランキング
  - 接頭辞分解フォールバック (overzealous -> 過度に + 熱心な 等)
  - CEFR-J + Octanove + NGSL + wordfreq による語彙レベル判定
  - 1ms 級の高速ルックアップ (LLM不使用・100%再現可能)
"""

from __future__ import annotations

import functools
import math
import re
import sqlite3
import threading
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
DATA_DIR = SERVER_DIR / "data"
DB_PATH = DATA_DIR / "dict.sqlite"

CEFR_ORDER = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6}

# 英語接頭辞分解フォールバック表 (語幹が3文字以上かつ辞書収録時のみ発動)
_PREFIX_RULES: list[tuple[str, str]] = [
    ("ultra", "超〜"),
    ("super", "超〜"),
    ("hyper", "過度に"),
    ("over", "過度に"),
    ("under", "不十分に"),
    ("multi", "多数の"),
    ("inter", "相互の"),
    ("counter", "対抗する"),
    ("anti", "反〜"),
    ("semi", "半〜"),
    ("mini", "小型の"),
    ("micro", "微小な"),
    ("mega", "超大型の"),
    ("self", "自己〜"),
    ("non", "非〜"),
    ("pre", "前の"),
    ("post", "後の"),
    ("mis", "誤って"),
    ("out", "上回って"),
    ("sub", "下位の"),
    ("un", "不〜 / 逆の"),
    ("re", "再び"),
]

# 日本語の稀語・専門語・不自然訳を軽く減点するパターン
_JA_NOISY_RE = re.compile(r"^[ァ-ヶー]{5,}$")
_JA_PART_RE = re.compile(r"[一-龯]{2,}|[ァ-ヶー]{2,}|[ぁ-ん]{2,}|[一-龯][ぁ-ん]?")
_JA_FUNC_PARTS = frozenset(("する", "ない", "ある", "いる", "なる", "こと", "もの", "よう"))
_JA_FREQ_LOCK = threading.Lock()
_JA_FREQ_DICT: dict[str, float] | None = None


def _get_ja_freq_dict() -> dict[str, float]:
    """MeCab 非依存で wordfreq の日本語頻度辞書を一度だけ遅延ロードする。"""
    global _JA_FREQ_DICT
    if _JA_FREQ_DICT is not None:
        return _JA_FREQ_DICT
    with _JA_FREQ_LOCK:
        if _JA_FREQ_DICT is None:
            try:
                from wordfreq import get_frequency_dict
                _JA_FREQ_DICT = get_frequency_dict("ja")
            except Exception:
                _JA_FREQ_DICT = {}
    return _JA_FREQ_DICT


@functools.lru_cache(maxsize=16384)
def _ja_freq(term: str) -> float:
    if not term:
        return 0.0
    d = _get_ja_freq_dict()
    if not d:
        return 0.0
    freq = d.get(term)
    if freq and freq > 0:
        return math.log10(freq) + 9.0
    parts = [p for p in _JA_PART_RE.findall(term) if p not in _JA_FUNC_PARTS]
    if not parts:
        return 0.0
    part_freqs = [d.get(p, 0.0) for p in parts]
    if all(x > 0 for x in part_freqs):
        return math.log10(min(part_freqs)) + 9.0
    return 0.0


@functools.lru_cache(maxsize=16384)
def _en_freq(term: str) -> float:
    try:
        from wordfreq import zipf_frequency
        return float(zipf_frequency(term, "en"))
    except Exception:
        return 0.0


_LITERAL_CATALOG_PREFIXES = (
    "used other than figuratively",
    "simple past of ",
    "past participle of ",
    "present participle of ",
    "third-person singular ",
)

_NON_IDIOM_EN_PREFIXES = (
    "ellipsis of ",
    "alternative ",
    "abbreviation of ",
    "initialism of ",
    "used to ",
    "clipping of ",
    "plural of ",
    "misspelling of ",
    "obsolete ",
    "archaic ",
)

_EJDICT_ENCYC_RE = re.compile(
    r"(?:^=|B\.C\.|A\.D\.|世紀|山脈|列島|海峡|半島|の王|大統領|米国|英国|ローマ|キリスト|カトリック|連盟|独立戦争)"
)


class DictionaryDB:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self._local = threading.local()
        self._available = db_path.exists()
        self._meta_lock = threading.Lock()
        self._curated_overlay: dict[str, tuple[str, str, bool]] | None = None
        self._phrasal_cache: dict[str, dict | None] = {}
        self._idiom_ngram_cache: dict[tuple[str, bool], dict | None] = {}
        self._common_phrases_cache: dict[str, dict] | None = None
        self._tables_cache: set[str] | None = None
        self._stats_cache: dict | None = None
        self._exists_cache: dict[str, bool] = {}
        self._phrase_cand_cache: dict[tuple[str, int], dict[str, list[dict]]] = {}

    def _get_curated_overlay(self) -> dict[str, tuple[str, str, bool]]:
        """TSV ファイルから精選句動詞・イディオムの最新定義を読み込む (headword -> (pos, ja, is_phrasal_verb))。"""
        with self._meta_lock:
            if self._curated_overlay is not None:
                return self._curated_overlay
            overlay: dict[str, tuple[str, str, bool]] = {}
            pv_path = DATA_DIR / "phrasal_verbs.tsv"
            if pv_path.exists():
                with open(pv_path, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#"):
                            continue
                        parts = line.split("\t")
                        if len(parts) >= 2:
                            ph = " ".join(parts[0].strip().lower().split())
                            ja = parts[1].strip()
                            if ph and ja:
                                overlay[ph] = ("VERB", ja, True)
            id_path = DATA_DIR / "idioms_curated.tsv"
            if id_path.exists():
                with open(id_path, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#"):
                            continue
                        parts = line.split("\t")
                        if len(parts) >= 2:
                            ph = " ".join(parts[0].strip().lower().split())
                            ja = parts[1].strip()
                            pos = parts[2].strip().upper() if len(parts) >= 3 and parts[2].strip() else "PHRASE"
                            if ph and ja:
                                was_pv = ph in overlay and overlay[ph][2]
                                overlay[ph] = (pos, ja, was_pv or pos == "VERB")
            self._curated_overlay = overlay
            return self._curated_overlay

    @property
    def available(self) -> bool:
        if not self._available and self.db_path.exists():
            self._available = True
        return self._available

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA cache_size = -16000")
            conn.execute("PRAGMA temp_store = MEMORY")
            self._local.conn = conn
        return conn

    def close_thread_conn(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def has_entry(self, headword: str) -> bool:
        if not self.available or not headword:
            return False
        hw = headword.strip().lower()
        row = self._conn().execute(
            "SELECT 1 FROM entries WHERE headword = ? LIMIT 1", (hw,)
        ).fetchone()
        if row is not None:
            return True
        # ハイフン除去や接頭辞分解で実在語なら True
        if "-" in hw:
            clean = hw.replace("-", "")
            if self._conn().execute("SELECT 1 FROM entries WHERE headword = ? LIMIT 1", (clean,)).fetchone():
                return True
        return self._decompose_prefix(hw) is not None

    def _fetch_raw_rows(self, hw: str, sources: tuple[str, ...] | None = None) -> list[sqlite3.Row]:
        conn = self._conn()
        if sources:
            placeholders = ",".join("?" for _ in sources)
            return conn.execute(
                f"SELECT ja_gloss, pos, source, en_gloss, priority, sense_order "
                f"FROM entries WHERE headword = ? AND source IN ({placeholders}) "
                f"ORDER BY priority, sense_order LIMIT 60",
                [hw, *sources],
            ).fetchall()
        return conn.execute(
            "SELECT ja_gloss, pos, source, en_gloss, priority, sense_order "
            "FROM entries WHERE headword = ? ORDER BY priority, sense_order LIMIT 60",
            (hw,),
        ).fetchall()

    def lookup(
        self,
        headword: str,
        pos: str | None = None,
        limit: int = 3,
        sources: tuple[str, ...] | None = None,
    ) -> list[dict]:
        """
        複数ソースのアンサンブル合意 + POS整合 + 日本語頻度でランキングした訳候補を返す。
        """
        if not self.available or not headword:
            return []
        hw = " ".join(headword.strip().lower().split())
        rows = self._fetch_raw_rows(hw, sources=sources)
        if not rows:
            return []

        # 単一ソース指定時(評価比較用)は素直に POS 優先 + sense_order 順で返す
        if sources is not None:
            ordered = sorted(
                rows,
                key=lambda r: (
                    0 if (pos and r["pos"] == pos) else (1 if r["pos"] is None else 2),
                    r["priority"],
                    r["sense_order"],
                ),
            )
            out: list[dict] = []
            seen: set[str] = set()
            for r in ordered:
                ja = (r["ja_gloss"] or "").strip()
                if not ja or ja in seen:
                    continue
                seen.add(ja)
                out.append({"ja": ja, "pos": r["pos"], "source": r["source"], "en": r["en_gloss"]})
                if len(out) >= limit:
                    break
            return out

        # 1) 精選フレーズ (phrasal_curated) があれば最優先で即返却
        curated = [r for r in rows if r["source"] == "phrasal_curated"]
        if curated:
            return [{
                "ja": curated[0]["ja_gloss"],
                "pos": curated[0]["pos"],
                "source": "phrasal_curated",
                "en": curated[0]["en_gloss"],
            }]

        # 2) EJDict の全文をアンサンブル投票用の参照テキストとして収集
        ej_rows = [r for r in rows if r["source"] == "ejdict"]
        ej_blob = " ".join(r["ja_gloss"] for r in ej_rows)

        # 3) Wiktionary / JMdict / NGSL の個別語義をスコアリング
        cand_map: dict[str, dict] = {}
        for r in rows:
            src = r["source"]
            if src == "ejdict":
                continue
            raw_ja = (r["ja_gloss"] or "").strip()
            if not raw_ja:
                continue

            terms = [t.strip() for t in re.split(r"[、,/]", raw_ja) if t.strip()] if src == "ngsl" else [raw_ja]
            for ti, term in enumerate(terms):
                if src == "ngsl":
                    base = 38.0 - ti * 3.0
                elif src == "wiktionary":
                    base = 24.0 - min(r["sense_order"], 40) * 0.45
                elif src == "jmdict":
                    is_common = r["sense_order"] < 100
                    base = (30.0 if is_common else 10.0) - (r["sense_order"] % 100) * 0.35
                    if r["sense_order"] == 0:
                        base += 10.0  # JMdict common 第1語義・第1gloss を優遇
                else:
                    base = 15.0

                # POS 整合ボーナス/ペナルティ
                if pos:
                    if r["pos"] == pos:
                        base += 16.0
                    elif r["pos"] is not None:
                        base -= 8.0

                entry = cand_map.get(term)
                if entry is None:
                    cand_map[term] = {
                        "ja": term,
                        "pos": r["pos"],
                        "sources": {src},
                        "best_src": src,
                        "score": base,
                        "en": r["en_gloss"],
                    }
                else:
                    if src not in entry["sources"]:
                        entry["sources"].add(src)
                        entry["score"] += 24.0
                    if base > entry["score"] and len(entry["sources"]) == 1:
                        entry["score"] = base
                        entry["best_src"] = src
                        entry["pos"] = r["pos"]
                    if not entry["en"] and r["en_gloss"]:
                        entry["en"] = r["en_gloss"]

        # EJDict に非常に簡潔な直接訳 (例: excited -> "興奮した") があれば候補にも参加させる
        # ただし VERB 検索時に名詞だけのEJDict訳で動詞訳を上書きしないよう軽く調整
        if ej_rows:
            ej_first_parts = [p.strip() for p in re.split(r"[、,/]", ej_rows[0]["ja_gloss"]) if p.strip()]
            for pi, ep in enumerate(ej_first_parts[:2]):
                if 1 <= len(ep) <= 8 and "(" not in ep and "…" not in ep and "・" not in ep:
                    verb_like = ep.endswith(("る", "す", "く", "ぐ", "む", "ぶ", "ぬ", "つ", "う", "た"))
                    if pos == "VERB" and not verb_like:
                        ej_score = 16.0 - pi * 4.0
                    else:
                        ej_score = 34.0 - pi * 6.0
                    if ep in cand_map:
                        cand_map[ep]["sources"].add("ejdict")
                        cand_map[ep]["score"] += 24.0 if pi == 0 else 16.0
                    else:
                        cand_map[ep] = {
                            "ja": ep,
                            "pos": None,
                            "sources": {"ejdict"},
                            "best_src": "ejdict",
                            "score": ej_score,
                            "en": None,
                        }

        # 候補がゼロなら EJDict フォールバック
        if not cand_map:
            if ej_rows:
                return [{
                    "ja": ej_rows[0]["ja_gloss"],
                    "pos": None,
                    "source": "ejdict",
                    "en": None,
                }]
            return []

        # 4) EJDict 含有ボーナスを先に計算し、上位 16 候補に絞ってから高速に日本語頻度評価
        for term, entry in cand_map.items():
            if ej_blob and "ejdict" not in entry["sources"]:
                if len(term) >= 2 and term in ej_blob:
                    entry["score"] += 22.0
                elif len(term) == 1 and re.search(rf"(?:^|[、,/ (]){re.escape(term)}(?:$|[、,/ )])", ej_blob):
                    entry["score"] += 22.0
                elif len(term) >= 3 and term[:-1] in ej_blob:
                    entry["score"] += 14.0
            if _JA_NOISY_RE.match(term):
                entry["score"] -= 5.0
            if term.startswith("...") or term.startswith("…"):
                entry["score"] -= 10.0

        pre_ranked = sorted(cand_map.values(), key=lambda e: -e["score"])[:16]

        for entry in pre_ranked:
            term = entry["ja"]
            zf = _ja_freq(term)
            if zf > 0:
                # 一般頻度の高い日常日本語訳を強く優遇 (炎/弾丸/ばか/感謝 等が専門語に勝つ)
                entry["score"] += (zf - 3.0) * 8.0
            else:
                # wordfreq ja に存在しない極稀語・専門語 (炎色/白痴/ビュレット等) を強く減点
                entry["score"] -= 18.0

        ranked = sorted(pre_ranked, key=lambda e: -e["score"])

        # 最上位候補のスコアが極端に低い(例: POS不一致の微妙な訳しかなくEJDictの方が圧倒的に良い)場合はEJDict優先
        if ej_rows and ranked[0]["score"] < 15.0 and len(ranked[0]["sources"]) == 1:
            return [{
                "ja": ej_rows[0]["ja_gloss"],
                "pos": None,
                "source": "ejdict",
                "en": None,
            }]

        results: list[dict] = []
        seen_stem: set[str] = set()
        for e in ranked:
            # 同じ語幹の表記ゆれ(傷付ける / 傷つける)重複を抑える
            stem_key = e["ja"].replace(" ", "")
            if stem_key in seen_stem:
                continue
            seen_stem.add(stem_key)
            results.append({
                "ja": e["ja"],
                "pos": e["pos"],
                "source": "+".join(sorted(e["sources"])) if len(e["sources"]) > 1 else e["best_src"],
                "en": e["en"],
            })
            if len(results) >= limit:
                break
        return results

    def _decompose_prefix(self, headword: str, pos: str | None = None) -> tuple[str, str] | None:
        """接頭辞 + 既存英単語 の分解フォールバック (overzealous, ultrarare 等)。"""
        hw = headword.strip().lower()
        if not hw or " " in hw or len(hw) < 6:
            return None
        # ハイフン付き複合語 (ultra-rare 等)
        if "-" in hw:
            left, right = hw.split("-", 1)
            for pref, pref_ja in _PREFIX_RULES:
                if left == pref and len(right) >= 3:
                    stem_items = self.lookup(right, pos=pos, limit=2)
                    if stem_items:
                        stem_ja = " / ".join(it["ja"] for it in stem_items)
                        return f"({pref_ja}) {stem_ja}", "prefix_decomp"
        for pref, pref_ja in _PREFIX_RULES:
            if hw.startswith(pref):
                stem = hw[len(pref):]
                if len(stem) >= 4:
                    stem_items = self.lookup(stem, pos=pos, limit=2)
                    if stem_items:
                        stem_ja = " / ".join(it["ja"] for it in stem_items)
                        return f"({pref_ja}) {stem_ja}", "prefix_decomp"
        return None

    def lookup_summary(
        self,
        headword: str,
        pos: str | None = None,
        max_items: int = 3,
    ) -> tuple[str, str]:
        """ポップアップ表示向けの簡潔な日本語訳文字列とソース名を返す。"""
        items = self.lookup(headword, pos=pos, limit=max_items)
        if not items:
            decomp = self._decompose_prefix(headword, pos=pos)
            if decomp:
                return decomp
            return "", ""

        primary_src = items[0]["source"]
        if primary_src in ("ejdict", "phrasal_curated"):
            return items[0]["ja"], primary_src

        glosses = [it["ja"] for it in items[:max_items] if it["ja"]]
        return " / ".join(glosses), primary_src

    def lookup_phrase(self, phrase: str) -> dict | None:
        """句動詞・イディオムを検索。精選TSV→頻出表現RAM→日本語訳SQLite→英語定義カタログの順で返す。"""
        if not phrase:
            return None
        hw = " ".join(phrase.strip().lower().split())
        overlay = self._get_curated_overlay()
        if hw in overlay:
            return {
                "phrase": hw,
                "pos": overlay[hw][0] or "PHRASE",
                "ja": overlay[hw][1],
                "en": "",
                "source": "phrasal_curated",
            }
        if not self.available:
            return None
        common_hit = self.get_common_phrases_map().get(hw)
        if common_hit and (common_hit.get("ja") or common_hit.get("pos")):
            return {
                "phrase": hw,
                "pos": common_hit.get("pos") or "PHRASE",
                "ja": common_hit.get("ja") or "",
                "en": "",
                "source": common_hit.get("source") or "common_phrases",
            }
        ja, src = self.lookup_summary(hw, pos=None, max_items=2)
        if ja:
            return {"phrase": hw, "pos": "PHRASE", "ja": ja, "en": "", "source": src}
        row = self._conn().execute(
            "SELECT pos, en_gloss, kind FROM phrase_catalog WHERE phrase = ? LIMIT 1",
            (hw,),
        ).fetchone()
        if row:
            return {
                "phrase": hw,
                "pos": (row["pos"] or "PHRASE"),
                "ja": "",
                "en": row["en_gloss"] or "",
                "source": "wiktionary_en",
            }
        return None

    def lookup_phrasal_verb(self, phrase: str) -> dict | None:
        """
        句動詞・前置詞動詞専用の精選ルックアップ (Wiktionary + phrase_catalog + TSV 統合)。
        文字通りの単なる動詞+前置詞誤爆を防ぐため、英語句動詞カタログ/精選リストのみを許可する。
        """
        if not phrase:
            return None
        hw = " ".join(phrase.strip().lower().split())
        with self._meta_lock:
            if hw in self._phrasal_cache:
                return self._phrasal_cache[hw]

        res: dict | None = None
        overlay = self._get_curated_overlay()
        if hw in overlay and overlay[hw][2]:
            res = {"phrase": hw, "ja": overlay[hw][1], "en": "", "source": "phrasal_curated"}
        elif self.available:
            conn = self._conn()
            cur_row = conn.execute(
                "SELECT ja_gloss FROM entries "
                "WHERE headword = ? AND source = 'phrasal_curated' AND (pos = 'VERB' OR pos IS NULL) "
                "ORDER BY priority, sense_order LIMIT 1",
                (hw,),
            ).fetchone()
            if cur_row and cur_row["ja_gloss"]:
                res = {"phrase": hw, "ja": cur_row["ja_gloss"], "en": "", "source": "phrasal_curated"}
            else:
                wik_rows = conn.execute(
                    "SELECT ja_gloss FROM entries "
                    "WHERE headword = ? AND source = 'wiktionary' AND pos = 'VERB' "
                    "ORDER BY sense_order LIMIT 3",
                    (hw,),
                ).fetchall()
                if wik_rows:
                    glosses: list[str] = []
                    for r in wik_rows:
                        g = (r["ja_gloss"] or "").strip()
                        if g and g not in glosses:
                            glosses.append(g)
                    if glosses:
                        res = {"phrase": hw, "ja": " / ".join(glosses[:2]), "en": "", "source": "wiktionary"}
                if res is None:
                    cat_rows = conn.execute(
                        "SELECT en_gloss, kind FROM phrase_catalog "
                        "WHERE phrase = ? AND pos = 'VERB' LIMIT 4",
                        (hw,),
                    ).fetchall()
                    valid_en = ""
                    for r in cat_rows:
                        eg = (r["en_gloss"] or "").strip()
                        if not eg:
                            continue
                        eg_low = eg.lower()
                        if any(eg_low.startswith(pref) for pref in _LITERAL_CATALOG_PREFIXES):
                            continue
                        valid_en = eg
                        break
                    if valid_en:
                        ja, _ = self.lookup_summary(hw, pos="VERB", max_items=2)
                        if not ja:
                            ja, _ = self.lookup_summary(hw, pos=None, max_items=2)
                        res = {
                            "phrase": hw,
                            "ja": ja,
                            "en": "" if ja else valid_en,
                            "source": "wiktionary_phrasal",
                        }

        with self._meta_lock:
            self._phrasal_cache[hw] = res
        return res

    def lookup_idiom_ngram(self, phrase: str, *, is_noun_compound: bool = False) -> dict | None:
        """
        統合オフライン辞書 (phrase_catalog / wiktionary / ejdict) から
        汎用多語イディオム・固定複合表現を検索する。
        """
        if not phrase or not self.available:
            return None
        hw = " ".join(phrase.strip().lower().split())
        if " " not in hw:
            return None

        cache_key = (hw, bool(is_noun_compound))
        with self._meta_lock:
            if cache_key in self._idiom_ngram_cache:
                return self._idiom_ngram_cache[cache_key]

        res: dict | None = None
        conn = self._conn()

        # 1) phrase_catalog (kind='idiom', VERB以外)
        cat_row = conn.execute(
            "SELECT pos, en_gloss FROM phrase_catalog "
            "WHERE phrase = ? AND kind = 'idiom' AND pos != 'VERB' LIMIT 1",
            (hw,),
        ).fetchone()
        if cat_row:
            en_g = (cat_row["en_gloss"] or "").strip()
            if en_g and not en_g.lower().startswith(_NON_IDIOM_EN_PREFIXES):
                ja, _ = self.lookup_summary(hw, pos=None, max_items=2)
                if ja and len(ja.strip()) >= 2:
                    res = {"phrase": hw, "ja": ja.strip(), "en": "", "source": "dict_idiom"}
                elif cat_row["pos"] == "PHRASE" and len(hw.split()) >= 3:
                    res = {"phrase": hw, "ja": "", "en": en_g, "source": "wiktionary_idiom_en"}

        # 2) Wiktionary 直接収録フレーズ
        if res is None:
            wik_rows = conn.execute(
                "SELECT pos, ja_gloss FROM entries "
                "WHERE headword = ? AND source = 'wiktionary' AND is_phrase = 1 "
                "AND pos IN ('PHRASE', 'ADJ', 'ADV', 'INTJ', 'NOUN') "
                "ORDER BY sense_order LIMIT 6",
                (hw,),
            ).fetchall()
            glosses: list[str] = []
            for r in wik_rows:
                if r["pos"] == "NOUN" and not is_noun_compound:
                    continue
                g = (r["ja_gloss"] or "").strip()
                if g and g not in glosses:
                    glosses.append(g)
            if glosses:
                res = {"phrase": hw, "ja": " / ".join(glosses[:2]), "en": "", "source": "wiktionary_idiom"}

        # 3) EJDict 2語複合表現フォールバック (固有名詞・百科事典ノイズは除外)
        if res is None and is_noun_compound and len(hw.split()) == 2:
            ej_row = conn.execute(
                "SELECT ja_gloss FROM entries "
                "WHERE headword = ? AND source = 'ejdict' AND is_phrase = 1 "
                "ORDER BY sense_order LIMIT 1",
                (hw,),
            ).fetchone()
            if ej_row:
                ja_g = (ej_row["ja_gloss"] or "").strip()
                if ja_g and 1 <= len(ja_g) <= 60 and not _EJDICT_ENCYC_RE.search(ja_g):
                    res = {"phrase": hw, "ja": ja_g, "en": "", "source": "ejdict_idiom"}

        with self._meta_lock:
            self._idiom_ngram_cache[cache_key] = res
        return res

    def get_cefr(self, headword: str, pos: str | None = None) -> tuple[str, str]:
        """
        CEFR レベル (A1..C2 or unknown) と判定ソース名を返す。
        優先順: CEFR-J / Octanove (POS一致) -> CEFR-J / NGSL (ANY) -> wordfreq 近似
        """
        hw = headword.strip().lower()
        if self.available and hw:
            conn = self._conn()
            if pos:
                row = conn.execute(
                    "SELECT cefr, source FROM cefr_levels WHERE headword = ? AND pos = ? LIMIT 1",
                    (hw, pos),
                ).fetchone()
                if row:
                    return row["cefr"], row["source"]
            row = conn.execute(
                "SELECT cefr, source FROM cefr_levels WHERE headword = ? AND pos = 'ANY' LIMIT 1",
                (hw,),
            ).fetchone()
            if row:
                return row["cefr"], row["source"]

        freq = _en_freq(hw)
        if freq >= 5.5: return "A1", "wordfreq"
        if freq >= 4.7: return "A2", "wordfreq"
        if freq >= 3.9: return "B1", "wordfreq"
        if freq >= 3.1: return "B2", "wordfreq"
        if freq >= 2.2: return "C1", "wordfreq"
        if freq > 0:    return "C2", "wordfreq"
        return "unknown", "none"

    def lookup_by_source(self, headword: str, pos: str | None = None, limit: int = 3) -> dict[str, list[str]]:
        """評価スクリプト用: ソース別の訳候補を返す。"""
        out: dict[str, list[str]] = {}
        for src in ("wiktionary", "jmdict", "ngsl", "ejdict", "phrasal_curated"):
            items = self.lookup(headword, pos=pos, limit=limit, sources=(src,))
            out[src] = [it["ja"] for it in items]
        return out

    def get_curated_phrases(self) -> list[dict]:
        """PhraseMatcher 用の精選フレーズ一覧を返す (SQLite + TSV 最新オーバーレイ統合)。"""
        merged: dict[str, dict] = {}
        if self.available:
            rows = self._conn().execute(
                "SELECT DISTINCT headword, pos, ja_gloss FROM entries "
                "WHERE is_phrase = 1 AND source = 'phrasal_curated' "
                "ORDER BY LENGTH(headword) DESC"
            ).fetchall()
            for r in rows:
                hw = r["headword"]
                if hw not in merged:
                    merged[hw] = {"phrase": hw, "pos": r["pos"], "ja": r["ja_gloss"]}
        for hw, (pos, ja, _) in self._get_curated_overlay().items():
            if " " in hw:
                merged[hw] = {"phrase": hw, "pos": pos, "ja": ja}
        return sorted(merged.values(), key=lambda x: -len(x["phrase"]))

    def _has_table(self, table_name: str) -> bool:
        """旧バージョンの dict.sqlite でも落ちないようテーブル有無を確認する。"""
        if not self.available:
            return False
        if self._tables_cache is None:
            with self._meta_lock:
                if self._tables_cache is None:
                    rows = self._conn().execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                    self._tables_cache = {r["name"] for r in rows}
        return table_name in self._tables_cache

    def get_common_phrases_map(self) -> dict[str, dict]:
        """build_dict で自動抽出された常用熟語マップを O(1) 参照用にキャッシュして返す。"""
        if not self._has_table("common_phrases"):
            return {}
        if self._common_phrases_cache is None:
            with self._meta_lock:
                if self._common_phrases_cache is None:
                    rows = self._conn().execute(
                        "SELECT phrase, pos, ja_gloss, source FROM common_phrases"
                    ).fetchall()
                    self._common_phrases_cache = {
                        r["phrase"]: {
                            "phrase": r["phrase"],
                            "pos": r["pos"],
                            "ja": r["ja_gloss"],
                            "source": r["source"],
                        }
                        for r in rows
                    }
        return self._common_phrases_cache

    def get_pronunciation(self, headword: str) -> dict[str, str]:
        """見出し語の IPA 発音情報 (US / UK / general) を返す。"""
        hw = re.sub(r"\s+", " ", (headword or "").strip().lower())
        if not hw or not self._has_table("pronunciations"):
            return {}
        row = self._conn().execute(
            "SELECT ipa_us, ipa_uk, ipa FROM pronunciations WHERE headword = ? LIMIT 1",
            (hw,),
        ).fetchone()
        if not row:
            return {}
        return {
            "ipa_us": row["ipa_us"] or "",
            "ipa_uk": row["ipa_uk"] or "",
            "ipa": row["ipa"] or row["ipa_us"] or row["ipa_uk"] or "",
        }

    def get_word_relations(self, headword: str) -> dict[str, list[str]]:
        """Wiktionary 由来の派生語・関連語・親見出しリンクを返す。"""
        hw = (headword or "").strip().lower()
        out: dict[str, list[str]] = {"derived": [], "related": [], "parents": []}
        if not hw or not self._has_table("word_relations"):
            return out
        conn = self._conn()
        seen_d: set[str] = set()
        seen_r: set[str] = set()
        seen_p: set[str] = set()
        for r in conn.execute(
            "SELECT related, rel_type FROM word_relations WHERE headword = ?",
            (hw,),
        ).fetchall():
            w, t = r["related"], r["rel_type"]
            if t == "derived" and w not in seen_d:
                seen_d.add(w)
                out["derived"].append(w)
            elif t == "related" and w not in seen_r:
                seen_r.add(w)
                out["related"].append(w)
        for r in conn.execute(
            "SELECT headword, rel_type FROM word_relations WHERE related = ?",
            (hw,),
        ).fetchall():
            w, t = r["headword"], r["rel_type"]
            if t == "derived" and w not in seen_p:
                seen_p.add(w)
                out["parents"].append(w)
            elif t == "related" and w not in seen_r:
                seen_r.add(w)
                out["related"].append(w)
        return out

    def get_en_word(self, headword: str, pos: str | None = None) -> list[dict]:
        """日本語訳が無い派生語等も含めて en_words テーブルの英語定義を返す。"""
        hw = (headword or "").strip().lower()
        if not hw or not self._has_table("en_words"):
            return []
        rows = self._conn().execute(
            "SELECT pos, en_gloss, is_rare FROM en_words WHERE headword = ? ORDER BY is_rare ASC, pos ASC",
            (hw,),
        ).fetchall()
        items = [{"pos": r["pos"], "en": r["en_gloss"], "is_rare": bool(r["is_rare"])} for r in rows]
        if pos:
            items.sort(key=lambda x: (0 if x["pos"] == pos else 1, x["is_rare"]))
        return items

    def word_exists_any(self, headword: str) -> bool:
        """entries / en_words / cefr_levels のいずれかに見出しが存在するかを高速判定する。"""
        hw = (headword or "").strip().lower()
        if not hw or not self.available:
            return False
        cached = self._exists_cache.get(hw)
        if cached is not None:
            return cached
        conn = self._conn()
        found = bool(
            conn.execute("SELECT 1 FROM entries WHERE headword = ? LIMIT 1", (hw,)).fetchone()
            or (self._has_table("en_words") and conn.execute("SELECT 1 FROM en_words WHERE headword = ? LIMIT 1", (hw,)).fetchone())
            or conn.execute("SELECT 1 FROM cefr_levels WHERE headword = ? LIMIT 1", (hw,)).fetchone()
            or (" " in hw and self.lookup_phrase(hw) is not None)
        )
        with self._meta_lock:
            if len(self._exists_cache) > 65536:
                self._exists_cache.clear()
            self._exists_cache[hw] = found
        return found

    def filter_existing_words(self, words: list[str] | set[str] | tuple[str, ...]) -> set[str]:
        """複数候補語について entries / en_words / cefr_levels に実在する語集合を一括で返す。"""
        if not self.available or not words:
            return set()
        normed = list(dict.fromkeys((w or "").strip().lower() for w in words if (w or "").strip()))
        if not normed:
            return set()

        result: set[str] = set()
        missing: list[str] = []
        for w in normed:
            c = self._exists_cache.get(w)
            if c is True:
                result.add(w)
            elif c is None:
                missing.append(w)

        if not missing:
            return result

        conn = self._conn()
        has_en = self._has_table("en_words")
        found_missing: set[str] = set()
        for start in range(0, len(missing), 200):
            chunk = missing[start:start + 200]
            rem = set(chunk)
            for tbl in (("entries", "en_words", "cefr_levels") if has_en else ("entries", "cefr_levels")):
                if not rem:
                    break
                rem_list = list(rem)
                ph = ",".join("?" for _ in rem_list)
                rows = conn.execute(
                    f"SELECT DISTINCT headword FROM {tbl} WHERE headword IN ({ph})",
                    rem_list,
                ).fetchall()
                for r in rows:
                    hw = r["headword"]
                    found_missing.add(hw)
                    rem.discard(hw)

        with self._meta_lock:
            if len(self._exists_cache) > 65536:
                self._exists_cache.clear()
            for w in missing:
                self._exists_cache[w] = (w in found_missing)

        return result | found_missing

    def suggest_headwords(self, prefix: str, limit: int = 12) -> list[dict]:
        """前方一致インクリメンタル検索用の見出し候補 (最大 limit 件) を返す。"""
        q = re.sub(r"\s+", " ", (prefix or "").strip().lower())
        q = re.sub(r"[^a-z0-9'\- ]", "", q)
        if not q or not self.available:
            return []
        upper = q[:-1] + chr(ord(q[-1]) + 1)
        conn = self._conn()

        candidates: dict[str, dict] = {}
        cefr_rows = conn.execute(
            "SELECT headword, cefr FROM cefr_levels WHERE headword >= ? AND headword < ? LIMIT 80",
            (q, upper),
        ).fetchall()
        for r in cefr_rows:
            hw = r["headword"]
            if hw not in candidates or CEFR_ORDER.get(r["cefr"], 9) < CEFR_ORDER.get(candidates[hw]["cefr"], 9):
                candidates[hw] = {"word": hw, "cefr": r["cefr"], "in_entries": False}

        entry_rows = conn.execute(
            "SELECT DISTINCT headword FROM entries WHERE headword >= ? AND headword < ? LIMIT 120",
            (q, upper),
        ).fetchall()
        for r in entry_rows:
            hw = r["headword"]
            c = candidates.setdefault(hw, {"word": hw, "cefr": "", "in_entries": True})
            c["in_entries"] = True

        if len(candidates) < limit and self._has_table("en_words"):
            en_rows = conn.execute(
                "SELECT DISTINCT headword FROM en_words WHERE headword >= ? AND headword < ? LIMIT 50",
                (q, upper),
            ).fetchall()
            for r in en_rows:
                hw = r["headword"]
                if hw not in candidates:
                    candidates[hw] = {"word": hw, "cefr": "", "in_entries": False}

        ranked = sorted(
            candidates.values(),
            key=lambda c: (
                0 if c["word"] == q else 1,
                0 if (" " not in c["word"] or " " in q) else 1,
                0 if c.get("in_entries") else 1,
                -_en_freq(c["word"]),
                CEFR_ORDER.get(c["cefr"], 9),
                len(c["word"]),
                c["word"],
            ),
        )[:limit]

        out: list[dict] = []
        for c in ranked:
            hw = c["word"]
            cefr = c["cefr"]
            if not cefr:
                cefr, _ = self.get_cefr(hw)
            ja, _ = self.lookup_summary(hw, max_items=2)
            if not ja:
                en_items = self.get_en_word(hw)
                if en_items:
                    ja = en_items[0]["en"][:60]
            out.append({
                "word": hw,
                "cefr": cefr,
                "ja": ja,
            })
        return out

    def lookup_by_pos(self, headword: str, limit_per_pos: int = 4) -> dict[str, list[dict]]:
        """品詞ごとに日本語訳・英語定義を整理して返す (単体辞書画面向け)。"""
        hw = re.sub(r"\s+", " ", (headword or "").strip().lower())
        if not hw or not self.available:
            return {}
        conn = self._conn()
        rows = conn.execute(
            """
            SELECT pos, ja_gloss, en_gloss, source, priority, sense_order
            FROM entries
            WHERE headword = ?
            ORDER BY priority ASC, sense_order ASC
            LIMIT 80
            """,
            (hw,),
        ).fetchall()

        grouped: dict[str, list[dict]] = {}
        seen_ja_per_pos: dict[str, set[str]] = {}
        for r in rows:
            p = r["pos"] or "OTHER"
            ja = r["ja_gloss"]
            seen = seen_ja_per_pos.setdefault(p, set())
            if ja in seen:
                continue
            bucket = grouped.setdefault(p, [])
            if len(bucket) >= limit_per_pos:
                continue
            seen.add(ja)
            bucket.append({
                "ja": ja,
                "en": r["en_gloss"] or "",
                "source": r["source"],
                "is_rare": False,
            })

        # en_words の英語定義を補強 (日本語訳が無い品詞や英語定義の補完)
        en_items = self.get_en_word(hw)
        for it in en_items:
            p = it["pos"] or "OTHER"
            if p not in grouped:
                grouped[p] = [{
                    "ja": "",
                    "en": it["en"],
                    "source": "wiktionary_en",
                    "is_rare": it["is_rare"],
                }]
            else:
                for entry in grouped[p]:
                    if not entry["en"]:
                        entry["en"] = it["en"]
                        break

        # 熟語・句動詞・コロケーション (スペース含む表現) は curated/phrase_catalog からも補完
        if " " in hw:
            ph = self.lookup_phrase(hw)
            if ph and (ph.get("ja") or ph.get("en")):
                ph_pos = (ph.get("pos") or "PHRASE").upper()
                ph_ja = (ph.get("ja") or "").strip()
                ph_en = (ph.get("en") or "").strip()
                existing = seen_ja_per_pos.setdefault(ph_pos, set())
                bucket = grouped.setdefault(ph_pos, [])
                if ph_ja and ph_ja not in existing:
                    existing.add(ph_ja)
                    item = {"ja": ph_ja, "en": ph_en, "source": ph.get("source", "phrase"), "is_rare": False}
                    if ph.get("source") in ("phrasal_curated", "common_phrases"):
                        bucket.insert(0, item)
                    else:
                        bucket.append(item)
                elif not ph_ja and ph_en and not bucket:
                    bucket.append({"ja": "", "en": ph_en, "source": ph.get("source", "phrase"), "is_rare": False})

        return grouped

    def query_phrase_candidates(self, word: str, limit: int = 120) -> dict[str, list[dict]]:
        """指定単語を含む句動詞・イディオム・連語候補を SQLite + RAM 精選キャッシュから取得する。"""
        w = (word or "").strip().lower()
        res: dict[str, list[dict]] = {"curated": [], "catalog": [], "entries": []}
        if not w:
            return res

        cache_key = (w, int(limit))
        if self.available:
            with self._meta_lock:
                cached = self._phrase_cand_cache.get(cache_key)
            if cached is not None:
                return cached

        # 1) 精選フレーズは RAM キャッシュから即時走査 (SQLite LIKE スキャンを回避)
        for ph, (pos, ja, _) in self._get_curated_overlay().items():
            if " " in ph and w in ph:
                res["curated"].append({
                    "phrase": ph,
                    "pos": pos or "PHRASE",
                    "ja": ja,
                    "en": "",
                    "source": "phrasal_curated",
                })
                if len(res["curated"]) >= limit:
                    break

        if not self.available:
            return res
        like_pat = f"%{w}%"
        conn = self._conn()

        for r in conn.execute(
            "SELECT phrase, pos, en_gloss, kind FROM phrase_catalog WHERE phrase LIKE ? LIMIT ?",
            (like_pat, limit),
        ).fetchall():
            res["catalog"].append({"phrase": r["phrase"], "pos": r["pos"] or "PHRASE", "ja": "", "en": r["en_gloss"], "kind": r["kind"], "source": "phrase_catalog"})

        for r in conn.execute(
            """
            SELECT headword, pos, ja_gloss, en_gloss, source, MIN(priority) AS mp, MIN(sense_order) AS ms
            FROM entries
            WHERE is_phrase = 1 AND headword LIKE ? AND source IN ('wiktionary', 'jmdict', 'ejdict')
            GROUP BY headword
            ORDER BY mp ASC, ms ASC
            LIMIT ?
            """,
            (like_pat, limit),
        ).fetchall():
            res["entries"].append({
                "phrase": r["headword"],
                "pos": r["pos"] or "PHRASE",
                "ja": r["ja_gloss"],
                "en": r["en_gloss"] or "",
                "source": r["source"],
                "priority": r["mp"],
                "sense_order": r["ms"],
            })
        with self._meta_lock:
            if len(self._phrase_cand_cache) >= 512:
                self._phrase_cand_cache.pop(next(iter(self._phrase_cand_cache)))
            self._phrase_cand_cache[cache_key] = res
        return res

    def stats(self) -> dict:
        if self._stats_cache is not None:
            return self._stats_cache
        if not self.available:
            return {"available": False}
        conn = self._conn()
        total = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        cefr_cnt = conn.execute("SELECT COUNT(DISTINCT headword) FROM cefr_levels").fetchone()[0]
        self._stats_cache = {
            "available": True,
            "path": str(self.db_path),
            "entries": total,
            "cefr_headwords": cefr_cnt,
        }
        return self._stats_cache


_singleton: DictionaryDB | None = None


def get_dict() -> DictionaryDB:
    global _singleton
    if _singleton is None:
        _singleton = DictionaryDB()
    return _singleton
