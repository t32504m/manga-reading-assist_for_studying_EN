"""
FastAPI (main.py) と Chrome Native Bridge (native_host.py) で共有する軽量サービス層。

注意:
- 軽量ブリッジの高速起動・省メモリ性を保つため、トップレベルで
  annotator / spacy / torch / surya / detector / fastapi / PIL / asker / translator / dictionary
  を import しないこと (すべて各関数内で遅延 import する)。
- Windows OpenBLAS スレッド import デッドロック回避のため、スレッド起動元 (native_host.py 等) で
  必要に応じてメインスレッド側で事前 import した上でサービス関数を呼ぶこと。
"""

from __future__ import annotations

import re
import sys
from typing import Any


class ServiceError(Exception):
    """HTTP / Native Bridge 双方へ統一的にエラー詳細と setup_guide を返す例外。"""

    def __init__(self, detail: str, status_code: int = 500, setup_guide: dict | None = None):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.setup_guide = setup_guide


def clean_text_input(text: str) -> str:
    """Web 選択テキストや手入力英文向けの軽量テキスト整形。"""
    t = (text or "").replace("\ufffd", "").strip()
    t = re.sub(r"(\w)-\s+(\w)", r"\1\2", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def clean_ocr_text(text: str) -> str:
    """OCR 結果の軽いクリーニング。英語マンガ向けに非テキストのゴミを除く。"""
    cleaned = (text or "").replace("\ufffd", "").strip()
    cleaned = re.sub(r"(\w)-\s+(\w)", r"\1\2", cleaned)
    cleaned = re.sub(r"^\s*[/\\|]+\s+", "", cleaned)
    cleaned = re.sub(r"\s+[/\\|]+\s*$", "", cleaned)
    if "(" not in cleaned:
        cleaned = re.sub(r"(?<!\S)\)+(?!\S)", "", cleaned)
    if ")" not in cleaned:
        cleaned = re.sub(r"(?<!\S)\(+(?!\S)", "", cleaned)
    if "[" not in cleaned:
        cleaned = re.sub(r"(?<!\S)\]+(?!\S)", "", cleaned)
    if "]" not in cleaned:
        cleaned = re.sub(r"(?<!\S)\[+(?!\S)", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    if not any("a" <= c.lower() <= "z" for c in cleaned):
        return ""
    return cleaned


def dict_suggest_service(q: str, limit: int = 12) -> dict[str, Any]:
    """見出し語の前方一致サジェストを返す。"""
    import dictionary

    safe_limit = min(max(int(limit or 12), 1), 25)
    db = dictionary.get_dict()
    return {
        "q": q,
        "items": db.suggest_headwords(q, limit=safe_limit),
    }


def dict_entry_service(word: str) -> dict[str, Any]:
    """指定単語の意味(品詞別)・IPA発音・派生語ツリー・関連フレーズを返す。"""
    w = (word or "").strip()
    if not w:
        raise ServiceError("検索する英単語を入力してください。", status_code=400)

    import dictionary
    import word_family

    return word_family.get_dictionary_entry(w, dictionary.get_dict())


def dict_lookup_service(word: str, context: str = "", prefer_fast: bool = False) -> dict[str, Any]:
    """
    単語/表現を辞書引きする。
    prefer_fast=True かつ annotator (spaCy) 未ロード時は SQLite 直参照 (~1ms) を使う。
    """
    if prefer_fast:
        if "annotator" in sys.modules:
            return sys.modules["annotator"].lookup_word(word, context_text=context)
        return _fast_sqlite_lookup(word)

    import annotator

    return annotator.lookup_word(word, context_text=context)


def _fast_sqlite_lookup(raw_word: str) -> dict[str, Any]:
    """spaCy 未ロード時に SQLite 直参照 (~1ms) と簡易語尾復元で辞書引きする。"""
    import dictionary

    db = dictionary.get_dict()
    cleaned = re.sub(r"\s+", " ", (raw_word or "").strip()).strip(".,!?;:\"'()[]{}")
    low = cleaned.lower()
    if not low or not db.available:
        return {"word": cleaned, "lemma": low, "ja": "", "level": "unknown", "pos": None}

    if " " in low:
        ph = db.lookup_phrase(low)
        if ph and (ph.get("ja") or ph.get("en")):
            return {
                "word": cleaned,
                "lemma": ph.get("phrase", low),
                "ja": ph.get("ja") or ph.get("en", ""),
                "level": "phrase",
                "pos": ph.get("pos") or "PHRASE",
            }

    # 軽量語尾復元候補 (spaCy なしで屈折語にも対応)
    cands = [low]
    if low.endswith("ies") and len(low) > 4:
        cands.append(low[:-3] + "y")
    if low.endswith("ied") and len(low) > 4:
        cands.append(low[:-3] + "y")
    if low.endswith("es") and len(low) > 3:
        cands.append(low[:-2])
    if low.endswith("s") and not low.endswith("ss") and len(low) > 3:
        cands.append(low[:-1])
    if low.endswith("ed") and len(low) > 3:
        cands.extend([low[:-1], low[:-2]])
        if len(low) > 4 and low[-3] == low[-4]:
            cands.append(low[:-3])
    if low.endswith("ing") and len(low) > 4:
        cands.extend([low[:-3], low[:-3] + "e"])
        if len(low) > 5 and low[-4] == low[-5]:
            cands.append(low[:-4])
    if low.endswith("ly") and len(low) > 4:
        cands.append(low[:-2])

    chosen = low
    ja = ""
    for cand in cands:
        ja_s, _ = db.lookup_summary(cand, max_items=3)
        if ja_s:
            chosen = cand
            ja = ja_s
            break
    if not ja:
        for cand in cands:
            en_list = db.get_en_word(cand)
            if en_list:
                chosen = cand
                ja = en_list[0].get("en", "")[:80]
                break

    cefr, _ = db.get_cefr(chosen)
    items = db.lookup(chosen, limit=1)
    pos = items[0].get("pos") if items else None
    return {
        "word": cleaned,
        "lemma": chosen,
        "ja": ja,
        "level": cefr,
        "pos": pos,
    }


def analyze_text_service(
    text: str,
    min_level: str = "B1",
    region_id: int | str | None = None,
    show_basic_grammar: bool | None = None,
    clean_mode: str = "input",
) -> dict[str, Any]:
    """テキストを整形して決定論的 NLP 解析を実行する。"""
    import annotator

    cleaned = clean_ocr_text(text) if clean_mode == "ocr" else clean_text_input(text)
    res = annotator.analyze_text(
        cleaned,
        min_level=min_level,
        show_basic_grammar=show_basic_grammar,
    )
    return {
        "region_id": region_id,
        "text": cleaned,
        "ocr_repairs": [],
        **res,
    }


def llm_status_service() -> dict[str, Any]:
    """現在の LLM 利用可否とセットアップ案内を返す。"""
    import asker

    return asker.get_llm_readiness()


def cancel_ask_service(request_id: str) -> dict[str, Any]:
    """進行中の質問・例文生成を中断する。"""
    import asker

    cancelled = asker.cancel_ask(request_id)
    return {"ok": True, "cancelled": cancelled, "request_id": request_id}


def dict_examples_service(
    word: str,
    pos: str = "",
    family_words: list[str] | None = None,
    style: str = "standard",
    request_id: str | None = None,
) -> dict[str, Any]:
    """単語・派生語の例文生成を実行する。"""
    import asker

    try:
        result = asker.generate_examples(
            word,
            pos=pos or "",
            family_words=family_words,
            style=style or "standard",
            request_id=request_id,
        )
        return {"request_id": request_id, **result}
    except asker.AskCancelledError:
        return {"word": word, "request_id": request_id, "cancelled": True}
    except ValueError as e:
        raise ServiceError(str(e), status_code=400) from e
    except Exception as e:
        raise ServiceError(
            f"例文生成エラー: {e}",
            status_code=503,
            setup_guide=asker.build_setup_guide(str(e), feature="examples"),
        ) from e


def ask_service(
    text: str,
    question: str,
    context: str = "",
    translation: str = "",
    history: list[dict] | None = None,
    request_id: str | None = None,
    region_id: int | str | None = None,
) -> dict[str, Any]:
    """英語表現に対する質問回答を実行する。"""
    import asker

    try:
        result = asker.ask(
            text,
            question,
            context=context,
            translation=translation,
            history=history,
            request_id=request_id,
        )
        return {"region_id": region_id, "request_id": request_id, **result}
    except asker.AskCancelledError:
        return {"region_id": region_id, "request_id": request_id, "cancelled": True}
    except Exception as e:
        raise ServiceError(
            f"質問エラー: {e}",
            status_code=503,
            setup_guide=asker.build_setup_guide(str(e), feature="ask"),
        ) from e


def translate_service(
    text: str,
    context: str = "",
    form: str = "plain",
    target_lang: str = "ja",
    glossary: Any = None,
    region_id: int | str | None = None,
) -> dict[str, Any]:
    """英文翻訳を実行する。"""
    if form not in ("plain", "polite", ""):
        raise ServiceError(f"不正な form 指定: {form}", status_code=400)

    import asker
    import translator

    try:
        result = translator.translate(
            text,
            context=context,
            form=form or "plain",
            target_lang=target_lang or "ja",
            glossary=glossary,
        )
        return {"region_id": region_id, **result}
    except Exception as e:
        raise ServiceError(
            f"翻訳エラー: {e}",
            status_code=503,
            setup_guide=asker.build_setup_guide(str(e), feature="translator"),
        ) from e
