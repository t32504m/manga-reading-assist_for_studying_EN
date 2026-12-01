"""
Windows 10/11 向け配布後セットアップ & 環境診断スクリプト (冪等・レジューム可能)

機能:
  1. PyTorch (NVIDIA GPU 検出時は CUDA 12.4、未検出または --cpu 時は CPU 版) の導入
  2. Python 依存パッケージ (requirements.txt) & spaCy en_core_web_sm の導入
  3. YOLO 吹き出し / テキスト検出モデル の ONNX エクスポート (yolo_bubble.onnx / yolo_text.onnx)
  4. Surya OCR 検出 / 認識モデルのローカル保存 (server/models/surya_det3, server/models/surya_rec2)
  5. PLaMo 3 Translate 0.8B 翻訳ローカル実行環境 (llama-server.exe 最小DLL + GGUF) の取得
  6. 統合オフライン辞書 (server/data/dict.sqlite) の構築またはダウンロード
  7. 導入状態の診断サマリ出力 (--check で変更なし・診断のみ実行)

使い方:
  python server/setup_env.py            # 未導入項目のみ自動セットアップ
  python server/setup_env.py --check    # 変更を行わず導入状況だけ診断
  python server/setup_env.py --cpu      # CPU 版としてセットアップ
"""

from __future__ import annotations

import argparse
import importlib.metadata
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
SERVER_DIR = Path(__file__).resolve().parent
MODELS_DIR = SERVER_DIR / "models"
DATA_DIR = SERVER_DIR / "data"
BIN_LLAMA_DIR = SERVER_DIR / "bin" / "llama.cpp"
REQ_PATH = SERVER_DIR / "requirements.txt"

PLAMO_REPO = "pfnet/plamo-3-translate-0.8b-GGUF"
PLAMO_FILENAME = "plamo-3-translate-0.8b-Q4_K_M.gguf"
RAPIDOCR_REPO = "SWHL/RapidOCR"
RAPIDOCR_EN_DIR = MODELS_DIR / "rapidocr_en"
RAPIDOCR_EN_FILES = (
    ("PP-OCRv4/en_PP-OCRv3_det_infer.onnx", "en_PP-OCRv3_det_infer.onnx"),
    ("PP-OCRv3/en_PP-OCRv3_rec_infer.onnx", "en_PP-OCRv3_rec_infer.onnx"),
)
LLAMA_BIN_EXE = BIN_LLAMA_DIR / ("llama-server.exe" if os.name == "nt" else "llama-server")
DICT_SQLITE_PATH = DATA_DIR / "dict.sqlite"
HOST_NAME = "com.manga_assistant.launcher"

REQUIRED_DISTS = [
    "fastapi",
    "uvicorn",
    "pydantic",
    "pillow",
    "numpy",
    "requests",
    "huggingface-hub",
    "onnxruntime",
    "onnx",
    "ultralytics",
    "spacy",
    "wordfreq",
    "surya-ocr",
    "transformers",
    "rapidocr-onnxruntime",
]


def _ensure_torch_dll_path() -> None:
    """Windows で PyTorch 付属 cuDNN DLL を正しく解決できるようにする。"""
    if os.name != "nt":
        return
    torch_lib = Path(sys.prefix) / "Lib" / "site-packages" / "torch" / "lib"
    if torch_lib.is_dir():
        tl = str(torch_lib)
        if tl not in os.environ.get("PATH", ""):
            os.environ["PATH"] = tl + os.pathsep + os.environ.get("PATH", "")
        if hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(tl)
            except Exception:
                pass


def _short_stage_root() -> Path:
    """260文字パス上限を回避するため、一時展開・HF取得用の短い作業ディレクトリを返す。"""
    root = Path.home() / ".mra" / "stage"
    try:
        root.mkdir(parents=True, exist_ok=True)
        return root
    except Exception:
        fallback = SERVER_DIR / ".stage"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _dist_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except Exception:
        return None


