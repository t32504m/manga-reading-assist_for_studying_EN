"""
単体英単語辞書・派生語ファミリーツリー構築モジュール

Wiktionary 由来の derived / related リンク、接頭辞・接尾辞の規則、
発音記号 (IPA)、CEFR、対訳・英語定義、関連コロケーション/イディオム/句動詞を統合し、
1 語から派生関係と関連表現をまとめて学習できる辞書エントリを組み立てる。
(※語源/ラテン語語根の解析は行わず、現代英語の品詞・接辞関係に絞る)
"""

from __future__ import annotations

import difflib
import re
import threading
from collections import deque
from typing import Any

from dictionary import CEFR_ORDER, DictionaryDB, _en_freq, get_dict

_ENTRY_CACHE_LOCK = threading.Lock()
_ENTRY_CACHE: dict[str, dict[str, Any]] = {}
_ENTRY_CACHE_MAX = 256

# 接頭辞ルール: (prefix, 日本語ラベル)
_PREFIX_INFO: list[tuple[str, str]] = [
    ("counter", "対抗・逆 counter-"),
    ("under", "不十分・下 under-"),
    ("super", "超・上 super-"),
    ("inter", "相互・間 inter-"),
    ("multi", "多・多数 multi-"),
    ("over", "過度・上 over-"),
    ("anti", "反・対抗 anti-"),
    ("auto", "自動・自己 auto-"),
    ("semi", "半・準 semi-"),
    ("mis", "誤った mis-"),
    ("non", "非・無 non-"),
    ("dis", "否定・分離 dis-"),
    ("pre", "前・あらかじめ pre-"),
    ("post", "後 post-"),
    ("sub", "下・副 sub-"),
    ("out", "上回る・外 out-"),
    ("re", "再び re-"),
    ("un", "否定・逆 un-"),
    ("im", "否定 im-"),
    ("in", "否定・内 in-"),
    ("il", "否定 il-"),
    ("ir", "否定 ir-"),
    ("de", "除去・逆 de-"),
    ("co", "共同 co-"),
    ("en", "〜にする en-"),
    ("em", "〜にする em-"),
]
_OUTER_NEG_PREFIXES = ("un", "non", "dis", "in", "im", "il", "ir", "mis", "re", "over", "under")

