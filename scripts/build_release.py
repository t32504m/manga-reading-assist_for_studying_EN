"""
配布用クリーン ZIP パッケージ生成スクリプト (dist/manga-assistant-v{version}-win.zip)

個人PC内のテスト用著作物画像・巨大モデル・仮想環境・ログ・PC固有設定を確実に除外し、
ソースコードとセットアップスクリプト・拡張機能のみを clean にパッケージングする。

実行:
  server/venv/Scripts/python.exe scripts/build_release.py
  server/venv/Scripts/python.exe scripts/build_release.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
EXT_DIR = ROOT_DIR / "extension"
SERVER_DIR = ROOT_DIR / "server"
DIST_DIR = ROOT_DIR / "dist"

ALLOWED_ROOT_FILES = (
    "README.md",
    "LICENSE",
    "THIRD_PARTY_LICENSES.md",
    ".gitattributes",
    "setup.bat",
    "install_autostart.bat",
    "start_server.bat",
)

ALLOWED_SERVER_NON_PY = (
    "requirements.txt",
    "find_venv.bat",
    "native_host.bat",
    "config.example.json",
)

ALLOWED_SERVER_DATA_FILES = (
    "phrasal_verbs.tsv",
    "collocations.tsv",
    "idioms_curated.tsv",
)

FORBIDDEN_EXACT_OR_PARTS = (
    "テスト画像",
    "test_images/",
    "/venv/",
    "/.venv_dir",
    "/.stage/",
    "/models/",
    "/bin/",
    "/dict_sources/",
    "/dict.sqlite",
    "/ejdict.tsv",
    "/config.json",
    "com.manga_assistant.launcher.json",
    "/server.log",
    "/server.pid",
    ".launcher.lock",
    "_diag",
    "/eval/",
    "反省点",
    "引き継ぎメモ",
    "要件定義書",
    "語彙フィルタ設計",
    "__pycache__",
    ".git/",
)

FORBIDDEN_SUFFIXES = (".pyc", ".pyo", ".pt", ".onnx", ".gguf")


def collect_release_files() -> list[tuple[Path, str]]:
    """(実ファイルパス, ZIP内相対パス) のソート済みリストを返す。"""
    entries: list[tuple[Path, str]] = []

    for name in ALLOWED_ROOT_FILES:
        p = ROOT_DIR / name
        if not p.is_file():
            raise FileNotFoundError(f"必須ルートファイルが見つかりません: {p}")
        entries.append((p, name))

    docs_dir = ROOT_DIR / "docs"
    if docs_dir.is_dir():
        for p in sorted(docs_dir.glob("*.md")):
            entries.append((p, p.relative_to(ROOT_DIR).as_posix()))

    for p in sorted(EXT_DIR.rglob("*")):
        if p.is_file():
            rel = p.relative_to(ROOT_DIR).as_posix()
            entries.append((p, rel))

    for p in sorted(SERVER_DIR.glob("*.py")):
        if p.name.startswith("_diag"):
            continue
        entries.append((p, p.relative_to(ROOT_DIR).as_posix()))

    for name in ALLOWED_SERVER_NON_PY:
        p = SERVER_DIR / name
        if not p.is_file():
            raise FileNotFoundError(f"必須 server ファイルが見つかりません: {p}")
        entries.append((p, p.relative_to(ROOT_DIR).as_posix()))

    dict_dir = SERVER_DIR / "dict"
    for p in sorted(dict_dir.glob("*.py")):
        entries.append((p, p.relative_to(ROOT_DIR).as_posix()))

    for name in ALLOWED_SERVER_DATA_FILES:
        p = SERVER_DIR / "data" / name
        if not p.is_file():
            raise FileNotFoundError(f"必須辞書TSVが見つかりません: {p}")
        entries.append((p, p.relative_to(ROOT_DIR).as_posix()))

    return entries


def validate_arcnames(arcnames: list[str]) -> list[str]:
    """禁止ファイル・個人情報・巨大バイナリが 1 件でも混入していればエラー一覧を返す。"""
    violations: list[str] = []
    for arc in arcnames:
        norm = "/" + arc.replace("\\", "/").lstrip("/")
        low = norm.lower()
        for pat in FORBIDDEN_EXACT_OR_PARTS:
            if pat.lower() in low:
                violations.append(f"{arc} (禁止パターン: {pat})")
        for suf in FORBIDDEN_SUFFIXES:
            if low.endswith(suf):
                violations.append(f"{arc} (禁止拡張子: {suf})")
    return violations


def build_zip(*, out_path: Path | None = None, dry_run: bool = False) -> Path:
    manifest = json.loads((EXT_DIR / "manifest.json").read_text(encoding="utf-8"))
    version = str(manifest.get("version") or "0.0.0").strip()
    archive_prefix = "manga-assistant"
    target = out_path or (DIST_DIR / f"manga-assistant-v{version}-win.zip")

    entries = collect_release_files()
    arcnames = [f"{archive_prefix}/{rel}" for _, rel in entries]
    violations = validate_arcnames(arcnames)
    for src, rel in entries:
        if rel.lower().endswith(".bat") and b"\n" in src.read_bytes().replace(b"\r\n", b""):
            violations.append(f"{archive_prefix}/{rel} (.bat に LF 改行が含まれています)")
    if violations:
        raise RuntimeError("配布ファイル検証に失敗しました:\n  - " + "\n  - ".join(violations))

    if dry_run:
        print(f"[dry-run] {target} ({len(entries)} ファイル):")
        for _, rel in entries:
            print(f"  {archive_prefix}/{rel}")
        return target

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_target = target.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp_target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for src, rel in entries:
            zf.write(src, arcname=f"{archive_prefix}/{rel}")

    # 生成済み ZIP を再読み込みして厳密検証
    try:
        with zipfile.ZipFile(tmp_target, "r") as zf:
            names_in_zip = zf.namelist()
            zip_violations = validate_arcnames(names_in_zip)
            for name in names_in_zip:
                if name.lower().endswith(".bat") and b"\n" in zf.read(name).replace(b"\r\n", b""):
                    zip_violations.append(f"{name} (.bat に LF 改行が含まれています)")
        if zip_violations:
            raise RuntimeError("ZIP内自己検証に失敗しました:\n  - " + "\n  - ".join(zip_violations))
        tmp_target.replace(target)
    except Exception:
        tmp_target.unlink(missing_ok=True)
        raise

    size_kb = target.stat().st_size / 1024.0
    print(f"[ok] 配布 ZIP を作成しました: {target} ({len(entries)} ファイル, {size_kb:.1f} KB)")
    return target


def main() -> int:
    ap = argparse.ArgumentParser(description="配布用クリーン ZIP パッケージ生成")
    ap.add_argument("--dry-run", action="store_true", help="ZIP を生成せず対象ファイル一覧のみ確認")
    ap.add_argument("--out", default="", help="出力 ZIP ファイルパス")
    args = ap.parse_args()

    out = Path(args.out) if args.out else None
    build_zip(out_path=out, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
