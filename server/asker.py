"""
オンデマンド英語学習 Q&A & VLM OCR エンジン (Ollama / OpenAI互換 API 対応)

役割分担:
  - 単語・イディオム・コロケーション・チャンク・文法: 古典 NLP + SQLite 統合辞書 (即時・決定的)
  - 全文翻訳: PLaMo 3 Translate 0.8B / llama.cpp (設定で Ollama / OpenAI互換 へも切替可)
  - 質問・ニュアンス解説 / 装飾文字 VLM OCR:
      設定ストア (config_store.py / server/config.json) に従い、
      Ollama ローカル LLM または OpenAI 互換 API (OpenAI / Gemini / LM Studio / OpenRouter 等) を呼び出す。
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests

import config_store

ASK_TIMEOUT = float(os.environ.get("ASK_TIMEOUT", "90"))

_ASK_MODEL_PREFS = (
    "gemma4:e4b",
    "gemma4:e2b",
    "gemma3:4b-it-qat",
    "gemma3:4b",
    "qwen3.5:9b",
    "qwen3:8b",
    "qwen3.5:4b",
    "qwen3:4b",
)
_VLM_MODEL_PREFS = (
    "gemma4:e4b",
    "gemma4:e2b",
    "gemma3:4b-it-qat",
    "gemma3:4b",
    "qwen3.5:9b",
    "qwen3.5:4b",
)

_lock = threading.Lock()
_ollama_proc: subprocess.Popen | None = None

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

_ask_cancels_lock = threading.Lock()
_ask_cancels: dict[str, threading.Event] = {}
_ask_responses: dict[str, requests.Response] = {}


class AskCancelledError(Exception):
    """ユーザー操作によって LLM 回答生成が停止されたことを示す例外。"""


def cancel_ask(request_id: str) -> bool:
    """進行中の質問リクエストをキャンセルし、接続中ストリームを即座に切断する。"""
    rid = (request_id or "").strip()
    if not rid:
        return False
    resp: requests.Response | None = None
    with _ask_cancels_lock:
        ev = _ask_cancels.get(rid)
        if ev is not None:
            ev.set()
        resp = _ask_responses.get(rid)
    if resp is not None:
        try:
            resp.close()
        except Exception:
            pass
    return ev is not None


def _strip_think_tags(text: str) -> str:
    """推論モデルが本文に混入した <think>...</think> ブロックを除去する。"""
    cleaned = _THINK_RE.sub("", text or "")
    # 閉じタグ欠落の先頭 <think> が残った場合も末尾まで除去
    cleaned = re.sub(r"^\s*<think>.*$", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
    return cleaned.strip()


def _is_local_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def _extract_http_error(resp: requests.Response) -> str:
    detail = ""
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("code") or err)
            elif err:
                detail = str(err)
            elif data.get("detail"):
                detail = str(data["detail"])
            elif data.get("message"):
                detail = str(data["message"])
    except Exception:
        pass
    if not detail:
        detail = (resp.text or "").strip()[:300]
    return f"HTTP {resp.status_code}" + (f": {detail}" if detail else "")


def _list_ollama_models(ollama_url: str, timeout: float = 2.0) -> list[str] | None:
    try:
        r = requests.get(f"{ollama_url.rstrip('/')}/api/tags", timeout=timeout)
        if not r.ok:
            return None
        data = r.json()
        return [m.get("name", "") for m in data.get("models", []) if m.get("name")]
    except Exception:
        return None


def _ensure_ollama(ollama_url: str, autostart: bool, wait_timeout: float = 15.0) -> list[str]:
    base_url = ollama_url.rstrip("/")
    models = _list_ollama_models(base_url, timeout=1.0)
    if models is not None:
        return models

    with _lock:
        models = _list_ollama_models(base_url, timeout=1.0)
        if models is not None:
            return models
        if not autostart:
            raise RuntimeError(f"Ollama ({base_url}) に接続できません。Ollama を起動してください。")
        if not _is_local_url(base_url):
            raise RuntimeError(
                f"Ollama ({base_url}) に接続できません。接続先サーバーの Ollama が起動しているか確認してください。"
            )
        exe = shutil.which("ollama")
        if not exe:
            raise RuntimeError("ollama コマンドが見つかりません。Ollama をインストール・起動してください。")

        global _ollama_proc
        if _ollama_proc is None or _ollama_proc.poll() is not None:
            creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            print("[asker] Ollama サーバを起動中 (ollama serve)...")
            _ollama_proc = subprocess.Popen(
                [exe, "serve"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )

        deadline = time.perf_counter() + wait_timeout
        while time.perf_counter() < deadline:
            models = _list_ollama_models(base_url, timeout=0.8)
            if models is not None:
                print(f"[asker] Ollama 準備完了: {models}")
                return models
            time.sleep(0.4)

    raise RuntimeError(
        f"Ollama ({base_url}) の起動待機がタイムアウトしました。手動で Ollama を起動して再試行してください。"
    )


def _resolve_ollama_model(
    available: list[str],
    preferred: str,
    prefs: tuple[str, ...] = _ASK_MODEL_PREFS,
) -> str:
    pref_clean = (preferred or "").strip()
    if pref_clean:
        if pref_clean in available:
            return pref_clean
        base = pref_clean.split(":", 1)[0]
        for a in available:
            if a == base or a.startswith(base + ":"):
                return a
        return pref_clean

    if not available:
        raise RuntimeError(
            "Ollama にモデルがインストールされていません (`ollama pull gemma4:e4b` 等を実行してください)。"
        )
    for pref in prefs:
        if pref in available:
            return pref
    for pref in prefs:
        pbase = pref.split(":", 1)[0]
        for a in available:
            if a.startswith(pbase + ":"):
                return a
    return available[0]


def _extract_openai_content(data: dict[str, Any]) -> str:
    choices = data.get("choices") or []
    if not choices:
        return ""
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    if content is None:
        return str(choices[0].get("text") or "")
    return str(content)


def _extract_sse_delta_content(chunk: dict[str, Any]) -> str:
    choices = chunk.get("choices") or []
    if not choices:
        return ""
    c0 = choices[0]
    delta = c0.get("delta")
    if isinstance(delta, dict):
        content = delta.get("content")
        if isinstance(content, list):
            return "".join(
                str(it.get("text")) if isinstance(it, dict) and it.get("text") else (it if isinstance(it, str) else "")
                for it in content
            )
        if content is not None:
            return str(content)
    msg = c0.get("message")
    if isinstance(msg, dict) and msg.get("content") is not None:
        return str(msg["content"])
    if c0.get("text") is not None:
        return str(c0["text"])
    return ""


def _read_ollama_stream(resp: requests.Response, cancel_ev: threading.Event | None) -> str:
    parts: list[str] = []
    for raw_line in resp.iter_lines(decode_unicode=False):
        if cancel_ev and cancel_ev.is_set():
            raise AskCancelledError("回答生成を停止しました。")
        if not raw_line:
            continue
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        chunk = json.loads(line)
        content = (chunk.get("message") or {}).get("content")
        if content:
            parts.append(str(content))
        if chunk.get("done"):
            break
    return "".join(parts)


def _read_openai_stream(resp: requests.Response, cancel_ev: threading.Event | None) -> str:
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "text/event-stream" not in ctype:
        resp.encoding = "utf-8"
        return _extract_openai_content(resp.json())

    parts: list[str] = []
    for raw_line in resp.iter_lines(decode_unicode=False):
        if cancel_ev and cancel_ev.is_set():
            raise AskCancelledError("回答生成を停止しました。")
        if not raw_line:
            continue
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue
        payload_str = line[5:].strip()
        if payload_str == "[DONE]":
            break
        try:
            chunk = json.loads(payload_str)
        except Exception:
            continue
        piece = _extract_sse_delta_content(chunk)
        if piece:
            parts.append(piece)
    return "".join(parts)


def chat_complete(
    messages: list[dict[str, Any]],
    *,
    provider: str | None = None,
    model: str = "",
    fallback_prefs: tuple[str, ...] = _ASK_MODEL_PREFS,
    temperature: float = 0.2,
    max_tokens: int = 400,
    num_ctx: int = 4096,
    timeout: float | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    keep_alive: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """
    設定された LLM プロバイダ (Ollama / OpenAI互換 API) でチャット補完を実行する。

    request_id 指定時はストリーミング受信を行い、cancel_ask(request_id) による中断に対応する。
    戻り値: {"content": str, "model": str, "elapsed_ms": float, "provider": str}
    """
    cfg = config_store.get_config()["llm"]
    eff_provider = (provider if provider is not None else cfg["provider"]).strip()
    eff_timeout = float(timeout) if timeout is not None else ASK_TIMEOUT

    if eff_provider == "disabled":
        raise RuntimeError("設定で LLM が無効になっています。設定ページから有効化してください。")

    rid = (request_id or "").strip() or None
    cancel_ev: threading.Event | None = None
    if rid:
        cancel_ev = threading.Event()
        with _ask_cancels_lock:
            _ask_cancels[rid] = cancel_ev

    try:
        if eff_provider == "ollama":
            eff_url = (base_url if base_url is not None else cfg["ollama_url"]).strip().rstrip("/")
            eff_ka = keep_alive if keep_alive is not None else cfg["ollama_keep_alive"]
            available = _ensure_ollama(eff_url, bool(cfg.get("ollama_autostart", True)))
            if cancel_ev and cancel_ev.is_set():
                raise AskCancelledError("回答生成を停止しました。")
            chosen_model = _resolve_ollama_model(available, model, prefs=fallback_prefs)

            use_stream = rid is not None
            body: dict[str, Any] = {
                "model": chosen_model,
                "stream": use_stream,
                "keep_alive": eff_ka,
                "options": {
                    "temperature": temperature,
                    "num_predict": max_tokens,
                    "num_ctx": num_ctx,
                },
                "messages": messages,
            }
            if any(k in chosen_model.lower() for k in ("qwen3", "gemma4")):
                body["think"] = False

            t0 = time.perf_counter()
            req_timeout: Any = (10.0, eff_timeout) if use_stream else eff_timeout
            resp = requests.post(
                f"{eff_url}/api/chat",
                json=body,
                stream=use_stream,
                timeout=req_timeout,
            )
            try:
                if rid:
                    with _ask_cancels_lock:
                        _ask_responses[rid] = resp
                    if cancel_ev and cancel_ev.is_set():
                        raise AskCancelledError("回答生成を停止しました。")
                if not resp.ok:
                    if cancel_ev and cancel_ev.is_set():
                        raise AskCancelledError("回答生成を停止しました。")
                    raise RuntimeError(f"Ollama API エラー ({chosen_model}): {_extract_http_error(resp)}")
                if use_stream:
                    raw = _read_ollama_stream(resp, cancel_ev)
                else:
                    raw = str((resp.json().get("message") or {}).get("content") or "")
            except AskCancelledError:
                raise
            except Exception as e:
                if cancel_ev and cancel_ev.is_set():
                    raise AskCancelledError("回答生成を停止しました。") from e
                raise
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return {
                "content": _strip_think_tags(raw),
                "model": chosen_model,
                "elapsed_ms": round(elapsed_ms, 1),
                "provider": "ollama",
            }

        if eff_provider == "openai_compat":
            eff_url = (base_url if base_url is not None else cfg["openai_base_url"]).strip().rstrip("/")
            if not eff_url:
                raise ValueError("OpenAI 互換 API のベース URL が空です。")
            eff_key = (
                str(cfg.get("openai_api_key") or "").strip()
                if api_key is None
                else str(api_key).strip()
            )
            if not eff_key and not _is_local_url(eff_url):
                raise RuntimeError(
                    "外部 API キーが未設定です。拡張機能の「⚙ 設定」から API キーを入力するか、ローカルの Ollama に切り替えてください。"
                )
            chosen_model = (model or cfg.get("openai_ask_model") or "gpt-4o-mini").strip()
            if not chosen_model:
                raise ValueError("OpenAI 互換 API のモデル名が指定されていません。")

            headers = {"Content-Type": "application/json"}
            if eff_key:
                headers["Authorization"] = f"Bearer {eff_key}"

            use_stream = rid is not None
            body = {
                "model": chosen_model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if use_stream:
                body["stream"] = True
            endpoint = eff_url if eff_url.endswith("/chat/completions") else f"{eff_url}/chat/completions"

            t0 = time.perf_counter()
            req_timeout = (10.0, eff_timeout) if use_stream else eff_timeout
            resp = requests.post(
                endpoint,
                headers=headers,
                json=body,
                stream=use_stream,
                timeout=req_timeout,
            )
            try:
                if rid:
                    with _ask_cancels_lock:
                        _ask_responses[rid] = resp
                    if cancel_ev and cancel_ev.is_set():
                        raise AskCancelledError("回答生成を停止しました。")
                if not resp.ok:
                    if cancel_ev and cancel_ev.is_set():
                        raise AskCancelledError("回答生成を停止しました。")
                    raise RuntimeError(f"OpenAI 互換 API エラー ({chosen_model}): {_extract_http_error(resp)}")
                if use_stream:
                    raw = _read_openai_stream(resp, cancel_ev)
                else:
                    raw = _extract_openai_content(resp.json())
            except AskCancelledError:
                raise
            except Exception as e:
                if cancel_ev and cancel_ev.is_set():
                    raise AskCancelledError("回答生成を停止しました。") from e
                raise
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return {
                "content": _strip_think_tags(raw),
                "model": chosen_model,
                "elapsed_ms": round(elapsed_ms, 1),
                "provider": "openai_compat",
            }

        raise ValueError(f"未知の LLM プロバイダ: {eff_provider}")
    finally:
        if rid:
            with _ask_cancels_lock:
                _ask_cancels.pop(rid, None)
                _ask_responses.pop(rid, None)


def list_available_models(
    *,
    provider: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    """設定済みまたは入力中の接続先から利用可能なモデル一覧を取得する（Ollama自動起動はしない）。"""
    cfg = config_store.get_config()["llm"]
    eff_provider = (provider if provider is not None else cfg["provider"]).strip()

    if eff_provider == "disabled":
        return {"ok": True, "provider": "disabled", "models": []}

    if eff_provider == "ollama":
        eff_url = (base_url if base_url is not None else cfg["ollama_url"]).strip().rstrip("/")
        if not eff_url:
            return {"ok": False, "provider": "ollama", "models": [], "running": False, "error": "Ollama URL が空です"}
        try:
            r = requests.get(f"{eff_url}/api/tags", timeout=2.5)
            if not r.ok:
                return {
                    "ok": False,
                    "provider": "ollama",
                    "models": [],
                    "running": False,
                    "error": _extract_http_error(r),
                }
            data = r.json()
            models = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
            return {"ok": True, "provider": "ollama", "models": models, "running": True}
        except Exception as e:
            return {
                "ok": False,
                "provider": "ollama",
                "models": [],
                "running": False,
                "error": f"Ollama ({eff_url}) に接続できません: {e}",
            }

    if eff_provider == "openai_compat":
        eff_url = (base_url if base_url is not None else cfg["openai_base_url"]).strip().rstrip("/")
        if not eff_url:
            return {"ok": False, "provider": "openai_compat", "models": [], "error": "ベース URL が空です"}
        eff_key = (
            str(cfg.get("openai_api_key") or "").strip()
            if api_key is None
            else str(api_key).strip()
        )
        headers: dict[str, str] = {}
        if eff_key:
            headers["Authorization"] = f"Bearer {eff_key}"
        if "anthropic.com" in eff_url.lower():
            if eff_key:
                headers["x-api-key"] = eff_key
            headers["anthropic-version"] = "2023-06-01"
        models_url = eff_url if eff_url.endswith("/models") else f"{eff_url}/models"
        try:
            r = requests.get(models_url, headers=headers, timeout=6.0)
            if not r.ok:
                return {
                    "ok": False,
                    "provider": "openai_compat",
                    "models": [],
                    "error": _extract_http_error(r),
                }
            data = r.json()
            raw_list = data.get("data") if isinstance(data, dict) else None
            if not isinstance(raw_list, list):
                raw_list = data.get("models") if isinstance(data, dict) else []
            ids: list[str] = []
            for item in raw_list or []:
                if isinstance(item, dict) and item.get("id"):
                    ids.append(str(item["id"]))
                elif isinstance(item, dict) and item.get("name"):
                    ids.append(str(item["name"]))
                elif isinstance(item, str) and item:
                    ids.append(item)
            models = sorted(dict.fromkeys(ids))
            return {"ok": True, "provider": "openai_compat", "models": models}
        except Exception as e:
            return {
                "ok": False,
                "provider": "openai_compat",
                "models": [],
                "error": f"モデル一覧の取得に失敗しました: {e}",
            }

    return {"ok": False, "provider": eff_provider, "models": [], "error": f"未知のプロバイダ: {eff_provider}"}


def test_connection(
    *,
    provider: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """設定中または指定の LLM 接続先へ疎通テストを行う。"""
    cfg = config_store.get_config()["llm"]
    eff_provider = (provider if provider is not None else cfg["provider"]).strip()
    if eff_provider == "disabled":
        return {"ok": False, "provider": "disabled", "error": "LLM が無効に設定されています。"}

    eff_model = (model or "").strip()
    if not eff_model:
        eff_model = cfg["ask_model"] if eff_provider == "ollama" else cfg["openai_ask_model"]

    try:
        res = chat_complete(
            [{"role": "user", "content": "Reply with OK only."}],
            provider=eff_provider,
            model=eff_model,
            temperature=0.0,
            max_tokens=16,
            num_ctx=512,
            timeout=20.0,
            base_url=base_url,
            api_key=api_key,
        )
        return {
            "ok": True,
            "provider": res["provider"],
            "model": res["model"],
            "elapsed_ms": res["elapsed_ms"],
            "reply": res["content"],
        }
    except Exception as e:
        return {"ok": False, "provider": eff_provider, "error": str(e)}


def get_status(probe: bool = False) -> dict[str, Any]:
    """現在の LLM 設定状態を返す。probe=False 時はネットワーク通信を行わない。"""
    cfg = config_store.get_config()["llm"]
    provider = cfg["provider"]

    if provider == "disabled":
        return {
            "provider": "disabled",
            "running": False,
            "url": "",
            "preferred_model": "(無効)",
            "vlm_model": "(無効)",
            "available_models": [],
        }

    if provider == "openai_compat":
        return {
            "provider": "openai_compat",
            "running": bool(cfg.get("openai_base_url")),
            "url": cfg.get("openai_base_url", ""),
            "preferred_model": cfg.get("openai_ask_model") or "gpt-4o-mini",
            "vlm_model": cfg.get("openai_vlm_model") or cfg.get("openai_ask_model") or "gpt-4o-mini",
            "api_key_set": bool((cfg.get("openai_api_key") or "").strip()),
            "available_models": [],
        }

    ollama_url = cfg["ollama_url"]
    models = _list_ollama_models(ollama_url, timeout=0.5) if probe else None
    running = (models is not None) if probe else bool(_ollama_proc is not None and _ollama_proc.poll() is None)
    return {
        "provider": "ollama",
        "running": running,
        "url": ollama_url,
        "preferred_model": cfg["ask_model"] or "auto (gemma4:e4b > gemma3:4b-it-qat)",
        "vlm_model": cfg["vlm_model"] or "auto",
        "available_models": models or [],
    }


def _detect_guide_code(error_or_code: str) -> str:
    known_codes = {
        "llm_disabled",
        "ollama_not_installed",
        "ollama_not_running",
        "ollama_no_models",
        "api_no_url",
        "api_no_key",
        "api_auth_error",
        "vlm_unsupported",
        "plamo_missing",
    }
    raw = (error_or_code or "").strip()
    if raw in known_codes:
        return raw
    low = raw.lower()
    if "無効" in raw or "disabled" in low:
        return "llm_disabled"
    if "ollama コマンドが見つかりません" in raw:
        return "ollama_not_installed"
    if "モデルがインストールされていません" in raw or "導入済みモデルが 0" in raw:
        return "ollama_no_models"
    if "ollama" in low and (
        "接続できません" in raw or "タイムアウト" in raw or "connection" in low or "refused" in low
    ):
        return "ollama_not_running" if shutil.which("ollama") else "ollama_not_installed"
    if "api キー" in low or "api key" in low:
        return "api_no_key"
    if "401" in low or "403" in low or "unauthorized" in low or "invalid_api_key" in low or "incorrect api key" in low:
        return "api_auth_error"
    if "ベース url" in low:
        return "api_no_url"
    if "vision" in low or "multimodal" in low or "missing data required for image input" in low or "does not support" in low:
        return "vlm_unsupported"
    if "plamo" in low or "llama-server" in low:
        return "plamo_missing"
    return "generic"


def build_setup_guide(error_or_code: str = "", *, feature: str = "llm") -> dict[str, Any]:
    """
    LLM / VLM / 翻訳エラーまたは未設定状態に応じて、拡張機能 UI へそのまま表示できる
    日本語セットアップ案内 (Ollama 手順 / 外部 API 手順 / 実行コマンド) を構築する。
    """
    code = _detect_guide_code(error_or_code)
    is_vlm = feature == "vlm"
    model_example = "gemma4:e4b (または gemma3:4b)"

    title_map = {
        "llm_disabled": "LLM 機能が無効になっています",
        "ollama_not_installed": "ローカル LLM (Ollama) がまだインストールされていません",
        "ollama_not_running": "Ollama サーバーが起動していません",
        "ollama_no_models": "Ollama に利用可能なモデルがまだ入っていません",
        "api_no_url": "OpenAI 互換 API のベース URL が未設定です",
        "api_no_key": "外部 API キーが未設定です",
        "api_auth_error": "API キーまたは認証設定が正しくありません",
        "vlm_unsupported": "現在のモデルは画像認識 (VLM) に対応していません",
        "plamo_missing": "ローカル翻訳エンジン (PLaMo 3) が未配置です",
        "generic": "LLM 機能を使うには初期設定が必要です",
    }
    summary_map = {
        "llm_disabled": "辞書・単語・文法解析はそのまま利用できますが、LLM 質問・VLM 読取・例文生成を使うには「⚙ 設定」から Ollama または外部 API を有効にしてください。",
        "ollama_not_installed": "この PC に Ollama が見つかりませんでした。無料で使えるローカル LLM (Ollama) を導入するか、Google Gemini / OpenAI 等の API キーを設定してください。",
        "ollama_not_running": "Ollama への接続に失敗しました。Ollama アプリを起動するか、「⚙ 設定」から外部 API に切り替えてください。",
        "ollama_no_models": f"Ollama は認識できましたがモデルが 0 件です。ターミナルで `ollama pull { 'gemma4:e4b' }` を実行してモデルを取得してください。",
        "api_no_url": "「⚙ 設定」で OpenAI / Google Gemini / OpenRouter などのプリセットを選択するか、ベース URL を入力してください。",
        "api_no_key": "「⚙ 設定」の「OpenAI 互換 API」欄に API キーを入力して保存すると、そのまま利用できます。",
        "api_auth_error": "API キーの期限・権限、または選択中のモデル名がプロバイダで利用可能か「⚙ 設定」の接続テストで確認してください。",
        "vlm_unsupported": "🤖 VLM 読取には画像入力対応モデル (Ollama の gemma4 / gemma3、または API の gemini-2.5-flash / gpt-4o-mini 等) が必要です。",
        "plamo_missing": "setup.bat で PLaMo 3 を導入するか、「⚙ 設定」→「3. 全文翻訳エンジン」を Ollama / OpenAI 互換 API に切り替えてください。",
        "generic": "質問・VLM 読取・例文生成を使うには、ローカルの Ollama または外部 API (OpenAI / Gemini / Claude / Groq 等) のいずれかを設定してください。",
    }
    summary = summary_map[code]
    if is_vlm and code in ("ollama_not_installed", "ollama_no_models", "api_no_key"):
        summary += " (※ VLM には画像入力対応の gemma4:e4b / gemma3 / gpt-4o-mini / gemini-2.5-flash 等が推奨です)"

    has_ollama_cli = bool(shutil.which("ollama"))
    if code == "ollama_no_models" or (has_ollama_cli and code != "ollama_not_installed"):
        commands = ["ollama pull gemma4:e4b"]
    else:
        commands = ["winget install Ollama.Ollama", "ollama pull gemma4:e4b"]

    ollama_steps = [
        "1. Ollama をインストール（コマンド: `winget install Ollama.Ollama` または https://ollama.com/ ）",
        f"2. モデルを 1 つ取得（例: `ollama pull {model_example}`）",
        "3. 「⚙ 設定」→「モデル一覧を取得」で好きなモデルを選び「設定を保存」",
    ]
    if code == "ollama_no_models":
        ollama_steps = [
            f"1. ターミナル / PowerShell で `ollama pull {model_example}` を実行",
            "2. 「⚙ 設定」→「モデル一覧を取得」を押して取得したモデルを選択し保存",
        ]
    elif code == "ollama_not_running":
        ollama_steps = [
            "1. スタートメニューから Ollama を起動する（または設定で自動起動を ON）",
            "2. モデル未取得なら `ollama pull gemma4:e4b` を実行後、「⚙ 設定」で確認",
        ]

    api_steps = [
        "1. 下の「⚙ LLM・API設定を開く」からプロバイダを「OpenAI 互換 API」に変更",
        "2. OpenAI / Google Gemini (無料枠あり) / Anthropic Claude / Groq / DeepSeek / OpenRouter / LM Studio を選択",
        "3. API キーと使いたいモデル名を入力 →「接続テスト」→「設定を保存」",
    ]

    return {
        "code": code,
        "title": title_map[code],
        "summary": summary,
        "ollama_steps": ollama_steps,
        "api_steps": api_steps,
        "commands": commands,
    }


def get_llm_readiness() -> dict[str, Any]:
    """
    拡張機能 UI が事前状態表示・案内カード表示に使う軽量 LLM レディネス判定。
    ネットワークはローカル Ollama への短時間プローブのみを行い、自動起動はしない。
    """
    cfg = config_store.get_config()["llm"]
    provider = (cfg.get("provider") or "ollama").strip()

    if provider == "disabled":
        return {
            "ready": False,
            "code": "llm_disabled",
            "provider": "disabled",
            "active_model": "",
            "vlm_model": "",
            "display_label": "無効 (オフラインのみ)",
            "setup_guide": build_setup_guide("llm_disabled"),
        }

    if provider == "ollama":
        url = (cfg.get("ollama_url") or "http://127.0.0.1:11434").strip().rstrip("/")
        ask_pref = (cfg.get("ask_model") or "").strip()
        vlm_pref = (cfg.get("vlm_model") or "").strip()
        models = _list_ollama_models(url, timeout=0.35)
        if models is not None:
            if len(models) > 0:
                active = _resolve_ollama_model(models, ask_pref, prefs=_ASK_MODEL_PREFS)
                vlm_m = _resolve_ollama_model(models, vlm_pref, prefs=_VLM_MODEL_PREFS)
                return {
                    "ready": True,
                    "code": "ok",
                    "provider": "ollama",
                    "active_model": active,
                    "vlm_model": vlm_m,
                    "display_label": f"Ollama ({active})",
                    "setup_guide": None,
                }
            return {
                "ready": False,
                "code": "ollama_no_models",
                "provider": "ollama",
                "active_model": "",
                "vlm_model": "",
                "display_label": "Ollama (モデル未導入)",
                "setup_guide": build_setup_guide("ollama_no_models"),
            }

        has_cli = bool(shutil.which("ollama"))
        autostart = bool(cfg.get("ollama_autostart", True))
        if _is_local_url(url) and has_cli and autostart:
            disp_m = ask_pref or "自動選択"
            return {
                "ready": True,
                "code": "ollama_autostart",
                "provider": "ollama",
                "active_model": disp_m,
                "vlm_model": vlm_pref or "自動選択",
                "display_label": f"Ollama ({disp_m} / 初回自動起動)",
                "setup_guide": None,
            }
        if _is_local_url(url) and not has_cli:
            return {
                "ready": False,
                "code": "ollama_not_installed",
                "provider": "ollama",
                "active_model": "",
                "vlm_model": "",
                "display_label": "Ollama 未インストール",
                "setup_guide": build_setup_guide("ollama_not_installed"),
            }
        return {
            "ready": False,
            "code": "ollama_not_running",
            "provider": "ollama",
            "active_model": "",
            "vlm_model": "",
            "display_label": "Ollama 未起動",
            "setup_guide": build_setup_guide("ollama_not_running"),
        }

    if provider == "openai_compat":
        base_url = (cfg.get("openai_base_url") or "").strip()
        api_key = (cfg.get("openai_api_key") or "").strip()
        ask_m = (cfg.get("openai_ask_model") or "gpt-4o-mini").strip()
        vlm_m = (cfg.get("openai_vlm_model") or ask_m).strip()
        if not base_url:
            return {
                "ready": False,
                "code": "api_no_url",
                "provider": "openai_compat",
                "active_model": "",
                "vlm_model": "",
                "display_label": "API URL 未設定",
                "setup_guide": build_setup_guide("api_no_url"),
            }
        if not _is_local_url(base_url) and not api_key:
            return {
                "ready": False,
                "code": "api_no_key",
                "provider": "openai_compat",
                "active_model": ask_m,
                "vlm_model": vlm_m,
                "display_label": "API キー未設定",
                "setup_guide": build_setup_guide("api_no_key"),
            }
        return {
            "ready": True,
            "code": "ok",
            "provider": "openai_compat",
            "active_model": ask_m,
            "vlm_model": vlm_m,
            "display_label": f"API ({ask_m})",
            "setup_guide": None,
        }

    return {
        "ready": False,
        "code": "generic",
        "provider": provider,
        "active_model": "",
        "vlm_model": "",
        "display_label": f"未対応 ({provider})",
        "setup_guide": build_setup_guide("generic"),
    }


_SYSTEM_PROMPT = (
    "あなたは英語学習者向けの親切で簡潔な英語教師です。"
    "漫画のセリフに関する質問に、日本語で分かりやすく答えてください。"
    "前置きや挨拶は省き、結論→理由・ニュアンス→必要なら短い例文の順で、"
    "ポップアップで読みやすい長さ（3〜6行程度）にまとめてください。"
    "肯定形と否定形（例: `push yourself` と `don't push yourself`）の意味を混同せず、"
    "例文の英文法・意味が正確になるよう注意してください。"
)

_MAX_HISTORY_MESSAGES = 8  # 最大4往復 (user/assistant 各4件)


def _build_messages(
    src: str,
    q: str,
    *,
    context: str = "",
    translation: str = "",
    history: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    """コンテキストは先頭 user メッセージに一度だけ含め、直近最大8件の履歴を並べる。"""
    ctx_lines = [f"【対象の英語セリフ】\n{src}"]
    if translation and translation.strip():
        ctx_lines.append(f"【参考訳】\n{translation.strip()}")
    if context and context.strip():
        ctx_lines.append(f"【前後のセリフ（文脈）】\n{context.strip()}")
    ctx_block = "\n\n".join(ctx_lines)

    clean_history: list[dict[str, str]] = []
    if history:
        for item in history:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            content = str(item.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                clean_history.append({"role": role, "content": content})
        clean_history = clean_history[-_MAX_HISTORY_MESSAGES:]

    messages: list[dict[str, str]] = [{"role": "system", "content": _SYSTEM_PROMPT}]
    if not clean_history:
        messages.append({"role": "user", "content": f"{ctx_block}\n\n【質問】\n{q}"})
        return messages

    if clean_history[0]["role"] == "user":
        first = clean_history[0]
        messages.append({"role": "user", "content": f"{ctx_block}\n\n【質問】\n{first['content']}"})
        messages.extend(clean_history[1:])
    else:
        messages.append({"role": "user", "content": ctx_block})
        messages.extend(clean_history)

    messages.append({"role": "user", "content": q})
    return messages


def ask(
    text: str,
    question: str,
    *,
    context: str = "",
    translation: str = "",
    history: list[dict[str, str]] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """漫画のセリフに関する英語学習の疑問に、設定された汎用 LLM で簡潔に回答する。"""
    q = (question or "").strip()
    src = (text or "").strip()
    if not src:
        raise ValueError("対象の英文テキストが空です。")
    if not q:
        q = "この英文の表現・文法・ニュアンスのポイントを簡潔に解説してください。"

    cfg = config_store.get_config()["llm"]
    provider = cfg["provider"]
    target_model = cfg["ask_model"] if provider == "ollama" else cfg["openai_ask_model"]
    messages = _build_messages(
        src,
        q,
        context=context,
        translation=translation,
        history=history,
    )
    res = chat_complete(
        messages,
        provider=provider,
        model=target_model,
        fallback_prefs=_ASK_MODEL_PREFS,
        temperature=0.2,
        max_tokens=380,
        num_ctx=4096,
        request_id=request_id,
    )
    return {
        "answer": res["content"],
        "model": res["model"],
        "elapsed_ms": res["elapsed_ms"],
        "provider": res["provider"],
    }


def ocr_with_vlm(img) -> dict[str, Any]:
    """
    装飾文字・白フチ文字・背景重なりなど従来の OCR で崩れる切り抜き画像を、
    設定されたマルチモーダル LLM (Gemma 4 / GPT-4o / Gemini 等) で再文字起こしする。
    """
    from PIL import Image

    cfg = config_store.get_config()["llm"]
    provider = cfg["provider"]
    if provider == "disabled":
        raise RuntimeError("設定で LLM が無効になっているため VLM 読取を実行できません。")

    rgb = img.convert("RGB")
    w, h = rgb.size
    if w > 0 and h > 0 and min(w, h) < 160:
        scale = 2
        while scale > 1 and max(w, h) * scale > 1600:
            scale -= 1
        if scale > 1:
            rgb = rgb.resize((w * scale, h * scale), Image.LANCZOS)

    buf = io.BytesIO()
    rgb.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    prompt = (
        "Transcribe ONLY the English dialogue text shown in this manga image crop verbatim. "
        "Output a single line of plain text in natural reading order. "
        "Do NOT translate, do NOT explain, and do NOT wrap in quotes or markdown."
    )

    if provider == "ollama":
        res = chat_complete(
            [{"role": "user", "content": prompt, "images": [b64]}],
            provider="ollama",
            model=cfg["vlm_model"],
            fallback_prefs=_VLM_MODEL_PREFS,
            temperature=0.0,
            max_tokens=180,
            num_ctx=2048,
        )
    elif provider == "openai_compat":
        vlm_model = (cfg.get("openai_vlm_model") or cfg.get("openai_ask_model") or "gpt-4o-mini").strip()
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }
        ]
        res = chat_complete(
            messages,
            provider="openai_compat",
            model=vlm_model,
            temperature=0.0,
            max_tokens=180,
        )
    else:
        raise ValueError(f"未知の LLM プロバイダ: {provider}")

    raw = res["content"]
    raw = re.sub(r"^```[^\n]*\n?|\n?```$", "", raw).strip()
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    text = " ".join(lines)
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'", "`"):
        text = text[1:-1].strip()
    return {
        "text": text,
        "model": res["model"],
        "elapsed_ms": res["elapsed_ms"],
        "provider": res["provider"],
    }


def generate_examples(
    word: str,
    *,
    pos: str = "",
    family_words: list[str] | None = None,
    style: str = "standard",
    request_id: str | None = None,
) -> dict[str, Any]:
    """
    単体辞書画面向けに、対象単語の自然な例文・和訳・使い分けポイントを生成する。
    style: "standard" (標準実用) | "casual" (漫画・日常会話) | "compare" (派生語との使い分け)
    """
    w = (word or "").strip()
    if not w:
        raise ValueError("単語が空です。")

    cfg = config_store.get_config()["llm"]
    provider = cfg["provider"]
    if provider == "disabled":
        raise RuntimeError("設定で LLM が無効になっているため例文生成を実行できません。")
    target_model = cfg["ask_model"] if provider == "ollama" else cfg["openai_ask_model"]

    pos_hint = f" (主な品詞: {pos})" if pos else ""
    clean_family = [str(fw).strip() for fw in (family_words or []) if str(fw).strip() and str(fw).strip().lower() != w.lower()][:6]
    fam_hint = f"関連・派生語候補: {', '.join(clean_family)}" if clean_family else ""

    if style == "casual":
        style_inst = "漫画のセリフや日常会話でそのまま使える自然で感情の乗ったカジュアルな例文を3つ作ってください。"
    elif style == "compare" and clean_family:
        style_inst = (
            f"「{w}」と派生・関連語 ({', '.join(clean_family[:4])}) をそれぞれ使った例文を合計3つ作り、"
            "品詞やニュアンスの違いが一目でわかるように対比してください。"
        )
    else:
        style_inst = "日常会話・ニュース・小説でそのまま覚えられる実践的な標準例文を3つ作ってください。"

    system_prompt = (
        "あなたは英語学習者向けの優秀な英和辞書・語学アシスタントです。\n"
        "出力は必ず以下の JSON 形式のみで返してください (余計な前置きや解説文は JSON の外に書かない):\n"
        '{\n'
        '  "examples": [\n'
        '    {"en": "英文", "ja": "自然な日本語訳", "focus_word": "文中で使われている見出し語または派生語"}\n'
        '  ],\n'
        '  "note": "品詞・コロケーション・派生語との使い分けの簡潔なポイント (1〜2文)"\n'
        '}'
    )
    user_prompt = (
        f"見出し語: {w}{pos_hint}\n"
        f"{fam_hint}\n"
        f"指示: {style_inst}"
    ).strip()

    res = chat_complete(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        provider=provider,
        model=target_model,
        fallback_prefs=_ASK_MODEL_PREFS,
        temperature=0.4,
        max_tokens=480,
        num_ctx=4096,
        request_id=request_id,
    )

    raw = (res.get("content") or "").strip()
    examples: list[dict[str, str]] = []
    note = ""

    # JSON パース (コードフェンス除去 + 波括弧抽出)
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I | re.S).strip()
    json_blob = cleaned
    m_obj = re.search(r"\{.*\}", cleaned, flags=re.S)
    if m_obj:
        json_blob = m_obj.group(0)
    try:
        parsed = json.loads(json_blob)
        if isinstance(parsed, dict):
            raw_ex = parsed.get("examples") or []
            if isinstance(raw_ex, list):
                for item in raw_ex[:5]:
                    if isinstance(item, dict) and (item.get("en") or "").strip():
                        examples.append({
                            "en": str(item.get("en", "")).strip(),
                            "ja": str(item.get("ja", "")).strip(),
                            "focus_word": str(item.get("focus_word", w)).strip(),
                        })
            note = str(parsed.get("note") or "").strip()
    except Exception:
        # JSON で返らないモデル用のフォールバック
        note = raw

    return {
        "word": w,
        "style": style,
        "examples": examples,
        "note": note,
        "raw": raw if not examples else "",
        "model": res["model"],
        "elapsed_ms": res["elapsed_ms"],
        "provider": res["provider"],
    }
