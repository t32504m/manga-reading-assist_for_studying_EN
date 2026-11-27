# Manga Reading Assistant

英語漫画を読みながら、ブラウザ上で吹き出し・テキスト検出、OCR、CEFR レベル別の語彙・イディオム・句動詞・コロケーション・文法解説、オンデマンド翻訳、LLM への質問を行える Chrome (MV3) 拡張機能 + ローカル FastAPI バックエンドです。

## 主な特徴

- **高速ローカル検出 & OCR**: YOLO (ONNX Runtime CPU) + Surya OCR による文字抽出に加え、難読な装飾文字・白フチ文字向けに `🤖 VLM` 再読取・`✎ 編集`・`CLINNING -> CUNNING` 等の辞書照合 OCR 補正に対応
- **選べる検出枠の色・スタイル**: クラシックなオレンジのほか、モード別カラー・ブルー・エメラルド・目立たない点線無色・極薄点線をポップアップや設定画面から即座に切替可能
- **イディオム・コロケーションの一塊抽出**: `in plain sight` / `dead end` / `out of the blue` 等や辞書から自動抽出した約 9,000 件の常用熟語を 1 つの意味単位として優先抽出し、コロケーション構成語には `🔗` 関連表示を付与して単語単位の誤学習を防止
- **LLM を使わない即時・決定的な英語解析**: spaCy + 統合オフライン辞書 (`dict.sqlite`: Wiktionary / JMdict / NGSL / EJDict / 精選句動詞・イディオム / CEFR-J・Octanove) により、クリック直後に単語・句動詞・コロケーション・文法ポイントを瞬時に表示
- **自由に選べる LLM・API 対応 + 導入ガイド内蔵**: 設定画面 (`⚙ 設定`) から **Ollama（ローカル）** や **OpenAI 互換 API**（OpenAI / Google Gemini / Anthropic Claude / Groq / DeepSeek / OpenRouter / LM Studio）を自由に切り替え可能。未設定で LLM ボタンを押した場合は、必要な導入手順・コマンド・設定画面リンクをその場で自動案内します

### LLM が必要な機能 / 不要な機能

| 分類 | 機能 |
|---|---|
| **LLM 不要（すぐ使える）** | 吹き出し・テキスト検出、Surya OCR、単語・句動詞・イディオム・コロケーション・文法解析、クリック即対訳、単体辞書 & 派生語ツリー、音声読み上げ (TTS)、PLaMo 3 ローカル全文翻訳 |
| **LLM / API 設定が必要** | **`質問 (LLM)`**（ニュアンス質問・対話）、**`🤖 VLM`**（装飾文字の画像読取）、**`✨ 例文を作成`**（辞書画面での例文生成）、Ollama / API 経由の全文翻訳 |

> 詳しいモデル選び・API キー設定・無料枠の使い方は **[LLM・API セットアップガイド (docs/LLM_SETUP.md)](./docs/LLM_SETUP.md)** をご覧ください。
- **起動準備中の待機表示 & Chrome Native Messaging 自動起動**: `Alt+Q` を押すだけでバックエンドを自動起動。Surya OCR 読込中に枠をクリックした場合も、ポップアップ内で経過秒・準備ステージをリアルタイム表示
- **単語・表現メモ帳 & 既知語管理**: 保存した語彙の復習・CSV エクスポート・既知語のワンクリック非表示に対応

---

## コンポーネント別の導入方式 (自動 vs 個別)

ライセンスとダウンロード負荷の観点から、次のように **「`setup.bat` で公式から自動取得するもの」** と **「任意で個別導入（または API 指定）するもの」** に切り分けています。

