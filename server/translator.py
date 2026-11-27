"""
翻訳エンジン: PLaMo 3 Translate 0.8B (llama.cpp) + 設定による Ollama / OpenAI互換 切替対応

方針:
  - 全文翻訳のみを担当する(単語・句動詞・文法の決定的解析とは完全分離)。
  - オンデマンド(/translate 呼び出し時)のみ実行し、/words の即時表示を阻害しない。
  - provider == "plamo_local" (既定): 初回翻訳時に llama-server を自動起動して常駐再利用。
  - provider == "ollama" / "openai_compat": asker.chat_complete() を介して指定 LLM で翻訳。
  - Windows の日本語パス問題を回避するため、PLaMo 起動時はモデルディレクトリを cwd にして起動する。
"""

from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

import asker
import config_store

SERVER_DIR = Path(__file__).parent
DEFAULT_BIN = SERVER_DIR / "bin" / "llama.cpp" / "llama-server.exe"
DEFAULT_MODELS_DIR = SERVER_DIR / "models"
DEFAULT_MODEL = DEFAULT_MODELS_DIR / "plamo-3-translate-0.8b-Q4_K_M.gguf"

LLAMA_CTX_SIZE = int(os.environ.get("LLAMA_CTX_SIZE", "4096"))
LLAMA_TIMEOUT = float(os.environ.get("LLAMA_TIMEOUT", "60"))
MODEL_ALIAS = "plamo-3-translate"

_proc: subprocess.Popen | None = None
_lock = threading.Lock()


def _get_tr_cfg() -> dict[str, Any]:
    return config_store.get_config()["translator"]


def _resolve_bin(tr_cfg: dict[str, Any] | None = None) -> Path | None:
    cfg = tr_cfg if tr_cfg is not None else _get_tr_cfg()
    for cand in (cfg.get("llama_server_bin"), os.environ.get("LLAMA_SERVER_BIN")):
        if cand:
            p = Path(str(cand))
            if p.exists():
                return p
    if DEFAULT_BIN.exists():
        return DEFAULT_BIN
    found = shutil.which("llama-server")
    return Path(found) if found else None


def _resolve_model(tr_cfg: dict[str, Any] | None = None) -> Path | None:
    cfg = tr_cfg if tr_cfg is not None else _get_tr_cfg()
    for cand in (cfg.get("plamo_model_path"), os.environ.get("PLAMO_MODEL_PATH")):
        if cand:
            p = Path(str(cand))
            if p.exists():
                return p
    if DEFAULT_MODEL.exists():
        return DEFAULT_MODEL
    if DEFAULT_MODELS_DIR.exists():
        candidates = sorted(DEFAULT_MODELS_DIR.glob("*plamo*.gguf"))
        if candidates:
            return candidates[0]
    return None


def _server_url(tr_cfg: dict[str, Any] | None = None) -> str:
    cfg = tr_cfg if tr_cfg is not None else _get_tr_cfg()
    return str(cfg.get("llama_server_url") or "http://127.0.0.1:8081").strip().rstrip("/")


def _host_port_from_url(url: str) -> tuple[str, int]:
    try:
        u = urlparse(url)
        host = u.hostname or "127.0.0.1"
        port = int(u.port or (443 if u.scheme == "https" else 80))
        return host, port
    except Exception:
        return "127.0.0.1", 8081


def is_server_healthy(timeout: float = 1.0, server_url: str | None = None) -> bool:
    url = (server_url or _server_url()).rstrip("/")
    try:
        r = requests.get(f"{url}/health", timeout=timeout)
        if not r.ok:
            return False
        data = r.json()
        return isinstance(data, dict) and data.get("status") == "ok"
    except Exception:
        return False


def get_status(probe: bool = False) -> dict[str, Any]:
    """現在の翻訳エンジン状態を返す。probe=False 時はネットワーク通信を行わない。"""
    cfg = config_store.get_config()
    tr_cfg = cfg["translator"]
    llm_cfg = cfg["llm"]
    provider = tr_cfg.get("provider", "plamo_local")
    bin_path = _resolve_bin(tr_cfg)
    model_path = _resolve_model(tr_cfg)
    server_url = _server_url(tr_cfg)
    autostart = bool(tr_cfg.get("llama_autostart", True))

    if provider == "plamo_local":
        running = (
            is_server_healthy(timeout=0.5, server_url=server_url)
            if probe
            else bool(_proc is not None and _proc.poll() is None)
        )
        llm_model = None
    else:
        running = True
        llm_model = (
            tr_cfg.get("llm_model")
            or (llm_cfg.get("ask_model") if provider == "ollama" else llm_cfg.get("openai_ask_model"))
            or "auto"
        )

    return {
        "provider": provider,
        "running": running,
        "autostart": autostart,
        "server_url": server_url,
        "bin_available": bin_path is not None,
        "model_available": model_path is not None,
        "model_name": model_path.name if model_path else None,
        "llm_model": llm_model,
    }


