"""
永続設定ストア (server/config.json)

拡張機能の設定画面や /config API から変更された LLM / 翻訳 / アイドル終了設定を
スレッドセーフかつ原子的に保存・読み込みする。
API キーは絶対に公開 API やログへ平文出力しない。
"""

from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any

SERVER_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SERVER_DIR / "config.json"

VALID_LLM_PROVIDERS = ("ollama", "openai_compat", "disabled")
VALID_TRANSLATOR_PROVIDERS = ("plamo_local", "ollama", "openai_compat")
VALID_OCR_ENGINES = ("auto", "rapidocr", "surya")

DEFAULT_CONFIG: dict[str, Any] = {
    "idle_timeout_min": 10,
    "ocr_engine": "auto",
    "llm": {
        "provider": "ollama",
        "ollama_url": "http://127.0.0.1:11434",
        "ollama_autostart": True,
        "ollama_keep_alive": "2m",
        "ask_model": "",
        "vlm_model": "",
        "openai_base_url": "https://api.openai.com/v1",
        "openai_api_key": "",
        "openai_ask_model": "gpt-4o-mini",
        "openai_vlm_model": "gpt-4o-mini",
    },
    "translator": {
        "provider": "plamo_local",
        "plamo_model_path": "",
        "llama_server_bin": "",
        "llama_server_url": "http://127.0.0.1:8081",
        "llama_autostart": True,
        "llm_model": "",
    },
}

_lock = threading.Lock()
_cached_cfg: dict[str, Any] | None = None
_cached_path: Path | None = None
_cached_mtime_ns: int | None = None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    v = raw.strip().lower()
    if v in ("0", "false", "no", "off"):
        return False
    if v in ("1", "true", "yes", "on"):
        return True
    return default


def _build_env_defaults() -> dict[str, Any]:
    """環境変数フォールバックを反映したデフォルト設定を構築する。"""
    cfg = copy.deepcopy(DEFAULT_CONFIG)

    raw_idle = os.environ.get("IDLE_TIMEOUT_MIN")
    if raw_idle is not None and raw_idle.strip() != "":
        try:
            cfg["idle_timeout_min"] = max(0, min(int(raw_idle.strip()), 1440))
        except ValueError:
            pass

    raw_ocr = os.environ.get("MRA_OCR_ENGINE")
    if raw_ocr is not None:
        eng = raw_ocr.strip().lower()
        if eng in VALID_OCR_ENGINES:
            cfg["ocr_engine"] = eng

    llm = cfg["llm"]
    if os.environ.get("OLLAMA_URL"):
        llm["ollama_url"] = os.environ["OLLAMA_URL"].strip().rstrip("/")
    llm["ollama_autostart"] = _env_bool("OLLAMA_AUTOSTART", True)
    if os.environ.get("ASK_KEEP_ALIVE"):
        llm["ollama_keep_alive"] = os.environ["ASK_KEEP_ALIVE"].strip()
    if os.environ.get("ASK_MODEL"):
        llm["ask_model"] = os.environ["ASK_MODEL"].strip()

    tr = cfg["translator"]
    if os.environ.get("PLAMO_MODEL_PATH"):
        tr["plamo_model_path"] = os.environ["PLAMO_MODEL_PATH"].strip()
    if os.environ.get("LLAMA_SERVER_BIN"):
        tr["llama_server_bin"] = os.environ["LLAMA_SERVER_BIN"].strip()
    if os.environ.get("LLAMA_SERVER_URL"):
        tr["llama_server_url"] = os.environ["LLAMA_SERVER_URL"].strip().rstrip("/")
    elif os.environ.get("LLAMA_HOST") or os.environ.get("LLAMA_PORT"):
        host = os.environ.get("LLAMA_HOST", "127.0.0.1").strip()
        port = os.environ.get("LLAMA_PORT", "8081").strip()
        tr["llama_server_url"] = f"http://{host}:{port}".rstrip("/")
    tr["llama_autostart"] = _env_bool("LLAMA_AUTOSTART", True)

    return cfg


def _normalize_url(val: Any, default: str) -> str:
    s = str(val or "").strip().rstrip("/")
    return s or default


def _coerce_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        v = val.strip().lower()
        if v in ("0", "false", "no", "off"):
            return False
        if v in ("1", "true", "yes", "on"):
            return True
    return default


