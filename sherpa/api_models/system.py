"""システム（実行構成・個人設定・接続テスト）の応答の型。"""
from __future__ import annotations

from pydantic import BaseModel


# ===== システム（sherpa/routers/system.py・routers/extras/） =====

class HealthSummaryResponse(BaseModel):
    """状態ドット用の最小サマリ（GET /health/summary）。"""
    status: str
    checked_at: str


class ConfigResponse(BaseModel):
    """現在の実行構成（GET /config）。"""
    agent: str
    label: str
    model: str


class ConstructChoice(BaseModel):
    """GET・PUT /settings の `constructs_available[]` 要素。`agent`/`codex_model_provider` は画面がそのまま PUT する設定値。"""
    id: str
    agent: str
    codex_model_provider: str | None
    label: str
    hint: str


class ModelChoiceInfo(BaseModel):
    """GET・PUT /settings の `ollama_url_choice` や GET・PUT /admin/settings の `model_catalog` のセルで使う選択肢の共通形。`allowed` が空でも `default` が非空のことがある。"""
    allowed: list[str]
    default: str


class OllamaUrlChoiceInfo(ModelChoiceInfo):
    """個人の Ollama 接続先の選択肢。`allowed` は許可ポリシーを満たす完全 URL のみ。`legacy` は現在の保存値が許可されていない場合だけ非 null。"""
    legacy: str | None


class SettingsResponse(BaseModel):
    """GET・PUT /settings（全キー常時存在）。

    モデル名・機能別プロバイダ・Web 検索の希望は個人設定に無い（モデルは管理者の使えるモデル一覧と選択中のクラウドプロバイダだけで決まり、Web 検索はチャットごとの希望だけで決まる）ため応答に含めない。
    """
    agent: str
    web_search_available: bool
    openai_key_set: bool
    # 接続先の種類（openai/azure/custom）とホスト名のみ（キー・パスは出さない）
    openai_endpoint_kind: str
    openai_base_url_host: str
    ollama_url: str | None
    # この環境で選べる実行構成（codex_openai / codex_ollama）
    codex_model_provider: str
    construct_id: str
    constructs_available: list[ConstructChoice]
    # 現在選択中のクラウドプロバイダ、と個人キー許可フラグ（既定 false）
    cloud_provider: str
    personal_api_keys_allowed: bool
    # 利用者本人による外部連携 API キー自己発行の許可（管理者設定・既定 false）
    user_api_keys_allowed: bool
    # 自己発行キーの1日あたり呼び出し上限（既定/上限・管理者統制）
    user_api_keys_daily_quota_default: int
    # 個人の Ollama 接続先 `<select>` の選択肢（allowed は完全 URL）
    ollama_url_choice: OllamaUrlChoiceInfo
    # チャット画面のクイック入力例。None＝未設定（フロントの組み込み既定を使う）、配列（空含む）＝管理者の明示設定（空＝非表示）
    chat_examples: list[str] | None


class SettingsTestResponse(BaseModel):
    """接続テスト結果（POST /settings/test）。全分岐で同じ4キー。"""
    ok: bool
    provider: str
    model: str
    detail: str | None


class AdminOllamaTestResponse(BaseModel):
    """管理画面の Ollama 接続テストの結果（POST /admin/settings/ollama-test）。"""
    ok: bool
    # 試した接続先（host:port だけ）
    host: str
    # 接続先で取得済みのモデル名
    models: list[str]
    # 使えるモデル一覧の Ollama のモデルのうち、接続先で取得されていないもの
    missing: list[str]
    # 道具の呼び出しが要る用途のモデルのうち、接続先が「対応していない」と答えたもの
    no_tools: list[str]
    detail: str