def ensure_started(wait_timeout: float = 30.0) -> None:
    """llama-server が応答可能であることを保証する。未起動なら自動起動する。"""
    tr_cfg = _get_tr_cfg()
    server_url = _server_url(tr_cfg)
    autostart = bool(tr_cfg.get("llama_autostart", True))

    if is_server_healthy(timeout=0.8, server_url=server_url):
        return

    with _lock:
        if is_server_healthy(timeout=0.8, server_url=server_url):
            return
        if not autostart:
            raise RuntimeError(
                f"llama-server ({server_url}) が起動していません。"
                "手動起動するか設定で自動起動を有効にしてください。"
            )

        global _proc
        if _proc is not None and _proc.poll() is None:
            pass
        else:
            bin_path = _resolve_bin(tr_cfg)
            if bin_path is None:
                raise RuntimeError(
                    f"llama-server バイナリが見つかりません ({DEFAULT_BIN})。"
                    "setup.bat を実行するか設定で翻訳エンジンを Ollama / API に切り替えてください。"
                )
            model_path = _resolve_model(tr_cfg)
            if model_path is None:
                raise RuntimeError(
                    f"PLaMo 3 Translate GGUF が見つかりません ({DEFAULT_MODEL})。"
                    "setup.bat を実行するか設定で翻訳エンジンを Ollama / API に切り替えてください。"
                )

            host, port = _host_port_from_url(server_url)
            cmd = [
                str(bin_path),
                "-m", model_path.name,
                "-c", str(LLAMA_CTX_SIZE),
                "--host", host,
                "--port", str(port),
                "--alias", MODEL_ALIAS,
                "--jinja",
                "--no-prefill-assistant",
            ]
            print(f"[translator] llama-server を起動中: {model_path.name} ({server_url})")
            creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            # Windows の日本語パス問題を回避するため cwd=model_path.parent + 相対ファイル名で起動
            _proc = subprocess.Popen(
                cmd,
                cwd=str(model_path.parent),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )

        deadline = time.perf_counter() + wait_timeout
        while time.perf_counter() < deadline:
            if _proc is not None and _proc.poll() is not None:
                err_tail = ""
                try:
                    if _proc.stderr:
                        err_tail = _proc.stderr.read()[-800:]
                except Exception:
                    pass
                code = _proc.returncode
                _proc = None
                raise RuntimeError(f"llama-server が起動失敗しました (exit={code}): {err_tail}")
            if is_server_healthy(timeout=0.5, server_url=server_url):
                print(f"[translator] llama-server 準備完了 ({server_url})")
                return
            time.sleep(0.25)

        raise RuntimeError(f"llama-server の起動がタイムアウトしました ({wait_timeout}s)")


def shutdown() -> None:
    """自前起動した llama-server プロセスを終了する。"""
    global _proc
    with _lock:
        if _proc is not None and _proc.poll() is None:
            print("[translator] llama-server を終了中...")
            _proc.terminate()
            try:
                _proc.wait(timeout=5)
            except Exception:
                _proc.kill()
        _proc = None


atexit.register(shutdown)


def _sanitize_pfml(s: str) -> str:
    """予約トークン <|plamo:...|> の誤混入を防ぐ。"""
    return s.replace("<|plamo:", "<|plamo_").strip()


def build_pfml3_prompt(
    text: str,
    *,
    source_lang: str = "en",
    target_lang: str = "ja",
    form: str | None = "plain",
    context: str = "",
    glossary: dict[str, str] | None = None,
) -> str:
    """PLaMo 3 Translate 用の PFML3 プロンプトを構築する。"""
    parts = ["<|plamo:tag|>dataset<|plamo:msg|>translation"]

    ctx = _sanitize_pfml(context) if context else ""
    if ctx:
        parts.append(f"<|plamo:tag|>context<|plamo:msg|>{ctx}")

    if glossary:
        entries = [
            (_sanitize_pfml(k), _sanitize_pfml(v))
            for k, v in glossary.items()
            if k and v and k.strip() and v.strip()
        ]
        if entries:
            parts.append("<|plamo:tag|>glossary")
            for src, tgt in entries:
                parts.append(f"<|plamo:index|>{src}<|plamo:item|>{tgt}")

    src_text = _sanitize_pfml(text)
    if source_lang:
        parts.append(f"<|plamo:tag|>input<|plamo:key|>lang<|plamo:val|>{source_lang}<|plamo:msg|>{src_text}")
    else:
        parts.append(f"<|plamo:tag|>input<|plamo:msg|>{src_text}")

    out_tag = f"<|plamo:tag|>output<|plamo:key|>lang<|plamo:val|>{target_lang}"
    if target_lang == "ja" and form in ("plain", "polite"):
        out_tag += f"<|plamo:key|>form<|plamo:val|>{form}"
    out_tag += "<|plamo:msg|>"
    parts.append(out_tag)

    return "".join(parts)


