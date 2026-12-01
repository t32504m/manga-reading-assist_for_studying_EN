# main.py - FastAPI アプリ定義とルーティング
# 起動: uvicorn main:app --host 127.0.0.1 --port 8000
#
# クリック単位は「テキスト領域」(region)。
#
# ワークフロー (bubble mode):
#   /analyze:
#     1. 吹き出し検出 (YOLO bubble) — フルページ
#     2. テキスト検出 (YOLO text)  — フルページ × 1回
#     3. 吹き出し内に中心を持つテキストboxを region 化 (各 region に crop を添付)
#        → 連結吹き出しでもテキストごとに分割される
#     4. テキスト未検出の吹き出しは吹き出し全体を1 region (フォールバック)
#   /words:
#     region の crop を OCR → NLP (YOLO は走らない)
#
# text mode:
#   /analyze: テキスト検出の各boxがそのまま region
#   /words:   region の crop を OCR

import base64
from collections import OrderedDict
import hashlib
import io
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import traceback
from contextlib import asynccontextmanager
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(line_buffering=True)
    except Exception:
        pass

# Windows + PyTorch cuDNN 9 で cudnn_graph64_9.dll 動的ロードが失敗するのを防ぐ
if os.name == "nt":
    _torch_lib = Path(sys.prefix) / "Lib" / "site-packages" / "torch" / "lib"
    if _torch_lib.is_dir():
        _tl = str(_torch_lib)
        if _tl not in os.environ.get("PATH", ""):
            os.environ["PATH"] = _tl + os.pathsep + os.environ.get("PATH", "")
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(_tl)

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from PIL import Image

import detector
import annotator
import asker
import config_store
import dictionary
import services
import translator
from schemas import (
    AnalyzeRequest,
    AnalyzeTextRequest,
    AskCancelRequest,
    AskRequest,
    DictExamplesRequest,
    LlmModelsRequest,
    LlmTestRequest,
    LookupRequest,
    ServerConfigRequest,
    TranslateRequest,
    WordsRequest,
)

# フルページテキスト検出の信頼度閾値
TEXT_DETECT_CONF = 0.25
PID_PATH = Path(__file__).resolve().parent / "server.pid"
LOG_PATH = Path(__file__).resolve().parent / "server.log"

# 段階的バックグラウンド起動状態
_startup_lock = threading.Lock()
_startup_state: dict = {
    "state": "starting",  # "starting" | "detect_ready" | "ready" | "error"
    "stage": "初期化中...",
    "detect_ready": False,
    "ocr_ready": False,
    "error": None,
    "started_at": time.monotonic(),
}
_detect_ready_event = threading.Event()
_ocr_ready_event = threading.Event()

# 初回 /analyze (YOLO推論) と Surya OCR ロードの GPU 競合回避用
_analyze_lock = threading.Lock()
_analyze_active: int = 0
_analyze_idle = threading.Event()
_analyze_idle.set()
_first_analyze_seen = threading.Event()

# OCR LRU キャッシュと /analyze 後のバックグラウンド先読み制御
_OCR_CACHE_MAX = 160
_ocr_cache: OrderedDict[tuple[str, str], str] = OrderedDict()
_ocr_cache_lock = threading.Lock()
_fg_ocr_lock = threading.Lock()
_fg_ocr_active: int = 0
_prefetch_lock = threading.Lock()
_prefetch_gen: int = 0


def _crop_cache_key(crop_b64: str, engine: str) -> tuple[str, str]:
    digest = hashlib.sha1(crop_b64.encode("ascii", errors="ignore")).hexdigest()
    return (digest, engine)


def _run_ocr_cached(
    crop_b64: str,
    img: Image.Image | None = None,
    *,
    is_prefetch: bool = False,
) -> tuple[str, str, bool]:
    """切り抜き画像に対する OCR 結果を LRU キャッシュ経由で返す。"""
    global _fg_ocr_active
    eff = annotator.get_effective_ocr_engine()
    key = _crop_cache_key(crop_b64, eff)
    with _ocr_cache_lock:
        if key in _ocr_cache:
            _ocr_cache.move_to_end(key)
            return _ocr_cache[key], eff, True

    if not is_prefetch:
        with _fg_ocr_lock:
            _fg_ocr_active += 1
    try:
        target_img = img if img is not None else _decode_image(crop_b64)
        raw_text = annotator.ocr(target_img, engine=eff)
    finally:
        if not is_prefetch:
            with _fg_ocr_lock:
                _fg_ocr_active = max(0, _fg_ocr_active - 1)

    with _ocr_cache_lock:
        _ocr_cache[key] = raw_text
        _ocr_cache.move_to_end(key)
        while len(_ocr_cache) > _OCR_CACHE_MAX:
            _ocr_cache.popitem(last=False)
    return raw_text, eff, False