def _merge_and_validate(base: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    cfg = copy.deepcopy(base)

    if "idle_timeout_min" in raw and raw["idle_timeout_min"] is not None:
        try:
            cfg["idle_timeout_min"] = max(0, min(int(raw["idle_timeout_min"]), 1440))
        except (TypeError, ValueError) as e:
            raise ValueError(f"不正な idle_timeout_min: {raw['idle_timeout_min']}") from e

    if "ocr_engine" in raw and raw["ocr_engine"] is not None:
        eng = str(raw["ocr_engine"]).strip().lower()
        if eng not in VALID_OCR_ENGINES:
            raise ValueError(f"不正な ocr_engine: {eng} (許可値: {VALID_OCR_ENGINES})")
        cfg["ocr_engine"] = eng

    raw_llm = raw.get("llm")
    if isinstance(raw_llm, dict):
        llm = cfg["llm"]
        if "provider" in raw_llm and raw_llm["provider"] is not None:
            p = str(raw_llm["provider"]).strip()
            if p not in VALID_LLM_PROVIDERS:
                raise ValueError(f"不正な llm.provider: {p} (許可値: {VALID_LLM_PROVIDERS})")
            llm["provider"] = p
        if "ollama_url" in raw_llm and raw_llm["ollama_url"] is not None:
            llm["ollama_url"] = _normalize_url(raw_llm["ollama_url"], DEFAULT_CONFIG["llm"]["ollama_url"])
        if "ollama_autostart" in raw_llm and raw_llm["ollama_autostart"] is not None:
            llm["ollama_autostart"] = _coerce_bool(raw_llm["ollama_autostart"], llm["ollama_autostart"])
        if "ollama_keep_alive" in raw_llm and raw_llm["ollama_keep_alive"] is not None:
            ka = str(raw_llm["ollama_keep_alive"]).strip()
            llm["ollama_keep_alive"] = ka if ka else "2m"
        if "ask_model" in raw_llm and raw_llm["ask_model"] is not None:
            llm["ask_model"] = str(raw_llm["ask_model"]).strip()
        if "vlm_model" in raw_llm and raw_llm["vlm_model"] is not None:
            llm["vlm_model"] = str(raw_llm["vlm_model"]).strip()
        if "openai_base_url" in raw_llm and raw_llm["openai_base_url"] is not None:
            llm["openai_base_url"] = _normalize_url(
                raw_llm["openai_base_url"], DEFAULT_CONFIG["llm"]["openai_base_url"]
            )
        if "openai_api_key" in raw_llm and raw_llm["openai_api_key"] is not None:
            key_str = str(raw_llm["openai_api_key"]).strip()
            if key_str:
                llm["openai_api_key"] = key_str
        if "openai_ask_model" in raw_llm and raw_llm["openai_ask_model"] is not None:
            llm["openai_ask_model"] = str(raw_llm["openai_ask_model"]).strip() or "gpt-4o-mini"
        if "openai_vlm_model" in raw_llm and raw_llm["openai_vlm_model"] is not None:
            llm["openai_vlm_model"] = str(raw_llm["openai_vlm_model"]).strip() or "gpt-4o-mini"

    raw_tr = raw.get("translator")
    if isinstance(raw_tr, dict):
        tr = cfg["translator"]
        if "provider" in raw_tr and raw_tr["provider"] is not None:
            p = str(raw_tr["provider"]).strip()
            if p not in VALID_TRANSLATOR_PROVIDERS:
                raise ValueError(f"不正な translator.provider: {p} (許可値: {VALID_TRANSLATOR_PROVIDERS})")
            tr["provider"] = p
        if "plamo_model_path" in raw_tr and raw_tr["plamo_model_path"] is not None:
            tr["plamo_model_path"] = str(raw_tr["plamo_model_path"]).strip()
        if "llama_server_bin" in raw_tr and raw_tr["llama_server_bin"] is not None:
            tr["llama_server_bin"] = str(raw_tr["llama_server_bin"]).strip()
        if "llama_server_url" in raw_tr and raw_tr["llama_server_url"] is not None:
            tr["llama_server_url"] = _normalize_url(
                raw_tr["llama_server_url"], DEFAULT_CONFIG["translator"]["llama_server_url"]
            )
        if "llama_autostart" in raw_tr and raw_tr["llama_autostart"] is not None:
            tr["llama_autostart"] = _coerce_bool(raw_tr["llama_autostart"], tr["llama_autostart"])
        if "llm_model" in raw_tr and raw_tr["llm_model"] is not None:
            tr["llm_model"] = str(raw_tr["llm_model"]).strip()

    return cfg


def _apply_env_fallbacks_over_empty(cfg: dict[str, Any]) -> dict[str, Any]:
    """config.json で空文字のままの項目について環境変数があれば補完する。"""
    env_cfg = _build_env_defaults()
    llm = cfg["llm"]
    env_llm = env_cfg["llm"]
    if not llm["ask_model"] and env_llm["ask_model"]:
        llm["ask_model"] = env_llm["ask_model"]

    tr = cfg["translator"]
    env_tr = env_cfg["translator"]
    for key in ("plamo_model_path", "llama_server_bin"):
        if not tr[key] and env_tr[key]:
            tr[key] = env_tr[key]
    return cfg


def _get_mtime_ns(p: Path) -> int | None:
    try:
        return p.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def _save_atomic(path: Path, cfg: dict[str, Any]) -> int | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    data = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)
    return _get_mtime_ns(path)


