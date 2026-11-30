"""
Windows MAX_PATH (260文字制限) 回避のための仮想環境パス解決モジュール。

標準ライブラリのみを使用し、setup.bat 実行時のシステム Python からも
venv 内の Python からも安全にインポート・実行できる。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
MARKER_NAME = ".venv_dir"
MAX_SAFE_VENV_LEN = 75


def is_windows_long_path_enabled() -> bool:
    """Windows の LongPathsEnabled が有効か判定する（非 Windows は常に True）。"""
    if os.name != "nt":
        return True
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\FileSystem",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "LongPathsEnabled")
            return int(val) == 1
    except Exception:
        return False


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def short_venv_dir(server_dir: Path) -> Path:
    """server_dir 固有の短縮仮想環境パス (%USERPROFILE%\\.mra\\v-<hash>) を返す。"""
    norm = os.path.normcase(str(server_dir.resolve()))
    digest8 = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:8]
    return Path.home() / ".mra" / f"v-{digest8}"


def _read_marker(server_dir: Path) -> Path | None:
    marker = server_dir / MARKER_NAME
    if not marker.is_file():
        return None
    try:
        raw = marker.read_text(encoding="utf-8-sig").splitlines()[0].strip()
    except Exception:
        return None
    return Path(raw) if raw else None


def resolve_existing_venv(server_dir: Path = SERVER_DIR) -> Path:
    """既存の仮想環境パスを返す（.venv_dir 優先、未配置時は server/venv）。"""
    configured = _read_marker(server_dir)
    if configured is not None and _venv_python(configured).is_file():
        return configured
    return server_dir / "venv"


def _has_complete_heavy_packages(venv_dir: Path) -> bool:
    site_packages = venv_dir / "Lib" / "site-packages"
    return (
        (site_packages / "transformers" / "__init__.py").is_file()
        and (site_packages / "surya").is_dir()
    )


def prepare_setup_venv(server_dir: Path = SERVER_DIR) -> Path:
    """setup.bat 用に仮想環境パスを決定し、必要なら .venv_dir を書き出す。"""
    marker = server_dir / MARKER_NAME
    configured = _read_marker(server_dir)
    if configured is not None and _venv_python(configured).is_file():
        return configured

    default_venv = server_dir / "venv"
    needs_short = (
        os.name == "nt"
        and not is_windows_long_path_enabled()
        and len(str(default_venv)) > MAX_SAFE_VENV_LEN
    )

    if not needs_short:
        marker.unlink(missing_ok=True)
        return default_venv

    if _has_complete_heavy_packages(default_venv) and len(str(default_venv)) <= 95:
        marker.unlink(missing_ok=True)
        return default_venv

    target = short_venv_dir(server_dir)
    if default_venv.exists():
        shutil.rmtree(default_venv, ignore_errors=True)

    target.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(str(target), encoding="utf-8")
    print(f"[setup] Windows の 260 文字パス上限を回避するため、仮想環境を短縮パスへ配置します: {target}")
    return target


def main() -> int:
    ap = argparse.ArgumentParser(description="仮想環境パス解決ユーティリティ")
    ap.add_argument("--prepare", action="store_true", help="setup 用に仮想環境パスを決定・設定する")
    ap.add_argument("--print-only", action="store_true", help="現在の解決済み仮想環境パスのみ出力する")
    args = ap.parse_args()

    if args.prepare:
        target = prepare_setup_venv(SERVER_DIR)
        if args.print_only:
            print(target)
        return 0

    print(resolve_existing_venv(SERVER_DIR))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