def _has_nvidia_gpu() -> bool:
    if shutil.which("nvidia-smi") is None:
        return False
    try:
        r = subprocess.run(
            ["nvidia-smi", "-L"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        return r.returncode == 0 and bool((r.stdout or "").strip())
    except Exception:
        return False


def _run_cmd(cmd: list[str], *, cwd: Path | None = None) -> None:
    print(f"[cmd] {' '.join(cmd)}")
    subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=True)


def step_pytorch(*, force_cpu: bool = False, force: bool = False) -> None:
    _ensure_torch_dll_path()
    torch_ver = _dist_version("torch")
    tv_ver = _dist_version("torchvision")
    if torch_ver and tv_ver and not force:
        print(f"[skip] PyTorch 導入済: torch=={torch_ver}, torchvision=={tv_ver}")
        return

    use_cuda = (not force_cpu) and _has_nvidia_gpu()
    idx = "https://download.pytorch.org/whl/cu124" if use_cuda else "https://download.pytorch.org/whl/cpu"
    print(f"[install] PyTorch を導入中 ({'CUDA 12.4' if use_cuda else 'CPU'})...")
    _run_cmd([
        sys.executable, "-m", "pip", "install",
        "torch==2.6.0", "torchvision==0.21.0",
        "--index-url", idx,
    ])


def step_requirements(*, force: bool = False) -> None:
    missing = [d for d in REQUIRED_DISTS if not _dist_version(d)]
    if missing or force:
        print(f"[install] 依存パッケージを導入中 (不足: {missing or '再確認'})...")
        _run_cmd([
            sys.executable, "-m", "pip", "install",
            "--upgrade-strategy", "only-if-needed",
            "-r", str(REQ_PATH),
        ])
    else:
        print(f"[skip] Python 依存パッケージ導入済 ({len(REQUIRED_DISTS)} 件)")

    if not _dist_version("en-core-web-sm") or force:
        print("[install] spaCy 英語モデル (en_core_web_sm) をダウンロード中...")
        _run_cmd([sys.executable, "-m", "spacy", "download", "en_core_web_sm"])
    else:
        print(f"[skip] en_core_web_sm 導入済 ({_dist_version('en-core-web-sm')})")


def step_yolo_onnx(*, force: bool = False) -> None:
    bubble_onnx = MODELS_DIR / "yolo_bubble.onnx"
    text_onnx = MODELS_DIR / "yolo_text.onnx"
    min_bytes = 10 * 1024 * 1024
    if (
        not force
        and bubble_onnx.exists()
        and bubble_onnx.stat().st_size > min_bytes
        and text_onnx.exists()
        and text_onnx.stat().st_size > min_bytes
    ):
        print("[skip] YOLO ONNX モデル導入済 (yolo_bubble.onnx / yolo_text.onnx)")
        return

    _ensure_torch_dll_path()
    sys.path.insert(0, str(SERVER_DIR))
    import export_yolo_onnx

    print("[install] YOLO モデルを取得・ONNX へ変換中...")
    export_yolo_onnx.export_all()


def step_surya_models(*, force: bool = False) -> None:
    det_dst = MODELS_DIR / "surya_det3"
    rec_dst = MODELS_DIR / "surya_rec2"
    if not force and (det_dst / "config.json").is_file() and (rec_dst / "config.json").is_file():
        print("[skip] Surya OCR ローカルモデル導入済 (server/models/surya_det3 + surya_rec2)")
        return

    from huggingface_hub import snapshot_download
    from surya.settings import settings

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    targets = (
        ("surya_det3", settings.DETECTOR_MODEL_CHECKPOINT, det_dst),
        ("surya_rec2", settings.RECOGNITION_MODEL_CHECKPOINT, rec_dst),
    )
    for subdir, ckpt, dst in targets:
        if not force and (dst / "config.json").is_file():
            print(f"[skip] {subdir} 配置済")
            continue
        repo, rev = ckpt.split("@", 1) if "@" in ckpt else (ckpt, None)
        with tempfile.TemporaryDirectory(dir=str(_short_stage_root()), ignore_cleanup_errors=True) as tmp_dir:
            stage_dir = Path(tmp_dir)
            loaded_from_cache = False
            if not force:
                try:
                    snapshot_download(repo, revision=rev, local_dir=str(stage_dir), local_files_only=True)
                    loaded_from_cache = True
                    print(f"[ok] {subdir} をローカルキャッシュから取得しました")
                except Exception:
                    loaded_from_cache = False
            if not loaded_from_cache:
                print(f"[download] {repo} ({rev or 'main'}) -> {dst} ...")
                snapshot_download(repo, revision=rev, local_dir=str(stage_dir), force_download=force)

            dst.mkdir(parents=True, exist_ok=True)
            stale_cache = dst / ".cache"
            if stale_cache.exists():
                shutil.rmtree(stale_cache, ignore_errors=True)
            for item in stage_dir.iterdir():
                if item.name == ".cache":
                    continue
                target = dst / item.name
                if target.exists():
                    if target.is_dir():
                        shutil.rmtree(target)
                    else:
                        target.unlink()
                shutil.move(str(item), str(target))
            print(f"[ok] {subdir} 配置完了: {dst}")
        if not (dst / "config.json").is_file():
            raise RuntimeError(f"Surya ローカルモデル配置に失敗しました: {dst / 'config.json'}")


def step_rapidocr_models(*, force: bool = False) -> None:
    targets = [(hf_path, RAPIDOCR_EN_DIR / local_name) for hf_path, local_name in RAPIDOCR_EN_FILES]
    if not force and all(dst.is_file() and dst.stat().st_size > 100 * 1024 for _, dst in targets):
        print("[skip] RapidOCR 英語モデル導入済 (server/models/rapidocr_en)")
        return

    from huggingface_hub import hf_hub_download

    RAPIDOCR_EN_DIR.mkdir(parents=True, exist_ok=True)
    for hf_path, dst in targets:
        if not force and dst.is_file() and dst.stat().st_size > 100 * 1024:
            print(f"[skip] {dst.name} 配置済")
            continue
        print(f"[download] {RAPIDOCR_REPO} / {hf_path} -> {dst} ...")
        with tempfile.TemporaryDirectory(dir=str(_short_stage_root()), ignore_cleanup_errors=True) as tmp_dir:
            downloaded = Path(
                hf_hub_download(
                    repo_id=RAPIDOCR_REPO,
                    filename=hf_path,
                    local_dir=tmp_dir,
                    force_download=force,
                )
            )
            if dst.exists():
                dst.unlink()
            shutil.move(str(downloaded), str(dst))
        print(f"[ok] {dst.name} 配置完了")


def _pick_llama_release_asset(releases: list[dict], *, force_cpu: bool) -> tuple[str, str, str]:
    target_kind = "cpu" if force_cpu else "vulkan"
    pat_primary = re.compile(rf"^llama-b\d+-bin-win-{target_kind}-x64\.zip$", re.IGNORECASE)
    pat_fallback = re.compile(r"^llama-b\d+-bin-win-cpu-x64\.zip$", re.IGNORECASE)

    for pat in (pat_primary, pat_fallback):
        for rel in releases:
            tag = str(rel.get("tag_name") or "")
            if not tag.startswith("b"):
                continue
            for asset in rel.get("assets") or []:
                name = str(asset.get("name") or "")
                if pat.match(name):
                    return tag, name, str(asset["browser_download_url"])
    raise RuntimeError("ggml-org/llama.cpp リリースに Windows x64 バイナリが見つかりません。")


def _download_stream(url: str, dest: Path, label: str) -> None:
    import requests

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    print(f"[download] {label} <- {url}")
    with requests.get(
        url,
        stream=True,
        timeout=60,
        headers={"User-Agent": "manga-assistant-setup/0.5"},
    ) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        last_pct = -1
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(chunk_size=256 * 1024):
                if chunk:
                    f.write(chunk)
                    done += len(chunk)
                    if total > 0:
                        pct = int(done * 100 / total)
                        if pct >= last_pct + 10:
                            print(f"  ... {pct}% ({done / 1024 / 1024:.1f}/{total / 1024 / 1024:.1f} MB)")
                            last_pct = pct
    tmp.replace(dest)


def step_llama_bin(*, force_cpu: bool = False, force: bool = False) -> None:
    if os.name != "nt":
        print("[warn] Windows 以外の環境では llama-server バイナリの自動取得をスキップします。")
        return

    if LLAMA_BIN_EXE.exists() and not force:
        print(f"[skip] llama-server 導入済: {LLAMA_BIN_EXE}")
        return

    import requests

    use_cpu = force_cpu
    print("[fetch] ggml-org/llama.cpp 最新リリース情報を確認中...")
    r = requests.get(
        "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10",
        headers={"User-Agent": "manga-assistant-setup/0.5"},
        timeout=20,
    )
    r.raise_for_status()
    tag, asset_name, url = _pick_llama_release_asset(r.json(), force_cpu=use_cpu)
    print(f"[select] {tag} / {asset_name}")

    BIN_LLAMA_DIR.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(_short_stage_root()), ignore_cleanup_errors=True) as tmp_dir:
        tmp_path = Path(tmp_dir)
        zip_path = tmp_path / asset_name
        _download_stream(url, zip_path, asset_name)

        BIN_LLAMA_DIR.mkdir(parents=True, exist_ok=True)
        extracted = 0
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                fname = Path(member.filename).name
                low = fname.lower()
                if low == "llama-server.exe" or low.endswith(".dll"):
                    out_file = BIN_LLAMA_DIR / fname
                    with zf.open(member, "r") as src, open(out_file, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted += 1
        if not LLAMA_BIN_EXE.exists():
            raise RuntimeError(f"展開後の {LLAMA_BIN_EXE} が見つかりません (extracted={extracted})")
        print(f"[ok] llama-server + 必要 DLL を配置しました ({extracted} ファイル -> {BIN_LLAMA_DIR})")


def step_plamo_model(*, force: bool = False) -> None:
    dst = MODELS_DIR / PLAMO_FILENAME
    if dst.exists() and dst.stat().st_size > 100 * 1024 * 1024 and not force:
        print(f"[skip] PLaMo 3 GGUF 導入済: {dst.name} ({dst.stat().st_size / 1024 / 1024:.1f} MB)")
        return

    from huggingface_hub import hf_hub_download

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    stale_cache = MODELS_DIR / ".cache"
    if stale_cache.exists():
        shutil.rmtree(stale_cache, ignore_errors=True)
    print(f"[download] {PLAMO_REPO} / {PLAMO_FILENAME} (~547 MB)...")
    with tempfile.TemporaryDirectory(dir=str(_short_stage_root()), ignore_cleanup_errors=True) as tmp_dir:
        downloaded = Path(
            hf_hub_download(
                repo_id=PLAMO_REPO,
                filename=PLAMO_FILENAME,
                local_dir=tmp_dir,
                force_download=force,
            )
        )
        if dst.exists():
            dst.unlink()
        shutil.move(str(downloaded), str(dst))
    print(f"[ok] PLaMo 3 GGUF 配置完了: {dst}")


def step_dictionary(*, dict_url: str = "", no_kaikki: bool = False, force: bool = False) -> None:
    if DICT_SQLITE_PATH.exists() and DICT_SQLITE_PATH.stat().st_size > 1024 * 1024 and not force:
        mb = DICT_SQLITE_PATH.stat().st_size / 1024 / 1024
        print(f"[skip] 統合オフライン辞書導入済: {DICT_SQLITE_PATH.name} ({mb:.1f} MB)")
        return

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if dict_url:
        _download_stream(dict_url, DICT_SQLITE_PATH, "dict.sqlite")
        if not DICT_SQLITE_PATH.exists() or DICT_SQLITE_PATH.stat().st_size < 1024 * 1024:
            raise RuntimeError("ダウンロードした dict.sqlite のサイズが不正です。")
        print("[ok] dict.sqlite のダウンロードが完了しました。")
        return

    dl_script = SERVER_DIR / "dict" / "download_sources.py"
    build_script = SERVER_DIR / "dict" / "build_dict.py"
    dl_cmd = [sys.executable, str(dl_script)]
    if no_kaikki:
        dl_cmd.append("--no-kaikki")
    if force:
        dl_cmd.append("--force")
    print("[dict] オープンソース辞書データを取得・構築中 (数分かかる場合があります)...")
    _run_cmd(dl_cmd, cwd=SERVER_DIR)
    _run_cmd([sys.executable, str(build_script)], cwd=SERVER_DIR)


def _check_native_messaging_registered() -> tuple[bool, str]:
    manifest_file = SERVER_DIR / f"{HOST_NAME}.json"
    if not manifest_file.exists():
        return False, "マニフェスト未生成 (install_autostart.bat 未実行)"
    if os.name != "nt":
        return manifest_file.exists(), str(manifest_file)
    try:
        import winreg

        for sub in (
            rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
            rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}",
            rf"Software\BraveSoftware\Brave-Browser\NativeMessagingHosts\{HOST_NAME}",
        ):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub) as k:
                    val, _ = winreg.QueryValueEx(k, "")
                    if val and Path(str(val)).exists():
                        return True, f"{sub} -> {Path(str(val)).name}"
            except OSError:
                continue
        return False, "レジストリ未登録 (install_autostart.bat を実行してください)"
    except Exception as e:
        return False, str(e)


