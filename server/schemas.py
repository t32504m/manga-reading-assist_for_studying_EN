from pydantic import BaseModel, Field


class AnalyzeRequest(BaseModel):
    image: str          # data URL ("data:image/png;base64,...") または生のbase64
    include_crops: bool = True
    mode: str = "bubble"   # "bubble" | "text"
    conf: float = 0.35


# ---- Phase 2 ----

class WordsRequest(BaseModel):
    crop: str              # テキスト領域の切り抜き画像 (または rect 指定時はフルスクリーン画像)
    region_id: int | None = 0
    min_level: str = "B1"  # "ALL" | "A1" | "A2" | "B1" | "B2" | "C1" | "C2"
    rect: dict[str, float] | None = None  # ドラッグ選択用: 正規化座標 {x, y, w, h} (0.0..1.0)
    show_basic_grammar: bool | None = None


class LookupRequest(BaseModel):
    word: str
    context: str = ""


class AnalyzeTextRequest(BaseModel):
    text: str
    min_level: str = "B1"
    region_id: int | None = 0
    show_basic_grammar: bool | None = None


# ---- オンデマンド翻訳 (PLaMo 3 Translate) ----

class TranslateRequest(BaseModel):
    text: str
    context: str = ""
    form: str = "plain"          # "plain" (常体・漫画口語向き) | "polite" (敬体)
    target_lang: str = "ja"      # "ja" | "ja-easy" 等
    glossary: dict[str, str] | None = None
    region_id: int | None = 0


# ---- オンデマンド質問・ニュアンス解説 (Ollama 汎用LLM) ----

class AskRequest(BaseModel):
    text: str
    question: str = ""
    context: str = ""
    translation: str = ""
    history: list[dict[str, str]] = Field(default_factory=list)
    region_id: int | None = 0
    request_id: str | None = None


class AskCancelRequest(BaseModel):
    request_id: str


class ServerConfigRequest(BaseModel):
    idle_timeout_min: int | None = None   # 0 で自動終了無効
    ocr_engine: str | None = None         # "auto" | "rapidocr" | "surya"
    llm: "LlmConfigPatch | None" = None
    translator: "TranslatorConfigPatch | None" = None


class LlmConfigPatch(BaseModel):
    provider: str | None = None              # "ollama" | "openai_compat" | "disabled"
    ollama_url: str | None = None
    ollama_autostart: bool | None = None
    ollama_keep_alive: str | None = None
    ask_model: str | None = None
    vlm_model: str | None = None
    openai_base_url: str | None = None
    openai_api_key: str | None = None
    openai_ask_model: str | None = None
    openai_vlm_model: str | None = None
    clear_openai_api_key: bool = False


class TranslatorConfigPatch(BaseModel):
    provider: str | None = None              # "plamo_local" | "ollama" | "openai_compat"
    plamo_model_path: str | None = None
    llama_server_bin: str | None = None
    llama_server_url: str | None = None
    llama_autostart: bool | None = None
    llm_model: str | None = None


class LlmModelsRequest(BaseModel):
    provider: str | None = None
    base_url: str | None = None
    api_key: str | None = None


class LlmTestRequest(BaseModel):
    provider: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None


class DictExamplesRequest(BaseModel):
    word: str
    pos: str | None = ""
    family_words: list[str] | None = None
    style: str = "standard"  # "standard" | "casual" | "compare"
    request_id: str | None = None