# 接尾辞ルール: (suffix, restore_tail_list, relation_label, target_pos)
_SUFFIX_INFO: list[tuple[str, tuple[str, ...], str, str]] = [
    ("lessness", ("", "e"), "名詞化(無) -lessness", "NOUN"),
    ("fulness", ("", "e"), "名詞化(充満) -fulness", "NOUN"),
    ("ization", ("ize", "ise", ""), "名詞化 -ization", "NOUN"),
    ("isation", ("ise", "ize", ""), "名詞化 -isation", "NOUN"),
    ("ability", ("able", "ate", "e", ""), "名詞化 -ability", "NOUN"),
    ("ibility", ("ible", "e", ""), "名詞化 -ibility", "NOUN"),
    ("lessly", ("", "e"), "副詞化(無) -lessly", "ADV"),
    ("fully", ("", "e"), "副詞化 -fully", "ADV"),
    ("ingly", ("", "e"), "副詞化 -ingly", "ADV"),
    ("edly", ("", "e"), "副詞化 -edly", "ADV"),
    ("tion", ("te", "t", "e", ""), "名詞化 -tion", "NOUN"),
    ("sion", ("de", "d", "t", "s", ""), "名詞化 -sion", "NOUN"),
    ("ment", ("", "e"), "名詞化 -ment", "NOUN"),
    ("ness", ("", "e", "y"), "名詞化 -ness", "NOUN"),
    ("ence", ("ent", "e", ""), "名詞化(状態) -ence", "NOUN"),
    ("ance", ("ant", "e", ""), "名詞化(状態) -ance", "NOUN"),
    ("ency", ("ent", "ence", "e", ""), "名詞化(性質) -ency", "NOUN"),
    ("ancy", ("ant", "ance", "e", ""), "名詞化(性質) -ancy", "NOUN"),
    ("less", ("", "e"), "形容詞化(無) -less", "ADJ"),
    ("able", ("", "e", "ate"), "形容詞化(可能) -able", "ADJ"),
    ("ible", ("", "e", "s"), "形容詞化(可能) -ible", "ADJ"),
    ("ical", ("ic", "y", ""), "形容詞化 -ical", "ADJ"),
    ("tive", ("te", "e", ""), "形容詞化 -tive", "ADJ"),
    ("ous", ("", "e", "y"), "形容詞化 -ous", "ADJ"),
    ("ive", ("", "e"), "形容詞化 -ive", "ADJ"),
    ("ful", ("", "e", "y"), "形容詞化 -ful", "ADJ"),
    ("ent", ("e", ""), "名詞/形容詞 -ent", "NOUN"),
    ("ant", ("e", "ate", ""), "名詞/形容詞 -ant", "NOUN"),
    ("ity", ("", "e", "ous"), "名詞化 -ity", "NOUN"),
    ("ism", ("", "e"), "名詞化(主義) -ism", "NOUN"),
    ("ist", ("", "e", "y"), "人・専門家 -ist", "NOUN"),
    ("ize", ("", "e"), "動詞化 -ize", "VERB"),
    ("ise", ("", "e"), "動詞化 -ise", "VERB"),
    ("ify", ("", "e"), "動詞化 -ify", "VERB"),
    ("ate", ("", "e"), "動詞化 -ate", "VERB"),
    ("al", ("", "e"), "形容詞/名詞 -al", "ADJ"),
    ("ic", ("", "e", "y"), "形容詞化 -ic", "ADJ"),
    ("ly", ("", "le", "y"), "副詞化 -ly", "ADV"),
    ("ed", ("", "e"), "過去分詞/形容詞 -ed", "ADJ"),
    ("ing", ("", "e"), "現在分詞/名詞 -ing", "ADJ"),
    ("er", ("", "e"), "人・もの -er", "NOUN"),
    ("or", ("", "e", "ate"), "人・行為者 -or", "NOUN"),
    ("en", ("", "e"), "動詞/形容詞 -en", "VERB"),
]

_POS_LABELS_JA = {
    "VERB": "動詞形の関連語",
    "NOUN": "名詞形の関連語",
    "ADJ": "形容詞形の関連語",
    "ADV": "副詞形の関連語",
    "PREP": "前置詞関連語",
    "ADP": "前置詞関連語",
    "PHRASE": "フレーズ",
}

_COMMON_FORWARD_PREFIXES = ("un", "re", "dis", "non", "over", "under", "mis", "pre", "sub")
_COMMON_FORWARD_SUFFIXES: list[tuple[str, tuple[str, ...]]] = [
    ("ed", ("",)),
    ("ing", ("",)),
    ("ly", ("",)),
    ("ness", ("",)),
    ("ment", ("",)),
    ("able", ("",)),
    ("less", ("",)),
    ("ful", ("",)),
    ("tion", ("te", "e", "")),
    ("ation", ("e", "")),
    ("ity", ("", "e")),
    ("er", ("",)),
    ("or", ("",)),
    ("ive", ("", "e")),
    ("al", ("",)),
]


def _strip_outer_prefix(word: str) -> str:
    w = word.lower()
    for pref in _OUTER_NEG_PREFIXES:
        if w.startswith(pref) and len(w) - len(pref) >= 4:
            return w[len(pref):]
    return w


def _shares_stem(w1: str, w2: str) -> bool:
    """2語が同一語族らしい語幹の重なりを持つか判定する (語源解析はせず綴りベース)。"""
    a = _strip_outer_prefix(w1)
    b = _strip_outer_prefix(w2)
    if len(a) >= 4 and len(b) >= 4 and (a in b or b in a):
        return True
    if len(a) >= 4 and len(b) >= 4 and a[:4] == b[:4]:
        return True
    w1l, w2l = w1.lower(), w2.lower()
    if len(w1l) >= 4 and len(w2l) >= 4 and (w1l in w2l or w2l in w1l):
        return True
    if min(len(a), len(b)) == 3 and a[:3] == b[:3] and (a in b or b in a):
        return True
    return False


