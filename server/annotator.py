"""
Phase 2: OCR + NLP アノテーション

吹き出し切り抜き画像からテキストを抽出し、
単語リストと句動詞を返すパイプライン。

パイプライン:
  1. OCR でテキスト抽出 (エンジン選択可)
  2. spaCy でトークン化・レンマ化・品詞付与・固有表現認識
  3. wordfreq の頻度ランクで CEFR レベルを近似し B1未満(A1/A2)を除外
  4. EJDict で日本語訳を取得
  5. spaCy 依存構造解析で句動詞(動詞+particle)を検出
"""

from __future__ import annotations
from collections import deque
import io
import json
import os
import re
import shutil
import statistics
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL import Image

# ============================================================
# OCRエンジン設定
#   "easyocr"  : EasyOCR  — GPU対応。pip install easyocr
#   "paddle"   : PaddleOCR — コミックフォントに強い場合あり。
#                  pip install paddlepaddle paddleocr
#                  (GPUは pip install paddlepaddle-gpu, PaddlePaddle公式参照)
#   "tesseract": Tesseract — 全大文字に強い。
#                  pip install pytesseract
#                  + バイナリのインストールが必要:
#                    https://github.com/UB-Mannheim/tesseract/wiki
#                    (デフォルト C:\Program Files\Tesseract-OCR に置くか
#                     TESSERACT_CMD 環境変数で指定)
#   "trocr"    : TrOCR (microsoft/trocr-large-printed) — Transformer OCR。
#                  印刷テキスト特化・GPU使用。EasyOCR検出+TrOCR認識のハイブリッド。
#                  pip install transformers timm
#   "surya"    : Surya OCR 0.10.x — 検出+認識を一体でこなす高精度エンジン。
#                  pip install surya-ocr==0.10.0
# ============================================================
OCR_ENGINE: str = "surya"

TROCR_MODEL = "microsoft/trocr-large-printed"

DATA_DIR = Path(__file__).parent / "data"
MODELS_DIR = Path(__file__).parent / "models"
EJDICT_PATH = DATA_DIR / "ejdict.tsv"
_ejdict_src_env = os.environ.get("EJDICT_LOCAL_SRC", "").strip()
EJDICT_LOCAL_SRC = Path(_ejdict_src_env) if _ejdict_src_env else None
EJDICT_URLS = [
    "https://raw.githubusercontent.com/kujirahand/EJDict/main/src/EJDict.tsv",
    "https://raw.githubusercontent.com/kujirahand/EJDict/master/src/EJDict.tsv",
    "https://raw.githubusercontent.com/kujirahand/EJDict/main/EJDict.tsv",
    "https://raw.githubusercontent.com/kujirahand/EJDict/master/EJDict.tsv",
]
EJDICT_ZIP_URLS = [
    "https://github.com/kujirahand/EJDict/archive/refs/heads/main.zip",
    "https://github.com/kujirahand/EJDict/archive/refs/heads/master.zip",
]
PHRASAL_VERBS_PATH = DATA_DIR / "phrasal_verbs.tsv"

CEFR_ORDER = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6}
DEFAULT_MIN_LEVEL = "B1"

_ocr_reader = None       # EasyOCR
_paddle_reader = None    # PaddleOCR
_trocr_processor = None  # TrOCR
_trocr_model = None      # TrOCR
_surya_det = None        # Surya 検出
_surya_rec = None        # Surya 認識
_rapid_reader = None     # RapidOCR (ONNX)
_surya_lock = threading.RLock()
_rapidocr_lock = threading.Lock()
_cuda_available: bool | None = None
_nlp = None
_nlp_lock = threading.Lock()
_ejdict: dict[str, str] | None = None
_phrasal_dict: dict[str, str] | None = None


def has_cuda_gpu(probe: bool = True) -> bool | None:
    """CUDA GPU が利用可能かをキャッシュ付きで判定する。probe=False 時は未判定でも import torch しない。"""
    global _cuda_available
    if _cuda_available is None and probe:
        try:
            import torch
            _cuda_available = bool(torch.cuda.is_available())
        except Exception:
            _cuda_available = False
    return _cuda_available


def get_effective_ocr_engine(configured: str | None = None, probe_cuda: bool = True) -> str:
    """設定値と CUDA GPU の有無から実効 OCR エンジン ('rapidocr' | 'surya' | 'auto') を返す。"""
    if configured is None:
        try:
            import config_store
            configured = config_store.get_config().get("ocr_engine", "auto")
        except Exception:
            configured = "auto"
    mode = str(configured or "auto").strip().lower()
    if mode == "rapidocr":
        return "rapidocr"
    if mode == "surya":
        return "surya"
    cuda = has_cuda_gpu(probe=probe_cuda)
    if cuda is None:
        return "auto"
    return "surya" if cuda else "rapidocr"


# ============================================================
# 遅延ロード: 各リソースを初回アクセス時に初期化
# ============================================================

def _get_ocr_reader():
    """EasyOCR リーダーを初期化して返す。"""
    global _ocr_reader
    if _ocr_reader is None:
        import easyocr
        try:
            import torch
            gpu = torch.cuda.is_available()
        except ImportError:
            gpu = False
        print(f"[annotator] EasyOCR を初期化中 (gpu={gpu})...")
        _ocr_reader = easyocr.Reader(["en"], gpu=gpu)
        print("[annotator] EasyOCR 初期化完了")
    return _ocr_reader


def _get_paddle_reader():
    """PaddleOCR リーダーを初期化して返す。"""
    global _paddle_reader
    if _paddle_reader is None:
        from paddleocr import PaddleOCR
        print("[annotator] PaddleOCR を初期化中...")
        _paddle_reader = PaddleOCR(use_angle_cls=True, lang="en", show_log=False)
        print("[annotator] PaddleOCR 初期化完了")
    return _paddle_reader


def _get_trocr_models():
    """TrOCR processor + model を初期化して返す。"""
    global _trocr_processor, _trocr_model
    if _trocr_model is None:  # modelで判定: 途中失敗時の部分初期化を防ぐ
        import torch
        from transformers import TrOCRProcessor, VisionEncoderDecoderModel
        device = "cuda" if torch.cuda.is_available() else "cpu"
        print(f"[annotator] TrOCR をロード中 ({TROCR_MODEL}, device={device})...")
        processor = TrOCRProcessor.from_pretrained(TROCR_MODEL)
        model = VisionEncoderDecoderModel.from_pretrained(TROCR_MODEL).to(device)
        model.eval()
        _trocr_processor = processor
        _trocr_model = model
        print("[annotator] TrOCR ロード完了")
    return _trocr_processor, _trocr_model


def _resolve_surya_local_dirs() -> tuple[str | None, str | None, str]:
    """Surya の検出/認識モデルのローカルディレクトリを解決する（環境変数/server/models 優先、次点で HF ローカルキャッシュ）。"""
    det_env = os.environ.get("SURYA_DET_DIR", "").strip()
    rec_env = os.environ.get("SURYA_REC_DIR", "").strip()
    det_local = Path(det_env) if det_env else (MODELS_DIR / "surya_det3")
    rec_local = Path(rec_env) if rec_env else (MODELS_DIR / "surya_rec2")
    if (det_local / "config.json").is_file() and (rec_local / "config.json").is_file():
        return str(det_local), str(rec_local), "local_models"

    try:
        from huggingface_hub import snapshot_download
        from surya.settings import settings

        resolved: list[str] = []
        for ckpt in (settings.DETECTOR_MODEL_CHECKPOINT, settings.RECOGNITION_MODEL_CHECKPOINT):
            repo, rev = ckpt.split("@", 1) if "@" in ckpt else (ckpt, None)
            snap_dir = snapshot_download(repo, revision=rev, local_files_only=True)
            if not (Path(snap_dir) / "config.json").is_file():
                return None, None, "hub"
            resolved.append(str(snap_dir))
        return resolved[0], resolved[1], "local_cache"
    except Exception:
        return None, None, "hub"


_RAPIDOCR_EN_REPO = "SWHL/RapidOCR"
_RAPIDOCR_EN_DIR = MODELS_DIR / "rapidocr_en"
_RAPIDOCR_EN_FILES = (
    ("PP-OCRv4/en_PP-OCRv3_det_infer.onnx", "en_PP-OCRv3_det_infer.onnx"),
    ("PP-OCRv3/en_PP-OCRv3_rec_infer.onnx", "en_PP-OCRv3_rec_infer.onnx"),
)


def _ensure_rapidocr_en_models() -> tuple[Path | None, Path | None]:
    """英語専用 RapidOCR モデル (server/models/rapidocr_en) を解決し、未配置時は取得を試みる。"""
    det_p = _RAPIDOCR_EN_DIR / _RAPIDOCR_EN_FILES[0][1]
    rec_p = _RAPIDOCR_EN_DIR / _RAPIDOCR_EN_FILES[1][1]
    if det_p.is_file() and rec_p.is_file():
        return det_p, rec_p

    try:
        import tempfile
        from huggingface_hub import hf_hub_download

        stage_root = Path.home() / ".mra" / "stage"
        try:
            stage_root.mkdir(parents=True, exist_ok=True)
        except Exception:
            stage_root = MODELS_DIR
        _RAPIDOCR_EN_DIR.mkdir(parents=True, exist_ok=True)

        for hf_path, local_name in _RAPIDOCR_EN_FILES:
            dst = _RAPIDOCR_EN_DIR / local_name
            if dst.is_file():
                continue
            with tempfile.TemporaryDirectory(dir=str(stage_root), ignore_cleanup_errors=True) as tmp_dir:
                downloaded = Path(
                    hf_hub_download(
                        repo_id=_RAPIDOCR_EN_REPO,
                        filename=hf_path,
                        local_dir=tmp_dir,
                    )
                )
                if dst.exists():
                    dst.unlink()
                shutil.move(str(downloaded), str(dst))
    except Exception as e:
        print(f"[annotator] RapidOCR 英語モデルの自動取得をスキップ (同梱モデルで続行): {e}")

    if det_p.is_file() and rec_p.is_file():
        return det_p, rec_p
    return None, None


def _get_rapid_reader():
    """RapidOCR (ONNX Runtime) リーダーをスレッドセーフに初期化して返す。"""
    global _rapid_reader
    if _rapid_reader is None:
        with _rapidocr_lock:
            if _rapid_reader is None:
                from rapidocr_onnxruntime import RapidOCR
                det_p, rec_p = _ensure_rapidocr_en_models()
                kwargs: dict = {
                    "use_cls": False,
                    "intra_op_num_threads": min(4, os.cpu_count() or 4),
                    "inter_op_num_threads": 1,
                }
                if det_p is not None and rec_p is not None:
                    kwargs["det_model_path"] = str(det_p)
                    kwargs["rec_model_path"] = str(rec_p)
                    model_tag = "en_PP-OCRv3"
                else:
                    model_tag = "default"
                print(f"[annotator] RapidOCR (ONNX, {model_tag}) を初期化中...")
                _rapid_reader = RapidOCR(**kwargs)
                print(f"[annotator] RapidOCR (ONNX, {model_tag}) 初期化完了")
    return _rapid_reader