def run_diagnostics() -> int:
    _ensure_torch_dll_path()
    print("\n=== Manga Reading Assistant 環境診断 ===")

    rows: list[tuple[str, str, str]] = []

    py_ok = (3, 10) <= sys.version_info[:2] <= (3, 12)
    rows.append((
        "OK" if py_ok else "WARN",
        "Python",
        f"{sys.version.split()[0]} ({sys.executable})",
    ))

    torch_ver = _dist_version("torch")
    tv_ver = _dist_version("torchvision")
    if torch_ver and tv_ver:
        cuda_info = "unknown"
        try:
            import torch
            cuda_info = f"cuda={torch.cuda.is_available()}"
            if torch.cuda.is_available():
                cuda_info += f" ({torch.cuda.get_device_name(0)})"
        except Exception as e:
            cuda_info = f"import error: {e}"
        rows.append(("OK", "PyTorch", f"torch=={torch_ver}, torchvision=={tv_ver}, {cuda_info}"))
    else:
        rows.append(("MISSING", "PyTorch", "未導入"))

    missing_dists = [d for d in REQUIRED_DISTS if not _dist_version(d)]
    if not missing_dists:
        rows.append((
            "OK",
            "Python 依存パッケージ",
            f"全 {len(REQUIRED_DISTS)} 件導入済 (surya-ocr=={_dist_version('surya-ocr')}, "
            f"transformers=={_dist_version('transformers')}, onnxruntime=={_dist_version('onnxruntime')})",
        ))
    else:
        rows.append(("MISSING", "Python 依存パッケージ", f"不足: {', '.join(missing_dists)}"))

    sm_ver = _dist_version("en-core-web-sm")
    rows.append((
        "OK" if sm_ver else "MISSING",
        "spaCy en_core_web_sm",
        f"v{sm_ver}" if sm_ver else "未導入 (python -m spacy download en_core_web_sm)",
    ))

    b_ok = (MODELS_DIR / "yolo_bubble.onnx").exists()
    t_ok = (MODELS_DIR / "yolo_text.onnx").exists()
    rows.append((
        "OK" if (b_ok and t_ok) else "MISSING",
        "YOLO ONNX モデル",
        "yolo_bubble.onnx + yolo_text.onnx" if (b_ok and t_ok) else "未生成",
    ))

    s_det_ok = (MODELS_DIR / "surya_det3" / "config.json").is_file()
    s_rec_ok = (MODELS_DIR / "surya_rec2" / "config.json").is_file()
    if s_det_ok and s_rec_ok:
        rows.append(("OK", "Surya OCR ローカルモデル", "server/models/surya_det3 + surya_rec2"))
    else:
        surya_src = "hub"
        try:
            if str(SERVER_DIR) not in sys.path:
                sys.path.insert(0, str(SERVER_DIR))
            import annotator
            _, _, surya_src = annotator._resolve_surya_local_dirs()
        except Exception:
            pass
        if surya_src == "local_cache":
            rows.append(("OK", "Surya OCR ローカルモデル", "ローカル HF キャッシュ済 (setup.bat で server/models へ配置可)"))
        else:
            rows.append(("MISSING", "Surya OCR ローカルモデル", "未配置 (setup.bat で自動取得)"))

    r_ok = all((RAPIDOCR_EN_DIR / local_name).is_file() for _, local_name in RAPIDOCR_EN_FILES)
    rows.append((
        "OK" if r_ok else "WARN",
        "RapidOCR 英語モデル",
        "server/models/rapidocr_en (CPU高速)" if r_ok else "未配置 (setup.bat で自動取得)",
    ))

    d_ok = DICT_SQLITE_PATH.exists() and DICT_SQLITE_PATH.stat().st_size > 1024 * 1024
    rows.append((
        "OK" if d_ok else "MISSING",
        "統合辞書 dict.sqlite",
        f"{DICT_SQLITE_PATH.stat().st_size / 1024 / 1024:.1f} MB" if d_ok else "未構築",
    ))

    bin_ok = LLAMA_BIN_EXE.exists()
    gguf_path = MODELS_DIR / PLAMO_FILENAME
    gguf_ok = gguf_path.exists() or any(MODELS_DIR.glob("*plamo*.gguf"))
    rows.append((
        "OK" if bin_ok else "WARN",
        "llama-server",
        str(LLAMA_BIN_EXE.name) if bin_ok else "未配置 (Ollama/外部API翻訳への切替可)",
    ))
    rows.append((
        "OK" if gguf_ok else "WARN",
        "PLaMo 3 GGUF",
        gguf_path.name if gguf_path.exists() else ("配置済" if gguf_ok else "未配置"),
    ))

    ollama_exe = shutil.which("ollama")
    rows.append((
        "OK" if ollama_exe else "WARN",
        "Ollama CLI",
        ollama_exe if ollama_exe else "未検出 (導入例: winget install Ollama.Ollama / または設定ページで API 指定可)",
    ))

    nm_ok, nm_msg = _check_native_messaging_registered()
    rows.append(("OK" if nm_ok else "WARN", "自動起動 (Native Host)", nm_msg))

    for level, name, detail in rows:
        print(f"  [{level:7s}] {name:<24s}: {detail}")

    print("==========================================\n")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Manga Reading Assistant 環境セットアップ・診断")
    ap.add_argument("--check", action="store_true", help="変更を行わず現在の環境を診断表示する")
    ap.add_argument("--cpu", action="store_true", help="GPU があっても CPU 版 PyTorch / llama.cpp を使用")
    ap.add_argument("--skip-plamo", action="store_true", help="llama-server と PLaMo 3 GGUF の取得を省略")
    ap.add_argument("--skip-dict", action="store_true", help="dict.sqlite の取得・構築を省略")
    ap.add_argument("--no-kaikki", action="store_true", help="辞書構築時に Wiktionary (509MB) をスキップ")
    ap.add_argument("--dict-url", default="", help="ビルド済み dict.sqlite を直接取得する URL")
    ap.add_argument("--force", action="store_true", help="導入済み項目も上書き再取得・再構築")
    args = ap.parse_args()

    if args.check:
        return run_diagnostics()

    step_pytorch(force_cpu=args.cpu, force=args.force)
    step_requirements(force=args.force)
    step_yolo_onnx(force=args.force)
    step_surya_models(force=args.force)
    step_rapidocr_models(force=args.force)
    if not args.skip_plamo:
        step_llama_bin(force_cpu=args.cpu, force=args.force)
        step_plamo_model(force=args.force)
    if not args.skip_dict:
        step_dictionary(dict_url=args.dict_url, no_kaikki=args.no_kaikki, force=args.force)

    rc = run_diagnostics()
    print(
        "セットアップが完了しました！ 次の手順:\n"
        "  1. Chrome で chrome://extensions を開き「デベロッパーモード」を ON\n"
        "     「パッケージ化されていない拡張機能を読み込む」から extension フォルダを選択\n"
        "  2. サーバー自動起動を有効化するため install_autostart.bat を 1 回実行\n"
        "  3. (任意) 質問機能(LLM)を使う場合:\n"
        "     - Ollama を個別導入 (`winget install Ollama.Ollama` 等) して `ollama pull gemma4:e4b` (または gemma3:4b-it-qat)\n"
        "     - もしくは拡張機能「設定」ページ (⚙ 設定) から OpenAI / Gemini 互換 API を指定\n"
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