def _candidate_morph_parents(word: str, db: DictionaryDB) -> list[tuple[str, str]]:
    """
    接頭辞・接尾辞を剥がして、辞書に存在する一段階親候補 [(parent_word, rel_label), ...] を返す。
    """
    w = word.lower()
    pref_cands: list[tuple[str, str]] = []
    suf_groups: list[tuple[list[str], str]] = []
    probe_words: list[str] = []

    # 1. 接頭辞を剥がす
    for pref, label in _PREFIX_INFO:
        if w.startswith(pref):
            base = w[len(pref):].lstrip("-")
            if len(base) >= 4 and base != w and re.fullmatch(r"[a-z][a-z\-]+", base):
                pref_cands.append((base, label))
                probe_words.append(base)

    # 2. 接尾辞を剥がして原形復元
    for suf, restores, label, _ in _SUFFIX_INFO:
        if not w.endswith(suf) or len(w) - len(suf) < 3:
            continue
        stem = w[:-len(suf)]
        cands = [stem + tail for tail in restores]
        if len(stem) >= 3 and stem[-1] == stem[-2]:
            cands.append(stem[:-1])
        if stem.endswith("i") and len(stem) >= 3:
            cands.append(stem[:-1] + "y")
        if suf == "ly" and stem.endswith("al"):
            cands.append(stem)

        valid_cands = [c for c in cands if len(c) >= 3 and c != w]
        if valid_cands:
            suf_groups.append((valid_cands, label))
            probe_words.extend(valid_cands)

    if not probe_words:
        return []

    existing = db.filter_existing_words(probe_words)
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for base, label in pref_cands:
        if base in existing and base not in seen:
            seen.add(base)
            out.append((base, label))
    for valid_cands, label in suf_groups:
        for c in valid_cands:
            if c in existing and c not in seen:
                seen.add(c)
                out.append((c, label))
                break

    return out


_FORWARD_SUFFIX_SET = {
    "ness", "less", "ful", "ment", "able", "ible", "ly", "ed", "ing",
    "er", "or", "tion", "sion", "ence", "ance", "ive", "al", "ic",
    "ity", "ize", "ous", "ent", "ant",
}


def _candidate_morph_children(word: str, db: DictionaryDB) -> list[tuple[str, str]]:
    """基本語に一般的な接辞を付けた派生候補のうち辞書に実在するものを探す。"""
    w = word.lower()
    if len(w) < 3 or "-" in w or " " in w:
        return []

    pref_cands: list[tuple[str, str]] = []
    suf_groups: list[tuple[list[str], str]] = []
    probe_words: list[str] = []

    for pref in _COMMON_FORWARD_PREFIXES:
        cand = pref + w
        if cand != w:
            label = next((lbl for p, lbl in _PREFIX_INFO if p == pref), f"{pref}-")
            pref_cands.append((cand, label))
            probe_words.append(cand)

    bases = [w]
    if w.endswith("e") and len(w) >= 4:
        bases.append(w[:-1])
    if w.endswith("y") and len(w) >= 4 and w[-2] not in "aeiou":
        bases.append(w[:-1] + "i")
    if w.endswith("te") and len(w) >= 5:
        bases.append(w[:-2])

    for suf, _expected_tails, lbl, _target_pos in _SUFFIX_INFO:
        if suf not in _FORWARD_SUFFIX_SET:
            continue
        group_cands: list[str] = []
        for base in bases:
            cand = base + suf
            if cand != w and len(cand) <= 32:
                if suf == "ed" and w.endswith("d") and cand.endswith("ded"):
                    continue
                group_cands.append(cand)
        if group_cands:
            suf_groups.append((group_cands, lbl))
            probe_words.extend(group_cands)

    if not probe_words:
        return []

    existing = db.filter_existing_words(probe_words)
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for cand, label in pref_cands:
        if cand in existing and cand not in seen:
            seen.add(cand)
            found.append((cand, label))
    for group_cands, lbl in suf_groups:
        for cand in group_cands:
            if cand in existing and cand not in seen:
                seen.add(cand)
                found.append((cand, lbl))
                break

    return found


