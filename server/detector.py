"""Phase 1: YOLOv8 による吹き出し / テキスト検出 (ONNX Runtime CPU 優先 + PyTorch フォールバック)"""

import os
from pathlib import Path
import numpy as np
from PIL import Image

SERVER_DIR = Path(__file__).resolve().parent
MODELS_DIR = SERVER_DIR / "models"
ONNX_PATHS = {
    "bubble": MODELS_DIR / "yolo_bubble.onnx",
    "text": MODELS_DIR / "yolo_text.onnx",
}

MODEL_REPO_BUBBLE = "kitsumed/yolov8m_seg-speech-bubble"
MODEL_REPO_TEXT = "ogkalu/comic-text-segmenter-yolov8m"

_models: dict = {"bubble": None, "text": None}
_backend: str | None = None


def _letterbox_640(img: Image.Image) -> tuple[np.ndarray, float, int, int]:
    """アスペクト比を維持して 640x640 レターボックス画像テンソル (1, 3, 640, 640) を作成する。"""
    rgb = img.convert("RGB")
    orig_w, orig_h = rgb.size
    scale = min(640.0 / orig_w, 640.0 / orig_h)
    new_w = int(round(orig_w * scale))
    new_h = int(round(orig_h * scale))
    resized = rgb.resize((new_w, new_h), Image.BILINEAR) if (new_w, new_h) != (orig_w, orig_h) else rgb

    dw = (640.0 - new_w) / 2.0
    dh = (640.0 - new_h) / 2.0
    left = int(round(dw - 0.1))
    top = int(round(dh - 0.1))

    canvas = Image.new("RGB", (640, 640), (114, 114, 114))
    canvas.paste(resized, (left, top))
    arr = np.asarray(canvas, dtype=np.float32) * (1.0 / 255.0)
    blob = np.ascontiguousarray(arr.transpose(2, 0, 1)[None, ...])
    return blob, scale, left, top


def _nms_boxes(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float = 0.7) -> list[int]:
    """純 NumPy によるベクトル化 NMS。降順スコアで残すインデックス一覧を返す。"""
    if len(scores) == 0:
        return []
    x1 = boxes[:, 0]
    y1 = boxes[:, 1]
    x2 = boxes[:, 2]
    y2 = boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]
    kept: list[int] = []
    while order.size > 0:
        i = int(order[0])
        kept.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[i], x1[rest])
        yy1 = np.maximum(y1[i], y1[rest])
        xx2 = np.minimum(x2[i], x2[rest])
        yy2 = np.minimum(y2[i], y2[rest])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        union = areas[i] + areas[rest] - inter + 1e-6
        iou = inter / union
        order = rest[iou <= iou_thresh]
    return kept


def _detect_onnx(session, img: Image.Image, conf: float) -> list[dict]:
    orig_w, orig_h = img.size
    blob, scale, pad_x, pad_y = _letterbox_640(img)
    input_name = session.get_inputs()[0].name
    outputs = session.run(None, {input_name: blob})

    preds = np.squeeze(outputs[0], axis=0).T  # (N, C)
    if len(outputs) >= 2 and outputs[1].ndim == 4:
        num_masks = int(outputs[1].shape[1])
        nc = preds.shape[1] - 4 - num_masks
    else:
        nc = preds.shape[1] - 4
    nc = max(1, nc)

    class_scores = preds[:, 4 : 4 + nc].max(axis=1)
    mask = class_scores >= conf
    if not np.any(mask):
        return []

    filtered = preds[mask]
    scores = class_scores[mask]
    cx = filtered[:, 0]
    cy = filtered[:, 1]
    w = filtered[:, 2]
    h = filtered[:, 3]

    x1 = np.clip((cx - w * 0.5 - pad_x) / scale, 0.0, float(orig_w))
    y1 = np.clip((cy - h * 0.5 - pad_y) / scale, 0.0, float(orig_h))
    x2 = np.clip((cx + w * 0.5 - pad_x) / scale, 0.0, float(orig_w))
    y2 = np.clip((cy + h * 0.5 - pad_y) / scale, 0.0, float(orig_h))
    boxes = np.stack([x1, y1, x2, y2], axis=1)

    keep_idxs = _nms_boxes(boxes, scores, iou_thresh=0.7)
    bubbles: list[dict] = []
    for k in keep_idxs:
        bubbles.append({
            "id": len(bubbles),
            "x1": float(boxes[k, 0]),
            "y1": float(boxes[k, 1]),
            "x2": float(boxes[k, 2]),
            "y2": float(boxes[k, 3]),
            "conf": float(scores[k]),
        })
    return bubbles


