"""
Chrome Native Messaging ホスト登録スクリプト (install_autostart.bat から実行)

Chrome / Edge / Brave の HKCU レジストリ (管理者権限不要) に
com.manga_assistant.launcher を登録し、拡張機能からのサーバー自動起動を有効化する。
"""

from __future__ import annotations

import json
import os
import re
import sys
import winreg
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
SERVER_DIR = Path(__file__).resolve().parent
EXT_DIR = ROOT_DIR / "extension"
HOST_NAME = "com.manga_assistant.launcher"
MANIFEST_PATH = SERVER_DIR / f"{HOST_NAME}.json"
HOST_BAT = SERVER_DIR / "native_host.bat"

BROWSER_REG_KEYS = [
    ("Google Chrome", r"Software\Google\Chrome\NativeMessagingHosts"),
    ("Microsoft Edge", r"Software\Microsoft\Edge\NativeMessagingHosts"),
    ("Brave", r"Software\BraveSoftware\Brave-Browser\NativeMessagingHosts"),
    ("Vivaldi", r"Software\Vivaldi\NativeMessagingHosts"),
    ("Chromium", r"Software\Chromium\NativeMessagingHosts"),
]


def _detect_extension_ids() -> list[str]:
    """ローカルの Chromium 系プロファイルから Manga Reading Assistant の拡張機能 ID を自動検出。"""
    local_app = Path(os.environ.get("LOCALAPPDATA", ""))
    if not local_app.exists():
        return []

    target_path = str(EXT_DIR.resolve()).lower()
    found: list[str] = []
    browser_dirs = [
        local_app / "Google" / "Chrome" / "User Data",
        local_app / "Microsoft" / "Edge" / "User Data",
        local_app / "BraveSoftware" / "Brave-Browser" / "User Data",
        local_app / "Vivaldi" / "User Data",
    ]
    for bdir in browser_dirs:
        if not bdir.exists():
            continue
        for pref_name in ("Preferences", "Secure Preferences"):
            for pref_file in bdir.glob(f"*/{pref_name}"):
                try:
                    data = json.loads(pref_file.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    continue
                settings = (data.get("extensions") or {}).get("settings") or {}
                for ext_id, info in settings.items():
                    if not isinstance(info, dict):
                        continue
                    p = str(info.get("path") or "").lower()
                    name = str((info.get("manifest") or {}).get("name") or "")
                    if p == target_path or (name == "Manga Reading Assistant" and "manga-assistant" in p):
                        if ext_id not in found:
                            found.append(ext_id)
    return found


def register(ext_ids: list[str]) -> None:
    manifest = {
        "name": HOST_NAME,
        "description": "Manga Reading Assistant local backend auto-launcher",
        "path": str(HOST_BAT.resolve()),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{eid}/" for eid in ext_ids],
    }
    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[ok] ホストマニフェスト生成: {MANIFEST_PATH}")
    print(f"     許可拡張ID: {', '.join(ext_ids)}")

    for bname, base_key in BROWSER_REG_KEYS:
        full_key = f"{base_key}\\{HOST_NAME}"
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, full_key) as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, str(MANIFEST_PATH.resolve()))
            print(f"[ok] レジストリ登録: {bname} (HKCU\\{full_key})")
        except Exception as e:
            print(f"[warn] {bname} 登録スキップ: {e}")


def main() -> None:
    ext_ids = [a.strip() for a in sys.argv[1:] if re.fullmatch(r"[a-p]{32}", a.strip())]
    if not ext_ids:
        ext_ids = _detect_extension_ids()

    if not ext_ids:
        print("ブラウザプロファイルから拡張機能 ID を自動検出できませんでした。")
        print("chrome://extensions を開き、「Manga Reading Assistant」に表示されている 32 文字の ID を入力してください。")
        entered = input("拡張機能 ID: ").strip()
        if not re.fullmatch(r"[a-p]{32}", entered):
            print("[error] 32文字の拡張機能 ID (a-p) ではありません。中止します。")
            sys.exit(1)
        ext_ids = [entered]

    register(ext_ids)
    print("\n完了！以降は start_server.bat を開かなくても Alt+Q でサーバーが自動起動します。")
    print("（※拡張機能の設定を反映するため chrome://extensions で一度再読み込みしてください）")


if __name__ == "__main__":
    main()