def infer_relation_label(parent: str, child: str, child_pos: str | None = None) -> str:
    """parent -> child の派生・関連関係を表す短い日本語ラベルを返す。"""
    p = (parent or "").lower()
    c = (child or "").lower()
    if not p or not c or p == c:
        return "関連語"

    for pref, label in _PREFIX_INFO:
        if c == pref + p or c == f"{pref}-{p}":
            return label

    for suf, restores, label, _ in _SUFFIX_INFO:
        if not c.endswith(suf) or len(c) - len(suf) < 3:
            continue
        stem = c[:-len(suf)]
        for tail in restores:
            if stem + tail == p:
                return label
        if len(stem) >= 3 and stem[-1] == stem[-2] and stem[:-1] == p:
            return label
        if stem.endswith("i") and stem[:-1] + "y" == p:
            return label

    # 逆に child が parent の元になっている場合
    for pref, label in _PREFIX_INFO:
        if p == pref + c:
            return "基本語(接頭辞なし)"

    # 接頭辞 + 接尾辞の複合変化 (例: precedent -> unprecedented)
    for pref, p_lbl in _PREFIX_INFO:
        if c.startswith(pref) and len(c) - len(pref) >= 4:
            sub = c[len(pref):]
            for suf, restores, s_lbl, _ in _SUFFIX_INFO:
                if sub.endswith(suf) and len(sub) - len(suf) >= 3:
                    stem = sub[:-len(suf)]
                    if any(stem + t == p for t in restores):
                        return f"{p_lbl.split()[0]} + -{suf}"

    pos_key = (child_pos or "").upper()
    if pos_key in _POS_LABELS_JA:
        return _POS_LABELS_JA[pos_key]
    return "関連語"


def _node_summary(word: str, db: DictionaryDB) -> dict[str, Any]:
    """ツリー内の 1 ノード分のメタ情報 (品詞/CEFR/発音/日本語訳/英語定義) を取得する。"""
    w = word.lower()
    cefr, _ = db.get_cefr(w)
    pron = db.get_pronunciation(w)
    items = db.lookup(w, limit=2)
    pos = ""
    ja = ""
    en = ""
    is_rare = False

    if items:
        for it in items:
            if not pos and it.get("pos"):
                pos = it.get("pos") or ""
            if not en and it.get("en"):
                en = it.get("en") or ""
        ja_list: list[str] = []
        for it in items:
            jg = it.get("ja") or ""
            if jg and jg not in ja_list:
                ja_list.append(jg)
        ja = "；".join(ja_list[:2])
    if not pos or not en:
        en_items = db.get_en_word(w)
        if en_items:
            if not pos:
                pos = en_items[0].get("pos") or ""
            if not en:
                en = en_items[0].get("en") or ""
            if not items:
                is_rare = bool(en_items[0].get("is_rare"))
        if not ja and not items:
            # 接頭辞ルールのみのフォールバック訳があれば利用
            fb = db.lookup(w, limit=1)
            if fb:
                ja = fb[0].get("ja") or ""

    if not pos and items:
        pos = items[0].get("pos") or ""

    return {
        "word": w,
        "pos": pos or "",
        "cefr": cefr if cefr and cefr != "unknown" else "",
        "ipa": pron.get("ipa_us") or pron.get("ipa") or pron.get("ipa_uk") or "",
        "ja": ja,
        "en": en,
        "is_rare": is_rare,
    }


