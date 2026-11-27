"""
タスク B: 無料オープンソース辞書・語彙レベル表のダウンロードスクリプト

取得対象 (すべて無料・機械可読・server/dict_sources/ へ保存、gitignore 対象):
  1. JMdict (scriptin/jmdict-simplified 最新英語JSON版, ~11MB)
  2. CEFR-J Wordlist v1.5 (A1〜B2) + Octanove Vocabulary Profile (C1〜C2)
  3. NGSL 1.01 (en-ja CSV)
  4. Wiktionary English (kaikki.org JSONL.gz, ~509MB) — --with-kaikki または既定で取得
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import requests

SERVER_DIR = Path(__file__).resolve().parent.parent
SOURCES_DIR = SERVER_DIR / "dict_sources"

STATIC_SOURCES = {
    "cefrj-vocabulary-profile-1.5.csv": (
        "https://raw.githubusercontent.com/openlanguageprofiles/olp-en-cefrj/master/cefrj-vocabulary-profile-1.5.csv"
    ),
    "octanove-vocabulary-profile-c1c2-1.0.csv": (
        "https://raw.githubusercontent.com/openlanguageprofiles/olp-en-cefrj/master/octanove-vocabulary-profile-c1c2-1.0.csv"
    ),
    "NGSL-1.01_en_ja.csv": (
        "https://raw.githubusercontent.com/koba-ninkigumi/ngsl/master/NGSL-1.01_en_ja.csv"
    ),
}

KAIKKI_FILENAME = "kaikki.org-dictionary-English.jsonl.gz"
KAIKKI_URL = "https://kaikki.org/dictionary/English/kaikki.org-dictionary-English.jsonl.gz"


def download_file(url: str, dest: Path, force: bool = False) -> Path:
    if dest.exists() and dest.stat().st_size > 0 and not force:
        print(f"[skip] 既存: {dest.name} ({dest.stat().st_size / 1024 / 1024:.2f} MB)")
        return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    print(f"[download] {dest.name} <- {url}")
    with requests.get(url, stream=True, timeout=60, headers={"User-Agent": "manga-assistant/0.4"}) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        last_pct = -1
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 256):
                if chunk:
                    f.write(chunk)
                    done += len(chunk)
                    if total > 0:
                        pct = int(done * 100 / total)
                        if pct >= last_pct + 10:
                            print(f"  ... {pct}% ({done / 1024 / 1024:.1f}/{total / 1024 / 1024:.1f} MB)")
                            last_pct = pct
    tmp.replace(dest)
    print(f"[done] {dest.name} ({dest.stat().st_size / 1024 / 1024:.2f} MB)")
    return dest


def fetch_jmdict(force: bool = False) -> Path:
    existing = sorted(SOURCES_DIR.glob("jmdict-eng-*.json.zip"))
    existing = [p for p in existing if "common" not in p.name and "examples" not in p.name]
    if existing and not force:
        p = existing[-1]
        print(f"[skip] 既存 JMdict: {p.name} ({p.stat().st_size / 1024 / 1024:.2f} MB)")
        return p

    r = requests.get(
        "https://api.github.com/repos/scriptin/jmdict-simplified/releases/latest",
        headers={"User-Agent": "manga-assistant/0.4"},
        timeout=20,
    )
    r.raise_for_status()
    rel = r.json()
    for a in rel.get("assets", []):
        name = a["name"]
        if name.startswith("jmdict-eng-") and name.endswith(".json.zip") and "common" not in name and "examples" not in name:
            return download_file(a["browser_download_url"], SOURCES_DIR / name, force=force)
    raise RuntimeError("jmdict-eng-*.json.zip が最新リリースに見つかりません")


def main() -> None:
    ap = argparse.ArgumentParser(description="辞書・語彙リスト原データのダウンロード")
    ap.add_argument("--no-kaikki", action="store_true", help="kaikki.org (509MB) をスキップ")
    ap.add_argument("--force", action="store_true", help="既存ファイルを上書き再取得")
    args = ap.parse_args()

    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    for fname, url in STATIC_SOURCES.items():
        download_file(url, SOURCES_DIR / fname, force=args.force)

    fetch_jmdict(force=args.force)

    if not args.no_kaikki:
        download_file(KAIKKI_URL, SOURCES_DIR / KAIKKI_FILENAME, force=args.force)

    print("[complete] ダウンロード完了:", SOURCES_DIR)


if __name__ == "__main__":
    main()
