"""
YOLO 吹き出し検出・テキスト検出モデル (.pt) を CPU ONNX Runtime 向け (.onnx) へ変換する。

実行:
  server/venv/Scripts/python.exe server/export_yolo_onnx.py

生成物:
  server/models/yolo_bubble.onnx
  server/models/yolo_text.onnx
"""

from __future__ import annotations

import shutil
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
MODELS_DIR = SERVER_DIR / "models"

MODEL_REPO_BUBBLE = "kitsumed/yolov8m_seg-speech-bubble"
MODEL_REPO_TEXT = "ogkalu/comic-text-segmenter-yolov8m"


def export_all() -> None:
    import onnxruntime as ort
    from huggingface_hub import snapshot_download
    from ultralytics import YOLO

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    targets = [
        ("bubble", MODEL_REPO_BUBBLE, MODELS_DIR / "yolo_bubble.onnx"),
        ("text", MODEL_REPO_TEXT, MODELS_DIR / "yolo_text.onnx"),
    ]
    for mode, repo, dst in targets:
        try:
            local_dir = snapshot_download(repo, local_files_only=True)
        except Exception:
            local_dir = snapshot_download(repo)
        pt_files = sorted(Path(local_dir).rglob("*.pt"))
        if not pt_files:
            raise RuntimeError(f".pt not found for {repo}")
        pt_path = pt_files[0]
        print(f"[export] {mode}: {pt_path} -> {dst}")
        model = YOLO(str(pt_path))
        exported = Path(model.export(format="onnx", imgsz=640, opset=17, simplify=False))
        shutil.copy2(exported, dst)

        sess = ort.InferenceSession(str(dst), providers=["CPUExecutionProvider"])
        ins = [(i.name, i.shape, i.type) for i in sess.get_inputs()]
        outs = [(o.name, o.shape, o.type) for o in sess.get_outputs()]
        size_mb = dst.stat().st_size / (1024 * 1024)
        print(f"[ok] {dst.name} ({size_mb:.1f} MB) inputs={ins} outputs={outs}")


if __name__ == "__main__":
    export_all()