def _find_family_root(target: str, db: DictionaryDB) -> str:
    """
    target から上位の親候補 (Wiktionary derived元 + 接辞剥離) を最大3ホップ辿り、
    最も自然で中心となる基本語をファミリーのルートとして選ぶ。
    """
    target_l = target.lower()
    best_root = target_l
    best_score = (_en_freq(target_l) - (0.4 if len(target_l) > 10 else 0.0), -len(target_l))

    queue: deque[tuple[str, int]] = deque([(target_l, 0)])
    visited = {target_l}

    while queue:
        cur, depth = queue.popleft()
        if depth >= 3:
            continue
        rels = db.get_word_relations(cur)
        parent_cands: list[str] = []
        for p in rels.get("parents", []):
            if " " not in p and p != cur and _shares_stem(cur, p):
                parent_cands.append(p)
        for p, _ in _candidate_morph_parents(cur, db):
            if p not in parent_cands:
                parent_cands.append(p)

        for p in parent_cands:
            if p in visited or not db.word_exists_any(p):
                continue
            visited.add(p)
            p_freq = _en_freq(p)
            # ルート候補が極端にマイナーな語 (preced など不完全語幹) でなければ採用
            if p_freq >= 1.5 or p in rels.get("parents", []):
                # 短い基本語・頻度の高い基本語にボーナス
                score = (p_freq + 0.35 * (len(target_l) - len(p)) / max(1, len(target_l)), -len(p))
                if score > best_score or (p in rels.get("parents", []) and len(p) < len(best_root) and p_freq >= 1.2):
                    best_score = score
                    best_root = p
                queue.append((p, depth + 1))

    return best_root


def build_word_family_tree(target: str, db: DictionaryDB, max_nodes: int = 26) -> dict[str, Any]:
    """
    指定単語を含む派生語・関連語ファミリーツリーを構築する (最大 max_nodes ノード)。
    """
    t_word = re.sub(r"\s+", " ", (target or "").strip().lower())
    if not t_word or " " in t_word:
        # 複合フレーズ時は主要語・そのまま単一ノードで返す
        summary = _node_summary(t_word, db)
        summary.update({"relation": "見出し表現", "is_target": True, "children": []})
        return {"root": t_word, "node_count": 1, "tree": summary}

    root = _find_family_root(t_word, db)

    # グラフ展開: edges[parent] -> list of child
    adj: dict[str, list[str]] = {}
    depth_map: dict[str, int] = {root: 0}
    bfs: deque[str] = deque([root])
    seen = {root}

    # target までの経路が切り落とされないよう明示的に展開して優先する
    must_keep: set[str] = {root, t_word}

    def _expand_word(u: str) -> list[str]:
        rels = db.get_word_relations(u)
        cands: list[str] = []
        seen_c: set[str] = set()
        for w in rels.get("derived", []):
            if " " not in w and w != u and w not in seen_c and (w.count("-") <= 1):
                seen_c.add(w)
                cands.append(w)
        for w in rels.get("related", []):
            if " " not in w and w != u and w not in seen_c and "-" not in w and _shares_stem(u, w):
                seen_c.add(w)
                cands.append(w)
        for w, _ in _candidate_morph_children(u, db):
            if w != u and w not in seen_c:
                seen_c.add(w)
                cands.append(w)
        return cands

    max_depth = 2
    while bfs:
        u = bfs.popleft()
        d = depth_map[u]
        if d >= max_depth:
            continue
        children_raw = _expand_word(u)
        # 品質・頻度で上位候補のみ残す
        scored_children: list[tuple[tuple, str]] = []
        for c in children_raw:
            if c in seen:
                continue
            freq = _en_freq(c)
            cefr, _ = db.get_cefr(c)
            has_ja = bool(db.lookup(c, limit=1))
            is_hyphen = "-" in c
            # 無意味な超マイナー語や長いハイフン語を抑える (target は無条件で保持)
            if c != t_word and is_hyphen:
                continue
            if c != t_word and freq < 1.0 and not has_ja and cefr == "unknown":
                continue
            prio_tuple = (
                1 if c == t_word else 0,
                1 if (cefr and cefr != "unknown") else 0,
                1 if has_ja else 0,
                freq,
                -len(c),
            )
            scored_children.append((prio_tuple, c))
        scored_children.sort(key=lambda x: x[0], reverse=True)

        kept_children: list[str] = []
        cap_per_node = 14 if d == 0 else 8
        for _, c in scored_children[:cap_per_node]:
            seen.add(c)
            depth_map[c] = d + 1
            kept_children.append(c)
            bfs.append(c)
        if kept_children:
            adj[u] = kept_children

    # 万一 target が BFS で繋がらなかった場合、形態素親またはルート直下に確実に接続する
    if t_word not in seen:
        placed = False
        for mp, _ in _candidate_morph_parents(t_word, db):
            if mp in seen:
                adj.setdefault(mp, []).append(t_word)
                depth_map[t_word] = depth_map[mp] + 1
                seen.add(t_word)
                placed = True
                break
        if not placed:
            adj.setdefault(root, []).insert(0, t_word)
            depth_map[t_word] = 1
            seen.add(t_word)

    # parent_of を構築し must_keep 経路を算出
    parent_of: dict[str, str] = {}
    for p, chs in adj.items():
        for c in chs:
            if c not in parent_of:
                parent_of[c] = p
    cur_p = t_word
    while cur_p in parent_of:
        p = parent_of[cur_p]
        must_keep.add(p)
        cur_p = p

    # max_nodes に収まるよう全ノードをランク付けして絞り込み
    all_candidates = list(seen)
    if len(all_candidates) > max_nodes:
        def _rank_node(w: str):
            cefr, _ = db.get_cefr(w)
            has_ja = bool(db.lookup(w, limit=1))
            return (
                1 if w in must_keep else 0,
                -depth_map.get(w, 9),
                1 if (cefr and cefr != "unknown") else 0,
                1 if has_ja else 0,
                _en_freq(w),
                -len(w),
            )

        selected = set(sorted(all_candidates, key=_rank_node, reverse=True)[:max_nodes])
        selected.update(must_keep)
    else:
        selected = seen

    def _build_rec(node_w: str, rel_label: str) -> dict[str, Any]:
        info = _node_summary(node_w, db)
        info["relation"] = rel_label
        info["is_target"] = node_w == t_word
        child_dicts: list[dict[str, Any]] = []
        for ch in adj.get(node_w, []):
            if ch not in selected:
                continue
            ch_info = _node_summary(ch, db)
            lbl = infer_relation_label(node_w, ch, ch_info.get("pos"))
            child_dicts.append(_build_rec(ch, lbl))
        # 子ノード見やすさ順: target経路優先 -> CEFRあり -> 頻度降順 -> 短さ
        child_dicts.sort(
            key=lambda x: (
                0 if (x["is_target"] or any(gc.get("is_target") for gc in x.get("children", []))) else 1,
                0 if x["cefr"] else 1,
                -_en_freq(x["word"]),
                len(x["word"]),
            )
        )
        info["children"] = child_dicts
        return info

    tree = _build_rec(root, "中心語" if root != t_word else "検索語")

    def _count_nodes(n: dict[str, Any]) -> int:
        return 1 + sum(_count_nodes(c) for c in n.get("children", []))

    return {
        "root": root,
        "node_count": _count_nodes(tree),
        "tree": tree,
    }