def _get_surya_predictors():
    """Surya DetectionPredictor + RecognitionPredictor をスレッドセーフに初期化して返す。"""
    global _surya_det, _surya_rec
    if _surya_det is None:
        with _surya_lock:
            if _surya_det is None:
                import torch
                from surya.detection import DetectionPredictor
                from surya.recognition import RecognitionPredictor
                from surya.settings import settings

                # 枠線ノイズ等で 175 トークンまで自己回帰暴走するのを抑止
                settings.RECOGNITION_MAX_TOKENS = 68

                device = "cuda" if torch.cuda.is_available() else "cpu"
                dtype = torch.float16 if device == "cuda" else torch.float32
                det_dir, rec_dir, source = _resolve_surya_local_dirs()
                local_mode = bool(det_dir and rec_dir)
                prev_hf = os.environ.get("HF_HUB_OFFLINE")
                prev_tr = os.environ.get("TRANSFORMERS_OFFLINE")
                print(f"[annotator] Surya をロード中 (device={device}, dtype={dtype}, source={source})...")
                try:
                    if local_mode:
                        os.environ["HF_HUB_OFFLINE"] = "1"
                        os.environ["TRANSFORMERS_OFFLINE"] = "1"
                        t_det = time.perf_counter()
                        det = DetectionPredictor(checkpoint=det_dir, device=device, dtype=dtype)
                        dt_det = time.perf_counter() - t_det
                        t_rec = time.perf_counter()
                        rec = RecognitionPredictor(checkpoint=rec_dir, device=device, dtype=dtype)
                        dt_rec = time.perf_counter() - t_rec
                    else:
                        t_det = time.perf_counter()
                        det = DetectionPredictor(device=device, dtype=dtype)
                        dt_det = time.perf_counter() - t_det
                        t_rec = time.perf_counter()
                        rec = RecognitionPredictor(device=device, dtype=dtype)
                        dt_rec = time.perf_counter() - t_rec
                    _surya_det = det
                    _surya_rec = rec
                finally:
                    if local_mode:
                        if prev_hf is None:
                            os.environ.pop("HF_HUB_OFFLINE", None)
                        else:
                            os.environ["HF_HUB_OFFLINE"] = prev_hf
                        if prev_tr is None:
                            os.environ.pop("TRANSFORMERS_OFFLINE", None)
                        else:
                            os.environ["TRANSFORMERS_OFFLINE"] = prev_tr
                print(f"[annotator] Surya ロード完了 (source={source}, det={dt_det:.2f}s, rec={dt_rec:.2f}s)")
    return _surya_det, _surya_rec


_TESSERACT_DEFAULT = (
    shutil.which("tesseract")
    or (r"C:\Program Files\Tesseract-OCR\tesseract.exe" if os.name == "nt" else "tesseract")
)
_tesseract_usable: bool | None = None


def _is_tesseract_usable() -> bool:
    """pytesseract + tesseract バイナリが使用可能かをキャッシュ付きで判定する。"""
    global _tesseract_usable
    if _tesseract_usable is not None:
        return _tesseract_usable
    try:
        import pytesseract

        cmd = os.environ.get("TESSERACT_CMD", _TESSERACT_DEFAULT)
        if not (os.path.isfile(cmd) or shutil.which(cmd)):
            _tesseract_usable = False
            return False
        pytesseract.pytesseract.tesseract_cmd = cmd
        pytesseract.get_tesseract_version()
        _tesseract_usable = True
    except Exception:
        _tesseract_usable = False
    return _tesseract_usable


def _check_tesseract():
    """Tesseract バイナリが使用可能か確認する。"""
    import pytesseract
    cmd = os.environ.get("TESSERACT_CMD", _TESSERACT_DEFAULT)
    pytesseract.pytesseract.tesseract_cmd = cmd
    try:
        ver = pytesseract.get_tesseract_version()
        print(f"[annotator] Tesseract バージョン: {ver}")
    except Exception as e:
        raise RuntimeError(
            f"Tesseract バイナリが見つかりません: {e}\n"
            "インストール: https://github.com/UB-Mannheim/tesseract/wiki\n"
            "またはパスを環境変数 TESSERACT_CMD に設定してください"
        )


def _get_nlp():
    global _nlp
    if _nlp is None:
        with _nlp_lock:
            if _nlp is None:
                import spacy
                print("[annotator] spaCy モデルをロード中...")
                _nlp = spacy.load("en_core_web_sm", exclude=["ner"])
                print("[annotator] spaCy ロード完了")
    return _nlp


def _get_ejdict() -> dict[str, str]:
    global _ejdict
    if _ejdict is None:
        _ejdict = _load_ejdict()
    return _ejdict


def _get_phrasal_dict() -> dict[str, str]:
    global _phrasal_dict
    if _phrasal_dict is None:
        _phrasal_dict = _load_phrasal_dict()
    return _phrasal_dict


# ============================================================
# データロード
# ============================================================

def _parse_ejdict_line(line: str) -> tuple[str, str] | None:
    parts = line.strip().split("\t")
    if len(parts) < 2:
        return None
    word = parts[0].lower().strip()
    meanings = [m.strip() for m in parts[1].split("/") if m.strip()]
    ja = " / ".join(meanings[:2]) if meanings else parts[1].strip()
    return word, ja


def _load_ejdict() -> dict[str, str]:
    DATA_DIR.mkdir(exist_ok=True)
    if not EJDICT_PATH.exists():
        if EJDICT_LOCAL_SRC and EJDICT_LOCAL_SRC.exists():
            print("[annotator] ローカルの EJDict-master から読み込み中...")
            d: dict[str, str] = {}
            for txt_file in sorted(EJDICT_LOCAL_SRC.glob("*.txt")):
                with open(txt_file, encoding="utf-8") as f:
                    for line in f:
                        entry = _parse_ejdict_line(line)
                        if entry:
                            d[entry[0]] = entry[1]
            with open(EJDICT_PATH, "w", encoding="utf-8") as f:
                for w, ja in d.items():
                    f.write(f"{w}\t{ja}\n")
            print(f"[annotator] EJDict ロード完了: {len(d):,} 語 (ローカル)")
            return d

        print("[annotator] EJDict をダウンロード中 (初回のみ)...")
        downloaded = False
        for url in EJDICT_URLS:
            try:
                urllib.request.urlretrieve(url, EJDICT_PATH)
                downloaded = True
                break
            except Exception as e:
                print(f"[annotator] ダウンロード失敗 ({url}): {e}")
        if not downloaded:
            print("[annotator] ZIP 経由でダウンロードを試みます...")
            for zip_url in EJDICT_ZIP_URLS:
                try:
                    with urllib.request.urlopen(zip_url) as resp:
                        zip_data = resp.read()
                    with zipfile.ZipFile(io.BytesIO(zip_data)) as zf:
                        for name in zf.namelist():
                            if name.endswith(".tsv") and "EJDict" in name:
                                EJDICT_PATH.write_bytes(zf.read(name))
                                downloaded = True
                                break
                    if downloaded:
                        break
                except Exception as e:
                    print(f"[annotator] ZIP ダウンロード失敗 ({zip_url}): {e}")

        if not downloaded:
            print("[annotator] ⚠ EJDict の自動ダウンロードに失敗しました。日本語訳なしで動作します。")
            return {}
        print("[annotator] EJDict ダウンロード完了")

    d: dict[str, str] = {}
    with open(EJDICT_PATH, encoding="utf-8") as f:
        for line in f:
            entry = _parse_ejdict_line(line)
            if entry:
                d[entry[0]] = entry[1]
    print(f"[annotator] EJDict ロード完了: {len(d):,} 語")
    return d


def _load_phrasal_dict() -> dict[str, str]:
    if not PHRASAL_VERBS_PATH.exists():
        return {}
    d: dict[str, str] = {}
    with open(PHRASAL_VERBS_PATH, encoding="utf-8") as f:
        for line in f:
            parts = line.strip().split("\t")
            if len(parts) >= 2:
                d[parts[0].lower().strip()] = parts[1].strip()
    return d


def _get_level(lemma: str) -> str:
    """wordfreq の Zipf 頻度スコアから CEFR レベルを近似する。"""
    from wordfreq import zipf_frequency
    freq = zipf_frequency(lemma, "en")
    if freq >= 6.0: return "A1"
    if freq >= 5.0: return "A2"
    if freq >= 4.0: return "B1"
    if freq >= 3.0: return "B2"
    if freq >= 2.0: return "C1"
    if freq > 0:    return "C2"
    return "unknown"


# ============================================================
# OCR 前処理 (全エンジン共通)
# ============================================================

def _preprocess_for_ocr(img: Image.Image) -> Image.Image:
    """
    OCR 精度向上のための前処理。
    小さい画像をアップスケールし、コントラストを軽く強調する。
    """
    from PIL import Image, ImageEnhance, ImageFilter
    w, h = img.size
    # 縦が小さいほど大きくアップスケール
    if h < 48:
        scale = max(3.0, 96 / h)
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    elif h < 96:
        img = img.resize((int(w * 2), int(h * 2)), Image.LANCZOS)
    elif h < 160:
        img = img.resize((int(w * 1.5), int(h * 1.5)), Image.LANCZOS)
    # コントラスト強調 (控えめ)
    img = ImageEnhance.Contrast(img).enhance(1.3)
    # 軽くシャープ化
    img = img.filter(ImageFilter.SHARPEN)
    return img


# ============================================================
# エンジン別 OCR 関数
# ============================================================

def _ocr_easyocr(img: Image.Image) -> str:
    import numpy as np
    reader = _get_ocr_reader()
    results = reader.readtext(np.array(img))
    texts = [r[1] for r in results if r[2] > 0.3]
    return " ".join(texts)


def _ocr_paddle(img: Image.Image) -> str:
    import numpy as np
    reader = _get_paddle_reader()
    results = reader.ocr(np.array(img), cls=True)
    if not results or not results[0]:
        return ""
    texts = [line[1][0] for line in results[0] if line[1][1] > 0.3]
    return " ".join(texts)


def _ocr_tesseract(img: Image.Image) -> str:
    import pytesseract
    cmd = os.environ.get("TESSERACT_CMD", _TESSERACT_DEFAULT)
    pytesseract.pytesseract.tesseract_cmd = cmd
    # PSM 6: 均一なテキストブロック (吹き出し向き)
    text = pytesseract.image_to_string(img, config="--psm 6 -l eng")
    return text.strip()


def _ocr_trocr(img: Image.Image) -> str:
    """
    EasyOCR で行領域を検出し、各行を TrOCR で認識するハイブリッド方式。
    検出ゼロの場合は画像全体を TrOCR に渡す。
    """
    import torch
    import numpy as np

    processor, model = _get_trocr_models()
    device = next(model.parameters()).device

    reader = _get_ocr_reader()
    detections = reader.readtext(np.array(img), detail=1, paragraph=False)

    def _recognize(crop: Image.Image) -> str:
        pixel_values = processor(crop.convert("RGB"), return_tensors="pt").pixel_values.to(device)
        with torch.no_grad():
            ids = model.generate(pixel_values, max_new_tokens=64)
        return processor.batch_decode(ids, skip_special_tokens=True)[0].strip()

    if not detections:
        return _recognize(img)

    w, h = img.size
    pad = 4
    texts = []
    for bbox, _, conf in detections:
        if conf < 0.2:
            continue
        xs = [p[0] for p in bbox]
        ys = [p[1] for p in bbox]
        x1 = max(0, int(min(xs)) - pad)
        y1 = max(0, int(min(ys)) - pad)
        x2 = min(w, int(max(xs)) + pad)
        y2 = min(h, int(max(ys)) + pad)
        line_img = img.crop((x1, y1, x2, y2))
        text = _recognize(line_img)
        if text:
            texts.append(text)

    return " ".join(texts)


_STROKE_ONLY_RE = re.compile(r"^[/\\|_~`^.,;:\-=+]+$")