def load_config(path: Path | None = None) -> dict[str, Any]:
    """設定ファイル（未作成時は環境変数・既定値）を読み込んで返す。"""
    global _cached_cfg, _cached_path, _cached_mtime_ns
    target = path or CONFIG_PATH
    with _lock:
        base = _build_env_defaults()
        mtime_ns = _get_mtime_ns(target)
        if mtime_ns is not None:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError(f"設定ファイルが JSON オブジェクトではありません: {target}")
            cfg = _merge_and_validate(base, raw)
            cfg = _apply_env_fallbacks_over_empty(cfg)
        else:
            cfg = base

        if path is None:
            _cached_cfg = cfg
            _cached_path = target
            _cached_mtime_ns = mtime_ns
        return copy.deepcopy(cfg)


def get_config(path: Path | None = None) -> dict[str, Any]:
    """最新の設定を返す。ファイル変更時は自動リロードし、防御的コピーを返す。"""
    global _cached_cfg, _cached_path, _cached_mtime_ns
    target = path or CONFIG_PATH
    with _lock:
        cur_mtime = _get_mtime_ns(target)
        if _cached_cfg is not None and _cached_path == target and _cached_mtime_ns == cur_mtime:
            return copy.deepcopy(_cached_cfg)

    return load_config(path=path)


def update_config(
    patch: dict[str, Any],
    *,
    clear_openai_api_key: bool = False,
    path: Path | None = None,
) -> dict[str, Any]:
    """設定を部分更新して config.json に原子的に保存し、更新後の設定を返す。"""
    global _cached_cfg, _cached_path, _cached_mtime_ns
    target = path or CONFIG_PATH
    with _lock:
        base = _build_env_defaults()
        if _get_mtime_ns(target) is not None:
            raw_existing = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw_existing, dict):
                base = _merge_and_validate(base, raw_existing)

        updated = _merge_and_validate(base, patch or {})
        if clear_openai_api_key:
            updated["llm"]["openai_api_key"] = ""

        # API キー以外の項目も含めて保存（API キーは clear 時以外保持済み）
        new_mtime = _save_atomic(target, updated)
        final_cfg = _apply_env_fallbacks_over_empty(copy.deepcopy(updated))
        if path is None:
            _cached_cfg = final_cfg
            _cached_path = target
            _cached_mtime_ns = new_mtime
        return copy.deepcopy(final_cfg)


def mask_api_key(raw_key: str) -> str:
    """API キーの短いヒント文字列を返す。平文キーは絶対に含めない。"""
    k = (raw_key or "").strip()
    if not k:
        return ""
    if len(k) >= 10:
        return f"{k[:4]}...{k[-4:]}"
    return "****"


def get_public_config(cfg: dict[str, Any] | None = None, path: Path | None = None) -> dict[str, Any]:
    """API キーを伏せた公開用設定辞書を返す。"""
    data = copy.deepcopy(cfg) if cfg is not None else get_config(path=path)
    llm = data["llm"]
    raw_key = str(llm.get("openai_api_key") or "")
    llm["openai_api_key"] = ""
    llm["openai_api_key_set"] = bool(raw_key.strip())
    llm["openai_api_key_hint"] = mask_api_key(raw_key)
    return data
