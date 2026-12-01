# サードパーティ・ライセンス一覧 (Third-Party Licenses)

本リポジトリ内の自社コード（Chrome 拡張機能・バックエンド・統合スクリプト）は MIT License の下で公開されています（[LICENSE](./LICENSE)）。
セットアップ時および実行時に外部公式リポジトリから自動取得・利用される各モデル・バイナリ・辞書データは、それぞれの提供元ライセンスに従います。再配布や商用利用を行う場合は必ず各ライセンス条件をご確認ください。

| コンポーネント | 提供元 / リポジトリ | ライセンス | 導入方式・補足 |
|---|---|---|---|
| **PLaMo 3 Translate 0.8B GGUF** | Preferred Networks (`pfnet/plamo-3-translate-0.8b-GGUF`) | **PLaMo Community License** | `setup.bat` により Hugging Face から公式重みを直接取得。個人・非商用利用は無償、商用利用等は PLaMo Community License 条件に従うこと。 |
| **llama.cpp (`llama-server`)** | `ggml-org/llama.cpp` | **MIT License** | `setup.bat` により GitHub Releases から公式ビルドを取得し、実行最小ファイルのみ展開。 |
| **YOLOv8 Speech Bubble / Comic Text Detector** | `kitsumed/yolov8m_seg-speech-bubble`, `ogkalu/comic-text-segmenter-yolov8m`, `ultralytics` | **AGPL-3.0** (`ultralytics`) / 各モデル配布元条件 | `setup.bat` により Hugging Face から取得し ONNX へ変換。`ultralytics` ライブラリは AGPL-3.0 の対象。 |
| **Surya OCR (0.10.0)** | VikParuchuri (`surya-ocr`) | **GPL-3.0** (コード) / **Modified AI Pubs Open Rail-M** (重み・個人/研究用途制限あり) | 初回起動・解析時に Hugging Face (`vikp/surya_det3`, `vikp/surya_rec2`) から自動取得。 |
| **RapidOCR (`rapidocr_onnxruntime`)** | `RapidAI/RapidOCR` | **Apache-2.0 License** | `setup.bat` (`requirements.txt`) で取得。PP-OCRv4 ONNX モデルを同梱し、GPU なし CPU 環境での高速 OCR に使用。 |
| **Wiktionary (kaikki.org)** | `kaikki.org` / Wiktionary Contributors | **CC BY-SA 4.0** / **GFDL** | `setup.bat` 内辞書ビルダーが自動取得して `server/data/dict.sqlite` へ統合。 |
| **JMdict (`jmdict-simplified`)** | Electronic Dictionary Research and Development Group / `scriptin/jmdict-simplified` | **CC BY-SA 4.0** | 同上（ビルド時に `server/data/dict.sqlite` へ統合）。 |
| **CEFR-J Wordlist / Octanove Profile** | `openlanguageprofiles/olp-en-cefrj` (東京外国語大学 投野研究室 / Octanove) | **CC BY-SA 4.0** | 同上（語彙レベル判定に使用）。 |
| **NGSL 1.01 (en-ja)** | New General Service List (`koba-ninkigumi/ngsl`) | **CC BY-SA 4.0** | 同上（基本語彙・頻度ランクに使用）。 |
| **EJDict-hand** | `kujirahand/EJDict` | **Public Domain** | フォールバックおよび簡潔訳の参照用。 |
| **spaCy / `en_core_web_sm`** | Explosion AI | **MIT License** | `setup.bat` により PyPI / spaCy 公式から自動取得。 |
| **Ollama** *(任意)* | Ollama (`ollama/ollama`) | **MIT License** | アプリ側には同梱しません。利用時は各自でインストール（`winget install Ollama.Ollama` 等）または外部 API を設定してください。 |
