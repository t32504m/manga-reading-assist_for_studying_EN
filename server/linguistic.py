"""
タスク C: 古典的言語解析モジュール (100%決定的・再現性100%・LLM不使用)

spaCy の依存構造木 (dep_)・品詞 (pos_)・形態素特徴 (morph) と
ローカル辞書 / パターン DB を組み合わせ、以下4つを決定的に解析する:

  1. イディオム・句動詞・定型表現 (extract_expressions)
     - テンプレート型 (risk one's life, live up to one's expectations 等)
     - レンマベース PhraseMatcher (精選イディオム + 3語句動詞 + 助動詞相当表現)
     - 依存構造ベース句動詞 (目的語挟み込み freak us out 等も捕捉)
  2. コロケーション (extract_collocations)
     - 依存構造ペア (VERB+dobj, ADJ+NOUN, ADV+VERB/ADJ, VERB+prep+pobj)
     - 精選コロケーション辞書 (collocations.tsv) 照合
  3. チャンク分割 / スラッシュリーディング (split_chunks)
     - 依存構造木の句・節境界に基づく意味のかたまり分割 + 役割ラベル付与
  4. 文法解説 (explain_grammar)
     - 主要 18 文法パターンを morph + 依存木ルールで高精度検出し定型解説を付与
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

SERVER_DIR = Path(__file__).resolve().parent
DATA_DIR = SERVER_DIR / "data"
COLLOCATIONS_PATH = DATA_DIR / "collocations.tsv"

# 句動詞・前置詞動詞を構成する不変化詞・前置詞
_PHRASAL_PARTICLES = {
    "up", "out", "off", "down", "in", "on", "away", "back", "over",
    "through", "around", "along", "across", "about", "apart", "aside",
    "past", "by", "forward", "under", "onto", "upon", "into", "after",
    "for", "with", "from", "to", "of", "at", "against", "without",
    "ahead", "behind", "together", "do",
}

# 汎用 SQLite N-gram イディオム検索の誤爆抑止セット
_EDGE_FUNC_WORDS = {
    "the", "a", "an", "to", "of", "and", "or", "but", "that", "which", "who",
    "whom", "whose", "is", "are", "was", "were", "be", "been", "being",
    "my", "your", "his", "her", "its", "our", "their", "this", "these", "those",
    "i", "you", "he", "she", "we", "they", "it", "me", "him", "us", "them",
    "not", "n't", "do", "does", "did", "have", "has", "had",
    "will", "would", "can", "could", "shall", "should", "may", "might", "must",
}
_LEADING_PREP_OK = {
    "in", "on", "at", "by", "for", "from", "out", "under", "off",
    "beyond", "behind", "against", "across", "over", "after", "before",
    "above", "below", "without", "within",
}
_ARTICLE_INSERT_PREPS = {"in", "on", "at", "by", "for", "from", "out", "under", "off"}
_MULTI_CONJ_PREV = {
    ("now", "that"), ("so", "that"), ("in", "that"), ("given", "that"),
    ("provided", "that"), ("seeing", "that"), ("except", "that"),
    ("even", "though"), ("even", "if"), ("as", "if"), ("as", "though"),
}
_TRANSITIVE_PREP_IDIOMS: dict[tuple[str, str], tuple[str, str]] = {
    ("force", "on"): ("force on", "〜を…に押し付ける / 強いる"),
    ("impose", "on"): ("impose on", "〜を…に課す / 押し付ける"),
    ("inflict", "on"): ("inflict on", "〜を…に負わせる / 加える"),
    ("blame", "on"): ("blame on", "〜を…のせいにする"),
    ("pin", "on"): ("pin on", "〜（罪など）を…になすりつける"),
    ("deprive", "of"): ("deprive of", "…から〜を奪う"),
    ("rob", "of"): ("rob of", "…から〜を奪う"),
    ("accuse", "of"): ("accuse of", "…を〜の罪で非難する"),
}

# 文字通りすぎる基本的な「動詞+前置詞」の誤爆抑止リスト (dep_ == prep / advmod 時のみ抑止)
_LITERAL_VERB_PREP_BLOCKLIST = {
    "go to", "go in", "go into", "go at", "come to", "come from", "come in",
    "be in", "be on", "be at", "be with", "be for", "be from", "be of", "be about", "be to",
    "have to", "want to", "need to", "try to", "like to", "love to",
    "start to", "begin to", "continue to", "seem to", "appear to", "use to",
    "look at", "listen to", "talk to", "speak to", "say to", "tell to",
    "give to", "send to", "bring to", "take to", "get to",
    "walk in", "walk into", "walk to", "walk along", "run to",
    "sit on", "sit in", "stand on", "stand in", "lie on",
    "live in", "live at", "stay in", "stay at", "work in", "work at",
    "wait for", "ask for", "ask about", "think about", "know about",
    "hear about", "talk about", "read about", "write about", "dream about",
    "care for", "belong to", "arrive at", "arrive in", "leave for",
    "return to", "move to", "lead to", "protect from", "save from", "keep in", "put in",
}

# テンプレート型イディオム (所有格スロット one's を許容)
# (pattern_list_for_spacy_Matcher, canonical_phrase, ja)
_TEMPLATE_IDIOMS: list[tuple[list[dict], str, str]] = [
    ([{"LEMMA": "risk"}, {"TAG": "PRP$"}, {"LEMMA": "life"}], "risk one's life", "命を懸ける"),
    ([{"LEMMA": "save"}, {"TAG": "PRP$"}, {"LEMMA": "life"}], "save one's life", "命を救う"),
    ([{"LEMMA": "lose"}, {"TAG": "PRP$"}, {"LEMMA": "life"}], "lose one's life", "命を落とす"),
    ([{"LEMMA": "lose"}, {"TAG": "PRP$"}, {"LEMMA": "mind"}], "lose one's mind", "正気を失う / 気が狂う"),
    ([{"LEMMA": "change"}, {"TAG": "PRP$"}, {"LEMMA": "mind"}], "change one's mind", "考えを変える"),
    ([{"LEMMA": "make"}, {"LOWER": "up"}, {"TAG": "PRP$"}, {"LEMMA": "mind"}], "make up one's mind", "決心する"),
    ([{"LEMMA": "live"}, {"LOWER": "up"}, {"LOWER": "to"}, {"TAG": "PRP$"}, {"LEMMA": "expectation"}], "live up to one's expectations", "期待に応える"),
    ([{"LEMMA": "do"}, {"TAG": "PRP$"}, {"LOWER": "best"}], "do one's best", "全力を尽くす"),
    ([{"LEMMA": "try"}, {"TAG": "PRP$"}, {"LOWER": "best"}], "try one's best", "ベストを尽くす"),
    ([{"LEMMA": "hold"}, {"TAG": "PRP$"}, {"LEMMA": "breath"}], "hold one's breath", "息を止める / 固唾を呑む"),
    ([{"LEMMA": "catch"}, {"TAG": "PRP$"}, {"LEMMA": "breath"}], "catch one's breath", "息を整える"),
    ([{"LEMMA": "keep"}, {"TAG": "PRP$"}, {"LEMMA": "word"}], "keep one's word", "約束を守る"),
    ([{"LEMMA": "take"}, {"TAG": "PRP$"}, {"LEMMA": "time"}], "take one's time", "ゆっくりやる / 時間をかける"),
    ([{"LEMMA": "behind"}, {"TAG": "PRP$"}, {"LEMMA": "back"}], "behind one's back", "陰で / こっそり"),
    ([{"LEMMA": "break"}, {"TAG": "PRP$"}, {"LEMMA": "heart"}], "break one's heart", "心を傷つける / 失恋させる"),
    ([{"LEMMA": "get"}, {"LOWER": "on"}, {"TAG": "PRP$"}, {"LEMMA": "nerve"}], "get on one's nerves", "イライラさせる / 神経に障る"),
    ([{"LEMMA": "lose"}, {"TAG": "PRP$"}, {"LEMMA": "temper"}], "lose one's temper", "キレる / かんしゃくを起こす"),
    ([{"LEMMA": "push"}, {"TAG": "PRP$"}, {"LEMMA": "luck"}], "push one's luck", "調子に乗る / 運を試しすぎる"),
    ([{"LEMMA": "speak"}, {"TAG": "PRP$"}, {"LEMMA": "mind"}], "speak one's mind", "本音を言う"),
    ([{"LEMMA": "put"}, {"LOWER": "an"}, {"LOWER": "end"}, {"LOWER": "to"}], "put an end to", "〜に終止符を打つ / 〜を終わらせる"),
    ([{"LEMMA": "get"}, {"LOWER": "out"}, {"LOWER": "of"}, {"LOWER": "hand"}], "get out of hand", "手に負えなくなる / 制御不能になる"),
    ([{"LEMMA": "think"}, {"LOWER": "better"}, {"LOWER": "of"}], "think better of", "〜を見直す / 考え直す"),
    ([{"LEMMA": "think"}, {"LOWER": "highly"}, {"LOWER": "of"}], "think highly of", "〜を高く評価する"),
    ([{"LEMMA": "be"}, {"LOWER": {"IN": ["not", "n't"]}, "OP": "?"}, {"LOWER": "meant"}, {"LOWER": "to"}], "be meant to", "〜することになっている / 〜するように作られている"),
    ([{"LEMMA": "be"}, {"LOWER": {"IN": ["not", "n't"]}, "OP": "?"}, {"LOWER": "supposed"}, {"LOWER": "to"}], "be supposed to", "〜することになっている / 〜のはずだ"),
    ([{"LEMMA": "be"}, {"LOWER": {"IN": ["not", "n't"]}, "OP": "?"}, {"LOWER": "about"}, {"LOWER": "to"}], "be about to", "まさに〜しようとしている"),
    ([{"LEMMA": "be"}, {"LOWER": {"IN": ["not", "n't"]}, "OP": "?"}, {"LOWER": "bound"}, {"LOWER": "to"}], "be bound to", "きっと〜する / 必ず〜する"),
    ([{"LEMMA": "be"}, {"LOWER": {"IN": ["not", "n't"]}, "OP": "?"}, {"LOWER": "willing"}, {"LOWER": "to"}], "be willing to", "喜んで〜する"),
    ([{"LEMMA": "be"}, {"LOWER": {"IN": ["not", "n't"]}, "OP": "?"}, {"LOWER": "likely"}, {"LOWER": "to"}], "be likely to", "〜しそうだ"),
    ([{"LOWER": "what"}, {"LOWER": "'s"}, {"LOWER": "done"}, {"LOWER": "is"}, {"LOWER": "done"}], "what's done is done", "済んだことは仕方ない"),
    ([{"LOWER": "what"}, {"LOWER": "is"}, {"LOWER": "done"}, {"LOWER": "is"}, {"LOWER": "done"}], "what's done is done", "済んだことは仕方ない"),
]

# キャッシュされた Matcher / PhraseMatcher / コロケーション辞書
_template_matcher = None
_phrase_matcher = None
_phrase_ja_map: dict[str, str] = {}
_colloc_db: dict[tuple[str, str, str], tuple[str, str]] | None = None
_colloc_displays: set[str] | None = None


def _get_colloc_db() -> dict[tuple[str, str, str], tuple[str, str]]:
    global _colloc_db, _colloc_displays
    if _colloc_db is not None:
        return _colloc_db
    db: dict[tuple[str, str, str], tuple[str, str]] = {}
    displays: set[str] = set()
    if COLLOCATIONS_PATH.exists():
        with open(COLLOCATIONS_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) < 5:
                    continue
                ptype, head, child, display, ja = (p.strip() for p in parts[:5])
                db[(ptype, head.lower(), child.lower())] = (display, ja)
                displays.add(display.lower())
    _colloc_db = db
    _colloc_displays = displays
    return _colloc_db


def _is_curated_collocation_span(span, phrase_lower: str) -> bool:
    """2語表現が collocations.tsv (AN/VO/AV) の管轄なら True を返し重複・横取りを防ぐ。"""
    colloc_db = _get_colloc_db()
    if _colloc_displays and phrase_lower in _colloc_displays:
        return True
    if len(span) != 2:
        return False
    t0, t1 = span[0], span[1]
    l0, l1 = t0.lemma_.lower(), t1.lemma_.lower()
    w0, w1 = t0.lower_, t1.lower_
    return (
        ("AN", l1, l0) in colloc_db
        or ("AN", l1, w0) in colloc_db
        or ("VO", l0, l1) in colloc_db
        or ("AV", l1, l0) in colloc_db
        or ("AV", w1, l0) in colloc_db
    )


def _ensure_matchers(nlp) -> tuple[Any, Any, dict[str, str]]:
    global _template_matcher, _phrase_matcher, _phrase_ja_map
    if _template_matcher is not None and _phrase_matcher is not None:
        return _template_matcher, _phrase_matcher, _phrase_ja_map

    from spacy.matcher import Matcher, PhraseMatcher
    from dictionary import get_dict

    tm = Matcher(nlp.vocab)
    for idx, (pat, canon, ja) in enumerate(_TEMPLATE_IDIOMS):
        tm.add(f"TMPL_{idx}", [pat])

    pm = PhraseMatcher(nlp.vocab, attr="LEMMA")
    ja_map: dict[str, str] = {}
    db = get_dict()

    # 精選イディオム・句動詞 (idioms_curated.tsv / phrasal_verbs.tsv)
    # テンプレート側で one's 展開するものはスキップして重複を避ける
    curated = db.get_curated_phrases() if db.available else []
    # フォールバック: dict.sqlite が無い場合は TSV を直接読む
    if not curated:
        for fname in ("idioms_curated.tsv", "phrasal_verbs.tsv"):
            p = DATA_DIR / fname
            if p.exists():
                with open(p, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#"):
                            continue
                        parts = line.split("\t")
                        if len(parts) >= 2:
                            curated.append({"phrase": parts[0].strip().lower(), "ja": parts[1].strip()})

    # 2語句動詞 (give up 等) は依存構造で拾う方が目的語挟み込み対応＋誤爆防止で優れるため、
    # PhraseMatcher には「3語以上の表現」または「動詞+小詞以外の定型表現」を登録する
    _SKIP_SINGLE_PAT = {"one's", "be meant to", "be supposed to", "be about to", "be bound to", "be willing to", "be likely to"}
    patterns_by_key: dict[str, list] = {}
    for item in curated:
        ph = item["phrase"]
        ja = item["ja"]
        if not ph or "one's" in ph or ph in _SKIP_SINGLE_PAT:
            continue
        words = ph.split()
        if len(words) < 2:
            continue
        if ph in _LITERAL_VERB_PREP_BLOCKLIST:
            continue
        # 単純な2語句動詞 (verb + particle) は依存構造検出に任せる
        # ただし come on, shut up, manage to, tend to 等 (to不定詞を取るものや定型表現) は PhraseMatcher にも入れる
        if len(words) == 2 and words[1] in _PHRASAL_PARTICLES and words[1] != "to" and item.get("pos") == "VERB":
            continue
        ja_map[ph] = ja
        patterns_by_key[ph] = [nlp.make_doc(ph)]

    # Lemma マッチさせるためパイプラインの lemmatizer を通した doc を登録
    if patterns_by_key:
        phrases = list(patterns_by_key.keys())
        docs = list(nlp.pipe(phrases, disable=["ner", "parser"]))
        for ph, d in zip(phrases, docs):
            pm.add(ph, [d])

    _template_matcher = tm
    _phrase_matcher = pm
    _phrase_ja_map = ja_map
    return _template_matcher, _phrase_matcher, _phrase_ja_map


def preload_matchers(nlp) -> None:
    """サーバー起動時に Matcher / PhraseMatcher を事前構築する。"""
    _ensure_matchers(nlp)
    _get_colloc_db()


def recover_mistagged_verbs(doc, db=None) -> dict[int, dict[str, Any]]:
    """
    長い前置詞句（特にハイフン複合語を含む "in my day-to-day forces ..." 等）の直後で
    en_core_web_sm が三人称単数の他動詞を NOUN/NNS (dep_=pobj) に誤吸収したケースを
    依存木＋辞書動詞義チェックで高精度に復元する。
    """
    if len(doc) < 4:
        return {}
    if db is None:
        from dictionary import get_dict
        db = get_dict()

    recovered: dict[int, dict[str, Any]] = {}
    for t in doc:
        if t.pos_ != "NOUN" or t.tag_ != "NNS" or t.dep_ != "pobj":
            continue
        prep = t.head
        if prep.pos_ != "ADP" or prep.i >= t.i:
            continue
        subj = prep.head
        if subj.pos_ not in ("PRON", "NOUN", "PROPN") or subj.dep_ in ("nsubj", "nsubjpass"):
            continue
        if any(c.pos_ in ("VERB", "AUX") and c.dep_ not in ("relcl", "advcl", "acl") for c in subj.children):
            continue

        has_hyph_or_noun = any(doc[k].tag_ == "HYPH" for k in range(prep.i + 1, t.i)) or any(
            c.pos_ in ("NOUN", "PROPN") and c.i < t.i for c in t.subtree
        )
        if not has_hyph_or_noun:
            continue

        if t.i + 1 >= len(doc) or doc[t.i + 1].is_punct:
            continue
        obj_tok = next(
            (
                cand for cand in doc
                if cand.i > t.i
                and cand.dep_ in ("appos", "npadvmod", "nmod", "dobj")
                and cand.head.i in (subj.i, t.i)
                and min(x.i for x in cand.subtree) == t.i + 1
            ),
            None,
        )
        if obj_tok is None:
            continue

        lemma = t.lemma_.lower()
        if getattr(db, "available", False) and not db.lookup(lemma, pos="VERB", limit=1):
            continue

        recovered[t.i] = {"subj": subj, "verb": t, "obj": obj_tok}

    return recovered


# ============================================================
# 1. イディオム・句動詞・定型表現の抽出
# ============================================================

def extract_expressions(doc, nlp) -> tuple[list[dict], set[int], list[tuple[int, int]]]:
    """
    イディオム・定型表現・句動詞を最長一致優先で抽出する。
    戻り値:
      - expressions: [{"phrase": str, "surface": str, "ja": str, "kind": "idiom"|"phrasal", "start": int, "end": int, "source": str}]
      - consumed_tokens: 単語リストから除外すべきトークン index の集合
      - protected_spans: チャンク分割で内部を切ってはいけない (start, end) スパン一覧
    """
    from dictionary import get_dict
    db = get_dict()
    tm, pm, ja_map = _ensure_matchers(nlp)
    recovered_verbs = recover_mistagged_verbs(doc, db)

    candidates: list[dict] = []

    # (A) テンプレート型イディオム (所有格スロット等)
    for match_id, start, end in tm(doc):
        name = nlp.vocab.strings[match_id]
        idx = int(name.split("_", 1)[1])
        _, canon, ja = _TEMPLATE_IDIOMS[idx]
        candidates.append({
            "phrase": canon,
            "surface": doc[start:end].text,
            "ja": ja,
            "kind": "idiom",
            "start": start,
            "end": end,
            "priority": 1,
            "source": "template_idiom",
            "token_indices": set(range(start, end)),
        })

    # (B) レンマベース PhraseMatcher (定型口語・慣用句・3語表現)
    for match_id, start, end in pm(doc):
        ph = nlp.vocab.strings[match_id]
        ja = ja_map.get(ph, "")
        # 誤爆ガード: "for nothing" 等はそのままOK、"have to" や "used to" は文法解説に任せるか表現にも残す
        candidates.append({
            "phrase": ph,
            "surface": doc[start:end].text,
            "ja": ja,
            "kind": "idiom",
            "start": start,
            "end": end,
            "priority": 2,
            "source": "curated_idiom",
            "token_indices": set(range(start, end)),
        })

    # (B2) 前置詞 + 冠詞 (the/a/an) 挟み込みイディオム正規化照合 (例: "in the plain sight" -> "in plain sight")
    n_doc = len(doc)
    for start in range(n_doc - 3):
        t0 = doc[start]
        t1 = doc[start + 1]
        if t0.lower_ not in _ARTICLE_INSERT_PREPS or t1.lower_ not in ("the", "a", "an"):
            continue
        span = doc[start:start + 4]
        if any(t.is_punct or t.is_space for t in span):
            continue
        for stripped in (
            f"{t0.lower_} {doc[start + 2].lower_} {doc[start + 3].lower_}",
            f"{t0.lemma_.lower()} {doc[start + 2].lemma_.lower()} {doc[start + 3].lemma_.lower()}",
        ):
            if stripped in ja_map:
                candidates.append({
                    "phrase": stripped,
                    "surface": span.text,
                    "ja": ja_map[stripped],
                    "kind": "idiom",
                    "start": start,
                    "end": start + 4,
                    "priority": 2,
                    "source": "curated_idiom",
                    "token_indices": set(range(start, start + 4)),
                })
                break

    # (C) 依存構造ベースの句動詞 (3語句動詞優先 -> 2語句動詞; 目的語挟み込みも捕捉)
    for token in doc:
        is_recovered_v = token.i in recovered_verbs
        prt_children = [c for c in token.children if c.dep_ == "prt"]
        is_root_imp = (
            token.i == 0
            and token.dep_ == "ROOT"
            and token.pos_ in ("NOUN", "PROPN")
        )
        if token.pos_ != "VERB" and not is_recovered_v:
            # 長い関係詞節の後や文頭命令文 ("Stick to...", "Power up") で動詞が NOUN/PROPN 誤タグされた場合を救済
            if not prt_children and not is_root_imp:
                continue

        v_lem = token.lemma_.lower() if (token.pos_ == "VERB" or is_recovered_v) else token.lower_

        # (C0) 目的語を挟む他動詞+前置詞定型表現 ("force X on Y", "deprive X of Y" 等)
        obj_heads = [c for c in token.children if c.dep_ == "dobj"]
        if is_recovered_v:
            obj_heads.append(recovered_verbs[token.i]["obj"])
        seen_prep_ids: set[int] = set()
        trans_prep_cands = []
        for parent_cand in [token] + obj_heads:
            for pc in parent_cand.children:
                if (
                    pc.dep_ == "prep"
                    and token.i < pc.i <= token.i + 6
                    and pc.i not in seen_prep_ids
                    and any(gc.dep_ == "pobj" for gc in pc.children)
                ):
                    seen_prep_ids.add(pc.i)
                    trans_prep_cands.append(pc)
        for pc in trans_prep_cands:
            t_spec = _TRANSITIVE_PREP_IDIOMS.get((v_lem, pc.lower_))
            if t_spec:
                ph_key, ph_ja = t_spec
                candidates.append({
                    "phrase": ph_key,
                    "surface": f"{token.text} ... {pc.text}" if pc.i - token.i > 1 else doc[token.i:pc.i + 1].text,
                    "ja": ph_ja,
                    "kind": "phrasal",
                    "start": token.i,
                    "end": pc.i + 1,
                    "priority": 3,
                    "source": "transitive_prep_curated",
                    "token_indices": {token.i, pc.i},
                })

        if is_recovered_v and not prt_children:
            continue

        adp_children = [
            c for c in token.children
            if c.pos_ in ("ADP", "ADV") and c.dep_ in ("prep", "advmod")
        ]
        verb_lemma = v_lem

        # 3語句動詞 (例: give up on, live up to, run out of, talk him out of)
        p1_cands = list(dict.fromkeys(
            prt_children + [
                c for c in adp_children
                if c.i > token.i and (
                    c.dep_ == "advmod"
                    or any(gc.dep_ == "prep" for gc in c.children)
                    or (c.i + 1 < len(doc) and doc[c.i + 1].dep_ == "prep")
                )
            ]
        ))
        for p1 in p1_cands:
            p1_txt = p1.text.lower().strip(".,!?'\"")
            prep_cands = [
                c for c in list(token.children) + list(p1.children)
                if c.dep_ == "prep" and c.i > p1.i
            ]
            if p1.i + 1 < len(doc) and doc[p1.i + 1].dep_ == "prep" and doc[p1.i + 1] not in prep_cands:
                prep_cands.append(doc[p1.i + 1])
            for prep in prep_cands:
                p2_txt = prep.text.lower().strip(".,!?'\"")
                phrase3 = f"{verb_lemma} {p1_txt} {p2_txt}"
                hit3 = db.lookup_phrasal_verb(phrase3) if (db.available or p1.dep_ == "prt") else None
                if not hit3 and p1.dep_ == "prt" and db.available:
                    hit3 = db.lookup_phrase(phrase3)
                if hit3 and (hit3.get("ja") or hit3.get("en")):
                    if token.pos_ != "VERB" and hit3.get("source") != "phrasal_curated":
                        continue
                    idxs = {token.i, p1.i, prep.i}
                    candidates.append({
                        "phrase": phrase3,
                        "surface": f"{token.text} ... {p1.text} {prep.text}" if abs(p1.i - token.i) > 1 else doc[min(idxs):max(idxs)+1].text,
                        "ja": hit3.get("ja") or hit3.get("en", ""),
                        "kind": "phrasal",
                        "start": min(idxs),
                        "end": max(idxs) + 1,
                        "priority": 2,
                        "source": hit3.get("source", "dict"),
                        "token_indices": idxs,
                    })

        # 2語句動詞・前置詞動詞 (prt 常時 + Wiktionary/精選カタログの prep/advmod)
        verb_has_dobj = any(c.dep_ == "dobj" for c in token.children)
        for child in prt_children + adp_children:
            if child.i <= token.i:
                continue
            part = child.text.lower().strip(".,!?'\"")
            if part not in _PHRASAL_PARTICLES:
                continue
            phrase2 = f"{verb_lemma} {part}"
            if child.dep_ == "prt":
                hit = db.lookup_phrasal_verb(phrase2) or (db.lookup_phrase(phrase2) if db.available else None)
                if token.pos_ != "VERB" and not (hit and (hit.get("ja") or hit.get("en"))):
                    continue
                ja = (hit.get("ja") or hit.get("en", "")) if hit else ""
                src = hit.get("source", "") if hit else ""
            else:
                # 誤爆防止: "breaking the silence in the room" のように dobj の後ろに付く場所前置詞句を句動詞にしない
                if child.dep_ == "prep" and verb_has_dobj and child.i > token.i + 1:
                    continue
                if phrase2 in _LITERAL_VERB_PREP_BLOCKLIST:
                    continue
                # VN_P コロケーション ("burst into flames", "fall into a trap" 等) が成立するなら上位のコロケーション側へ譲る
                colloc_db_c = _get_colloc_db()
                if any(
                    ("VN_P", phrase2, pobj.lemma_.lower()) in colloc_db_c
                    for pobj in child.children
                    if pobj.dep_ == "pobj" and pobj.pos_ == "NOUN"
                ):
                    continue
                hit = db.lookup_phrasal_verb(phrase2)
                if not (hit and (hit.get("ja") or hit.get("en"))):
                    continue
                if token.pos_ != "VERB" and hit.get("source") != "phrasal_curated":
                    continue
                ja = hit.get("ja") or hit.get("en", "")
                src = hit.get("source", "")
            idxs = {token.i, child.i}
            candidates.append({
                "phrase": phrase2,
                "surface": f"{token.text} ... {child.text}" if abs(child.i - token.i) > 1 else doc[min(idxs):max(idxs)+1].text,
                "ja": ja,
                "kind": "phrasal",
                "start": min(idxs),
                "end": max(idxs) + 1,
                "priority": 3,
                "source": src,
                "token_indices": idxs,
            })

        # (D) 汎用構造: 動詞 + 再帰代名詞 (push yourself -> push oneself 等を辞書から自動照合)
        if token.pos_ == "VERB" and db.available:
            for child in token.children:
                if child.dep_ == "dobj" and child.lower_ in (
                    "myself", "yourself", "himself", "herself", "itself", "ourselves", "yourselves", "themselves"
                ):
                    v_lem = token.lemma_.lower()
                    hit_ref = db.lookup_phrase(f"{v_lem} {child.lower_}") or db.lookup_phrase(f"{v_lem} oneself")
                    if hit_ref and (hit_ref.get("ja") or hit_ref.get("en")):
                        idxs = {token.i, child.i}
                        candidates.append({
                            "phrase": f"{v_lem} oneself",
                            "surface": doc[min(idxs):max(idxs)+1].text,
                            "ja": hit_ref.get("ja") or hit_ref.get("en", ""),
                            "kind": "idiom",
                            "start": min(idxs),
                            "end": max(idxs) + 1,
                            "priority": 3,
                            "source": hit_ref.get("source", "dict"),
                            "token_indices": idxs,
                        })

    # (E) 汎用 SQLite 常用熟語・N-gram イディオムスキャン (4 -> 3 -> 2 語)
    if db.available and n_doc >= 2:
        common_phrases_map = db.get_common_phrases_map()
        for n_gram in (4, 3, 2):
            for start in range(n_doc - n_gram + 1):
                span = doc[start:start + n_gram]
                if any(t.is_punct or t.is_space for t in span):
                    continue
                first_t, last_t = span[0], span[-1]
                first_l, last_l = first_t.lower_, last_t.lower_
                if last_l in _EDGE_FUNC_WORDS or (last_t.is_stop and last_t.pos_ == "ADP"):
                    continue
                if first_l in _EDGE_FUNC_WORDS and not (n_gram >= 4 and first_l in ("a", "an")):
                    continue
                if first_t.pos_ == "ADP" and not (n_gram >= 3 and first_l in _LEADING_PREP_OK):
                    continue
                if n_gram == 2 and first_t.is_stop and last_t.is_stop:
                    continue
                if not any((not t.is_stop) and t.pos_ in ("NOUN", "ADJ", "ADV", "VERB", "INTJ") for t in span):
                    continue

                surf_phrase = " ".join(t.lower_ for t in span)
                lemma_phrase = " ".join(t.lemma_.lower() for t in span)
                if _is_curated_collocation_span(span, surf_phrase):
                    continue

                # (E1) 自動マイニング済み常用熟語マップを O(1) で優先参照
                matched_common = False
                for cand_ph in (surf_phrase,) if surf_phrase == lemma_phrase else (surf_phrase, lemma_phrase):
                    cp = common_phrases_map.get(cand_ph)
                    if cp and cp.get("ja"):
                        candidates.append({
                            "phrase": cp["phrase"],
                            "surface": span.text,
                            "ja": cp["ja"],
                            "kind": "idiom",
                            "start": start,
                            "end": start + n_gram,
                            "priority": 4,
                            "source": cp.get("source", "common_phrases"),
                            "token_indices": set(range(start, start + n_gram)),
                        })
                        matched_common = True
                        break
                if matched_common:
                    continue

                all_propn = all(t.pos_ == "PROPN" for t in span)
                if n_gram == 2:
                    is_nc = (
                        (not all_propn)
                        and last_t.pos_ == "NOUN"
                        and all((not t.is_stop) and t.pos_ in ("ADJ", "NOUN") for t in span)
                    )
                else:
                    is_nc = (
                        (not all_propn)
                        and last_t.pos_ == "NOUN"
                        and all((not t.is_stop) or t.lower_ == "of" for t in span)
                    )

                for cand_ph in (surf_phrase,) if surf_phrase == lemma_phrase else (surf_phrase, lemma_phrase):
                    hit_ng = db.lookup_idiom_ngram(cand_ph, is_noun_compound=is_nc)
                    if hit_ng and (hit_ng.get("ja") or hit_ng.get("en")):
                        candidates.append({
                            "phrase": hit_ng["phrase"],
                            "surface": span.text,
                            "ja": hit_ng.get("ja") or hit_ng.get("en", ""),
                            "kind": "idiom",
                            "start": start,
                            "end": start + n_gram,
                            "priority": 4,
                            "source": hit_ng.get("source", "dict_idiom"),
                            "token_indices": set(range(start, start + n_gram)),
                        })
                        break

    # 最長一致 + 優先度順で重複解消 (例: "get out of hand" が "get out" を確実に抑える)
    candidates.sort(key=lambda c: (-len(c["token_indices"]), c["priority"], c["start"]))

    selected: list[dict] = []
    used_tokens: set[int] = set()
    seen_phrase: set[str] = set()
    protected_spans: list[tuple[int, int]] = []

    for c in candidates:
        if c["token_indices"] & used_tokens:
            continue
        if c["phrase"] in seen_phrase:
            continue
        seen_phrase.add(c["phrase"])
        used_tokens |= c["token_indices"]
        # 連続したスパンならチャンク保護対象に登録
        if len(c["token_indices"]) == (c["end"] - c["start"]) and c["end"] - c["start"] <= 6:
            protected_spans.append((c["start"], c["end"]))
        selected.append({
            "phrase": c["phrase"],
            "surface": c["surface"],
            "ja": c["ja"],
            "kind": c["kind"],
            "start": c["start"],
            "end": c["end"],
            "source": c["source"],
        })

    selected.sort(key=lambda x: x["start"])
    return selected, used_tokens, protected_spans


# ============================================================
# 2. コロケーション抽出 (依存構造ペア照合)
# ============================================================

def extract_collocations(doc, already_phrases: set[str] | None = None) -> list[dict]:
    """
    spaCy の依存構造ペア (VO / AN / AV / VN_P) を精選コロケーション辞書と照合する。
    語が離れて配置されていても (例: "risked your precious life") 依存木経由で正確に捕捉する。
    """
    colloc_db = _get_colloc_db()
    already = already_phrases or set()
    found: list[dict] = []
    seen: set[str] = set()

    def _add(display: str, ja: str, pattern: str, surface: str, token_idxs: set[int]):
        key = display.lower()
        # 既にイディオム/句動詞で上位表現 ("take advantage of", "pay attention to") が出ている場合は重複除外
        if key in seen or any(key == p or key in p for p in already):
            return
        seen.add(key)
        found.append({
            "collocation": display,
            "surface": surface,
            "ja": ja,
            "pattern": pattern,
            "token_indices": sorted(token_idxs),
        })

    for token in doc:
        # (1) VO: VERB + dobj NOUN (受動態 nsubjpass も対応: "a decision was made" -> make + decision)
        if token.pos_ == "VERB":
            v_lem = token.lemma_.lower()
            for child in token.children:
                if child.dep_ in ("dobj", "nsubjpass") and child.pos_ in ("NOUN", "PROPN"):
                    n_lem = child.lemma_.lower()
                    hit = colloc_db.get(("VO", v_lem, n_lem))
                    if hit:
                        _add(hit[0], hit[1], "V+O", f"{token.text} ... {child.text}", {token.i, child.i})

            # (4) VN_P: VERB + (prt) + prep + pobj NOUN (例: live up to expectations, burst into flames)
            prt_toks = [c for c in token.children if c.dep_ == "prt"]
            prts = [c.text.lower() for c in prt_toks]
            preps = [c for c in token.children if c.dep_ == "prep"]
            for p_child in prt_toks:
                preps.extend([c for c in p_child.children if c.dep_ == "prep"])
            for prep in preps:
                p_text = prep.text.lower()
                keys_to_try = [(f"{v_lem} {p_text}", None)] + [
                    (f"{v_lem} {pt.text.lower()} {p_text}", pt.i) for pt in prt_toks
                ]
                for pobj in prep.children:
                    if pobj.dep_ == "pobj" and pobj.pos_ == "NOUN":
                        n_lem = pobj.lemma_.lower()
                        for k, pt_i in keys_to_try:
                            hit = colloc_db.get(("VN_P", k, n_lem))
                            if hit:
                                idxs = {token.i, prep.i, pobj.i}
                                if pt_i is not None:
                                    idxs.add(pt_i)
                                _add(hit[0], hit[1], "V+P+N", f"{token.text} ... {prep.text} {pobj.text}", idxs)

        # (2) AN: NOUN + amod ADJ/VERB/NOUN (例: heavy rain, rippling strength, secret room)
        if token.pos_ == "NOUN":
            n_lem = token.lemma_.lower()
            for child in token.children:
                if child.dep_ == "amod" and child.pos_ in ("ADJ", "VERB", "NOUN"):
                    a_lem = child.lemma_.lower()
                    hit = colloc_db.get(("AN", n_lem, a_lem)) or colloc_db.get(("AN", n_lem, child.text.lower()))
                    if hit:
                        _add(hit[0], hit[1], "Adj+N", f"{child.text} {token.text}", {child.i, token.i})

        # (3) AV: VERB/ADJ + advmod ADV (例: think highly, horribly wounded, deeply sorry)
        if token.pos_ in ("VERB", "ADJ"):
            h_lem = token.lemma_.lower()
            for child in token.children:
                if child.dep_ == "advmod" and child.pos_ == "ADV":
                    adv_lem = child.lemma_.lower()
                    hit = colloc_db.get(("AV", h_lem, adv_lem)) or colloc_db.get(("AV", token.text.lower(), adv_lem))
                    if hit:
                        _add(hit[0], hit[1], "Adv+V/Adj", f"{child.text} {token.text}", {child.i, token.i})

    return found


# ============================================================
# 3. チャンク分割 (スラッシュリーディング)
# ============================================================

# 助動詞的に後続の "to + V" と強く結びつく動詞・形容詞 (ここでは切らない)
_TIGHT_TO_HEADS = {
    "have", "has", "had", "got", "ought", "used", "going", "need", "want",
    "try", "manage", "able", "meant", "supposed", "about", "bound", "likely",
    "willing", "ready", "glad", "afraid", "seem", "tend", "begin", "start",
}


_CAUSATIVE_VERBS = {"let", "make", "have"}
_PERCEPTION_VERBS = {"see", "watch", "hear", "feel", "notice", "observe"}
_SVOC_VERBS = {"keep", "make", "leave", "find", "consider", "call", "paint", "drive", "render"}

_LINKING_VERBS = {
    "be", "become", "seem", "appear", "look", "feel", "sound", "taste", "smell",
    "remain", "stay", "keep", "grow", "turn", "get", "prove", "fall", "go",
    "come", "run", "lie", "stand",
}
_DITRANSITIVE_VERBS = {
    "give", "tell", "show", "teach", "send", "offer", "lend", "pass", "bring",
    "buy", "make", "get", "find", "ask", "pay", "promise", "owe", "hand",
    "grant", "award", "leave", "read", "write", "cook", "sing", "throw",
    "cost", "save", "spare", "wish", "envy", "forgive", "remind", "warn",
    "inform", "convince", "assure", "notify",
}
_SVOC_BASE_VERBS = _SVOC_VERBS | _CAUSATIVE_VERBS | {
    "help", "name", "elect", "appoint", "choose", "declare", "turn", "prove",
    "think", "believe", "hold", "judge", "deem", "get", "set", "catch",
    "send", "push", "pull", "wipe", "cut", "dye",
}
_SVOC_TO_VERBS = {
    "want", "ask", "tell", "allow", "enable", "expect", "force", "order",
    "encourage", "persuade", "advise", "remind", "warn", "urge", "invite",
    "permit", "forbid", "cause", "get", "help", "teach", "require", "compel",
    "convince", "motivate", "inspire", "beg", "implore", "command", "instruct",
    "lead", "need", "like",
}
_SVOC_ALL_VERBS = _SVOC_BASE_VERBS | _PERCEPTION_VERBS | _SVOC_TO_VERBS
_CLAUSE_WH_MARKS = {"that", "if", "whether", "what", "who", "whom", "whose", "which", "how", "why", "where", "when"}
_CLAUSE_PRIORITY = {"ROOT": 0, "conj": 1, "advcl": 2, "ccomp": 3, "relcl": 4}


def _short_phrase(tok, doc, max_words: int = 5, exclude_ids: set[int] | None = None) -> str:
    """要素スパン (S/O/C) 用の簡潔な句テキストを返す。"""
    if tok is None:
        return ""
    skip_deps = {"advcl", "relcl", "ccomp", "parataxis", "punct"}
    if tok.dep_ == "dative":
        skip_deps = skip_deps | {"appos", "npadvmod"}
    excluded = exclude_ids or set()
    collected: list[Any] = []

    def _walk(node) -> None:
        if node.i in excluded:
            return
        collected.append(node)
        for ch in node.children:
            if ch.i in excluded or ch.dep_ in skip_deps or ch.is_punct or ch.is_space:
                continue
            _walk(ch)

    _walk(tok)
    collected.sort(key=lambda t: t.i)
    words = [t.text for t in collected if not t.is_punct and not t.is_space]
    if not words:
        return tok.text
    if len(words) > max_words:
        return " ".join(words[:max_words]) + "..."
    # 除外トークンがなく連続区間なら原文そのまま (アポストロフィ等を保持)
    first_i, last_i = collected[0].i, collected[-1].i
    if not excluded and (last_i - first_i + 1) == len(collected):
        return doc[first_i:last_i + 1].text.strip()
    return " ".join(words)


def _format_verb_phrase(outer_tok, inner_tok, doc) -> str:
    """動詞 (V) 要素の助動詞・否定・小詞を含めた簡潔な表記を返す。"""
    toks: list[Any] = [outer_tok]
    for c in outer_tok.children:
        if c.dep_ in ("aux", "auxpass", "neg", "prt"):
            toks.append(c)
    if inner_tok is not None and inner_tok.i != outer_tok.i:
        toks.append(inner_tok)
        for c in inner_tok.children:
            if c.dep_ in ("aux", "auxpass", "neg", "prt"):
                toks.append(c)
    toks = sorted({t.i: t for t in toks}.values(), key=lambda t: t.i)
    if not toks:
        return outer_tok.text
    return doc[toks[0].i:toks[-1].i + 1].text.strip()


def _has_wh_or_mark(tok) -> bool:
    return any(
        c.lower_ in _CLAUSE_WH_MARKS and c.dep_ in ("mark", "advmod", "nsubj", "dobj", "pobj", "det")
        for c in tok.children
    )


def _dep_depth(tok) -> int:
    d = 0
    cur = tok
    seen = set()
    while cur.head != cur and cur.i not in seen and d < 32:
        seen.add(cur.i)
        cur = cur.head
        d += 1
    return d


def _classify_clauses(doc, recovered_verbs: dict[int, dict[str, Any]] | None = None) -> dict[int, dict[str, Any]]:
    """
    doc 内の有限節（主節・従属節・等位節・関係詞節・命令文）ごとに 5 文型 (SV/SVC/SVO/SVOO/SVOC) を判定し、
    {clause_head_token_i: {"pattern": str, "elements": dict[str, str], "priority": int}} を返す。
    体言止め・感嘆文・非有限句は無理に分類しない。
    """
    cand_deps = {"ROOT", "advcl", "relcl", "ccomp", "conj"}
    candidates = []
    for tok in doc:
        if tok.dep_ not in cand_deps:
            continue
        children = list(tok.children)
        has_own_subj = any(c.dep_ in ("nsubj", "nsubjpass", "csubj", "csubjpass", "expl") for c in children)
        if tok.pos_ not in ("VERB", "AUX") and not has_own_subj:
            continue

        # 非有限の分詞構文 / 不定詞副詞節・不定詞形容詞句は節として独立分類しない
        has_to_aux = any(c.lower_ == "to" and c.dep_ == "aux" for c in children)
        has_finite_aux = any(c.dep_ in ("aux", "auxpass") and c.lower_ != "to" for c in children)
        if tok.dep_ == "advcl" and not has_own_subj:
            if has_to_aux or (tok.tag_ in ("VBG", "VBN") and not has_finite_aux):
                continue
        if tok.dep_ == "relcl" and not has_own_subj and tok.tag_ == "VB" and has_to_aux:
            continue
        if tok.tag_ == "VBG" and not has_own_subj and not has_finite_aux:
            continue

        candidates.append(tok)

    # 親節を先に処理し、SVOC が ccomp 小節を吸収できるようにする
    candidates.sort(key=lambda t: (_dep_depth(t), t.i))
    absorbed_ccomp_ids: set[int] = set()
    clause_by_head: dict[int, dict[str, Any]] = {}

    for outer in candidates:
        if outer.i in absorbed_ccomp_ids:
            continue

        # 半助動詞 (be going to V / used to V) を展開
        v = outer
        outer_children = list(outer.children)
        if outer.lemma_.lower() == "go":
            xc = next((c for c in outer_children if c.dep_ == "xcomp" and c.pos_ in ("VERB", "AUX")), None)
            if xc is not None and any(gc.lower_ == "to" and gc.dep_ == "aux" for gc in xc.children):
                v = xc
        elif outer.lower_ == "used" and outer.i + 1 < len(doc) and doc[outer.i + 1].lower_ == "to":
            xc = next((c for c in outer_children if c.dep_ == "xcomp" and c.pos_ in ("VERB", "AUX")), None)
            if xc is not None:
                v = xc

        # 主語探索 (conj は主節と主語を共有するケースを許容)
        subj_tok = next(
            (c for c in outer_children if c.dep_ in ("nsubj", "nsubjpass", "csubj", "csubjpass")),
            None,
        )
        expl_tok = next((c for c in outer_children if c.dep_ == "expl"), None)
        has_subj = subj_tok is not None or expl_tok is not None
        if not has_subj and outer.dep_ == "conj":
            cur = outer
            seen_h = set()
            while cur.dep_ == "conj" and cur.head != cur and cur.i not in seen_h:
                seen_h.add(cur.i)
                cur = cur.head
                h_subj = next(
                    (c for c in cur.children if c.dep_ in ("nsubj", "nsubjpass", "csubj", "csubjpass", "expl")),
                    None,
                )
                if h_subj is not None:
                    has_subj = True
                    if h_subj.dep_ == "expl":
                        expl_tok = h_subj
                    else:
                        subj_tok = h_subj
                    break

        outer_aux = [c for c in outer_children if c.dep_ in ("aux", "auxpass")]
        is_imperative = (
            not has_subj
            and outer.dep_ in ("ROOT", "conj")
            and outer.tag_ in ("VB", "VBP")
            and not any(c.tag_ == "MD" for c in outer_aux)
        )
        # 主語も命令法でもない従属・等位断片 ("Not gonna lie" 等) は除外
        if not has_subj and not is_imperative:
            continue

        children = list(v.children)
        aux_list = [c for c in children if c.dep_ in ("aux", "auxpass")]
        is_passive = any(c.dep_ == "auxpass" for c in (outer_aux + aux_list)) or (
            any(c.dep_ == "nsubjpass" for c in outer_children)
        )
        lemma = v.lemma_.lower()
        verb_txt = _format_verb_phrase(outer, v, doc)

        dobjs = sorted((c for c in children if c.dep_ == "dobj"), key=lambda t: t.i)
        real_datives = sorted((c for c in children if c.dep_ == "dative" and c.pos_ != "ADP"), key=lambda t: t.i)
        oprds = sorted((c for c in children if c.dep_ == "oprd"), key=lambda t: t.i)
        attrs = sorted((c for c in children if c.dep_ == "attr"), key=lambda t: t.i)
        acomps = sorted((c for c in children if c.dep_ == "acomp"), key=lambda t: t.i)
        acomp_attr = acomps + attrs
        ccomps = sorted((c for c in children if c.dep_ == "ccomp"), key=lambda t: t.i)
        xcomps = sorted((c for c in children if c.dep_ == "xcomp"), key=lambda t: t.i)

        pattern = "SV"
        elements: dict[str, str] = {}
        if not is_imperative:
            if subj_tok is not None:
                elements["S"] = _short_phrase(subj_tok, doc)
            elif expl_tok is not None:
                elements["S"] = expl_tok.text
        elements["V"] = verb_txt

        # 1) 受動態: be + Vpp / get + Vpp
        if is_passive:
            if dobjs or ccomps:
                pattern = "SVO"
                elements["O"] = _short_phrase(dobjs[0] if dobjs else ccomps[0], doc)
            elif oprds or acomp_attr or (xcomps and lemma in _SVOC_ALL_VERBS):
                pattern = "SVC"
                c_tok = oprds[0] if oprds else (acomp_attr[0] if acomp_attr else xcomps[0])
                elements["C"] = _short_phrase(c_tok, doc)
            else:
                pattern = "SV"

        # 2) 存在文 There + be
        elif lemma == "be" and expl_tok is not None and expl_tok.lower_ == "there":
            pattern = "SV"
            if attrs and not is_imperative:
                elements["S"] = _short_phrase(attrs[0], doc)

        # 3) 第4文型 (SVOO)
        elif real_datives and (dobjs or ccomps or xcomps or lemma in _DITRANSITIVE_VERBS):
            pattern = "SVOO"
            elements["O1"] = _short_phrase(real_datives[0], doc)
            if dobjs:
                elements["O2"] = _short_phrase(dobjs[0], doc)
            elif ccomps:
                elements["O2"] = _short_phrase(ccomps[0], doc)
            elif xcomps:
                elements["O2"] = _short_phrase(xcomps[0], doc)
            else:
                # spaCy が "showed his friends the secret map" の第2目的語を dative 後に appos/npadvmod へ落とす場合の補完
                o2_cand = next(
                    (c for c in children if c.i > real_datives[0].i and c.dep_ in ("npadvmod", "appos", "nmod", "nsubj")),
                    None,
                )
                if o2_cand is None:
                    o2_cand = next(
                        (gc for gc in real_datives[0].children if gc.dep_ in ("appos", "npadvmod")),
                        None,
                    )
                if o2_cand is None and real_datives[0].i + 1 < len(doc):
                    dative_end = max(t.i for t in real_datives[0].subtree)
                    if dative_end + 1 < len(doc):
                        nxt = doc[dative_end + 1]
                        if nxt.pos_ in ("DET", "NOUN", "PRON", "PROPN", "ADJ") and nxt.head.i in (v.i, real_datives[0].i):
                            o2_cand = nxt if nxt.pos_ != "DET" else nxt.head
                if o2_cand is not None:
                    elements["O2"] = _short_phrase(o2_cand, doc)

        elif dobjs and lemma in _DITRANSITIVE_VERBS and (
            any(_has_wh_or_mark(cc) for cc in ccomps) or any(_has_wh_or_mark(xc) for xc in xcomps)
        ):
            pattern = "SVOO"
            elements["O1"] = _short_phrase(dobjs[0], doc)
            wh_comp = next((c for c in (ccomps + xcomps) if _has_wh_or_mark(c)), None)
            if wh_comp is not None:
                elements["O2"] = _short_phrase(wh_comp, doc)

        # 4) 第5文型 (SVOC)
        else:
            svoc_matched = False

            # (4a) dobj + oprd ("They named their baby Leo")
            if dobjs and oprds:
                pattern = "SVOC"
                elements["O"] = _short_phrase(dobjs[0], doc)
                elements["C"] = _short_phrase(oprds[0], doc)
                svoc_matched = True

            # (4b) small clause in ccomp ("made everyone happy", "consider him my best friend", "want you to join", "keep the door closed")
            if not svoc_matched and ccomps:
                for cc in ccomps:
                    cc_children = list(cc.children)
                    cc_subjs = sorted((gc for gc in cc_children if gc.dep_ in ("nsubj", "nsubjpass")), key=lambda t: t.i)
                    if not cc_subjs or _has_wh_or_mark(cc):
                        continue
                    cc_finite_aux = any(
                        gc.dep_ in ("aux", "auxpass") and gc.tag_ in ("MD", "VBZ", "VBD", "VBP")
                        for gc in cc_children
                    )
                    if cc_finite_aux:
                        continue
                    is_nominal_adj_sc = cc.pos_ in ("ADJ", "NOUN", "PROPN") and (
                        lemma in _SVOC_ALL_VERBS or cc.pos_ == "ADJ"
                    )
                    is_nonfinite_sc = (
                        cc.pos_ in ("VERB", "AUX")
                        and cc.tag_ in ("VB", "VBG", "VBN")
                        and lemma in _SVOC_ALL_VERBS
                    )
                    if is_nominal_adj_sc or is_nonfinite_sc:
                        pattern = "SVOC"
                        elements["O"] = _short_phrase(cc_subjs[0], doc)
                        elements["C"] = _short_phrase(cc, doc, exclude_ids={cc_subjs[0].i})
                        absorbed_ccomp_ids.add(cc.i)
                        svoc_matched = True
                        break

            # (4c) dobj + xcomp ("asked me to wait", "kept the system running")
            if not svoc_matched and dobjs and xcomps and lemma in _SVOC_ALL_VERBS:
                xc = next((c for c in xcomps if not _has_wh_or_mark(c)), None)
                if xc is not None:
                    pattern = "SVOC"
                    elements["O"] = _short_phrase(dobjs[0], doc)
                    elements["C"] = _short_phrase(xc, doc)
                    svoc_matched = True

            # (4d) perception / catch / keep + dobj + acl(VBG/VBN) ("heard someone knocking on the door")
            if not svoc_matched and dobjs and lemma in (_PERCEPTION_VERBS | {"find", "catch", "keep", "leave", "get", "have"}):
                for obj in dobjs:
                    acl_v = next(
                        (gc for gc in obj.children if gc.dep_ == "acl" and gc.pos_ == "VERB" and gc.tag_ in ("VBG", "VBN")),
                        None,
                    )
                    if acl_v is not None:
                        pattern = "SVOC"
                        elements["O"] = _short_phrase(obj, doc)
                        elements["C"] = _short_phrase(acl_v, doc)
                        svoc_matched = True
                        break

            # (4e) keep/make + NP(as adj.compound) + adj ("keep Elbaph safe")
            if not svoc_matched and lemma in _SVOC_BASE_VERBS:
                adj_c = next(
                    (c for c in children if c.dep_ in ("oprd", "xcomp", "ccomp") and c.pos_ == "ADJ" and c.i > v.i + 1),
                    None,
                )
                if adj_c is not None:
                    pattern = "SVOC"
                    obj_guess = dobjs[0] if dobjs else doc[v.i + 1]
                    elements["O"] = _short_phrase(obj_guess, doc) if obj_guess.i < adj_c.i else doc[v.i + 1:adj_c.i].text.strip()
                    elements["C"] = adj_c.text
                    if adj_c.dep_ == "ccomp":
                        absorbed_ccomp_ids.add(adj_c.i)
                    svoc_matched = True

            # 5) 第2文型 (SVC)
            if not svoc_matched:
                if acomp_attr and (lemma in _LINKING_VERBS or v.pos_ == "AUX" or not dobjs):
                    pattern = "SVC"
                    elements["C"] = _short_phrase(acomp_attr[0], doc)
                elif oprds and not dobjs:
                    pattern = "SVC"
                    elements["C"] = _short_phrase(oprds[0], doc)
                elif xcomps and not dobjs and lemma in ("seem", "appear", "prove", "turn"):
                    pattern = "SVC"
                    elements["C"] = _short_phrase(xcomps[0], doc)
                # 6) 第3文型 (SVO)
                elif dobjs or ccomps or xcomps:
                    pattern = "SVO"
                    o_tok = dobjs[0] if dobjs else (ccomps[0] if ccomps else xcomps[0])
                    elements["O"] = _short_phrase(o_tok, doc)
                # 7) 第1文型 (SV)
                else:
                    pattern = "SV"

        if is_imperative:
            pattern = "(S)" + pattern[1:] if pattern.startswith("S") else f"(S){pattern}"
            elements.pop("S", None)

        clause_by_head[outer.i] = {
            "pattern": pattern,
            "elements": elements,
            "priority": _CLAUSE_PRIORITY.get(outer.dep_, 5),
        }

    if recovered_verbs:
        for v_idx, info in recovered_verbs.items():
            if v_idx not in clause_by_head:
                clause_by_head[v_idx] = {
                    "pattern": "SVO",
                    "elements": {
                        "S": _short_phrase(info["subj"], doc),
                        "V": info["verb"].text,
                        "O": _short_phrase(info["obj"], doc),
                    },
                    "priority": 1,
                }

    return clause_by_head


def _label_chunk(span, recovered_verbs: dict[int, dict[str, Any]] | None = None) -> str:
    """チャンクの代表トークンから学習者向けの短い役割ラベルを付与する。"""
    toks = [t for t in span if not t.is_punct and not t.is_space]
    if not toks:
        return ""
    first = toks[0]
    deps = {t.dep_ for t in toks}
    if recovered_verbs and any(t.i in recovered_verbs for t in toks):
        return "主節・述部"
    if len(toks) >= 2 and (toks[0].lower_, toks[1].lower_) in _MULTI_CONJ_PREV:
        return "従属節"
    if first.dep_ == "mark" or first.lower_ in ("when", "if", "because", "although", "though", "while", "since", "unless", "until", "before", "after"):
        return "従属節"
    if any(t.dep_ == "relcl" for t in toks) or (first.lower_ in ("who", "which", "that", "whose", "where") and first.dep_ in ("nsubj", "dobj", "pobj", "advmod", "nsubjpass")):
        return "関係詞節"
    if first.pos_ == "ADP" and first.dep_ == "prep":
        return "前置詞句"
    if first.lower_ == "to" and len(toks) >= 2 and toks[1].pos_ == "VERB":
        return "不定詞句"
    if "ROOT" in deps:
        return "主節・述部"
    if "nsubj" in deps or "nsubjpass" in deps:
        return "主語"
    if "dobj" in deps or "attr" in deps:
        return "目的語/補語"
    if first.pos_ == "CCONJ":
        return "接続"
    return "句"


def split_chunks(doc, protected_spans: list[tuple[int, int]] | None = None) -> list[dict]:
    """
    spaCy の依存構造木に基づき、意味のかたまり (スラッシュリーディング用チャンク) を生成する。
    """
    n = len(doc)
    if n == 0:
        return []

    protected = protected_spans or []

    # noun_chunks の内部境界は原則保護する
    no_cut: set[int] = set()
    for s, e in protected:
        for i in range(s + 1, e):
            no_cut.add(i)
    for nc in doc.noun_chunks:
        for i in range(nc.start + 1, nc.end):
            no_cut.add(i)
    # 助動詞連鎖 (aux/auxpass/neg) とその head 動詞の間は切らない
    # (ただし advcl の接続副詞 when/where は切るので advmod のうち従属節境界は除外)
    for tok in doc:
        if tok.dep_ in ("aux", "auxpass", "neg", "prt", "compound", "det", "poss", "amod"):
            lo, hi = min(tok.i, tok.head.i), max(tok.i, tok.head.i)
            if hi - lo <= 3:
                for i in range(lo + 1, hi + 1):
                    no_cut.add(i)
        elif tok.dep_ == "advmod" and tok.lower_ not in ("when", "where", "while", "how", "why"):
            lo, hi = min(tok.i, tok.head.i), max(tok.i, tok.head.i)
            if hi - lo <= 2:
                for i in range(lo + 1, hi + 1):
                    no_cut.add(i)

    # ハイフン複合語 (day-to-day 等) の内部を分割しない
    for tok in doc:
        if tok.tag_ == "HYPH" or (tok.text in ("-", "–") and tok.i > 0 and not doc[tok.i - 1].whitespace_ and not tok.whitespace_):
            if tok.i > 0:
                no_cut.add(tok.i)
            if tok.i + 1 < n:
                no_cut.add(tok.i + 1)

    # 2語複合接続詞 (now that / so that / even though 等) の境界は前語の前で切る
    multi_conj_seconds: set[int] = set()
    for i in range(1, n):
        if (doc[i - 1].lower_, doc[i].lower_) in _MULTI_CONJ_PREV:
            no_cut.add(i)
            multi_conj_seconds.add(i)

    # 誤タグ復元された本動詞の前は前置詞句から切り離す
    recovered = recover_mistagged_verbs(doc)
    cuts: set[int] = set()
    for v_idx in recovered:
        if 0 < v_idx < n:
            no_cut.discard(v_idx)
            cuts.add(v_idx)

    for i, tok in enumerate(doc):
        if i == 0:
            continue

        # 句読点 (, ; : ... — ! ?) の直後で切る (複合語ハイフン "-"・無空白 "–" は除外)
        prev = doc[i - 1]
        if prev.text in (",", ";", ":", "...", "—", "!", "?", "!!", "?!", ".") or (prev.text == "–" and prev.whitespace_):
            cuts.add(i)
            continue

        if i in multi_conj_seconds:
            is_clause_start = (
                tok.dep_ == "mark"
                or tok.head.dep_ in ("advcl", "ccomp", "acl")
                or (tok.head.dep_ == "relcl" and tok.i == min(t.i for t in tok.head.subtree))
            )
            if is_clause_start and i - 1 > 0:
                no_cut.discard(i - 1)
                cuts.add(i - 1)
            continue

        if i in no_cut:
            continue

        # 1. 前置詞句の開始 (prep)
        if tok.dep_ == "prep" and tok.pos_ == "ADP":
            if tok.lower_ == "of":
                sub_len = len(list(tok.subtree))
                if sub_len <= 4:
                    continue
            # 目的語が代名詞1語だけ ("about you", "to them", "of him") は短すぎるので切らない
            sub_toks = [t for t in tok.subtree if not t.is_punct]
            if len(sub_toks) <= 2 and all(t.pos_ in ("ADP", "PRON") for t in sub_toks):
                continue
            cuts.add(i)
            continue

        # 2. 不定詞句 (to + VERB) の開始: 助動詞的結合以外
        if tok.lower_ == "to" and tok.dep_ == "aux" and tok.head.pos_ == "VERB":
            parent = tok.head.head
            if parent.lemma_.lower() not in _TIGHT_TO_HEADS and parent.text.lower() not in _TIGHT_TO_HEADS:
                cuts.add(i)
            continue

        # 3. 従属節・関係詞節・後置修飾分詞の開始
        if tok.dep_ == "mark" and tok.head.dep_ in ("advcl", "ccomp", "acl"):
            cuts.add(i)
            continue
        if tok.lower_ in ("when", "where", "while", "before", "after", "until", "unless", "although", "though", "because", "since", "if") and tok.head.dep_ == "advcl":
            cuts.add(i)
            continue
        if tok.head.dep_ == "relcl" and tok.i == min(t.i for t in tok.head.subtree):
            cuts.add(i)
            continue
        if tok.dep_ == "relcl" and tok.i == min(t.i for t in tok.subtree):
            cuts.add(i)
            continue
        if tok.dep_ == "acl" and tok.pos_ == "VERB" and tok.tag_ in ("VBG", "VBN") and tok.head.pos_ == "NOUN":
            cuts.add(i)
            continue
        if tok.lower_ in ("how", "why", "what", "where", "when", "whether") and tok.head.dep_ in ("ccomp", "pcomp", "xcomp"):
            cuts.add(i)
            continue
        # 句動詞 + 前置詞 + 動名詞 ("given up on / kidnapping those children")
        if tok.pos_ == "VERB" and tok.tag_ == "VBG" and tok.dep_ == "pcomp" and tok.head.pos_ == "ADP":
            cuts.add(i)
            continue

        # 4. 等位接続詞 (and / but / or / so) の直前: 節レベルの接続のみ切る (短い名詞並列 "A and B" は切らない)
        if tok.pos_ == "CCONJ" and tok.lower_ in ("and", "but", "or", "so", "yet"):
            # 直後に動詞句や主語+動詞が続く場合 (head が VERB/AUX、または右側に長い構造)
            if tok.head.pos_ in ("VERB", "AUX") or (i + 3 < n and any(t.pos_ in ("VERB", "AUX") for t in doc[i+1:min(n, i+6)])):
                cuts.add(i)
                continue

    # 分割位置をソートしてチャンク配列を構築
    boundaries = [0] + sorted(c for c in cuts if 0 < c < n) + [n]
    raw_spans = [doc[boundaries[k]:boundaries[k + 1]] for k in range(len(boundaries) - 1)]

    # 句読点だけのチャンクは前のチャンクへ吸収
    merged_ranges: list[tuple[int, int]] = []
    for sp in raw_spans:
        has_word = any(not t.is_punct and not t.is_space for t in sp)
        if not has_word and merged_ranges:
            prev_s, _ = merged_ranges[-1]
            merged_ranges[-1] = (prev_s, sp.end)
        elif has_word:
            merged_ranges.append((sp.start, sp.end))

    # 1語だけの孤立機能語チャンク (文頭の "But", "And", "So" 以外で短すぎる場合) は極端に細切れにならないよう調整
    clause_map = _classify_clauses(doc, recovered_verbs=recovered)
    chunks: list[dict] = []
    for s, e in merged_ranges:
        sp = doc[s:e]
        txt = sp.text.strip()
        if not txt:
            continue
        item: dict[str, Any] = {
            "text": txt,
            "role": _label_chunk(sp, recovered_verbs=recovered),
            "start": s,
            "end": e,
        }
        in_chunk = [(clause_map[i]["priority"], i, clause_map[i]) for i in range(s, e) if i in clause_map]
        if in_chunk:
            _, _, best = min(in_chunk, key=lambda x: (x[0], x[1]))
            item["pattern"] = best["pattern"]
            item["elements"] = best["elements"]
        chunks.append(item)

    return chunks


# ============================================================
# 4. 文法解説 (18パターン決定的ルール検出)
# ============================================================

_MODAL_EXPLAIN = {
    "must": ("助動詞 must", "強い義務「〜しなければならない」または強い確信「〜に違いない」を表します。"),
    "should": ("助動詞 should", "助言・当然「〜すべきだ / 〜のはずだ」を表します。"),
    "might": ("助動詞 might", "控えめな推量「〜かもしれない」を表します。"),
    "may": ("助動詞 may", "推量「〜かもしれない」または許可「〜してもよい」を表します。"),
}

# B1以上では標準で非表示にする基礎文法 ID
_BASIC_GRAMMAR_IDS = {
    "present_progressive",
    "past_progressive",
    "passive",
    "present_perfect",
    "conditional_if",
    "gerund_prep",
}


def explain_grammar(
    doc,
    include_basic: bool = False,
    already_expressions: set[str] | None = None,
) -> list[dict]:
    """
    spaCy の morph + 依存木から主要文法構造を決定的に検出し、
    重複排除した解説リスト [{"id", "name", "span", "explanation", "tier"}] を返す。
    Precision (誤解説しないこと) を最優先に設計。
    """
    points: list[dict] = []
    seen_keys: set[tuple[str, str]] = set()
    exprs = already_expressions or set()

    # ルール15・17共有: "Is [長い主語] V-ing?" で進行形本動詞が pcomp 誤吸着されたトークンを事前特定
    root_be = next(
        (t for t in doc if t.dep_ == "ROOT" and t.lemma_.lower() == "be" and t.i == 0),
        None,
    )
    be_lacks_complement = (
        root_be is not None
        and not any(c.dep_ in ("acomp", "attr", "prep", "advmod", "xcomp", "ccomp") for c in root_be.children)
    )
    has_question = any(t.text in ("?", "?!") for t in doc)
    split_prog_idxs: set[int] = set()
    if be_lacks_complement and has_question:
        for t in doc:
            if t.pos_ == "VERB" and t.tag_ == "VBG" and t.dep_ == "pcomp" and t.head.pos_ == "ADP":
                split_prog_idxs.add(t.i)

    def _add(gid: str, name: str, span_text: str, explanation: str, tier: str | None = None):
        eff_tier = tier or ("basic" if gid in _BASIC_GRAMMAR_IDS else "core")
        if not include_basic and eff_tier == "basic":
            return
        key = (gid, span_text.lower())
        if key in seen_keys:
            return
        seen_keys.add(key)
        points.append({
            "id": gid,
            "name": name,
            "span": span_text.strip(),
            "explanation": explanation,
            "tier": eff_tier,
        })

    for tok in doc:
        children = list(tok.children)
        aux_list = [c for c in children if c.dep_ in ("aux", "auxpass")]
        aux_lemmas = [c.lemma_.lower() for c in aux_list]
        aux_lowers = [c.lower_ for c in aux_list]

        # ------------------------------------------------------------
        # 1. 助動詞 + have + 過去分詞 (should have done / must have done 等)
        # ------------------------------------------------------------
        is_modal_perf = False
        if tok.pos_ == "VERB" and tok.tag_ == "VBN" and "have" in aux_lemmas:
            modals = [c for c in aux_list if c.tag_ == "MD" and c.lower_ not in ("will", "shall", "'ll")]
            if modals:
                is_modal_perf = True
                m = modals[0].lower_
                span_lo = min(c.i for c in aux_list)
                span_txt = doc[span_lo:tok.i + 1].text
                nuance = {
                    "should": "「〜すべきだったのに（実際はしなかった）」という過去への後悔・非難",
                    "could": "「〜できたはずなのに / 〜だったかもしれない」という過去の可能性",
                    "would": "「（もし〜なら）〜しただろうに」という仮定法過去完了の帰結",
                    "might": "「〜だったかもしれない」という過去への推量",
                    "must": "「〜だったに違いない」という過去への強い確信",
                    "can": "（否定で）「〜だったはずがない」という過去への強い否定推量",
                    "ca": "（否定で）「〜だったはずがない」という過去への強い否定推量",
                }.get(m, "過去に対する推量・後悔・仮定")
                _add("modal_perfect", "助動詞 + 完了形", span_txt, f"「助動詞 + have + 過去分詞」で{nuance}を表します。")

        # ------------------------------------------------------------
        # 2. 現在完了進行形 (have/has been + V-ing)
        # ------------------------------------------------------------
        if tok.pos_ == "VERB" and tok.tag_ == "VBG" and "have" in aux_lemmas and "be" in aux_lemmas:
            span_lo = min(c.i for c in aux_list)
            _add(
                "present_perfect_progressive",
                "現在完了進行形",
                doc[span_lo:tok.i + 1].text,
                "「have/has been + -ing」で、過去から現在までずっと動作が継続していることを表します。",
            )

        # ------------------------------------------------------------
        # 3. 完了形 (現在完了 have/has + Vpp / 過去完了 had + Vpp)
        #    ※ 仮定法過去完了 (if S had Vpp) と助動詞+完了形は重複計上しない
        # ------------------------------------------------------------
        if not is_modal_perf and tok.pos_ == "VERB" and tok.tag_ == "VBN" and "have" in aux_lemmas and "be" not in aux_lemmas:
            have_tok = next(c for c in aux_list if c.lemma_.lower() == "have")
            is_if_subjunctive = tok.dep_ == "advcl" and any(c.lower_ == "if" and c.dep_ == "mark" for c in children)
            has_inv_subj = (
                tok.dep_ == "advcl"
                and have_tok.lower_ == "had"
                and (
                    have_tok.i == 0
                    or any(c.dep_ == "nsubj" and have_tok.i < c.i < tok.i for c in children)
                )
                and any(
                    c.dep_ == "aux" and c.tag_ == "MD" and c.lower_ in ("would", "could", "might", "'d")
                    for c in tok.head.children
                )
            )
            span_lo = min(c.i for c in aux_list)
            if (have_tok.tag_ == "VBD" or have_tok.lower_ == "had"):
                if not is_if_subjunctive and not has_inv_subj:
                    _add("past_perfect", "過去完了形", doc[span_lo:tok.i + 1].text,
                         "「had + 過去分詞」で、過去のある時点よりさらに前の出来事（大過去・完了・経験）を表します。")
            else:
                _add("present_perfect", "現在完了形", doc[span_lo:tok.i + 1].text,
                     "「have/has + 過去分詞」で、過去の出来事が現在まで影響・継続・完了していることを表します。")

        # ------------------------------------------------------------
        # 4. 受動態 (be + Vpp / get + Vpp / 状態受動 be + 感情過去分詞形容詞)
        # ------------------------------------------------------------
        if tok.pos_ == "VERB" and tok.tag_ == "VBN":
            auxpass = [c for c in children if c.dep_ == "auxpass"]
            if auxpass:
                span_lo = min(c.i for c in aux_list)
                if any(c.lemma_.lower() in ("get", "getting") or c.lower_.startswith("get") for c in auxpass):
                    _add("passive_get", "get 受動態", doc[span_lo:tok.i + 1].text,
                         "「get + 過去分詞」は口語的な受動態で、状態への変化や被害・出来事のニュアンス（〜される / 〜してしまう）を強調します。")
                elif not (tok.lower_ == "done" and "what's done is done" in exprs):
                    _add("passive", "受動態 (be + 過去分詞)", doc[span_lo:tok.i + 1].text,
                         "「be動詞 + 過去分詞」で「〜される / 〜されている」という受け身を表します。")
            elif tok.dep_ == "acomp" and tok.head.lemma_.lower() == "get":
                # spaCy は "get horribly wounded" を get -> acomp(wounded/VBN) と解析する
                _add("passive_get", "get 受動態", doc[tok.head.i:tok.i + 1].text,
                     "「get + 過去分詞」は口語的な受動態で、状態への変化や被害・出来事のニュアンス（〜される / 〜してしまう）を強調します。")

        # 感情の過去分詞形容詞 ("was deeply disappointed", "is surprised" 等)
        if tok.pos_ == "ADJ" and tok.dep_ == "acomp" and tok.head.lemma_.lower() == "be":
            if tok.lower_ in (
                "disappointed", "surprised", "excited", "interested", "worried",
                "scared", "amazed", "shocked", "confused", "perplexed", "wounded",
                "injured", "known", "satisfied", "pleased", "bored", "tired", "exhausted",
            ):
                _add("passive", "受動・状態の過去分詞 (be + 過去分詞)", doc[tok.head.i:tok.i + 1].text,
                     f"「be + {tok.text}（過去分詞）」で「〜させられた状態 / 〜している」を表します。")

        # ------------------------------------------------------------
        # 5. 進行形 (be + V-ing; be going to は除外)
        # ------------------------------------------------------------
        if tok.pos_ == "VERB" and tok.tag_ == "VBG" and "be" in aux_lemmas and "have" not in aux_lemmas:
            # "be going to + V" は未来表現なので進行形から除外
            is_going_to = tok.lower_ == "going" and any(c.dep_ == "xcomp" for c in children)
            if not is_going_to:
                be_tok = next(c for c in aux_list if c.lemma_.lower() == "be")
                span_lo = min(be_tok.i, tok.i)
                if be_tok.tag_ == "VBD":
                    _add("past_progressive", "過去進行形", doc[span_lo:tok.i + 1].text,
                         "「was/were + -ing」で、過去のある時点で動作が進行中だったことを表します。")
                else:
                    _add("present_progressive", "現在進行形", doc[span_lo:tok.i + 1].text,
                         "「be + -ing」で、まさに今進行中の動作や近い未来の予定を表します。")

        # ------------------------------------------------------------
        # 6. 準助動詞・定型助動詞 (ought to / used to / had better)
        #    ※ B1+ では expressions 側と重複する場合は非表示
        # ------------------------------------------------------------
        if tok.lower_ == "ought" and tok.i + 1 < len(doc) and doc[tok.i + 1].lower_ == "to":
            if include_basic or "ought to" not in exprs:
                end_i = min(len(doc), tok.i + 3)
                _add("ought_to", "準助動詞 ought to", doc[tok.i:end_i].text,
                     "「ought to + 原形」は should と同様に義務・当然「〜すべきだ / 〜のはずだ」を表します。")
        if tok.lower_ == "used" and tok.i + 1 < len(doc) and doc[tok.i + 1].lower_ == "to" and tok.head.pos_ == "VERB":
            if include_basic or "used to" not in exprs:
                end_i = min(len(doc), tok.i + 3)
                _add("used_to", "過去の習慣 used to", doc[tok.i:end_i].text,
                     "「used to + 原形」で「以前は〜したものだ（今は違う）」という過去の習慣・状態を表します。")
        if tok.lower_ == "better" and tok.i > 0 and doc[tok.i - 1].lower_ in ("had", "'d"):
            if include_basic or "had better" not in exprs:
                end_i = min(len(doc), tok.i + 2)
                _add("had_better", "助動詞的表現 had better", doc[tok.i - 1:end_i].text,
                     "「had better + 原形」で強めの忠告「〜した方がよい（しないとまずい）」を表します。")

        # ------------------------------------------------------------
        # 7. 強調の do / does / did (肯定文で本動詞の前に do/does/did)
        # ------------------------------------------------------------
        if tok.pos_ == "VERB" and tok.tag_ == "VB":
            do_aux = [c for c in aux_list if c.lemma_.lower() == "do"]
            has_neg = any(c.dep_ == "neg" for c in children)
            # 疑問文 (文頭や主語の前に do がある) と否定文を除外
            if do_aux and not has_neg:
                d_tok = do_aux[0]
                nsubj = [c for c in children if c.dep_ == "nsubj"]
                if nsubj and nsubj[0].i < d_tok.i < tok.i:
                    _add("emphatic_do", "強調の do / did", doc[d_tok.i:tok.i + 1].text,
                         "肯定文の動詞の直前に置かれた do/does/did は「本当に / 確かに〜する（した）」という強調を表します。")

        # ------------------------------------------------------------
        # 8. 使役動詞 (let / make / have / help + O + 原形不定詞)
        # ------------------------------------------------------------
        if tok.pos_ == "VERB" and tok.lemma_.lower() in (_CAUSATIVE_VERBS | {"help"}):
            ccomp_or_xcomp = [c for c in children if c.dep_ in ("ccomp", "xcomp") and c.pos_ in ("VERB", "AUX")]
            matched_causative = False
            for comp in ccomp_or_xcomp:
                # 原形不定詞 (to なし、または help の場合は to ありも可)
                has_to = any(gc.lower_ == "to" and gc.dep_ == "aux" for gc in comp.children)
                comp_subj = [gc for gc in comp.children if gc.dep_ == "nsubj"]
                has_dobj = any(c.dep_ == "dobj" for c in children)
                if (comp_subj or has_dobj) and (not has_to or tok.lemma_.lower() == "help"):
                    if comp.tag_ in ("VB", "VBP"):
                        matched_causative = True
                        vname = tok.lemma_.lower()
                        span_txt = doc[tok.i:comp.i + 1].text
                        if vname == "let":
                            _add("causative_let", "使役動詞 let + O + 原形", span_txt,
                                 "「let + 目的語 + 動詞の原形」で「Oに〜させる / Oが〜するのを許す」を表します。")
                        elif vname == "make":
                            _add("causative_make", "使役動詞 make + O + 原形", span_txt,
                                 "「make + 目的語 + 動詞の原形」で「（強制・原因として）Oに〜させる」を表します。")
                        elif vname == "help":
                            _add("causative_help", "help + O + (to) 原形", span_txt,
                                 "「help + 目的語 + (to) 原形」で「Oが〜するのを助ける」を表します（口語では to がよく省略されます）。")
                        elif vname == "have":
                            _add("causative_have", "使役動詞 have + O + 原形", span_txt,
                                 "「have + 目的語 + 動詞の原形」で「Oに〜してもらう / させる」を表します。")
            # 関係詞節などで dobj が長くなり spaCy が後続の句動詞 ("power up") を関係節内へ誤吸着した場合の救済
            if not matched_causative and tok.lemma_.lower() == "help":
                dobj_tok = next((c for c in children if c.dep_ == "dobj"), None)
                if dobj_tok is not None and any(gc.dep_ == "relcl" for gc in dobj_tok.subtree):
                    sub_end = max(t.i for t in dobj_tok.subtree)
                    for cand in doc[dobj_tok.i + 1:sub_end + 1]:
                        if any(gc.dep_ == "prt" for gc in cand.children) and not any(gc.dep_ in ("aux", "nsubj") for gc in cand.children):
                            _add("causative_help", "help + O + (to) 原形", f"{tok.text} ... {cand.text}",
                                 "「help + 目的語 + (to) 原形」で「Oが〜するのを助ける」を表します（間に長い修飾語句が挟まっています）。")
                            break

        # ------------------------------------------------------------
        # 9. 知覚動詞 (see / hear / watch / feel + O + 原形 / -ing)
        # ------------------------------------------------------------
        if tok.pos_ == "VERB" and tok.lemma_.lower() in _PERCEPTION_VERBS:
            comps = [c for c in children if c.dep_ in ("ccomp", "xcomp") and c.pos_ == "VERB" and c.tag_ in ("VB", "VBG")]
            for comp in comps:
                has_obj = any(c.dep_ == "dobj" for c in children) or any(gc.dep_ == "nsubj" for gc in comp.children)
                has_wh = any(gc.lower_ in ("how", "why", "what", "where", "when", "that", "if") for gc in comp.children)
                if has_obj and not has_wh:
                    _add("perception_verb", "知覚動詞 + O + 原形/-ing", doc[tok.i:comp.i + 1].text,
                         "「知覚動詞 + 目的語 + 原形/-ing」で「Oが〜する（している）のを見る・聞く・感じる」を表します。")

        # ------------------------------------------------------------
        # 10. SVOC 第5文型 (keep / make / find / leave + O + 形容詞補語)
        # ------------------------------------------------------------
        if tok.pos_ == "VERB" and tok.lemma_.lower() in _SVOC_VERBS:
            oprd_or_ccomp = [c for c in children if c.dep_ in ("oprd", "xcomp", "ccomp") and c.pos_ == "ADJ"]
            has_dobj = any(c.dep_ == "dobj" for c in children)
            for adj in oprd_or_ccomp:
                # "keep elbaph safe" では spaCy が elbaph を safe の compound に付けるため adj.i > tok.i + 1 も許容
                if has_dobj or adj.dep_ == "oprd" or any(gc.dep_ == "nsubj" for gc in adj.children):
                    if adj.i > tok.i + 1:
                        _add("svoc", f"第5文型 SVOC ({tok.lemma_.lower()} + O + C)", doc[tok.i:adj.i + 1].text,
                             f"「{tok.lemma_.lower()} + 目的語 + 形容詞」で「OをCの状態にする・保つ・見なす」という第5文型(SVOC)です。")

        # ------------------------------------------------------------
        # 11. 関係代名詞節 (relcl) & 関係代名詞の省略 (接触節)
        # ------------------------------------------------------------
        if tok.dep_ == "relcl" and tok.head.pos_ in ("NOUN", "PROPN", "PRON"):
            sub_toks = sorted(tok.subtree, key=lambda t: t.i)
            rel_markers = [t for t in sub_toks if t.lower_ in ("that", "who", "whom", "whose", "which", "where", "when") and t.i < tok.i]
            # 先行詞の直前から節末までを短めに取得
            ant_start = tok.head.i
            if ant_start > 0 and doc[ant_start - 1].pos_ in ("DET", "ADJ"):
                ant_start -= 1
            span_end = min(sub_toks[-1].i + 1, ant_start + 12)
            span_txt = doc[ant_start:span_end].text
            if rel_markers:
                first_rel = rel_markers[0]
                if (
                    first_rel.lower_ == "that"
                    and first_rel.i > 0
                    and (doc[first_rel.i - 1].lower_, "that") in _MULTI_CONJ_PREV
                ):
                    pass
                else:
                    _add("relative_clause", "関係詞節 (後置修飾)", span_txt,
                         f"関係詞「{first_rel.text}」以下の節が直前の名詞「{tok.head.text}」を後ろから修飾しています。")
            else:
                # 関係代名詞の省略 (接触節: "the strength we need")
                has_subj = any(c.dep_ in ("nsubj", "nsubjpass") for c in children)
                if has_subj:
                    _add("contact_clause", "関係代名詞の省略 (接触節)", span_txt,
                         f"名詞「{tok.head.text}」の直後に目的格の関係代名詞 (that/which) が省略され、「{tok.head.text} [that] S V…」の形で後ろから修飾しています。")

        # ------------------------------------------------------------
        # 12. 関係代名詞 what (先行詞を含む「〜すること／もの」)
        # ------------------------------------------------------------
        if tok.lower_ == "what" and tok.head.pos_ in ("VERB", "AUX"):
            is_question = any(t.text in ("?", "?!") for t in doc)
            if not is_question and tok.head.dep_ in ("csubj", "csubjpass", "ccomp", "pcomp", "attr", "ROOT"):
                if tok.head.dep_ in ("csubj", "csubjpass", "ccomp", "pcomp", "attr") or tok.i == 0:
                    sub_toks = sorted(tok.head.subtree, key=lambda t: t.i)
                    s_end = min(len(doc), tok.i + 5, sub_toks[-1].i + 1)
                    if s_end - tok.i >= 2:
                        _add("rel_what", "関係代名詞 what", doc[tok.i:s_end].text,
                             "先行詞を含む関係代名詞 what で「〜すること / 〜するもの」というかたまり（名詞節）を作ります。")

        # ------------------------------------------------------------
        # 13. 間接疑問文 (wh + S + V / wh + to V)
        # ------------------------------------------------------------
        if tok.lower_ in ("how", "why", "where", "when", "who", "whether") and tok.head.dep_ in ("ccomp", "pcomp", "xcomp"):
            parent_v = tok.head.head
            if parent_v.pos_ in ("VERB", "ADJ", "ADP") and tok.i > parent_v.i:
                sub_toks = sorted(tok.head.subtree, key=lambda t: t.i)
                span_txt = doc[tok.i:min(sub_toks[-1].i + 1, tok.i + 8)].text
                _add("indirect_question", "間接疑問文 (wh + S + V / to V)", span_txt,
                     f"疑問詞「{tok.text}」の後に平叙文の語順（S + V）や不定詞（to V）が続き、「〜するか / 〜すべきか」という名詞節になっています。")

        # ------------------------------------------------------------
        # 14. 条件文・仮定法 (if 節 / 倒置 Had S Vpp)
        # ------------------------------------------------------------
        if tok.lower_ == "if" and tok.dep_ == "mark" and tok.head.dep_ == "advcl":
            cond_v = tok.head
            main_v = cond_v.head
            cond_sub = sorted(cond_v.subtree, key=lambda t: t.i)
            span_txt = doc[tok.i:min(cond_sub[-1].i + 1, tok.i + 9)].text
            main_modals = [c.lower_ for c in main_v.children if c.dep_ == "aux" and c.tag_ == "MD"]
            cond_aux = [c.lower_ for c in cond_v.children if c.dep_ == "aux"]
            if "had" in cond_aux and cond_v.tag_ == "VBN":
                _add("subjunctive_past_perfect", "仮定法過去完了", span_txt,
                     "「If S had + 過去分詞, S would/could have + 過去分詞」で過去の事実に反する仮定（「もしあのとき〜していたら」）を表します。")
            elif (cond_v.tag_ == "VBD" or cond_v.lower_ == "were") and any(m in ("would", "could", "might", "'d") for m in main_modals):
                _add("subjunctive_past", "仮定法過去", span_txt,
                     "「If + 過去形, S would/could + 原形」で現在の事実に反する仮定（「もし今〜なら…だろうに」）を表します。")
            else:
                _add("conditional_if", "条件節 (if)", span_txt,
                     "「if + S + V」で条件「もし〜なら」を表します。時・条件の副詞節内では未来のことも現在形で表します。")
        elif (
            tok.dep_ == "advcl"
            and tok.tag_ == "VBN"
            and not any(c.dep_ == "mark" for c in children)
        ):
            had_aux = [c for c in aux_list if c.lower_ == "had"]
            if had_aux and (
                had_aux[0].i == 0
                or any(c.dep_ == "nsubj" and had_aux[0].i < c.i < tok.i for c in children)
            ):
                main_modals = [c.lower_ for c in tok.head.children if c.dep_ == "aux" and c.tag_ == "MD"]
                if any(m in ("would", "could", "might", "'d") for m in main_modals):
                    cond_sub = sorted(tok.subtree, key=lambda t: t.i)
                    span_txt = doc[had_aux[0].i:min(cond_sub[-1].i + 1, had_aux[0].i + 9)].text
                    _add("subjunctive_past_perfect", "仮定法過去完了 (if 省略の倒置)", span_txt,
                         "「Had + S + 過去分詞 ...」は「If S had + 過去分詞」から if を省略した倒置で、過去の事実に反する仮定を表します。")

        # ------------------------------------------------------------
        # 15. 前置詞 + 動名詞 (prep + V-ing)
        #     誤爆ガード: "Is [the lady travelling with you] staying...?" のように
        #     文頭 be 動詞 (ROOT) に補語が欠けた疑問文では、本来 "Is ... V-ing" の進行形が
        #     長い主語のせいで前置詞の pcomp に誤吸着されるため、動名詞にせず進行形へ補正する。
        # ------------------------------------------------------------
        if tok.pos_ == "VERB" and tok.tag_ == "VBG" and tok.dep_ == "pcomp" and tok.head.pos_ == "ADP":
            if tok.i in split_prog_idxs and root_be is not None:
                prog_id = "past_progressive" if root_be.tag_ == "VBD" else "present_progressive"
                prog_name = "過去進行形" if root_be.tag_ == "VBD" else "現在進行形"
                _add(
                    prog_id,
                    prog_name,
                    f"{root_be.text} ... {tok.text}",
                    f"文頭の「{root_be.text}」と「{tok.text}」がペアになって進行形の疑問文を作っています（間に長い主語が挟まっています）。",
                    tier="core",
                )
            else:
                _add("gerund_prep", "前置詞 + 動名詞 (-ing)", doc[tok.head.i:min(len(doc), tok.i + 3)].text,
                     f"前置詞「{tok.head.text}」の目的語として動詞を -ing 形（動名詞）にしています（「〜すること」）。")

        # ------------------------------------------------------------
        # 16. 否定疑問文 (Can't you...? / Didn't you...? / Don't you...?)
        # ------------------------------------------------------------
        if tok.dep_ == "neg" and tok.head.pos_ in ("VERB", "AUX") and any(t.text in ("?", "?!") for t in doc):
            # 文頭付近に助動詞 + 否定 + 主語 の語順
            head_aux = [c for c in tok.head.children if c.dep_ == "aux" and c.i < tok.i]
            nsubj = [c for c in tok.head.children if c.dep_ == "nsubj" and c.i > tok.i]
            if head_aux and nsubj and head_aux[0].i <= 2:
                _add("negative_question", "否定疑問文", doc[head_aux[0].i:nsubj[0].i + 1].text + " ...?",
                     "否定疑問文（〜ではないのか？）は、驚き・確認・反語・強い主張のニュアンスを帯びます。")

        # ------------------------------------------------------------
        # 17. 分詞構文 / 後置修飾分詞 (advcl / acl の V-ing / Vpp)
        # ------------------------------------------------------------
        if tok.pos_ == "VERB" and tok.tag_ in ("VBG", "VBN") and tok.dep_ in ("advcl", "acl"):
            has_mark = any(c.dep_ == "mark" for c in children)
            has_aux = bool(aux_list)
            is_going_to = tok.lemma_.lower() == "go" and any(c.dep_ == "xcomp" for c in children)
            if not has_mark and not has_aux and not is_going_to:
                sub = sorted(tok.subtree, key=lambda t: t.i)
                span_txt = doc[tok.i:min(sub[-1].i + 1, tok.i + 6)].text
                if tok.dep_ == "advcl":
                    _add("participle_clause", "分詞構文", span_txt,
                         "接続詞を省いて分詞 (-ing / 過去分詞) で節をつなぐ分詞構文です（時・理由・付帯状況「〜しながら / 〜して」）。")
                elif tok.head.pos_ in ("NOUN", "PRON"):
                    cutoff = min((idx for idx in split_prog_idxs if idx > tok.i), default=len(doc))
                    sub_trimmed = [t for t in sub if t.i < cutoff]
                    last_i = sub_trimmed[-1].i if sub_trimmed else tok.i
                    _add("participle_modifier", "分詞の後置修飾", doc[tok.head.i:min(last_i + 1, tok.i + 4)].text,
                         f"分詞「{tok.text}」以下が直前の名詞「{tok.head.text}」を後ろから修飾しています。")

        # ------------------------------------------------------------
        # 18. 倒置 (There goes ... / Here comes ... / 否定語文頭倒置)
        # ------------------------------------------------------------
        if tok.lower_ in ("there", "here") and tok.i == 0 and tok.dep_ in ("expl", "advmod"):
            if tok.head.pos_ == "VERB" and tok.head.lemma_.lower() in ("go", "come", "stand", "lie", "live", "be"):
                if tok.head.lemma_.lower() != "be":
                    _add("inversion_there", "倒置 (There/Here + V + S)", doc[0:min(len(doc), 5)].text,
                         "「There/Here + 動詞 + 主語」の倒置構文です。「ほら〜が来る / これで〜がおしまいだ」といった臨場感を出します。")
        if tok.lower_ in ("never", "rarely", "seldom", "hardly", "scarcely", "only", "little") and tok.i == 0:
            # 直後に助動詞 + 主語が来れば否定語文頭倒置
            if len(doc) >= 3 and doc[1].pos_ == "AUX" and doc[2].dep_ in ("nsubj", "nsubjpass"):
                _add("inversion_neg", "否定語文頭の倒置", doc[0:min(len(doc), 5)].text,
                     "否定語を強調のため文頭に置いたため、疑問文と同じ「助動詞 + 主語」の倒置が起きています。")
        if tok.i == 0 and len(doc) >= 4:
            pair = f"{doc[0].lower_} {doc[1].lower_}"
            if pair in ("not only", "never before", "no sooner") and doc[2].pos_ == "AUX":
                _add("inversion_neg", "否定語文頭の倒置", doc[0:min(len(doc), 6)].text,
                     f"「{doc[0].text} {doc[1].text}」などの否定表現を文頭に置いたため、「助動詞 + 主語」の倒置が起きています。")

        # ------------------------------------------------------------
        # 19. 口語の強調 now that (= Now, THAT is...) vs 接続詞 now that (今や〜なので)
        # ------------------------------------------------------------
        if tok.lower_ == "now" and tok.i + 1 < len(doc) and doc[tok.i + 1].lower_ == "that":
            t_that = doc[tok.i + 1]
            # "Now that is surprising" / "Now that's what I call..." -> that が主語(nsubj)で直後に be 動詞
            if t_that.i + 1 < len(doc) and doc[t_that.i + 1].lemma_.lower() == "be" and t_that.dep_ == "nsubj":
                _add(
                    "emphatic_now_that",
                    "口語強調の Now, THAT is...",
                    doc[tok.i:min(len(doc), tok.i + 4)].text,
                    "接続詞の「now that（今や〜なので）」ではなく、会話の切り替え・感嘆の「Now（いやあ / ほう）」＋強調の主語「THAT（それこそは！）」です。",
                )
            elif t_that.dep_ == "mark" or (tok.dep_ == "advmod" and t_that.head.dep_ == "advcl"):
                _add(
                    "conj_now_that",
                    "接続詞 now that",
                    doc[tok.i:min(len(doc), tok.i + 5)].text,
                    "「now that + S + V」で「今や〜なので / 〜したからには」という理由・状況変化を表します。",
                )

    return points


# ============================================================
# 統合エントリポイント
# ============================================================

def analyze_linguistics(doc, nlp, include_basic: bool = False) -> dict:
    """
    解析済み spaCy doc に対して タスク C の4要素を一括実行して返す。
    """
    expressions, consumed_tokens, protected_spans = extract_expressions(doc, nlp)
    expr_set = {e["phrase"].lower() for e in expressions}
    collocations = extract_collocations(doc, already_phrases=expr_set)
    colloc_token_map: dict[int, str] = {}
    for col in collocations:
        for idx in col.get("token_indices") or ():
            colloc_token_map.setdefault(idx, col["collocation"])
    chunks = split_chunks(doc, protected_spans=protected_spans)
    grammar = explain_grammar(doc, include_basic=include_basic, already_expressions=expr_set)

    return {
        "expressions": expressions,
        "consumed_tokens": consumed_tokens,
        "collocations": collocations,
        "colloc_token_map": colloc_token_map,
        "chunks": chunks,
        "grammar": grammar,
    }