| コンポーネント | 導入方式 | 取得元 / 備考 |
|---|---|---|
| **Python 環境 (`server/venv`) & 依存** | **`setup.bat` 自動導入** | PyTorch (NVIDIA GPU 検出時 CUDA 12.4 / 非検出時 CPU) + spaCy `en_core_web_sm` + 各種パッケージ |
| **吹き出し・テキスト検出 (YOLO ONNX)** | **`setup.bat` 自動取得 & 変換** | Hugging Face から取得して `yolo_bubble.onnx` / `yolo_text.onnx` を生成 |
| **翻訳エンジン (PLaMo 3 0.8B + `llama-server`)** | **`setup.bat` 自動取得** | `ggml-org/llama.cpp` 公式ビルド + `pfnet/plamo-3-translate-0.8b-GGUF`（`--skip-plamo` で省略可） |
| **統合オフライン辞書 (`dict.sqlite`)** | **`setup.bat` 自動取得・構築** | Wiktionary / JMdict / CEFR-J / NGSL 等から初回構築（`--skip-dict` で省略可） |
| **文字認識 (Surya OCR 0.10.0)** | **初回起動時に自動取得** | 初回バックエンド起動時に Hugging Face から自動ダウンロード |
| **質問・VLM 用 LLM (Ollama / 外部 API)** | **任意・個別インストール (または API キー設定)** | ローカル LLM を使う場合のみユーザー側で [Ollama](https://ollama.com/)（`winget install Ollama.Ollama` 等）を導入。OpenAI / Gemini API 等だけ使う場合は不要 |

> 詳細な各サードパーティのライセンス条項は [THIRD_PARTY_LICENSES.md](./THIRD_PARTY_LICENSES.md) をご覧ください。

---

## 動作環境

- **OS**: Windows 10 / Windows 11 (x64)
- **Python**: 3.10 〜 3.12（`setup.bat` 用）
- **ブラウザ**: Google Chrome / Microsoft Edge / Brave 等 Chromium 系ブラウザ
- **ハードウェア**: NVIDIA GPU 推奨（Surya OCR 高速化。未搭載の CPU 環境や `--cpu` でも動作可）

---

## セットアップ手順 (Windows)

### 1. バックエンド・モデル・辞書の一括導入

リポジトリ直下の `setup.bat` を実行します（仮想環境作成、GPU/CPU 判別、モデル・辞書構築まで自動実行します）。

```bat
setup.bat
```

主なオプション:
- `setup.bat --cpu` : CPU 専用構成でセットアップ
- `setup.bat --skip-plamo` : PLaMo 3 を使わず Ollama / 外部 API 翻訳のみ使う場合に省略
- `setup.bat --check` : 変更を行わず導入状況だけ診断

> 初回セットアップ時、辞書・モデル等のダウンロードに数分〜十数分かかる場合があります（中断しても再実行すれば未導入箇所から再開できます）。

### 2. Chrome 拡張機能の読み込み

1. Chrome で `chrome://extensions` を開く
2. 右上の **「デベロッパーモード」** を ON にする
3. **「パッケージ化されていない拡張機能を読み込む」** → このフォルダ内の `extension` フォルダを選択

### 3. ワンキー自動起動の登録（推奨）

リポジトリ直下の `install_autostart.bat` を 1 回実行します（管理者権限不要・Chrome/Edge 等の拡張機能 ID を自動検出して Native Messaging を登録します）。

```bat
install_autostart.bat
```

登録後、`chrome://extensions` で拡張機能を一度「再読み込み (更新ボタン)」してください。以降は `start_server.bat` を手動起動しなくても `Alt+Q` で自動起動します。

---

## LLM・翻訳モデルの設定方法 (`⚙ 設定` ページ)

拡張機能ポップアップ右上の **「⚙ 設定」**（または拡張機能アイコン右クリック → **「オプション」**）から設定ページを開けます。設定は `server/config.json` に永続保存されます（`.gitignore` 対象・非公開）。

> **Ollama や API が未導入の状態で `質問 (LLM)`・`🤖 VLM`・`✨ 例文を作成` を押した場合**も、原因に応じた導入手順・コピー可能なコマンド・設定画面を開くボタンがそのまま画面内に表示されます。詳細な導入方法は **[docs/LLM_SETUP.md](./docs/LLM_SETUP.md)** を参照してください。

### A. ローカル Ollama を使う場合（無料・PC内完結）
1. [Ollama](https://ollama.com/) をインストールし、使いたいモデルを取得します（例: `winget install Ollama.Ollama` 後に `ollama pull gemma4:e4b` または `ollama pull gemma3:4b-it-qat`）。
2. 設定ページで **「Ollama (ローカル LLM)」** を選び、**「モデル一覧を取得」** を押すとプルダウン（または手入力）から質問用・VLM 用・翻訳用モデルを個別に好きなモデルへ変更できます。

### B. 外部 / ローカル OpenAI 互換 API を使う場合
1. 設定ページで **「OpenAI 互換 API」** を選び、プリセット（**OpenAI** / **Google Gemini** / **Anthropic Claude** / **Groq** / **DeepSeek** / **OpenRouter** / **LM Studio**）または任意のベース URL と API キーを入力します（Google Gemini 等は無料枠でも利用できます）。
2. 「モデル一覧を取得」または手入力で好きなモデルを指定し、**「接続テスト」** で疎通確認後、**「設定を保存」** を押します。
3. 同様に「3. 全文翻訳エンジン」も PLaMo 3 ローカル / Ollama / OpenAI 互換 API から選べます。

---

## 使い方・ショートカットキー

| キー | 動作 |
|---|---|
| **`Alt+Q`** | 現在の画面を解析して枠を表示（未起動時は自動起動） |
| **`Alt+S`** | ドラッグで任意の矩形範囲を直接選択して文字解析（枠なしセリフ向け） |
| **`Alt+D`** | 検出モードを **吹き出しのみ (オレンジ枠)** ⇔ **全テキスト・枠外含む (青枠)** に切替 |
| **`Alt+W` / `Esc`** | 表示中のオーバーレイやポップアップを消去 |

> - サーバー起動準備中に枠をクリックした場合も、ポップアップ内で準備ステージと経過秒数を自動表示し、準備完了後にそのまま解析結果を表示します。
> - LLM への質問実行中は、経過秒数の表示と赤い **「■ 停止」** ボタンでいつでも中断できます。
> - ホットキーは `chrome://extensions/shortcuts` から変更できます。

---

## 単体英単語辞書・派生語ツリー (`📖 辞書・ツリー` / `🌳`)

拡張機能ポップアップの **「📖 辞書・ツリー」** ボタン、漫画上の単語ポップアップや保存一覧の各単語横にある **「🌳」** ボタンから単体の英単語辞書・派生語ツリー画面を開けます。

- **インクリメンタル検索 & 未収録語補完**: 前方一致サジェストのほか、見当たらない語（例: `precedention`）では近い語候補と推定ファミリーツリーを表示します。
- **品詞別の意味・IPA 発音・読み上げ**: 動詞・名詞・形容詞などの品詞別に意味を整理し、US / UK の IPA 発音表記と通常／ゆっくり (`0.72x`) 音声読み上げに対応しています。
- **派生語・関連語ファミリーツリー**: Wiktionary の派生・関連リンクと接辞規則から派生関係（品詞・接頭辞・接尾辞・CEFR・発音・意味）をツリー表示し、ノードクリックで関連語へすぐ移動できます。
- **関連表現 & オンデマンド例文生成**: その単語を含む句動詞・イディオム・コロケーション一覧に加え、設定済み LLM で標準／漫画調／派生語比較の例文を作成（経過秒数表示・`■ 停止` 中断対応）できます。
- **常用熟語の自動拡充**: Wiktionary・JMdict・EJDict・語彙頻度から常用イディオム／複合表現（約 9,000 件）を辞書ビルド時に自動抽出し、手作業登録に頼らず熟語単位で学習できるようにしています。

---

## 配布用クリーン ZIP の作成（開発者向け）

個人環境のファイル・テスト画像・大容量モデル・仮想環境・API キー入り `server/config.json` を除外したクリーンな配布用アーカイブを作成するには以下を実行します:

```bat
server\venv\Scripts\python.exe scripts\build_release.py
```

`dist/manga-assistant-v<version>-win.zip` が生成されます（`--dry-run` で対象ファイル一覧のみ事前確認可能）。

---

## トラブルシューティング

- **`Alt+Q` で自動起動しない**: `install_autostart.bat` 実行後に `chrome://extensions` で拡張機能を再読み込みしたか確認してください。手動確認は `start_server.bat` で起動できます。
- **環境の状態を詳しく確認したい**: `setup.bat --check` で Python・PyTorch・ONNX・辞書・PLaMo・Ollama・Native Messaging の状態を一括表示できます。
- **OCR が装飾文字で崩れる**: ポップアップ内の **「🤖 VLM」** ボタン（視覚対応 LLM 使用）または **「✎ 編集」** でその場で修正・再解析できます。

---

## ライセンス

- 本体コード: [MIT License](./LICENSE)
- 同梱対象外の外部モデル・辞書・バイナリ: [THIRD_PARTY_LICENSES.md](./THIRD_PARTY_LICENSES.md)