_OCR_PREFETCH_MAX = 6
_OCR_PREFETCH_PAUSE_SEC = 0.20


def _start_ocr_prefetch(crops: list[str]) -> None:
    """/analyze 完了後、GPU/DWM へ配慮しつつ読み順先頭数件だけをバックグラウンド先読みする。"""
    global _prefetch_gen
    valid = [c for c in crops[:_OCR_PREFETCH_MAX] if c]
    if not valid:
        return
    with _prefetch_lock:
        _prefetch_gen += 1
        gen = _prefetch_gen

    def _worker() -> None:
        if not _ocr_ready_event.wait(timeout=45.0):
            return
        st = _get_startup_snapshot()
        if st.get("state") == "error" or st.get("error"):
            return
        last_idx = len(valid) - 1
        for idx, crop_b64 in enumerate(valid):
            while True:
                with _prefetch_lock:
                    if gen != _prefetch_gen:
                        return
                with _fg_ocr_lock:
                    busy = _fg_ocr_active > 0
                if not busy:
                    break
                time.sleep(0.05)
            cache_hit = False
            try:
                _, _, cache_hit = _run_ocr_cached(crop_b64, is_prefetch=True)
            except Exception:
                pass
            if idx < last_idx and not cache_hit:
                time.sleep(_OCR_PREFETCH_PAUSE_SEC)
                with _prefetch_lock:
                    if gen != _prefetch_gen:
                        return

    threading.Thread(target=_worker, daemon=True, name="ocr-prefetch").start()