def _translate_via_llm(
    cleaned: str,
    *,
    provider: str,
    context: str = "",
    form: str = "plain",
    target_lang: str = "ja",
    glossary: dict[str, str] | None = None,
    max_tokens: int = 512,
) -> dict[str, Any]:
    cfg = config_store.get_config()
    tr_cfg = cfg["translator"]
    llm_cfg = cfg["llm"]

    target_model = str(tr_cfg.get("llm_model") or "").strip()
    if not target_model:
        target_model = (
            str(llm_cfg.get("ask_model") or "").strip()
            if provider == "ollama"
            else str(llm_cfg.get("openai_ask_model") or "gpt-4o-mini").strip()
        )

    if target_lang == "ja-easy":
        lang_desc = "やさしい日本語"
    elif target_lang == "ja":
        lang_desc = "自然な日本語"
    else:
        lang_desc = target_lang

    style_desc = (
        "丁寧語・敬体（です/ます調）"
        if form == "polite"
        else "漫画のセリフとして自然な常体・口語（だ/である・話し言葉）"
    )

    sys_prompt = (
        f"あなたは英語漫画の翻訳者です。英語のセリフを{lang_desc}に翻訳してください。"
        f"文体は{style_desc}にしてください。"
        "翻訳文のみを出力し、解説・注釈・前置き・引用符は一切書かないでください。"
    )
    user_parts: list[str] = []
    if context and context.strip():
        user_parts.append(f"【前後のセリフ（文脈の参考）】\n{context.strip()}")
    if glossary:
        pairs = [f"{k} => {v}" for k, v in glossary.items() if k and v]
        if pairs:
            user_parts.append("【用語集】\n" + "\n".join(pairs))
    user_parts.append(f"【翻訳対象】\n{cleaned}")

    res = asker.chat_complete(
        [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ],
        provider=provider,
        model=target_model,
        temperature=0.1,
        max_tokens=max_tokens,
        num_ctx=4096,
    )
    out = res["content"].strip()
    if len(out) >= 2 and out[0] == out[-1] and out[0] in ('"', "'"):
        out = out[1:-1].strip()
    return {
        "translation": out,
        "elapsed_ms": res["elapsed_ms"],
        "model": res["model"],
        "provider": res["provider"],
    }


def translate(
    text: str,
    *,
    context: str = "",
    form: str = "plain",
    target_lang: str = "ja",
    glossary: dict[str, str] | None = None,
    max_tokens: int = 512,
) -> dict[str, Any]:
    """
    英文を設定された翻訳エンジン (PLaMo 3 / Ollama / OpenAI互換 API) で日本語に翻訳する。

    戻り値: {"translation": str, "elapsed_ms": float, "model": str, "provider": str}
    """
    cleaned = text.strip()
    tr_cfg = _get_tr_cfg()
    provider = str(tr_cfg.get("provider") or "plamo_local").strip()

    if not cleaned:
        return {"translation": "", "elapsed_ms": 0.0, "model": MODEL_ALIAS, "provider": provider}

    if provider in ("ollama", "openai_compat"):
        return _translate_via_llm(
            cleaned,
            provider=provider,
            context=context,
            form=form,
            target_lang=target_lang,
            glossary=glossary,
            max_tokens=max_tokens,
        )

    ensure_started()
    server_url = _server_url(tr_cfg)

    prompt = build_pfml3_prompt(
        cleaned,
        source_lang="en",
        target_lang=target_lang,
        form=form if target_lang == "ja" else None,
        context=context,
        glossary=glossary,
    )

    body = {
        "model": MODEL_ALIAS,
        "prompt": prompt,
        "temperature": 0,
        "max_tokens": max_tokens,
        "stop": ["<|plamo:tag|>", "<|plamo:bos|>"],
    }

    t0 = time.perf_counter()
    r = requests.post(f"{server_url}/v1/completions", json=body, timeout=LLAMA_TIMEOUT)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if not r.ok:
        raise RuntimeError(f"llama-server エラー: HTTP {r.status_code} {r.text[:300]}")
    resp = r.json()

    raw_out = ""
    choices = resp.get("choices") or []
    if choices:
        raw_out = str(choices[0].get("text") or "")

    for stop_tok in ("<|plamo:tag|>", "<|plamo:bos|>"):
        if stop_tok in raw_out:
            raw_out = raw_out.split(stop_tok, 1)[0]

    model_path = _resolve_model(tr_cfg)
    return {
        "translation": raw_out.strip(),
        "elapsed_ms": round(elapsed_ms, 1),
        "model": model_path.name if model_path else MODEL_ALIAS,
        "provider": "plamo_local",
    }