def load_models(on_progress=None) -> None:
    """起動時に一度だけ呼ぶ。ONNX モデルがあれば CPU ONNX Runtime で高速読込し、無ければ PyTorch 版にフォールバックする。"""
    global _backend

    def _report(msg: str) -> None:
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass

    if ONNX_PATHS["bubble"].exists() and ONNX_PATHS["text"].exists():
        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = min(8, os.cpu_count() or 4)
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

            for mode, msg in [
                ("bubble", "1/4: YOLO(ONNX) 吹き出し検出モデル読込中..."),
                ("text", "2/4: YOLO(ONNX) テキスト検出モデル読込中..."),
            ]:
                _report(msg)
                p = ONNX_PATHS[mode]
                print(f"[startup] {mode} (ONNX) モデルをロード中: {p.name}")
                _models[mode] = ort.InferenceSession(
                    str(p),
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )
                print(f"[startup] {mode} (ONNX) ロード完了")
            _backend = "onnx"
            return
        except Exception as e:
            print(f"[startup] ONNX ロード失敗のため PyTorch 版へフォールバック: {e}")

    os.environ.setdefault("YOLO_VERBOSE", "False")
    os.environ.setdefault("ULTRALYTICS_AUTOINSTALL", "False")
    os.environ.setdefault("ULTRALYTICS_OFFLINE", "1")
    from huggingface_hub import snapshot_download
    from ultralytics import YOLO

    steps = [
        ("bubble", MODEL_REPO_BUBBLE, "1/4: YOLO 吹き出し検出モデル読込中..."),
        ("text", MODEL_REPO_TEXT, "2/4: YOLO テキスト検出モデル読込中..."),
    ]
    for mode, repo, msg in steps:
        _report(msg)
        print(f"[startup] {mode} モデルをロード中: {repo}")
        # キャッシュ済みなら local_files_only でネットワークアクセスなし
        try:
            local_dir = snapshot_download(repo, local_files_only=True)
        except Exception:
            print(f"[startup] キャッシュ未検出、ダウンロードします: {repo}")
            local_dir = snapshot_download(repo)
        pt_files = sorted(Path(local_dir).rglob("*.pt"))
        if not pt_files:
            raise RuntimeError(
                f"{repo} に .pt ファイルが見つかりません。MODEL_REPO の指定を確認してください。"
            )
        _models[mode] = YOLO(str(pt_files[0]))
        print(f"[startup] {mode} ロード完了: {pt_files[0]}")
    _backend = "torch"


def is_loaded() -> bool:
    return all(m is not None for m in _models.values())


def get_backend() -> str:
    return _backend or "none"


def detect(img: Image.Image, mode: str, conf: float) -> list[dict]:
    """
    画像から吹き出し/テキスト領域を検出し、座標リストを返す。

    戻り値の各要素: {id, x1, y1, x2, y2, conf}
    読み順(上→下 / 右→左)でソート済み。
    """
    model = _models.get(mode)
    if model is None:
        raise ValueError(f"モード '{mode}' のモデルが未ロードです")

    if _backend == "onnx":
        bubbles = _detect_onnx(model, img, conf)
    else:
        results = model.predict(img, conf=conf, verbose=False)
        r = results[0]

        bubbles = []
        if r.boxes is not None:
            has_masks = r.masks is not None
            for i in range(len(r.boxes)):
                x1, y1, x2, y2 = (float(v) for v in r.boxes.xyxy[i].tolist())
                b: dict = {
                    "id": i,
                    "x1": x1, "y1": y1, "x2": x2, "y2": y2,
                    "conf": float(r.boxes.conf[i]),
                }
                if has_masks:
                    # xy は元画像座標の [[x,y], ...] ndarray
                    b["mask_poly"] = r.masks.xy[i].tolist()
                bubbles.append(b)

    # 読み順ソート: 上→下、同帯内は右→左 (右開き漫画想定)
    bubbles.sort(key=lambda b: (round(b["y1"] / 80), -b["x1"]))
    for new_id, b in enumerate(bubbles):
        b["id"] = new_id
    return bubbles