def _normalize_dark_outlined(rgb: Image.Image, gray_img: Image.Image) -> tuple[Image.Image, bool]:
    """
    暗背景上に白い袋文字（黒文字＋白フチ）で描かれたコマなし文字を、
    四辺外周の暗色フラッドフィル＋2px膨張で白背景・黒文字へ正規化する。
    通常の黒地白抜き文字（内部に黒画線が無い）は誤変換しない。
    """
    import numpy as np
    from PIL import Image, ImageFilter

    gray = np.array(gray_img)
    rh, rw = gray.shape
    is_dark = gray < 145
    visited = np.zeros((rh, rw), dtype=bool)
    q: deque[tuple[int, int]] = deque()
    for x in range(rw):
        if is_dark[0, x]:
            visited[0, x] = True
            q.append((0, x))
        if is_dark[rh - 1, x] and not visited[rh - 1, x]:
            visited[rh - 1, x] = True
            q.append((rh - 1, x))
    for y in range(rh):
        if is_dark[y, 0] and not visited[y, 0]:
            visited[y, 0] = True
            q.append((y, 0))
        if is_dark[y, rw - 1] and not visited[y, rw - 1]:
            visited[y, rw - 1] = True
            q.append((y, rw - 1))

    while q:
        y, x = q.popleft()
        for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
            if 0 <= ny < rh and 0 <= nx < rw and not visited[ny, nx] and is_dark[ny, nx]:
                visited[ny, nx] = True
                q.append((ny, nx))

    ext_ratio = float(visited.mean())
    rem_ratio = float(((gray < 115) & (~visited)).mean())
    if ext_ratio < 0.20 or rem_ratio < 0.04:
        return rgb, False

    mask_img = Image.fromarray((visited.astype(np.uint8) * 255)).filter(ImageFilter.MaxFilter(5))
    ext_mask = np.array(mask_img) > 0
    out = np.full((rh, rw), 255, dtype=np.uint8)
    interior = ~ext_mask
    out[interior] = np.where(
        gray[interior] < 115,
        np.clip(gray[interior] * 0.7, 0, 255).astype(np.uint8),
        255,
    )
    return Image.fromarray(out).convert("RGB"), True


def _erase_light_border_lines(rgb: Image.Image) -> Image.Image:
    """
    白背景吹き出しの外周マージン（左右 14% / 上下 10%）に接する長い枠線や
    雲吹き出しの波線（外端 10%Strip 内の狭幅アーチ）だけを白消しし、文字領域を守る。
    """
    import numpy as np
    from PIL import Image

    gray = np.array(rgb.convert("L"))
    H, W = gray.shape
    if H < 32 or W < 32:
        return rgb

    dark = gray < 155
    visited = np.zeros((H, W), dtype=bool)
    out = np.array(rgb).copy()
    erased_any = False

    seeds: list[tuple[int, int]] = []
    for y in range(H):
        for x in (0, 1, W - 2, W - 1):
            if dark[y, x]:
                seeds.append((y, x))
    for x in range(W):
        for y in (0, 1, H - 2, H - 1):
            if dark[y, x]:
                seeds.append((y, x))

    lr_margin = max(6, int(W * 0.14))
    tb_margin = max(5, int(H * 0.10))
    arc_margin = max(5, int(W * 0.10))
    arc_max_w = max(8, int(W * 0.08))

    for sy, sx in seeds:
        if visited[sy, sx]:
            continue
        q: deque[tuple[int, int]] = deque([(sy, sx)])
        visited[sy, sx] = True
        comp: list[tuple[int, int]] = []
        min_x = max_x = sx
        min_y = max_y = sy
        while q:
            cy, cx = q.popleft()
            comp.append((cy, cx))
            if cx < min_x: min_x = cx
            if cx > max_x: max_x = cx
            if cy < min_y: min_y = cy
            if cy > max_y: max_y = cy
            for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                if 0 <= ny < H and 0 <= nx < W and not visited[ny, nx] and dark[ny, nx]:
                    visited[ny, nx] = True
                    q.append((ny, nx))

        ch = max_y - min_y + 1
        cw = max_x - min_x + 1
        is_wall = (
            (max_x < lr_margin and ch >= H * 0.30)
            or (min_x >= W - lr_margin and ch >= H * 0.30)
            or (max_y < tb_margin and cw >= W * 0.30)
            or (min_y >= H - tb_margin and cw >= W * 0.30)
        )
        is_edge_arc = (max_x < arc_margin or min_x >= W - arc_margin) and cw <= arc_max_w and ch >= 6
        if is_wall or is_edge_arc:
            for cy, cx in comp:
                out[max(0, cy - 2):min(H, cy + 3), max(0, cx - 2):min(W, cx + 3)] = 255
            erased_any = True

    return Image.fromarray(out) if erased_any else rgb