class _QuietHealthAccessFilter(logging.Filter):
    """ポーリング専用の /health・/logs 正常応答 (200) でログが埋まるのを防ぐ。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            args = record.args
            if isinstance(args, tuple) and len(args) >= 5:
                method = str(args[1])
                path = str(args[2]).split("?", 1)[0]
                status = int(args[4])
                if method == "GET" and path in ("/health", "/logs") and status == 200:
                    return False
            msg = record.getMessage()
            if ('"GET /health ' in msg or '"GET /logs ' in msg) and msg.rstrip().endswith(" 200"):
                return False
        except Exception:
            pass
        return True

# アイドル自動終了管理 (既定 10 分、0 で無効。config.json / 拡張機能の設定から動的変更可)
_idle_timeout_min: int = int(config_store.load_config()["idle_timeout_min"])
_last_activity: float = time.monotonic()
_stop_watcher = threading.Event()


def _write_pid_file() -> None:
    try:
        launcher_pid = None
        if PID_PATH.exists():
            try:
                old = json.loads(PID_PATH.read_text(encoding="utf-8").strip())
                if isinstance(old, dict):
                    launcher_pid = old.get("launcher_pid") or old.get("pid")
            except Exception:
                pass
        PID_PATH.write_text(
            json.dumps({
                "pid": os.getpid(),
                "ppid": os.getppid(),
                "launcher_pid": launcher_pid or os.getppid(),
                "started_at": time.time(),
            }),
            encoding="utf-8",
        )
    except Exception:
        pass


def _remove_pid_file() -> None:
    try:
        if not PID_PATH.exists():
            return
        raw = PID_PATH.read_text(encoding="utf-8").strip()
        try:
            data = json.loads(raw)
            owner_pid = int(data.get("pid"))
            launcher_pid = int(data.get("launcher_pid") or 0)
        except Exception:
            owner_pid = int(raw) if raw.isdigit() else None
            launcher_pid = 0
        if owner_pid is None or owner_pid == os.getpid() or launcher_pid == os.getppid():
            PID_PATH.unlink(missing_ok=True)
    except Exception:
        pass


def _set_startup(**kwargs) -> None:
    with _startup_lock:
        _startup_state.update(kwargs)


def _get_startup_snapshot() -> dict:
    with _startup_lock:
        return dict(_startup_state)


def _wait_ready_event(ev: threading.Event, label: str, timeout: float = 60.0) -> None:
    if not ev.wait(timeout=timeout):
        st = _get_startup_snapshot()
        raise HTTPException(
            status_code=503,
            detail=f"サーバー初期化待機がタイムアウトしました ({label}: {st.get('stage', '')})",
        )
    st = _get_startup_snapshot()
    if st.get("state") == "error" or st.get("error"):
        raise HTTPException(status_code=503, detail=f"サーバー起動エラー: {st.get('error')}")


def _touch_activity() -> None:
    global _last_activity
    _last_activity = time.monotonic()


def _trigger_process_shutdown(reason: str) -> None:
    print(f"[shutdown] {reason} -> サーバーと翻訳プロセスを終了します", flush=True)
    try:
        translator.shutdown()
    except Exception:
        pass
    _remove_pid_file()
    try:
        os.kill(os.getpid(), signal.SIGTERM)
    except Exception:
        os._exit(0)
    # Windows の uvicorn が SIGTERM で即落ちない場合の保険
    time.sleep(2.5)
    os._exit(0)


def _idle_watcher_loop() -> None:
    while not _stop_watcher.wait(15.0):
        timeout_min = _idle_timeout_min
        if timeout_min <= 0:
            continue
        elapsed = time.monotonic() - _last_activity
        if elapsed >= timeout_min * 60:
            _trigger_process_shutdown(f"アイドル状態が {timeout_min} 分続いたため自動終了")
            return


def _background_loader() -> None:
    t0 = time.monotonic()
    try:
        _set_startup(state="starting", stage="1/4: YOLO ライブラリ・モデル読込中...")
        detector.load_models(on_progress=lambda s: _set_startup(stage=s))
        t_det = time.monotonic() - t0
        print(f"[startup] 検出モデル準備完了 ({t_det:.2f}s)", flush=True)
        _set_startup(
            state="detect_ready",
            detect_ready=True,
            stage="3/4: OCR・NLP 読込中 (吹き出し検出は利用可能)...",
        )
        _detect_ready_event.set()

        # YOLO が GPU 実行時のみ、Alt+Q 直後の初回 /analyze (GPU) と Surya ロードの競合を回避する
        # (既定の CPU ONNX 時は即座に OCR ロードへ進む)
        if detector.get_backend() != "onnx":
            _first_analyze_seen.wait(timeout=0.8)
            _analyze_idle.wait(timeout=15.0)

        annotator.preload(on_progress=lambda s: _set_startup(stage=s))
        st = translator.get_status()
        ask_st = asker.get_status()
        print(
            f"[startup] 翻訳エンジン: provider={st['provider']}, "
            f"model={st['model_name'] or st['llm_model']}, bin={st['bin_available']}, "
            f"autostart={st['autostart']}",
            flush=True,
        )
        print(
            f"[startup] LLM (質問/VLM): provider={ask_st['provider']}, "
            f"model={ask_st['preferred_model']}, url={ask_st['url']}",
            flush=True,
        )
        print(f"[startup] アイドル自動終了: {_idle_timeout_min} 分 (0=無効)", flush=True)
        t_all = time.monotonic() - t0
        print(f"[startup] 全モデル準備完了 ({t_all:.2f}s)", flush=True)
        _set_startup(state="ready", ocr_ready=True, stage="準備完了")
        _ocr_ready_event.set()
    except Exception as e:
        traceback.print_exc()
        _set_startup(
            state="error",
            stage=f"起動エラー: {e}",
            error=str(e),
        )
        _detect_ready_event.set()
        _ocr_ready_event.set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _idle_timeout_min
    cfg = config_store.load_config()
    _idle_timeout_min = int(cfg["idle_timeout_min"])
    _touch_activity()
    _write_pid_file()
    _detect_ready_event.clear()
    _ocr_ready_event.clear()
    _first_analyze_seen.clear()
    _analyze_idle.set()
    _access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _QuietHealthAccessFilter) for f in _access_logger.filters):
        _access_logger.addFilter(_QuietHealthAccessFilter())
    _set_startup(
        state="starting",
        stage="初期化中...",
        detect_ready=False,
        ocr_ready=False,
        error=None,
        started_at=time.monotonic(),
    )
    print(f"[startup] HTTP 受付開始 (pid={os.getpid()}) — モデルをバックグラウンド読込中", flush=True)
    _stop_watcher.clear()
    loader = threading.Thread(target=_background_loader, daemon=True, name="model-loader")
    watcher = threading.Thread(target=_idle_watcher_loop, daemon=True, name="idle-watcher")
    loader.start()
    watcher.start()
    try:
        yield
    finally:
        _stop_watcher.set()
        translator.shutdown()
        _remove_pid_file()


app = FastAPI(title="Manga Reading Assistant Server", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _decode_image(b64: str) -> Image.Image:
    if b64.startswith("data:"):
        try:
            b64 = b64.split(",", 1)[1]
        except IndexError:
            raise HTTPException(status_code=400, detail="不正なdata URLです")
    try:
        return Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
    except Exception:
        raise HTTPException(status_code=400, detail="画像のデコードに失敗しました")


def _b64png(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


_clean_ocr_text = services.clean_ocr_text


def _service_error_response(exc: services.ServiceError) -> JSONResponse:
    if exc.setup_guide is not None:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "setup_guide": exc.setup_guide},
        )
    raise HTTPException(status_code=exc.status_code, detail=exc.detail)


def _center_in(box: dict, region: dict) -> bool:
    cx = (box["x1"] + box["x2"]) / 2
    cy = (box["y1"] + box["y2"]) / 2
    return region["x1"] <= cx <= region["x2"] and region["y1"] <= cy <= region["y2"]


def _crop_box(img: Image.Image, box: dict) -> Image.Image:
    w, h = img.size
    x1 = max(0, int(box["x1"]))
    y1 = max(0, int(box["y1"]))
    x2 = min(w, int(box["x2"]))
    y2 = min(h, int(box["y2"]))
    return img.crop((x1, y1, x2, y2))


@app.middleware("http")
async def activity_middleware(request, call_next):
    # /health や /logs や /config 以外の実利用リクエストでアイドルタイマーをリセット
    if request.url.path not in ("/health", "/logs", "/config", "/shutdown"):
        _touch_activity()
    return await call_next(request)


@app.get("/health")
def health():
    st = _get_startup_snapshot()
    db = dictionary.get_dict()
    dict_info = db.stats() if st["ocr_ready"] else {"available": db.available}
    ocr_cfg = config_store.get_config().get("ocr_engine", "auto")
    probe_cuda = bool(st["ocr_ready"])
    return {
        "status": "ok",
        "state": st["state"],
        "stage": st["stage"],
        "detect_ready": st["detect_ready"],
        "ocr_ready": st["ocr_ready"],
        "model_loaded": st["detect_ready"],
        "detector_backend": detector.get_backend(),
        "ocr_engine": ocr_cfg,
        "effective_ocr_engine": annotator.get_effective_ocr_engine(ocr_cfg, probe_cuda=probe_cuda),
        "cuda_available": annotator.has_cuda_gpu(probe=probe_cuda),
        "pid": os.getpid(),
        "uptime_sec": round(time.monotonic() - st["started_at"], 1),
        "error": st["error"],
        "idle_timeout_min": _idle_timeout_min,
        "idle_elapsed_sec": int(time.monotonic() - _last_activity),
        "dictionary": dict_info,
        "translator": translator.get_status(),
        "asker": asker.get_status(),
    }


@app.get("/logs")
def get_logs(lines: int = 60):
    """拡張機能ポップアップ向けのリアルタイムサーバーログ取得エンドポイント。"""
    n = max(1, min(int(lines), 200))
    if not LOG_PATH.exists():
        return {"ok": True, "lines": [], "text": "", "path": str(LOG_PATH)}
    raw = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
    tail = raw[-n:]
    return {"ok": True, "lines": tail, "text": "\n".join(tail), "path": str(LOG_PATH)}


def _get_assets_status() -> dict:
    db = dictionary.get_dict()
    tr_st = translator.get_status(probe=False)
    ocr_cfg = config_store.get_config().get("ocr_engine", "auto")
    return {
        "dict_ready": bool(db.available),
        "yolo_onnx_ready": bool(
            detector.ONNX_PATHS["bubble"].exists() and detector.ONNX_PATHS["text"].exists()
        ),
        "plamo_bin_ready": bool(tr_st.get("bin_available")),
        "plamo_model_ready": bool(tr_st.get("model_available")),
        "cuda_available": annotator.has_cuda_gpu(),
        "effective_ocr_engine": annotator.get_effective_ocr_engine(ocr_cfg),
    }


@app.get("/config")
def get_config_endpoint():
    """永続設定 (APIキーはマスク) とローカル導入アセットの状態を返す。"""
    return {
        "ok": True,
        "config": config_store.get_public_config(),
        "assets": _get_assets_status(),
    }


@app.post("/config")
def update_config(req: ServerConfigRequest):
    """拡張機能の設定画面からアイドル自動終了時間・LLM・翻訳設定を変更・永続化する。"""
    global _idle_timeout_min
    patch: dict = {}
    if req.idle_timeout_min is not None:
        patch["idle_timeout_min"] = req.idle_timeout_min
    if req.ocr_engine is not None:
        patch["ocr_engine"] = req.ocr_engine
    clear_key = False
    if req.llm is not None:
        llm_data = req.llm.model_dump(exclude_none=True)
        clear_key = bool(llm_data.pop("clear_openai_api_key", False))
        patch["llm"] = llm_data
    if req.translator is not None:
        patch["translator"] = req.translator.model_dump(exclude_none=True)

    try:
        saved = config_store.update_config(patch, clear_openai_api_key=clear_key)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    _idle_timeout_min = int(saved["idle_timeout_min"])
    _touch_activity()
    pub = config_store.get_public_config(saved)
    print(
        f"[config] 設定更新: idle={_idle_timeout_min}m, "
        f"ocr={pub.get('ocr_engine', 'auto')}, "
        f"llm={pub['llm']['provider']}, translator={pub['translator']['provider']}"
    )
    return {"ok": True, "idle_timeout_min": _idle_timeout_min, "config": pub}


@app.post("/llm/models")
def list_llm_models_endpoint(req: LlmModelsRequest):
    """設定中または入力中の Ollama / OpenAI 互換 API から利用可能モデル一覧を取得する。"""
    return asker.list_available_models(
        provider=req.provider,
        base_url=req.base_url,
        api_key=req.api_key,
    )


@app.post("/llm/test")
def test_llm_connection_endpoint(req: LlmTestRequest):
    """設定中または入力中の LLM 接続先へ疎通テストを行う。"""
    return asker.test_connection(
        provider=req.provider,
        base_url=req.base_url,
        api_key=req.api_key,
        model=req.model,
    )


@app.get("/llm/status")
def llm_status_endpoint():
    """現在の LLM 利用可否と未設定・未導入時のセットアップ案内を返す。"""
    return services.llm_status_service()


@app.post("/shutdown")
def shutdown_endpoint():
    """拡張機能の「サーバー停止」ボタンから安全にプロセスと VRAM を解放する。"""
    threading.Thread(
        target=lambda: (time.sleep(0.2), _trigger_process_shutdown("ユーザー操作による手動停止")),
        daemon=True,
    ).start()
    return {"ok": True, "message": "サーバーを停止します"}


# ============================================================
# Phase 1: テキスト領域 (region) の検出
# ============================================================

@app.post("/analyze")
def analyze(req: AnalyzeRequest):
    global _analyze_active
    if req.mode not in ("bubble", "text"):
        raise HTTPException(status_code=400, detail=f"不正なモード: {req.mode}")

    _wait_ready_event(_detect_ready_event, "検出モデル")
    _first_analyze_seen.set()
    with _analyze_lock:
        _analyze_active += 1
        _analyze_idle.clear()
    try:
        img = _decode_image(req.image)
        width, height = img.size

        try:
            text_conf = req.conf if req.mode == "text" else TEXT_DETECT_CONF
            text_boxes = detector.detect(img, "text", text_conf)
        except ValueError as e:
            raise HTTPException(status_code=503, detail=str(e))

        regions: list[dict] = []

        if req.mode == "text":
            # テキスト検出の各boxがそのまま region (ユーザー指定の conf 閾値を反映)
            for t in text_boxes:
                regions.append({
                    "x1": t["x1"], "y1": t["y1"], "x2": t["x2"], "y2": t["y2"],
                })
        else:
            # bubble mode: 吹き出し内のテキストboxを region 化
            try:
                bubbles = detector.detect(img, "bubble", req.conf)
            except ValueError as e:
                raise HTTPException(status_code=503, detail=str(e))

            for b in bubbles:
                matched = [t for t in text_boxes if _center_in(t, b)]
                if matched:
                    for t in matched:
                        regions.append({
                            "x1": t["x1"], "y1": t["y1"], "x2": t["x2"], "y2": t["y2"],
                        })
                else:
                    # テキスト未検出 → 吹き出し全体をフォールバック region に
                    regions.append({
                        "x1": b["x1"], "y1": b["y1"], "x2": b["x2"], "y2": b["y2"],
                    })

        # 読み順ソート: 上→下、同帯内は右→左 (右開き漫画想定)
        regions.sort(key=lambda r: (round(r["y1"] / 80), -r["x1"]))
        for i, r in enumerate(regions):
            r["id"] = i
            if req.include_crops:
                r["crop"] = _b64png(_crop_box(img, r))

        if req.include_crops and regions:
            _start_ocr_prefetch([r["crop"] for r in regions if r.get("crop")])

        return {"width": width, "height": height, "mode": req.mode, "regions": regions}
    finally:
        with _analyze_lock:
            _analyze_active = max(0, _analyze_active - 1)
            if _analyze_active == 0:
                _analyze_idle.set()


# ============================================================
# Phase 2: OCR + 単語解析
# ============================================================

@app.post("/words")
def words(req: WordsRequest):
    """テキスト領域の切り抜きを受け取り、OCRテキスト・単語リスト・句動詞・保留を即座に返す(LLM不使用)。"""
    global _fg_ocr_active
    _wait_ready_event(_ocr_ready_event, "OCR/辞書モデル")
    if req.rect:
        img = _decode_image(req.crop)
        w, h = img.size
        rx = max(0.0, min(1.0, float(req.rect.get("x", 0.0))))
        ry = max(0.0, min(1.0, float(req.rect.get("y", 0.0))))
        rw = max(0.0, min(1.0 - rx, float(req.rect.get("w", 0.0))))
        rh = max(0.0, min(1.0 - ry, float(req.rect.get("h", 0.0))))
        x1, y1 = int(rx * w), int(ry * h)
        x2, y2 = max(x1 + 1, int((rx + rw) * w)), max(y1 + 1, int((ry + rh) * h))
        img = img.crop((x1, y1, min(w, x2), min(h, y2)))
        eff = annotator.get_effective_ocr_engine()
        with _fg_ocr_lock:
            _fg_ocr_active += 1
        try:
            raw_text = annotator.ocr(img, engine=eff)
        finally:
            with _fg_ocr_lock:
                _fg_ocr_active = max(0, _fg_ocr_active - 1)
        cache_hit = False
    else:
        raw_text, eff, cache_hit = _run_ocr_cached(req.crop)
    text = _clean_ocr_text(raw_text)
    text, ocr_repairs = annotator.repair_ocr_text(text)
    return {
        "region_id": req.region_id,
        "text": text,
        "ocr_repairs": ocr_repairs,
        "ocr_engine": eff,
        "ocr_cache_hit": cache_hit,
        **annotator.analyze_text(text, min_level=req.min_level, show_basic_grammar=req.show_basic_grammar),
    }


@app.post("/ocr_vlm")
def ocr_vlm_endpoint(req: WordsRequest):
    """装飾文字・コマなし等向けにオンデマンドで VLM (Gemma 4 / Gemma 3 等) 再読取とNLP解析を実行する。"""
    _wait_ready_event(_ocr_ready_event, "辞書/NLPモデル")
    img = _decode_image(req.crop)
    if req.rect:
        w, h = img.size
        rx = max(0.0, min(1.0, float(req.rect.get("x", 0.0))))
        ry = max(0.0, min(1.0, float(req.rect.get("y", 0.0))))
        rw = max(0.0, min(1.0 - rx, float(req.rect.get("w", 0.0))))
        rh = max(0.0, min(1.0 - ry, float(req.rect.get("h", 0.0))))
        x1, y1 = int(rx * w), int(ry * h)
        x2, y2 = max(x1 + 1, int((rx + rw) * w)), max(y1 + 1, int((ry + rh) * h))
        img = img.crop((x1, y1, min(w, x2), min(h, y2)))
    try:
        vlm = asker.ocr_with_vlm(img)
    except Exception as e:
        msg = f"VLM 読取エラー: {e}"
        return JSONResponse(
            status_code=503,
            content={"detail": msg, "setup_guide": asker.build_setup_guide(str(e), feature="vlm")},
        )
    text = _clean_ocr_text(vlm["text"])
    text, ocr_repairs = annotator.repair_ocr_text(text)
    return {
        "region_id": req.region_id,
        "text": text,
        "ocr_repairs": ocr_repairs,
        "ocr_engine": f"vlm:{vlm['model']}",
        "vlm_elapsed_ms": vlm["elapsed_ms"],
        **annotator.analyze_text(text, min_level=req.min_level, show_basic_grammar=req.show_basic_grammar),
    }


@app.post("/lookup")
def lookup_endpoint(req: LookupRequest):
    """UI逃げ道: OCRテキスト中の任意の1語を即座に辞書引きする(1ms級・LLM不使用)。"""
    return services.dict_lookup_service(
        req.word,
        context=req.context,
        prefer_fast=not _ocr_ready_event.is_set(),
    )


@app.post("/analyze_text")
def analyze_text_endpoint(req: AnalyzeTextRequest):
    """連結した複数吹き出しやユーザー編集後のテキストを再OCRなしで即座に解析する(LLM不使用)。"""
    return services.analyze_text_service(
        req.text,
        min_level=req.min_level,
        region_id=req.region_id,
        show_basic_grammar=req.show_basic_grammar,
        clean_mode="ocr",
    )


# ============================================================
# オンデマンド翻訳 (PLaMo 3 Translate + llama.cpp)
# ============================================================

@app.post("/translate")
def translate_endpoint(req: TranslateRequest):
    """ボタン押下時のみ呼び出される全文翻訳エンドポイント。"""
    try:
        return services.translate_service(
            req.text,
            context=req.context,
            form=req.form or "plain",
            target_lang=req.target_lang or "ja",
            glossary=req.glossary,
            region_id=req.region_id,
        )
    except services.ServiceError as exc:
        return _service_error_response(exc)


# ============================================================
# オンデマンド質問・ニュアンス解説 (Ollama ローカル汎用LLM)
# ============================================================

@app.post("/ask")
def ask_endpoint(req: AskRequest):
    """「なぜこの表現？」などの英語学習の疑問にローカル汎用LLMでオンデマンド回答する。"""
    try:
        return services.ask_service(
            req.text,
            req.question,
            context=req.context,
            translation=req.translation,
            history=req.history,
            request_id=req.request_id,
            region_id=req.region_id,
        )
    except services.ServiceError as exc:
        return _service_error_response(exc)


@app.post("/ask/cancel")
def cancel_ask_endpoint(req: AskCancelRequest):
    """進行中の /ask 質問生成を中断する。"""
    return services.cancel_ask_service(req.request_id)


# ============================================================
# 単体英単語辞書・派生語ツリー・例文生成 (dict.html)
# ============================================================

@app.get("/dict/suggest")
def dict_suggest_endpoint(q: str = "", limit: int = 12):
    """見出し語の前方一致サジェストを返す (インクリメンタル検索用)。"""
    return services.dict_suggest_service(q, limit=limit)


@app.get("/dict/entry")
def dict_entry_endpoint(word: str = ""):
    """指定単語の意味(品詞別)・IPA発音・派生語ツリー・関連イディオム/句動詞を返す。"""
    try:
        return services.dict_entry_service(word)
    except services.ServiceError as exc:
        return _service_error_response(exc)


@app.post("/dict/examples")
def dict_examples_endpoint(req: DictExamplesRequest):
    """選択中の単語・派生語に対して LLM で自然な例文と解説を生成する (/ask/cancel で中断可)。"""
    try:
        return services.dict_examples_service(
            req.word,
            pos=req.pos or "",
            family_words=req.family_words,
            style=req.style or "standard",
            request_id=req.request_id,
        )
    except services.ServiceError as exc:
        return _service_error_response(exc)