def find_word_phrases(word: str, db: DictionaryDB, limit_each: int = 12) -> dict[str, list[dict[str, Any]]]:
    """
    指定単語を含む句動詞 (phrasal_verbs)・イディオム (idioms)・連語 (collocations) を収集する。
    """
    w = re.sub(r"\s+", " ", (word or "").strip().lower())
    empty = {"phrasal_verbs": [], "idioms": [], "collocations": []}
    if not w or not db.available:
        return empty

    wb_re = re.compile(rf"(?<![a-z0-9\-]){re.escape(w)}(?![a-z0-9\-])")
    common_map = db.get_common_phrases_map()
    sql_cands = db.query_phrase_candidates(w, limit=140)

    phrasal_map: dict[str, dict[str, Any]] = {}
    idiom_map: dict[str, dict[str, Any]] = {}
    colloc_map: dict[str, dict[str, Any]] = {}

    def _score_phrase(ph: str, ja: str, en: str, is_curated: bool = False) -> tuple:
        ws = ph.split()
        starts_with = 1 if (ws and ws[0] == w) else 0
        has_ja = 1 if ja else 0
        freqs = [_en_freq(t) for t in ws]
        min_f = min(freqs) if freqs else 0.0
        return (1 if is_curated else 0, starts_with, has_ja, min_f, -len(ws), -len(ph))

    def _add_item(bucket: dict[str, dict[str, Any]], phrase: str, pos: str, ja: str, en: str, source: str, curated: bool = False):
        ph = re.sub(r"\s+", " ", phrase.strip().lower())
        if not ph or " " not in ph or not wb_re.search(ph):
            return
        if ph not in bucket:
            bucket[ph] = {
                "phrase": ph,
                "pos": pos or "PHRASE",
                "ja": ja or "",
                "en": en or "",
                "source": source,
                "_score": _score_phrase(ph, ja, en, curated),
            }
        else:
            if ja and not bucket[ph]["ja"]:
                bucket[ph]["ja"] = ja
            if en and not bucket[ph]["en"]:
                bucket[ph]["en"] = en

    # 1. common_phrases RAMキャッシュから全件高速走査 (1ms未満)
    for ph, info in common_map.items():
        if w in ph and wb_re.search(ph):
            pos = info.get("pos") or "PHRASE"
            target_bucket = phrasal_map if pos == "VERB" else idiom_map
            _add_item(target_bucket, ph, pos, info.get("ja", ""), "", info.get("source", "common_phrases"))

    # 2. curated (phrasal_verbs.tsv / idioms_curated.tsv)
    for it in sql_cands.get("curated", []):
        pos = (it.get("pos") or "").upper()
        target_bucket = phrasal_map if pos == "VERB" else idiom_map
        _add_item(target_bucket, it["phrase"], pos, it.get("ja", ""), "", "curated", curated=True)

    # 3. phrase_catalog
    for it in sql_cands.get("catalog", []):
        kind = it.get("kind") or "idiom"
        target_bucket = phrasal_map if kind == "phrasal" or it.get("pos") == "VERB" else idiom_map
        _add_item(target_bucket, it["phrase"], it.get("pos", "PHRASE"), "", it.get("en", ""), "phrase_catalog")

    # 4. entries (wiktionary / jmdict / ejdict) -> コロケーション / 句動詞補完
    for it in sql_cands.get("entries", []):
        ph = it["phrase"]
        pos = (it.get("pos") or "").upper()
        ja = it.get("ja") or ""
        en = it.get("en") or ""
        if len(ph.split()) > 5 or len(ja) > 55:
            continue
        if ph in idiom_map or ph in phrasal_map:
            if ph in idiom_map and ja and not idiom_map[ph]["ja"]:
                idiom_map[ph]["ja"] = ja
            if ph in phrasal_map and ja and not phrasal_map[ph]["ja"]:
                phrasal_map[ph]["ja"] = ja
            continue
        if pos == "VERB" and ph.startswith(w + " ") and len(ph.split()) <= 3:
            _add_item(phrasal_map, ph, pos, ja, en, it.get("source", "dict"))
        elif pos != "PROPN":
            _add_item(colloc_map, ph, pos or "PHRASE", ja, en, it.get("source", "dict"))

    def _finalize(bucket: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        vals = sorted(bucket.values(), key=lambda x: x["_score"], reverse=True)[:limit_each]
        for v in vals:
            v.pop("_score", None)
        return vals

    return {
        "phrasal_verbs": _finalize(phrasal_map),
        "idioms": _finalize(idiom_map),
        "collocations": _finalize(colloc_map),
    }


def _suggest_for_missing_word(raw_word: str, db: DictionaryDB, limit: int = 8) -> list[dict[str, Any]]:
    """辞書に無い語・誤綴り (例: precedention -> precedent) に対する近い見出し候補を返す。"""
    w = re.sub(r"[^a-z\-']", "", (raw_word or "").strip().lower())
    if not w:
        return []
    candidates: dict[str, dict[str, Any]] = {}

    # 1. 接尾辞差し替えヒューリスティック (precedention -> precedent, precedence, precede)
    for bad_suf in ("tion", "sion", "ation", "ment", "ness", "ity", "able", "ible", "al", "ic", "ous", "ly", "ed", "ing", "ize", "ise"):
        if w.endswith(bad_suf) and len(w) - len(bad_suf) >= 3:
            stem = w[:-len(bad_suf)]
            for s_alt in (stem, stem + "e", stem + "t", stem + "ent", stem + "ence", stem + "ant", stem + "ance", stem + "ate"):
                if db.word_exists_any(s_alt) and s_alt not in candidates:
                    cefr, _ = db.get_cefr(s_alt)
                    ja_s, _ = db.lookup_summary(s_alt, max_items=2)
                    candidates[s_alt] = {
                        "word": s_alt,
                        "cefr": cefr if cefr != "unknown" else "",
                        "ja": ja_s,
                    }

    # 2. 最長共通接頭辞で前方一致候補を収集 + difflib 類似度ランク
    bucket_words: dict[str, dict[str, Any]] = {}
    for pref_len in range(min(len(w), 7), 1, -1):
        for item in db.suggest_headwords(w[:pref_len], limit=40):
            bucket_words.setdefault(item["word"], item)
        if len(bucket_words) >= 35:
            break

    close = difflib.get_close_matches(w, list(bucket_words.keys()), n=limit, cutoff=0.55)
    for cw in close:
        candidates.setdefault(cw, bucket_words[cw])

    if len(candidates) < limit:
        for bw, item in bucket_words.items():
            if bw not in candidates:
                candidates[bw] = item
            if len(candidates) >= limit * 2:
                break

    ranked = sorted(
        candidates.values(),
        key=lambda c: (
            difflib.SequenceMatcher(None, w, c["word"]).ratio() + (0.15 if _en_freq(c["word"]) >= 3.0 else 0.0),
            _en_freq(c["word"]),
        ),
        reverse=True,
    )
    return ranked[:limit]


def get_dictionary_entry(raw_word: str, db: DictionaryDB | None = None) -> dict[str, Any]:
    """
    単体辞書ページ (`dict.html`) 向けの完全な辞書レスポンスを組み立てる。
    見つからない場合は近い候補一覧と推定ツリー (suggested_tree) を返す。
    """
    if db is None:
        db = get_dict()

    word = re.sub(r"\s+", " ", (raw_word or "").strip().lower())
    if not word:
        return {"word": "", "found": False, "suggestions": [], "error": "検索語が空です"}

    if not db.available:
        return {"word": word, "found": False, "suggestions": [], "error": "辞書DB (dict.sqlite) が未構築です"}

    use_cache = (db is get_dict())
    if use_cache:
        with _ENTRY_CACHE_LOCK:
            cached = _ENTRY_CACHE.get(word)
        if cached is not None:
            return cached

    exists = db.word_exists_any(word)
    if not exists:
        suggestions = _suggest_for_missing_word(word, db, limit=8)
        suggested_tree = None
        if suggestions:
            suggested_tree = build_word_family_tree(suggestions[0]["word"], db)
        return {
            "word": word,
            "found": False,
            "suggestions": suggestions,
            "suggested_tree": suggested_tree,
        }

    cefr, cefr_src = db.get_cefr(word)
    pron = db.get_pronunciation(word)
    meanings_by_pos = db.lookup_by_pos(word, limit_per_pos=5)
    summary_ja, _ = db.lookup_summary(word, max_items=3)
    if not summary_ja and meanings_by_pos:
        for plist in meanings_by_pos.values():
            first_ja = next((s.get("ja") for s in plist if s.get("ja")), "")
            if first_ja:
                summary_ja = first_ja
                break
    family = build_word_family_tree(word, db)
    phrases = find_word_phrases(word, db, limit_each=12)

    entry = {
        "word": word,
        "found": True,
        "cefr": cefr if cefr != "unknown" else "unknown",
        "cefr_source": cefr_src,
        "pronunciation": pron,
        "summary_ja": summary_ja,
        "meanings_by_pos": meanings_by_pos,
        "family": family,
        "phrases": phrases,
    }
    if use_cache:
        with _ENTRY_CACHE_LOCK:
            if len(_ENTRY_CACHE) >= _ENTRY_CACHE_MAX:
                _ENTRY_CACHE.pop(next(iter(_ENTRY_CACHE)))
            _ENTRY_CACHE[word] = entry
    return entry