def _prepare_surya_image(img: Image.Image, *, max_upscale_dim: int = 1600) -> tuple[Image.Image, int]:
    """
    OCR 用に小画像を拡大し、必要なら暗背景袋文字を白背景化し、周囲余白を付与する。
    """
    from PIL import Image, ImageOps

    rgb = img.convert("RGB")
    w, h = rgb.size
    if w <= 0 or h <= 0:
        return rgb, 0

    min_dim = min(w, h)
    max_dim = max(w, h)
    if min_dim < 100:
        scale = 3
    elif min_dim < 220:
        scale = 2
    else:
        scale = 1
    while scale > 1 and max_dim * scale > max_upscale_dim:
        scale -= 1
    if scale > 1:
        rgb = rgb.resize((w * scale, h * scale), Image.LANCZOS)

    rw, rh = rgb.size
    b = max(1, min(2, rw // 4, rh // 4))
    gray_img = rgb.convert("L")
    samples: list[int] = []
    samples.extend(gray_img.crop((0, 0, rw, b)).getdata())
    samples.extend(gray_img.crop((0, rh - b, rw, rh)).getdata())
    samples.extend(gray_img.crop((0, 0, b, rh)).getdata())
    samples.extend(gray_img.crop((rw - b, 0, rw, rh)).getdata())
    med_lum = statistics.median(samples) if samples else 255

    if med_lum < 128:
        rgb, cleaned = _normalize_dark_outlined(rgb, gray_img)
        if cleaned:
            med_lum = 255

    if med_lum >= 128:
        rgb = _erase_light_border_lines(rgb)

    fill = (255, 255, 255) if med_lum >= 128 else (0, 0, 0)
    pad = 16
    padded = ImageOps.expand(rgb, border=pad, fill=fill)
    return padded, pad


def _is_surya_hallucination_text(text: str, bw: float, bh: float) -> bool:
    """
    Surya デコーダが縦長枠線ノイズ等で自己回帰ループや物理的に不可能な長文を幻覚生成したかを判定する。
    """
    compact = re.sub(r"\s+", "", text or "")
    if not compact:
        return True
    if bh > 0 and bw > 0:
        if len(compact) >= 5 and (bw / bh) < 0.85:
            return True
        if len(compact) >= 14 and len(compact) > max(14.0, (bw / max(8.0, bh)) * 5.0):
            return True

    words = [w.lower() for w in re.findall(r"[A-Za-z']+", text or "")]
    if len(words) >= 8:
        bigram_counts: dict[tuple[str, str], int] = {}
        for i in range(len(words) - 1):
            bg = (words[i], words[i + 1])
            bigram_counts[bg] = bigram_counts.get(bg, 0) + 1
            if bigram_counts[bg] >= 3:
                return True
    if len(words) >= 12 and (len(set(words)) / len(words)) < 0.40:
        return True
    return False


def _filter_surya_lines(text_lines, img_w: int, img_h: int, pad: int) -> list[str]:
    """
    Surya の行認識結果から、吹き出し枠線・隅のゴミに由来する低信頼・短小・非ラテン・幻覚ループを除外する。
    1単語・1文字だけの正常な吹き出し ("?", "NO!", "I...") は無傷で残す。
    """
    candidates: list[dict] = []
    for ln in text_lines:
        text = (getattr(ln, "text", "") or "").strip()
        if not text:
            continue
        compact = re.sub(r"\s+", "", text)
        if not compact:
            continue
        if _STROKE_ONLY_RE.match(compact) and "..." not in compact and "…" not in compact:
            continue
        if not any((c.isascii() and c.isalnum()) or c in ("?", "!", "…") for c in compact):
            continue
        bbox = list(getattr(ln, "bbox", None) or [0.0, 0.0, 0.0, 0.0])
        bx1, by1, bx2, by2 = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
        bw, bh = max(0.0, bx2 - bx1), max(0.0, by2 - by1)
        if _is_surya_hallucination_text(text, bw, bh):
            continue
        conf = float(getattr(ln, "confidence", 1.0) or 0.0)
        candidates.append({
            "text": text,
            "compact": compact,
            "conf": conf,
            "bbox": (bx1, by1, bx2, by2),
            "bw": bw,
            "bh": bh,
        })

    if not candidates:
        return []

    anchors = [
        c for c in candidates
        if len(c["compact"]) >= 2 and c["conf"] >= 0.72 and any(ch.isascii() and ch.isalpha() for ch in c["compact"])
    ]
    if not anchors:
        kept_short = [c["text"] for c in candidates if c["conf"] >= 0.35]
        return kept_short if kept_short else [c["text"] for c in candidates]

    med_h = max(8.0, float(statistics.median(a["bh"] for a in anchors)))
    alpha_chars = [ch for a in anchors for ch in a["compact"] if ch.isascii() and ch.isalpha()]
    is_all_caps = len(alpha_chars) >= 6 and (sum(ch.isupper() for ch in alpha_chars) / len(alpha_chars)) >= 0.85
    edge_tol = max(4.0, med_h * 0.30)

    kept: list[str] = []
    for c in candidates:
        compact = c["compact"]
        conf = c["conf"]
        bx1, by1, bx2, by2 = c["bbox"]
        bw, bh = c["bw"], c["bh"]
        touches_edge = (
            bx1 <= pad + edge_tol
            or bx2 >= img_w - pad - edge_tol
            or by1 <= pad + edge_tol
            or by2 >= img_h - pad - edge_tol
        )
        overlaps_anchor_y = any(
            (min(by2, a["bbox"][3]) - max(by1, a["bbox"][1])) >= 0.4 * min(bh, a["bh"])
            for a in anchors
            if a is not c and min(bh, a["bh"]) > 0
        )

        if touches_edge and bh > 0 and (bw / bh) < 0.90 and len(compact) >= 2 and conf < 0.85:
            continue

        if is_all_caps:
            ln_alphas = [ch for ch in compact if ch.isascii() and ch.isalpha()]
            if len(ln_alphas) >= 2:
                lower_ratio = sum(ch.islower() for ch in ln_alphas) / len(ln_alphas)
                if lower_ratio >= 0.70 and (conf < 0.72 or (touches_edge and conf < 0.85)):
                    continue

        if len(compact) == 1 and compact not in ("?", "!"):
            if conf < 0.78:
                continue
            if is_all_caps and compact.islower() and conf < 0.94:
                continue
            if compact.upper() not in ("I", "A"):
                if touches_edge or conf < 0.90 or bh < med_h * 0.65 or bh > med_h * 1.45 or bw < med_h * 0.75:
                    continue
            elif touches_edge and overlaps_anchor_y:
                if conf < 0.88 or bh < med_h * 0.65 or bh > med_h * 1.45:
                    continue
        elif len(compact) == 2 and touches_edge and conf < 0.72:
            continue
        elif touches_edge and conf < 0.50 and (bh < med_h * 0.55 or bh > med_h * 1.70 or bw < med_h * 0.80):
            continue

        out_text = c["text"]
        if bx2 >= img_w - pad - edge_tol and re.search(r"\s+\|\s*$", out_text):
            out_text = re.sub(r"\s+\|\s*$", "", out_text).strip()
        if out_text:
            kept.append(out_text)

    return kept


def _int_surya_polygon(poly) -> list[list[int]]:
    """Surya の polygon 座標を slice_and_pad_poly 用の整数リストへ変換する。"""
    return [[int(round(p[0])), int(round(p[1]))] for p in poly]


def _is_dark_border_gray(gray) -> bool:
    """外周 1px の輝度中央値から背景が暗色かどうかを判定する。"""
    import numpy as np

    border_med = float(np.median(np.concatenate([gray[0, :], gray[-1, :], gray[:, 0], gray[:, -1]])))
    return border_med < 128


def _dedup_contained_surya_polygons(polys: list[list[list[int]]]) -> list[list[list[int]]]:
    """他ポリゴンに面積比 70% 以上内包される重複小ポリゴンを除外する。"""
    if len(polys) <= 1:
        return polys

    def _bbox(poly: list[list[int]]) -> tuple[int, int, int, int]:
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        return min(xs), min(ys), max(xs), max(ys)

    boxes = [_bbox(p) for p in polys]
    areas = [max(1, (b[2] - b[0]) * (b[3] - b[1])) for b in boxes]
    keep = [True] * len(polys)
    for i in range(len(polys)):
        if not keep[i]:
            continue
        for j in range(len(polys)):
            if i == j or not keep[j] or areas[i] > areas[j]:
                continue
            if areas[i] == areas[j] and i < j:
                continue
            ix1 = max(boxes[i][0], boxes[j][0])
            iy1 = max(boxes[i][1], boxes[j][1])
            ix2 = min(boxes[i][2], boxes[j][2])
            iy2 = min(boxes[i][3], boxes[j][3])
            inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
            if inter / areas[i] >= 0.70:
                keep[i] = False
                break
    return [p for p, k in zip(polys, keep) if k]


def _split_merged_surya_polygons(prep_img: Image.Image, det_boxes) -> list[list[list[int]]]:
    """
    Surya の行検出が近接した複数行を 1 つの縦長ボックスに結合した場合のみ、
    水平インク投影の明確な空白谷で行単位のポリゴンへ分割し、各分割行の左右余白を詰める。
    単一行ボックスは元の polygon をそのまま無変更で保持する。
    """
    if not det_boxes:
        return []

    import numpy as np

    gray = np.array(prep_img.convert("L"))
    H, W = gray.shape
    is_dark_bg = _is_dark_border_gray(gray)

    heights = [float(b.bbox[3] - b.bbox[1]) for b in det_boxes if (b.bbox[3] - b.bbox[1]) > 8]
    if not heights:
        return [_int_surya_polygon(b.polygon) for b in det_boxes]
    sorted_h = sorted(heights)
    ref_h = float(sorted_h[len(sorted_h) // 4])
    ref_h = max(12.0, ref_h)

    out_polys: list[list[list[int]]] = []
    for b in det_boxes:
        x1, y1, x2, y2 = [float(v) for v in b.bbox]
        bh = y2 - y1
        bw = x2 - x1
        is_tall_rel = bh >= ref_h * 1.50
        is_tall_abs = (bh >= 48.0 and bw >= 24.0)
        if not (is_tall_rel or is_tall_abs) or bw < 10:
            out_polys.append(_int_surya_polygon(b.polygon))
            continue

        ix1, iy1 = max(0, int(round(x1))), max(0, int(round(y1)))
        ix2, iy2 = min(W, int(round(x2))), min(H, int(round(y2)))
        roi = gray[iy1:iy2, ix1:ix2]
        if roi.size == 0 or roi.shape[0] < 24 or ix2 <= ix1:
            out_polys.append(_int_surya_polygon(b.polygon))
            continue

        fg = (roi > 150) if is_dark_bg else (roi < 150)
        trim = min(10, max(0, (fg.shape[1] - 16) // 8))
        inner = fg[:, trim:-trim] if trim > 0 else fg
        row_ink = inner.mean(axis=1)
        peak = float(row_ink.max()) if row_ink.size else 0.0
        if peak <= 0.03:
            out_polys.append(_int_surya_polygon(b.polygon))
            continue

        min_band_h = max(10.0, min(ref_h * 0.42, 18.0))

        def _extract_bands(thr: float) -> list[tuple[int, int]]:
            is_text = row_ink > thr
            bands: list[tuple[int, int]] = []
            in_band = False
            start = 0
            for r, flag in enumerate(is_text):
                if flag and not in_band:
                    start = r
                    in_band = True
                elif not flag and in_band:
                    bands.append((start, r))
                    in_band = False
            if in_band:
                bands.append((start, len(is_text)))
            merged: list[tuple[int, int]] = []
            for s, e in bands:
                if merged and (s - merged[-1][1]) <= 2:
                    merged[-1] = (merged[-1][0], e)
                else:
                    merged.append((s, e))
            return [(s, e) for s, e in merged if (e - s) >= min_band_h]

        thr_primary = min(0.025 if not is_tall_rel else 0.04, peak * (0.10 if not is_tall_rel else 0.16))
        real_bands = _extract_bands(thr_primary)
        if len(real_bands) < 2 and ((is_tall_rel and bh >= ref_h * 1.65) or bh >= 90.0):
            real_bands = _extract_bands(min(0.085, peak * 0.26))

        if len(real_bands) >= 2 and not is_tall_rel:
            bhs = [e - s for s, e in real_bands]
            if max(bhs) / max(1, min(bhs)) > 2.3:
                real_bands = []

        if len(real_bands) >= 2:
            for idx, (s, e) in enumerate(real_bands):
                prev_e = real_bands[idx - 1][1] if idx > 0 else 0
                next_s = real_bands[idx + 1][0] if idx + 1 < len(real_bands) else (iy2 - iy1)
                top_pad = min(4, max(1, (s - prev_e) // 2)) if idx > 0 else 4
                bot_pad = min(4, max(1, (next_s - e) // 2)) if idx + 1 < len(real_bands) else 4
                ny1 = max(0, iy1 + s - top_pad)
                ny2 = min(H, iy1 + e + bot_pad)
                xs = np.where(fg[s:e, :].any(axis=0))[0]
                if xs.size >= 2:
                    nx1 = max(ix1, ix1 + int(xs[0]) - 6)
                    nx2 = min(ix2, ix1 + int(xs[-1]) + 7)
                else:
                    nx1, nx2 = ix1, ix2
                out_polys.append([[nx1, ny1], [nx2, ny1], [nx2, ny2], [nx1, ny2]])
        else:
            out_polys.append(_int_surya_polygon(b.polygon))

    return _dedup_contained_surya_polygons(out_polys)


def _rescue_low_conf_surya_lines(prep_img: Image.Image, text_lines) -> list:
    """
    Surya が低信頼・空文字・ALL-CAPS 内の小文字誤認を出した行だけを、
    Tesseract 単一行 OCR (--psm 7 / --psm 8) + 辞書/頻度スコアで局所救済する。
    """
    if not text_lines or not _is_tesseract_usable():
        return text_lines

    import numpy as np
    import pytesseract
    from PIL import ImageOps
    from dictionary import get_dict, _en_freq

    db = get_dict()
    anchors = [ln for ln in text_lines if float(getattr(ln, "confidence", 0.0) or 0.0) >= 0.85]
    alpha = [ch for ln in anchors for ch in (getattr(ln, "text", "") or "") if ch.isascii() and ch.isalpha()]
    is_all_caps = len(alpha) >= 6 and (sum(ch.isupper() for ch in alpha) / len(alpha)) >= 0.88

    gray = np.array(prep_img.convert("L"))
    fill = (0, 0, 0) if _is_dark_border_gray(gray) else (255, 255, 255)
    W, H = prep_img.size

    def _word_quality(txt_val: str) -> tuple[int, float]:
        toks = re.findall(r"[A-Za-z']+", txt_val)
        if not toks:
            return (0, 0.0)
        known = sum(1 for t in toks if _is_known_dict_word(t.lower(), db) or _en_freq(t.lower()) >= 3.0)
        avg_f = sum(_en_freq(t.lower()) for t in toks) / len(toks)
        return (known, avg_f)

    for ln in text_lines:
        txt = (getattr(ln, "text", "") or "").strip()
        compact = re.sub(r"\s+", "", txt)
        if compact and len(compact) == 1:
            continue

        bbox = list(getattr(ln, "bbox", None) or [0.0, 0.0, 0.0, 0.0])
        bw_ln = max(0.0, float(bbox[2]) - float(bbox[0]))
        bh_ln = max(0.0, float(bbox[3]) - float(bbox[1]))
        if txt and _is_surya_hallucination_text(txt, bw_ln, bh_ln):
            continue

        conf = float(getattr(ln, "confidence", 1.0) or 0.0)
        has_lower = any("a" <= c <= "z" for c in txt)
        toks = re.findall(r"[A-Za-z']+", txt)
        unknown_tok = any(
            len(t) >= 3 and not _is_known_dict_word(t.lower(), db) and _en_freq(t.lower()) < 2.5
            for t in toks
        )
        suspicious = (not txt) or (is_all_caps and has_lower) or (conf < 0.86 and unknown_tok)
        if not suspicious:
            continue

        cx1 = max(0, int(round(bbox[0])) - 6)
        cy1 = max(0, int(round(bbox[1])) - 6)
        cx2 = min(W, int(round(bbox[2])) + 6)
        cy2 = min(H, int(round(bbox[3])) + 6)
        if cx2 - cx1 < 12 or cy2 - cy1 < 10:
            continue

        crop = ImageOps.expand(prep_img.crop((cx1, cy1, cx2, cy2)), border=12, fill=fill)
        orig_alphas = [ch for ch in txt if ch.isascii() and ch.isalpha()]

        cands: list[str] = []
        for psm in ("7", "8"):
            t = pytesseract.image_to_string(crop, config=f"--psm {psm} -l eng").strip()
            t = re.sub(r"\s+", " ", t)
            t_compact = re.sub(r"\s+", "", t)
            t_alphas = [ch for ch in t if ch.isascii() and ch.isalpha()]
            if len(t_compact) < 2 or not t_alphas:
                continue
            if orig_alphas:
                ratio = len(t_alphas) / len(orig_alphas)
                if ratio < 0.4 or ratio > 2.2:
                    continue
            cands.append(t)

        if not cands:
            continue

        orig_known, orig_f = _word_quality(txt)
        orig_score = orig_known * 10.0 + orig_f + (2.0 if (is_all_caps and not has_lower and txt) else 0.0)

        best_cand: str | None = None
        best_ck = 0
        best_score = -1.0
        for c in cands:
            ck, cf = _word_quality(c)
            c_alphas = [ch for ch in c if ch.isascii() and ch.isalpha()]
            c_ur = sum(ch.isupper() for ch in c_alphas) / max(1, len(c_alphas))
            score = ck * 10.0 + cf + (2.0 if (is_all_caps and c_ur >= 0.85) else 0.0)
            if score > best_score:
                best_score = score
                best_cand = c
                best_ck = ck

        if best_cand and ((not txt and best_ck >= 1) or (best_score >= orig_score + 1.5)):
            ln.text = best_cand.upper() if is_all_caps else best_cand
            ln.confidence = max(conf, 0.85)

    return text_lines


def _split_glued_english_tokens(text: str) -> str:
    """辞書・単語頻度 DP により、スペース抜けの英単語連結だけを自然分割する。"""
    if not text or not any("A" <= c <= "z" for c in text):
        return text

    from dictionary import get_dict, _en_freq

    db = get_dict()

    def _split_token(orig: str) -> str:
        low = orig.lower()
        n = len(low)
        if n < 6 or n > 36:
            return orig
        if _en_freq(low) >= 1.8 or _is_known_dict_word(low, db):
            return orig

        dp: list[tuple[float, list[tuple[int, int]]] | None] = [None] * (n + 1)
        dp[0] = (0.0, [])
        for i in range(n):
            cur = dp[i]
            if cur is None:
                continue
            base_score, base_parts = cur
            for j in range(i + 1, min(n, i + 20) + 1):
                sub = low[i:j]
                slen = j - i
                if slen == 1:
                    if sub not in ("a", "i"):
                        continue
                    freq = _en_freq(sub) - 1.5
                elif slen == 2:
                    freq = _en_freq(sub)
                    if freq < 4.2:
                        continue
                else:
                    freq = _en_freq(sub)
                    if freq < 3.1:
                        if not _is_known_dict_word(sub, db):
                            continue
                        freq = max(freq, 2.8)
                score = base_score + freq + min(slen, 10) * 0.6 - 7.5
                nxt = dp[j]
                if nxt is None or score > nxt[0]:
                    dp[j] = (score, base_parts + [(i, j)])

        best = dp[n]
        if best is None or len(best[1]) < 2:
            return orig
        parts = [orig[s:e] for s, e in best[1]]
        if orig.isupper():
            return " ".join(p.upper() for p in parts)
        return " ".join(parts)

    def _sub(m: re.Match) -> str:
        start = m.start()
        if start > 0 and text[start - 1] in ("'", "’"):
            return m.group(0)
        return _split_token(m.group(0))

    return re.sub(r"[A-Za-z]+", _sub, text)


def _ocr_rapidocr(img: Image.Image) -> str:
    """RapidOCR (ONNX Runtime CPU) で高速に行検出・認識し、行順で結合して返す。"""
    import numpy as np
    from PIL import ImageOps

    reader = _get_rapid_reader()
    prep_img, _ = _prepare_surya_image(img, max_upscale_dim=960)
    gray = np.array(prep_img.convert("L"))
    if _is_dark_border_gray(gray):
        prep_img = ImageOps.invert(prep_img)
    bgr = np.asarray(prep_img)[:, :, ::-1]
    with _rapidocr_lock:
        result, _ = reader(bgr)
    if not result:
        return ""

    items: list[dict] = []
    for entry in result:
        if not entry or len(entry) < 3:
            continue
        box, raw_txt, raw_score = entry[0], entry[1], entry[2]
        txt = str(raw_txt or "").strip()
        if not txt:
            continue
        try:
            score = float(raw_score or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        if score < 0.42:
            continue
        compact = re.sub(r"\s+", "", txt)
        if not compact:
            continue
        if _STROKE_ONLY_RE.match(compact) and "..." not in compact and "…" not in compact:
            continue
        if not any((c.isascii() and c.isalnum()) or c in ("?", "!", "…") for c in compact):
            continue
        try:
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
        except Exception:
            continue
        bx1, bx2 = min(xs), max(xs)
        by1, by2 = min(ys), max(ys)
        bw, bh = max(0.0, bx2 - bx1), max(0.0, by2 - by1)
        if _is_surya_hallucination_text(txt, bw, bh):
            continue
        items.append({
            "text": txt,
            "x1": bx1,
            "cy": (by1 + by2) * 0.5,
            "bh": max(8.0, bh),
        })

    if not items:
        return ""

    items.sort(key=lambda it: (it["cy"], it["x1"]))
    rows: list[list[dict]] = []
    for it in items:
        placed = False
        for row in rows:
            avg_cy = sum(r["cy"] for r in row) / len(row)
            avg_bh = sum(r["bh"] for r in row) / len(row)
            if abs(it["cy"] - avg_cy) <= max(it["bh"], avg_bh) * 0.55:
                row.append(it)
                placed = True
                break
        if not placed:
            rows.append([it])

    rows.sort(key=lambda row: sum(r["cy"] for r in row) / len(row))
    lines: list[str] = []
    for row in rows:
        row.sort(key=lambda r: r["x1"])
        lines.append(" ".join(r["text"] for r in row))
    return _split_glued_english_tokens(" ".join(lines))


def _ocr_surya(img: Image.Image) -> str:
    """Surya OCR: 検出+行分割補正+認識+低信頼行の局所救済をスレッド安全に実行する。"""
    import contextlib

    prep_img, pad = _prepare_surya_image(img)
    with _surya_lock:
        det_predictor, rec_predictor = _get_surya_predictors()
        orig_det_size = None
        proc = getattr(det_predictor, "processor", None)
        if not has_cuda_gpu() and proc is not None and isinstance(getattr(proc, "size", None), dict):
            orig_det_size = dict(proc.size)
            max_dim = max(prep_img.size)
            target_dim = 512 if max_dim <= 560 else (768 if max_dim <= 900 else 1024)
            proc.size = {"width": target_dim, "height": target_dim}
        try:
            # surya は tqdm の進捗バーを stderr に出す(ダウンロードと紛らわしい)。
            # 推論中だけ stderr を抑制する。例外は捕捉側に伝播するので実エラーは消えない。
            with open(os.devnull, "w") as devnull, contextlib.redirect_stderr(devnull):
                det_results = det_predictor([prep_img])
                if not det_results or not getattr(det_results[0], "bboxes", None):
                    return ""
                polys = _split_merged_surya_polygons(prep_img, det_results[0].bboxes)
                filtered_polys = []
                for poly in polys:
                    xs = [p[0] for p in poly]
                    ys = [p[1] for p in poly]
                    pw = max(xs) - min(xs)
                    ph = max(ys) - min(ys)
                    if pw < 14 and ph >= 28 and (pw / max(1.0, ph)) < 0.35:
                        continue
                    filtered_polys.append(poly)
                polys = filtered_polys
                if not polys:
                    return ""
                results = rec_predictor(
                    [prep_img],
                    [["en"]],
                    polygons=[polys],
                )
        finally:
            if orig_det_size is not None and proc is not None:
                proc.size = orig_det_size
    if not results:
        return ""
    rescued = _rescue_low_conf_surya_lines(prep_img, results[0].text_lines)
    lines = _filter_surya_lines(rescued, prep_img.width, prep_img.height, pad)
    return " ".join(lines)


# ============================================================
# Phase 2 コア処理
# ============================================================

_OCR_MULTI_SUBS = (
    ("li", "u", 2.2), ("l1", "u", 2.2), ("1i", "u", 2.2), ("ii", "u", 3.0), ("lj", "u", 2.5),
    ("rn", "m", 2.8), ("iii", "m", 3.5), ("cl", "d", 3.2), ("ci", "d", 3.5), ("vv", "w", 2.8),
    ("ii", "n", 3.5), ("ii", "h", 3.5), ("ri", "n", 3.8),
    ("nn", "m", 4.2), ("lc", "k", 3.8), ("ic", "k", 4.2), ("ir", "n", 4.2),
)
_LI_TO_U_PATS = {"li", "l1", "1i"}
_OCR_DIGIT_MAP_I = str.maketrans({"0": "o", "1": "i", "5": "s", "8": "b"})
_OCR_DIGIT_MAP_L = str.maketrans({"0": "o", "1": "l", "5": "s", "8": "b"})
_OCR_CONTRACTION_RE = re.compile(
    r"\b(COULD|WOULD|SHOULD|DID|DO|DOES|HAS|HAVE|HAD|WAS|WERE|IS|ARE|WO|CA|MUST|AI)N[I1l;|.,`´:]T\b",
    re.IGNORECASE,
)
_OCR_APOSTROPHE_CONTR_RES = (
    re.compile(r"(?<![A-Za-z0-9./:@])(I)[.,`´](M|LL|VE|D)\b(?!\.)", re.IGNORECASE),
    re.compile(
        r"(?<![A-Za-z0-9./:@])(HE|SHE|IT|THAT|THERE|HERE|WHAT|WHO|WHERE|WHEN|WHY|HOW|LET|"
        r"EVERYONE|SOMEONE|ANYONE|NOBODY|SOMEBODY|EVERYBODY|NOTHING|SOMETHING)[.,`´](S)\b(?!\.)",
        re.IGNORECASE,
    ),
    re.compile(r"(?<![A-Za-z0-9./:@])(YOU|WE|THEY)[.,`´](RE|VE|LL|D)\b(?!\.)", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9./:@])(HE|SHE|IT|THAT|THERE|WHO|WHAT|WHERE)[.,`´](LL|D)\b(?!\.)", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9./:@])(COULD|WOULD|SHOULD|MIGHT|MUST)[.,`´](VE)\b(?!\.)", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9./:@])(Y)[.,`´](ALL)\b(?!\.)", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9./:@,])([A-Za-z]{2,})[,`´](S)\b(?![,A-Za-z0-9])", re.IGNORECASE),
)
_OCR_ID_CARD_PREV_RE = re.compile(
    r"\b(?:MY|YOUR|HIS|HER|THEIR|OUR|AN?|THE|FAKE|PHOTO|STUDENT)\s+$",
    re.IGNORECASE,
)
_OCR_PRONOUN_CONTR_PIPE_RE = re.compile(r"(?<![A-Za-z0-9])\|(['’](?:m|ll|ve|d))\b", re.IGNORECASE)
_OCR_PRONOUN_IM_NO_APO_RE = re.compile(r"(?<![A-Za-z0-9])\|M\b")
_OCR_PRONOUN_CONTR_L_RE = re.compile(r"(?<![A-Za-z0-9])l(['’](?:M|LL|VE|D))\b")
_OCR_STANDALONE_PIPE_RE = re.compile(r"(?<![A-Za-z0-9])\|(?![A-Za-z0-9])")
_OCR_SPLIT_H_RE = re.compile(r"\b[A-Za-z0-9|]*(?:I-I|\|-\|)[A-Za-z0-9|-]*\b")
_OCR_SO_ADJS = (
    "MUCH|MANY|FAR|LONG|THAT|WHAT|SORRY|GLAD|HAPPY|SAD|TIRED|SCARED|CUTE|COOL|WEIRD|STRANGE|"
    "FUNNY|STUPID|CRAZY|GOOD|BAD|HARD|EASY|CLOSE|FAST|SLOW|LATE|EARLY|WRONG|RIGHT|TRUE|SURE|"
    "NICE|KIND|MEAN|RUDE|AWESOME|AMAZING|GREAT|TERRIBLE|AWFUL|HORRIBLE|BORING|EXCITED|NERVOUS|"
    "PROUD|LUCKY|UNLUCKY|BUSY|HUNGRY|THIRSTY|COLD|HOT|WARM|DARK|BRIGHT|LOUD|QUIET|HIGH|LOW|"
    "DEEP|BIG|SMALL|LITTLE|FEW|OFTEN|SOON|WELL|BADLY|EASILY|QUICKLY|SLOWLY|REALLY"
)
_OCR_50_TO_SO_RES = (
    re.compile(r"\b50(?=\s+OUT\s+OF\s+[A-Za-z])", re.IGNORECASE),
    re.compile(rf"\b50(?=\s+(?:{_OCR_SO_ADJS})\b)", re.IGNORECASE),
    re.compile(
        r"(?:^|(?<=[.!?,;—–-]\s))50(?=\s+(?:I|I'M|I'LL|I'VE|I'D|YOU|YOU'RE|WE|WE'RE|HE|HE'S|SHE|SHE'S|IT|IT'S|THEY|THEY'RE|THAT|THAT'S|THIS|THERE|THERE'S|WHAT|WHY|HOW|WHO|WHEN|WHERE|DON'T|DO|DID|DOES|LET'S|NOW|THEN|JUST|IF|EVEN)\b)",
        re.IGNORECASE,
    ),
    re.compile(r"\b(THINK|HOPE|GUESS|SUPPOSE|BELIEVE|IS\s+THAT)\s+50(?=\s*(?:[.!?,;]|$))", re.IGNORECASE),
)
_OCR_COPULA_GO_TO_SO_RE = re.compile(
    rf"\b((?:I'M|YOU'RE|WE'RE|THEY'RE|HE'S|SHE'S|IT'S|THAT'S|THERE'S|IS|ARE|WAS|WERE|FEEL|FEELS|LOOK|LOOKS|SEEM|SEEMS|SOUND|SOUNDS)\s+)(GO)(?=\s+(?:OUT\s+OF\s+[A-Za-z]|(?:{_OCR_SO_ADJS})\b))",
    re.IGNORECASE,
)


def _contextual_so_case(full_text: str, pos: int) -> str:
    alphas = [c for c in full_text if c.isascii() and c.isalpha()]
    if alphas and (sum(c.isupper() for c in alphas) / len(alphas)) >= 0.75:
        return "SO"
    prefix = full_text[:pos]
    if not prefix.strip() or re.search(r"[.!?]\s*$", prefix):
        return "So"
    return "so"


def _preserve_ocr_case(orig: str, fixed: str) -> str:
    if orig.isupper():
        return fixed.upper()
    if orig.islower():
        return fixed.lower()
    if orig[:1].isupper() and orig[1:].islower():
        return fixed.capitalize()
    alphas = [c for c in orig if c.isalpha()]
    if alphas and sum(c.isupper() for c in alphas) >= len(alphas) / 2:
        return fixed.upper()
    return fixed


def _is_known_dict_word(word_low: str, db) -> bool:
    """原形および基本的な屈折形 (stumbled -> stumble 等) が辞書にあるか判定する。"""
    if not db.available:
        return True
    if db.has_entry(word_low):
        return True
    for suf in ("s", "es", "ed", "d", "ing", "ly", "er", "est"):
        if word_low.endswith(suf) and len(word_low) - len(suf) >= 3:
            stem = word_low[:-len(suf)]
            if db.has_entry(stem) or db.has_entry(stem + "e"):
                return True
    return False


def _repair_ocr_word(word: str, db, en_freq_fn) -> str:
    has_pipe_plus = ("|" in word) or ("+" in word)
    has_digit = any(c.isdigit() for c in word)
    _upper_cnt = sum("A" <= c <= "Z" for c in word)
    is_upper_l_confusable = (
        "l" in word
        and all(c.isupper() or c == "l" for c in word if c.isalpha())
        and (_upper_cnt >= 2 or (word[0] == "l" and _upper_cnt >= 1))
    )
    if len(word) < 2 or (len(word) < 3 and not (is_upper_l_confusable or has_pipe_plus or has_digit)):
        return word

    low = word.lower()
    has_alpha = any("a" <= c <= "z" for c in low)
    if not has_alpha:
        return word

    # すでに辞書または高頻度英単語に存在する語・屈折語には一切触れない
    # (dict未収録で低頻度の文字誤読 CORNE -> COME 等のみ候補探索へ進める)
    if not has_digit and not has_pipe_plus and not is_upper_l_confusable:
        in_dict = db.available and db.has_entry(low)
        zf_orig = en_freq_fn(low)
        if in_dict or (zf_orig >= 3.5) or (not db.available and zf_orig >= 2.0):
            return word
        for suf in ("s", "es", "ed", "ing", "ly"):
            if low.endswith(suf) and len(low) - len(suf) >= 3:
                stem = low[:-len(suf)]
                if (db.available and db.has_entry(stem)) or en_freq_fn(stem) >= 3.5 or (not db.available and en_freq_fn(stem) >= 2.5):
                    return word

    # word -> rank_score (順位比較用: li->u 視覚一致ボーナス含む)
    cands: dict[str, float] = {}

    # 0) 全大文字語中の小文字 l -> I (THlS->THIS, WlTH->WITH, lNTO->INTO, lF->IF, WlLL->WILL)
    if is_upper_l_confusable and not has_digit and not has_pipe_plus:
        c = "".join("i" if ch == "l" else ch.lower() for ch in word)
        if c.isalpha() and len(c) >= 2:
            zf = en_freq_fn(c)
            if zf >= 3.0 and _is_known_dict_word(c, db):
                cands[c] = max(cands.get(c, 0.0), zf)

    # 1) 英数字・縦棒・プラス混在トークン (AB0UT, TH1S, TH|S, W|TH, WHA+)
    if has_digit or has_pipe_plus:
        norm_base = low.replace("+", "t")
        for pipe_rep in ("i", "l") if "|" in norm_base else ("i",):
            pipe_fixed = norm_base.replace("|", pipe_rep)
            for tmap in (_OCR_DIGIT_MAP_I, _OCR_DIGIT_MAP_L):
                c = pipe_fixed.translate(tmap)
                if c.isalpha():
                    min_req = 2.8 if has_pipe_plus and not has_digit else 3.0
                    zf = en_freq_fn(c)
                    if zf >= min_req and _is_known_dict_word(c, db):
                        cands[c] = max(cands.get(c, 0.0), zf)

    # 2) OCR特有の文字分割・結合誤読 (CLINNING -> CUNNING, ABOLIT -> ABOUT, WOLIND -> WOUND 等)
    base_for_multi = low.replace("|", "i").replace("+", "t").translate(_OCR_DIGIT_MAP_I)
    for pat, rep, min_zf in _OCR_MULTI_SUBS:
        start = 0
        while True:
            idx = base_for_multi.find(pat, start)
            if idx < 0:
                break
            c = base_for_multi[:idx] + rep + base_for_multi[idx + len(pat):]
            if c.isalpha() and len(c) >= 3:
                zf = en_freq_fn(c)
                if zf >= min_zf and _is_known_dict_word(c, db):
                    score = zf + (0.5 if pat in _LI_TO_U_PATS else 0.0)
                    cands[c] = max(cands.get(c, 0.0), score)
            start = idx + 1

    if not cands:
        return word

    ranked = sorted(cands.items(), key=lambda kv: -kv[1])
    best_word, best_score = ranked[0]
    if len(ranked) >= 2 and (best_score - ranked[1][1]) < 0.8:
        return word
    return _preserve_ocr_case(word, best_word)


def repair_ocr_text(text: str) -> tuple[str, list[dict[str, str]]]:
    """
    OCR テキストの視覚的誤読（ABOLIT->ABOUT, WOLIND->WOUND, COULDNIT->COULDN'T, |->I, rn->m 等）を
    英語辞書 + wordfreq の厳格照合で決定的に補正し、(補正後テキスト, 変更履歴) を返す。
    """
    if not text or not text.strip():
        return text, []

    from dictionary import get_dict, _en_freq
    db = get_dict()
    repairs: list[dict[str, str]] = []

    def _sub_contr(m: re.Match) -> str:
        orig = m.group(0)
        fixed = _preserve_ocr_case(orig, m.group(1) + "n't")
        if fixed != orig:
            repairs.append({"from": orig, "to": fixed})
        return fixed

    step1 = _OCR_CONTRACTION_RE.sub(_sub_contr, text)

    for apo_re in _OCR_APOSTROPHE_CONTR_RES:
        def _sub_apo(m: re.Match, src_ref: str = step1) -> str:
            orig = m.group(0)
            if orig.upper() == "I.D" and _OCR_ID_CARD_PREV_RE.search(src_ref[:m.start()]):
                return orig
            fixed = f"{m.group(1)}'{m.group(2)}"
            repairs.append({"from": orig, "to": fixed})
            return fixed
        step1 = apo_re.sub(_sub_apo, step1)

    def _sub_pron_contr(m: re.Match) -> str:
        orig = m.group(0)
        fixed = "I" + m.group(1)
        repairs.append({"from": orig, "to": fixed})
        return fixed

    step1 = _OCR_PRONOUN_CONTR_PIPE_RE.sub(_sub_pron_contr, step1)
    step1 = _OCR_PRONOUN_CONTR_L_RE.sub(_sub_pron_contr, step1)

    def _sub_im_no_apo(m: re.Match) -> str:
        orig = m.group(0)
        repairs.append({"from": orig, "to": "I'M"})
        return "I'M"

    step1 = _OCR_PRONOUN_IM_NO_APO_RE.sub(_sub_im_no_apo, step1)

    def _sub_split_h(m: re.Match) -> str:
        orig = m.group(0)
        if not any("A" <= ch <= "Z" for ch in orig):
            return orig
        parts = [p for p in orig.split("-") if p]
        if len(parts) >= 2 and all(
            len(p) >= 3 and _en_freq(p.lower()) >= 4.0 and _is_known_dict_word(p.lower(), db)
            for p in parts
        ):
            return orig
        cand = orig.replace("I-I", "H").replace("|-|", "H").replace("|", "I").translate(_OCR_DIGIT_MAP_I)
        if not cand.isalpha() or len(cand) < 3:
            return orig
        c_low = cand.lower()
        if _en_freq(c_low) >= 3.0 and _is_known_dict_word(c_low, db):
            fixed = _preserve_ocr_case(orig, c_low)
            if fixed != orig:
                repairs.append({"from": orig, "to": fixed})
            return fixed
        return orig

    step1 = _OCR_SPLIT_H_RE.sub(_sub_split_h, step1)

    if any("a" <= c.lower() <= "z" for c in step1):
        def _sub_pipe(m: re.Match) -> str:
            repairs.append({"from": "|", "to": "I"})
            return "I"
        step1 = _OCR_STANDALONE_PIPE_RE.sub(_sub_pipe, step1)

    # アポストロフィ・ハイフンを含む語はスキップするため、独立語のみを差し替える
    def _sub_word(m: re.Match) -> str:
        start, end = m.span()
        if start > 0 and step1[start - 1] in ("'", "’", "-"):
            return m.group(0)
        if end < len(step1) and step1[end] in ("'", "’", "-"):
            return m.group(0)
        orig = m.group(0)
        fixed = _repair_ocr_word(orig, db, _en_freq)
        if fixed != orig:
            repairs.append({"from": orig, "to": fixed})
        return fixed

    out = re.sub(r"[A-Za-z0-9|+]+", _sub_word, step1)

    for so_re in _OCR_50_TO_SO_RES:
        def _sub_50(m: re.Match, src_ref: list[str]) -> str:
            full_m = m.group(0)
            prefix = full_m[:-2] if full_m.endswith("50") and len(full_m) > 2 else ""
            fixed = _contextual_so_case(src_ref[0], m.start() + len(prefix))
            repairs.append({"from": "50", "to": fixed})
            return prefix + fixed
        cur = [out]
        out = so_re.sub(lambda m, r=cur: _sub_50(m, r), out)

    def _sub_copula_go(m: re.Match) -> str:
        orig_go = m.group(2)
        fixed = _preserve_ocr_case(orig_go, "so")
        repairs.append({"from": orig_go, "to": fixed})
        return m.group(1) + fixed

    out = _OCR_COPULA_GO_TO_SO_RE.sub(_sub_copula_go, out)

    return out, repairs


def ocr(img: Image.Image, engine: str | None = None) -> str:
    """
    吹き出し画像からテキストを抽出する。
    engine 指定時または OCR_ENGINE=='surya' 時は設定 (auto/rapidocr/surya) に従う。
    """
    if engine is not None or OCR_ENGINE in ("surya", "rapidocr", "auto"):
        eff = get_effective_ocr_engine(engine if engine is not None else None)
        if eff == "rapidocr":
            return _ocr_rapidocr(img)
        return _ocr_surya(img)
    img = _preprocess_for_ocr(img)
    if OCR_ENGINE == "paddle":
        return _ocr_paddle(img)
    if OCR_ENGINE == "tesseract":
        return _ocr_tesseract(img)
    if OCR_ENGINE == "trocr":
        return _ocr_trocr(img)
    return _ocr_easyocr(img)


# ============================================================
# OCR テキスト前処理 & 単語・句動詞抽出 (タスク B: 統合辞書 + 2層保留)
# ============================================================

# 口語・短縮形の正規化マップ (OCRされたマンガのセリフに多い)
_SLANG_MAP = {
    "gonna": "going to", "wanna": "want to", "gotta": "got to",
    "gimme": "give me", "lemme": "let me", "kinda": "kind of",
    "sorta": "sort of", "outta": "out of", "lotta": "lot of",
    "dunno": "do not know", "tryna": "trying to", "c'mon": "come on",
    "y'all": "you all", "'cause": "because", "cuz": "because",
    "'em": "them", "til": "until", "ya": "you", "ain't": "is not",
    "hafta": "have to", "oughta": "ought to", "shoulda": "should have",
    "woulda": "would have", "coulda": "could have", "musta": "must have",
    "whatcha": "what are you", "gotcha": "got you", "betcha": "bet you",
}

# 句動詞を構成する不変化詞 (副詞的小詞・一部の前置詞)
_PHRASAL_PARTICLES = {
    "up", "out", "off", "down", "in", "on", "away", "back", "over",
    "through", "around", "along", "across", "about", "apart", "aside",
    "past", "by", "forward", "under", "onto", "upon", "into", "after",
}

_DERIV_SUFFIXES = (
    "ness", "less", "ful", "able", "ible", "tion", "sion", "ment",
    "ous", "ive", "ist", "ism", "ize", "ise", "ship", "hood", "ward",
)

_CORE_SYNTAX_DEPS = {
    "ROOT", "nsubj", "nsubjpass", "dobj", "pobj", "attr", "acomp",
    "amod", "advmod", "xcomp", "ccomp", "conj",
}


def _clean_for_nlp(text: str) -> str:
    """
    OCR テキストを NLP 解析用に整える(表示用原文は変更しない)。
    1. スマートクォート・改行・非ASCIIゴミ除去
    2. 行頭/行末の孤立1文字OCRゴミ ("1 ", "f ", "l ", "o ", "/ ", " 11" 等) を除去
    3. 全大文字 (ALL CAPS) の Smart Truecasing:
       英語漫画はほぼ全大文字だが、spaCy は通常ケースで学習されているため
       全大文字のままだと POS / lemma / 依存解析が大きく崩壊する。
    """
    s = text.replace("\u2019", "'").replace("\u2018", "'")
    s = s.replace("\u201c", '"').replace("\u201d", '"')
    s = re.sub(r"[\r\n]+", " ", s)
    # 非ラテン文字(タミル文字等のOCR誤認)を除去
    s = re.sub(r"[^\x20-\x7E]", " ", s)
    # 末尾の " 11" / " 1" は "!!" / "!" のOCR誤認
    s = re.sub(r"\s+11+\s*$", "!!", s)
    s = re.sub(r"\s+1\s*$", "!", s)
    # 先頭の孤立記号・孤立1文字ゴミ (例: "/ BUT...", "1 CAN'T...", "f RODO...", "l YEAH...", "o BUT...")
    s = re.sub(r"^\s*[/\\|10fFlLoO]\s+(?=[A-Za-z])", "", s)
    # 末尾の孤立小文字ゴミ (例: "!! a", "... A e in")
    s = re.sub(r"\s+[a-z]\s*$", "", s)
    s = re.sub(r"\s+A\s+e\s+in\s*$", "", s)
    s = re.sub(r"\s+", " ", s).strip()

    # Smart Truecasing: 英字の大文字比率が 85% 以上なら全大文字セリフとみなす
    letters = [c for c in s if c.isalpha()]
    if len(letters) >= 3:
        upper_ratio = sum(1 for c in letters if c.isupper()) / len(letters)
        if upper_ratio >= 0.85:
            s = s.lower()
            # 単独の "i" とその短縮形 ("i'm", "i'll", "i'd", "i've") を大文字化
            s = re.sub(r"\bi('(?:m|ll|d|ve))?\b", lambda m: "I" + (m.group(1) or ""), s)
            # 文頭を大文字化
            s = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), s)

    return s


def _normalize_slang(text: str) -> str:
    """口語・短縮形・漫画固有の滑舌表現を標準形に正規化する (NLP入力用。表示テキストには使わない)。"""
    # "freakin'" → "freaking" (語尾の in' を ing に)
    text = re.sub(r"([A-Za-z]{2,})in'(?!\w)", r"\1ing", text, flags=re.I)

    # キャラの滑舌リスピング ("it'sh", "piratesh", "thinksh", "sho", "shee", "ush", "plush,")
    # 文中に明確なリスピング語が1つ以上ある場合のみ安全に正規化する
    lisp_markers = re.findall(r"\b(?:it'sh|that'sh|what'sh|shee|thinksh|ush|piratesh|[a-z]+'sh)\b", text, flags=re.I)
    if lisp_markers:
        text = re.sub(r"\b([A-Za-z]+)'sh\b", r"\1's", text, flags=re.I)
        lisp_word_map = {
            "shee": "see", "sho": "so", "ush": "us", "plush": "plus",
            "thinksh": "thinks", "piratesh": "pirates", "ish": "is",
            "wash": "was", "yesh": "yes", "thish": "this",
        }
        text = re.sub(
            r"\b[A-Za-z]+\b",
            lambda m: lisp_word_map.get(m.group(0).lower(), m.group(0)),
            text,
        )

    def _repl(m: "re.Match") -> str:
        low = m.group(0).lower()
        return _SLANG_MAP.get(low, m.group(0))

    return re.sub(r"[A-Za-z']+", _repl, text)


def _is_onomatopoeia_suspect(word: str, raw_text: str) -> bool:
    """擬音・感嘆叫び (GWAH!!, BOOOM, WHOOSH 等) のヒューリスティック判定。"""
    w = word.lower()
    if len(w) < 2:
        return True
    # 同一文字3連続 (booom, aaah, grrr)
    if re.search(r"(.)\1\1", w):
        return True
    # 母音(a,e,i,o,u,y)を含まない (krk, zzz, pffft)
    if not re.search(r"[aeiouy]", w):
        return True
    # 全体が1〜2語のみの感嘆文で辞書未ヒット (例: "GWAH!!")
    alpha_words = re.findall(r"[A-Za-z]+", raw_text)
    if len(alpha_words) <= 2 and "!" in raw_text and len(w) <= 6:
        return True
    return False


def _is_dialect_or_ocr_noise(word: str) -> bool:
    """キャラの口癖リスピング (piratesh, thinksh, shee) や OCR ノイズの判定。"""
    w = word.lower()
    if len(w) <= 2:
        return True
    if not re.match(r"^[a-z][a-z'\-]*$", w):
        return True
    # 英語音素配列で極めて不自然な語尾 "sh" 付加 (piratesh, thinksh, ush 等)
    # 語幹 w[:-1] が実在語(sで終わる)ならリスピング変形と判定
    if w.endswith("sh") and len(w) >= 4:
        from dictionary import get_dict
        db = get_dict()
        if db.has_entry(w[:-1]) or db.has_entry(w[:-2]):
            return True
    return False


def _classify_unhit_token(token, raw_text: str) -> tuple[str, str]:
    """
    統合辞書に未ヒットの語を 2層保留 (held_candidate / held_noise) へ振り分ける。
    返り値: (category, reason)
    """
    word = token.text
    lemma = token.lemma_.lower()

    # 1. 明らかな口癖変形・OCRノイズ
    if _is_dialect_or_ocr_noise(word):
        return "held_noise", "ocr_or_dialect_noise"

    # 2. 擬音疑い
    if _is_onomatopoeia_suspect(word, raw_text):
        return "held_noise", "onomatopoeia_suspect"

    # 3. 固有名詞疑い (NER / PROPN / 呼格カンマ・感嘆符の直前直後)
    if token.pos_ == "PROPN" or token.ent_type_ in (
        "PERSON", "ORG", "GPE", "LOC", "NORP", "FAC", "PRODUCT", "EVENT", "WORK_OF_ART"
    ):
        return "held_noise", "proper_noun_suspect"

    # 呼格チェック: "WELL DONE, BIBLO!!" / "SOMMERS!! ..." / "KILLINGHAM?!"
    # カンマの直後や感嘆符・疑問符の直前に置かれた辞書未ヒットの単独名詞
    next_tok = token.nbor(1) if token.i + 1 < len(token.doc) else None
    prev_tok = token.nbor(-1) if token.i > 0 else None
    if next_tok is not None and next_tok.text in ("!", "?", "!!", "?!", ","):
        if prev_tok is None or prev_tok.text in (",", "!", "?", "..."):
            return "held_noise", "proper_noun_vocative"

    # 4. Rescue Rule: 英語らしい派生接尾辞を持つ内容語は candidate に救済
    if token.pos_ in ("NOUN", "VERB", "ADJ", "ADV"):
        if any(lemma.endswith(suf) for suf in _DERIV_SUFFIXES):
            return "held_candidate", "derived_unknown_word"
        # "brother bjorn" のような同格固有名詞は noise 寄り
        if token.dep_ == "appos":
            return "held_noise", "proper_noun_appos"
        # 辞書未収録で wordfreq もほぼ0な名詞単体は大半が固有名詞・造語 (Elbaph, Bjorn, Gunko 等)
        from wordfreq import zipf_frequency
        zf = zipf_frequency(lemma, "en")
        if zf >= 2.0 and token.dep_ in _CORE_SYNTAX_DEPS and token.pos_ in ("VERB", "ADJ", "ADV"):
            return "held_candidate", "content_word_unknown"
        if token.pos_ == "NOUN":
            return "held_noise", "proper_noun_or_coined"
        if token.dep_ in _CORE_SYNTAX_DEPS and zf > 0:
            return "held_candidate", "content_word_unknown"

    return "held_noise", "unrecognized"


def _level_meets_threshold(level: str, min_level: str) -> bool:
    if min_level == "ALL":
        return True
    lvl_rank = CEFR_ORDER.get(level)
    min_rank = CEFR_ORDER.get(min_level, CEFR_ORDER[DEFAULT_MIN_LEVEL])
    if lvl_rank is None:
        return False
    return lvl_rank >= min_rank


def _extract_from_doc(
    doc,
    raw_text: str = "",
    min_level: str = DEFAULT_MIN_LEVEL,
    consumed_override: set[int] | None = None,
    colloc_token_map: dict[int, str] | None = None,
) -> tuple[list[dict], list[dict]]:
    """
    解析済み doc から (単語リスト, 保留リスト) を返す。
    句動詞・イディオム・コロケーション・チャンク・文法は linguistic.py が担当し、
    consumed_override で渡された構成語トークンは単語リストから重複除外する。
    """
    from dictionary import get_dict
    db = get_dict()
    use_sqlite = db.available
    ejdict = {} if use_sqlite else _get_ejdict()

    consumed = consumed_override or set()

    # ---- 単語抽出 + 2層保留分類 ----
    from linguistic import recover_mistagged_verbs
    recovered_verbs = recover_mistagged_verbs(doc, db if use_sqlite else None)
    seen: set[str] = set()
    words: list[dict] = []
    held: list[dict] = []

    for token in doc:
        if token.i in consumed:
            continue
        if token.is_stop or token.is_punct or token.is_space:
            continue
        if token.pos_ in ("NUM", "SYM", "PUNCT", "SPACE"):
            continue

        # 英字を含まない / 1文字トークンはスキップ
        raw_w = token.text.strip(".,!?'\";:()[]")
        if len(raw_w) <= 1 or not re.search(r"[A-Za-z]", raw_w):
            continue

        lemma = token.lemma_.lower().strip(".,!?'\";:")
        if not lemma or lemma in seen:
            continue
        seen.add(lemma)

        eff_pos = "VERB" if token.i in recovered_verbs else token.pos_

        # 固有名詞・NER は原則非表示 (ノイズ混入防止)
        if eff_pos == "PROPN" or token.ent_type_ in (
            "PERSON", "ORG", "GPE", "LOC", "NORP", "FAC", "PRODUCT", "EVENT", "WORK_OF_ART"
        ):
            if use_sqlite and not db.has_entry(lemma):
                held.append({
                    "word": raw_w, "lemma": lemma, "pos": eff_pos,
                    "category": "held_noise", "reason": "proper_noun_ner",
                })
            continue

        if eff_pos not in ("VERB", "NOUN", "ADJ", "ADV"):
            continue

        # 辞書引き (POS整合 + アンサンブル + 接頭辞分解フォールバック)
        if use_sqlite:
            ja, src = db.lookup_summary(lemma, pos=eff_pos)
            if not ja and raw_w.lower() != lemma:
                ja, src = db.lookup_summary(raw_w.lower(), pos=eff_pos)
            level, level_src = db.get_cefr(lemma, pos=eff_pos)
            if level == "unknown" and raw_w.lower() != lemma:
                level, level_src = db.get_cefr(raw_w.lower(), pos=eff_pos)
        else:
            ja = ejdict.get(lemma, "")
            src = "ejdict" if ja else ""
            level, level_src = _get_level(lemma), "wordfreq"

        # 辞書未ヒット語は絶対にメイン欄へ出さず、2層保留 (held) へ送る
        if not ja:
            cat, reason = _classify_unhit_token(token, raw_text)
            held.append({
                "word": raw_w,
                "lemma": lemma,
                "pos": eff_pos,
                "category": cat,
                "reason": reason,
            })
            continue

        if level == "unknown":
            level = "C2"
            level_src = "dict_rare"

        if not _level_meets_threshold(level, min_level):
            continue

        entry_word = {
            "word": raw_w,
            "lemma": lemma,
            "pos": eff_pos,
            "level": level,
            "level_source": level_src,
            "ja": ja,
            "source": src,
        }
        if colloc_token_map and token.i in colloc_token_map:
            entry_word["in_collocation"] = colloc_token_map[token.i]
        words.append(entry_word)

    return words, held


# ============================================================
# テキスト解析 (決定的処理のみ・LLM不使用)
# ============================================================

def analyze_text(
    text: str,
    min_level: str = DEFAULT_MIN_LEVEL,
    show_basic_grammar: bool | None = None,
) -> dict:
    """
    テキストから単語・イディオム/句動詞・コロケーション・チャンク・文法解説・保留を返す。
    すべて決定的処理 (LLM不使用・非ブロッキング)。
    """
    empty = {
        "words": [],
        "phrasal_verbs": [],
        "expressions": [],
        "collocations": [],
        "chunks": [],
        "grammar": [],
        "held": [],
    }
    if not text or not text.strip():
        return empty

    nlp_input = _normalize_slang(_clean_for_nlp(text))
    if not nlp_input:
        return empty

    from linguistic import analyze_linguistics

    include_basic = (
        (min_level or "").upper() in ("ALL", "A1", "A2")
        if show_basic_grammar is None
        else bool(show_basic_grammar)
    )
    nlp = _get_nlp()
    doc = nlp(nlp_input)
    ling = analyze_linguistics(doc, nlp, include_basic=include_basic)

    # 句動詞・イディオムに取り込まれた構成語のうち、基本語や動詞+小詞の重複を消費する
    # (ただし B2/C1/C2 の難単語が長いテンプレート表現の中にある場合は単語にも残して学習しやすくする)
    words, held = _extract_from_doc(
        doc,
        raw_text=text,
        min_level=min_level,
        consumed_override=ling["consumed_tokens"],
        colloc_token_map=ling.get("colloc_token_map"),
    )

    phrasal_verbs = [
        {"phrase": e["phrase"], "ja": e["ja"], "source": e["source"]}
        for e in ling["expressions"]
    ]

    return {
        "words": words,
        "phrasal_verbs": phrasal_verbs,
        "expressions": ling["expressions"],
        "collocations": ling["collocations"],
        "chunks": ling["chunks"],
        "grammar": ling["grammar"],
        "held": held,
    }


def lookup_word(word: str, context_text: str = "") -> dict:
    """
    UI の逃げ道②: OCR テキスト中の任意の1語をクリック時に即辞書引きする (1ms級・LLM不要)。
    """
    from dictionary import get_dict
    cleaned = re.sub(r"^[^A-Za-z']+|[^A-Za-z']+$", "", word or "")
    if not cleaned:
        return {"word": word, "lemma": "", "pos": "", "level": "", "ja": "", "senses": [], "source": ""}

    # 口語正規化 + 文脈付き spaCy レンマ化・品詞判定
    norm = _normalize_slang(cleaned.lower())
    nlp = _get_nlp()
    db = get_dict()

    lemma = cleaned.lower()
    pos = None
    ctx_clean = _clean_for_nlp(context_text) if context_text else ""
    if ctx_clean and " " not in norm:
        from linguistic import recover_mistagged_verbs

        ctx_doc = nlp(_normalize_slang(ctx_clean))
        recovered_ctx = recover_mistagged_verbs(ctx_doc, db if db.available else None)
        cleaned_low = cleaned.lower()
        ctx_tok = next(
            (t for t in ctx_doc if t.text.strip(".,!?'\";:()[]").lower() == cleaned_low),
            None,
        )
        if ctx_tok is None:
            ctx_tok = next((t for t in ctx_doc if t.lemma_.lower() == cleaned_low), None)
        if ctx_tok is not None:
            lemma = ctx_tok.lemma_.lower()
            pos = "VERB" if ctx_tok.i in recovered_ctx else ctx_tok.pos_

    if pos is None:
        doc = nlp(norm)
        tok = doc[0] if len(doc) > 0 else None
        lemma = tok.lemma_.lower() if tok is not None else cleaned.lower()
        pos = tok.pos_ if tok is not None else None
    if db.available:
        # フレーズに展開された場合 (gonna -> going to 等) や通常単語を検索
        if " " in norm:
            ph = db.lookup_phrase(norm)
            if ph:
                return {
                    "word": cleaned, "lemma": norm, "pos": "PHRASE",
                    "level": "A2", "ja": ph.get("ja") or ph.get("en", ""),
                    "senses": [{"ja": ph.get("ja") or ph.get("en", ""), "pos": "PHRASE", "source": ph.get("source", "")}],
                    "source": ph.get("source", ""),
                }
        senses = db.lookup(lemma, pos=pos, limit=5)
        ja, src = db.lookup_summary(lemma, pos=pos, max_items=3)
        if not ja and cleaned.lower() != lemma:
            senses = db.lookup(cleaned.lower(), pos=pos, limit=5)
            ja, src = db.lookup_summary(cleaned.lower(), pos=pos, max_items=3)
        level, _ = db.get_cefr(lemma, pos=pos)
        return {
            "word": cleaned,
            "lemma": lemma,
            "pos": pos or "",
            "level": level if level != "unknown" else "",
            "ja": ja,
            "senses": senses,
            "source": src,
        }

    ej = _get_ejdict()
    ja = ej.get(lemma) or ej.get(cleaned.lower(), "")
    return {
        "word": cleaned, "lemma": lemma, "pos": pos or "",
        "level": _get_level(lemma), "ja": ja,
        "senses": [{"ja": ja, "pos": None, "source": "ejdict"}] if ja else [],
        "source": "ejdict" if ja else "",
    }


def extract_words(text: str) -> list[dict]:
    """後方互換: 単語リストのみ返す。"""
    return analyze_text(text)["words"]


def extract_phrasal_verbs(text: str) -> list[dict]:
    """後方互換: 句動詞リストのみ返す。"""
    return analyze_text(text)["phrasal_verbs"]


def annotate(img: Image.Image) -> dict:
    """
    吹き出し切り抜き画像をアノテートする。

    戻り値: {text, words, phrasal_verbs}
    エラー発生時は空値を返す(Phase 1 の動作を妨げない)。
    """
    try:
        text = ocr(img)
        return {"text": text, **analyze_text(text)}
    except Exception as e:
        print(f"[annotator] annotate エラー: {e}")
        return {"text": "", "words": [], "phrasal_verbs": []}


def preload(on_progress=None) -> None:
    """
    サーバー起動時にすべての Phase 2 リソースをロードする。
    各ステップは独立して実行し、一部が失敗しても残りを継続する。
    """
    def _report(msg: str) -> None:
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass

    _ocr_inits: dict[str, tuple[str, object]] = {
        "easyocr":   ("EasyOCR",   _get_ocr_reader),
        "paddle":    ("PaddleOCR", _get_paddle_reader),
        "tesseract": ("Tesseract", _check_tesseract),
        "trocr":     ("TrOCR",     _get_trocr_models),
        "surya":     ("Surya",     _get_surya_predictors),
        "rapidocr":  ("RapidOCR",  _get_rapid_reader),
    }
    target_engine = (
        get_effective_ocr_engine()
        if OCR_ENGINE in ("surya", "rapidocr", "auto")
        else OCR_ENGINE
    )
    ocr_name, ocr_fn = _ocr_inits.get(target_engine, ("RapidOCR", _get_rapid_reader))

    def _warmup_dict():
        from dictionary import get_dict, _ja_freq
        db = get_dict()
        if db.available:
            _ja_freq("テスト")
            db.get_common_phrases_map()
            print(f"[annotator] 統合辞書 SQLite ロード完了: {db.stats()}")
        else:
            _get_ejdict()
            _get_phrasal_dict()

    def _warmup_matchers():
        import linguistic
        linguistic.preload_matchers(_get_nlp())

    steps = [
        ("spaCy",              _get_nlp,         "3/4: spaCy・辞書・句動詞マッチャー準備中..."),
        ("統合辞書",            _warmup_dict,     None),
        ("言語解析マッチャー",   _warmup_matchers, None),
        (ocr_name,             ocr_fn,           f"3/4: {ocr_name} OCR モデル読込中..."),
    ]
    failed = []
    timings: list[str] = []
    for name, fn, msg in steps:
        if msg:
            _report(msg)
        t_step = time.perf_counter()
        if name == ocr_name and OCR_ENGINE == "trocr":
            try:
                _get_ocr_reader()
            except Exception as e:
                print(f"[annotator] EasyOCR (TrOCR用検出器) のロード失敗: {e}")
        try:
            fn()
            dt_step = time.perf_counter() - t_step
            timings.append(f"{name}={dt_step:.2f}s")
        except Exception as e:
            print(f"[annotator] {name} のロード失敗: {e}")
            failed.append(name)

    timing_summary = ", ".join(timings)
    if not failed:
        print(f"[annotator] Phase 2 プリロード完了 (OCRエンジン: {target_engine}; {timing_summary})")
    else:
        print(f"[annotator] Phase 2 プリロード完了 (制限あり — 失敗: {', '.join(failed)}; {timing_summary})")
