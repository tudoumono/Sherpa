"""管理者の全体設定の表示（GET・PUT /admin/settings）が集める型。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from sherpa.schemas_embed import EmbedDimInfo, EmbedProviderInfo, EmbedRangeInfo
from sherpa.schemas_ingest import OcrInfo, RagLlmRenderInfo

from . import system


# ---- 管理者:全体設定 ----

class CloudInfo(BaseModel):
    """クラウド AI プロバイダの中央設定。"""
    provider: str
    # `provider` は既定 openai への読み替え込みの実効値。`provider_raw` は生の保存値（未選択＝一度も PUT されていなければ null）
    provider_raw: str | None
    providers: list[str]
    personal_api_keys_allowed: bool
    openai_key_set: bool
    ollama_url: str
    # 保存済みの `cloud_provider` が閉じたプロバイダ（gemini/bedrock）のときだけその名前。それ以外は null
    retired_provider: str | None
    personal_keys_in_use_count: int
    web_search_allowed: bool


class ExtKeysDailyQuotaDefaultInfo(BaseModel):
    """自己発行キーの1日あたり呼び出し上限（`configured`=管理者の生値・`effective`=実際に適用される値・`default`=組み込みの既定値）。"""
    configured: int | None
    effective: int
    default: int


class ExtKeysResearchProviderInfo(BaseModel):
    """既定の提供元の設定（Codex 調査の接続先）。`configured`=管理者の生値・`effective`=実際に適用される値・`default`=組み込みの既定値（Codex の接続先は自動選択＝"auto"）。"""
    configured: str | None
    effective: str
    default: str


class ExtKeysAdminInfo(BaseModel):
    """外部連携 API キーの自己発行の許可。`self_issued_active_count` は OFF にする前の確認用の件数（失効済み/期限切れは含まない）。"""
    user_api_keys_allowed: bool
    user_api_keys_permissions: list[str]
    self_issued_active_count: int
    daily_quota_default: ExtKeysDailyQuotaDefaultInfo
    codex_default_model_provider: ExtKeysResearchProviderInfo


class OpenaiEndpointConfigured(BaseModel):
    """`openai_endpoint.configured`（管理者が保存した生値・未設定なら null）。"""
    kind: str | None
    base_url: str | None
    auth_header: str | None
    api_version: str | None


class OpenaiEndpointEffective(BaseModel):
    """`openai_endpoint.effective`（解決結果）。"""
    kind: str
    base_url: str
    auth_header: str
    api_version: str


class OpenaiEndpointInfo(BaseModel):
    """OpenAI 互換 API の接続先（本家／Azure OpenAI／その他 OpenAI 互換）。"""
    configured: OpenaiEndpointConfigured
    effective: OpenaiEndpointEffective
    kinds: list[str]
    auth_headers: list[str]


class ArmsInfo(BaseModel):
    known: list[str]
    enabled: list[str]
    configured: list[str] | None
    env_default: list[str]
    available: dict[str, bool]


class LibreofficeInfo(BaseModel):
    available: bool
    version: str | None


class OfficeComInfo(BaseModel):
    configured_url: bool
    mode: str
    powershell: bool
    available: bool
    versions: dict[str, Any] | None


class RequiredToolInfo(BaseModel):
    id: str
    label: str
    installed: bool
    version: str | None = None
    used_by: list[str]
    how_to_install: str
    detail: str | None = None


class LegacyBackendInfo(BaseModel):
    configured: str | None
    effective: str
    default: str
    options: list[str]
    libreoffice: LibreofficeInfo
    office_com: OfficeComInfo


class VlmInfo(BaseModel):
    configured: dict[str, Any] | None
    effective: dict[str, Any]
    default: dict[str, Any]
    available: bool
    providers: list[str]
    openai_key_present: bool


class OllamaAllowlistInfo(BaseModel):
    configured: list[str] | None
    effective: list[str]


class WebhookAllowlistInfo(BaseModel):
    """Webhook 宛先の許可リスト（`configured`=管理者の生値・`effective`=実際に許可される非 loopback の host:port）。"""
    configured: list[str] | None
    effective: list[str]


class LogSettingInfo(BaseModel):
    configured: int | None
    effective: int
    default: int
    min: int
    max: int


class CodexSessionRetentionInfo(BaseModel):
    """`configured`=管理者が保存した生値（未設定なら null）、`effective`=実効値、`default`=未設定時の既定日数（`0` は明示設定時のみ「無制限」）。"""
    configured: int | None
    effective: int
    default: int


class ChatExamplesAdminInfo(BaseModel):
    """チャット画面のクイック入力例。`configured`=保存されている生値（未設定なら null）、`effective`=実際に表示される内容（非表示なら空リスト）、`default`=組み込み既定4例。"""
    configured: dict[str, Any] | None
    effective: list[str]
    default: list[str]
    max_items: int
    max_item_length: int


class ModelCatalogAdminInfo(BaseModel):
    """GET・PUT /admin/settings の `model_catalog`。`configured`=管理者が保存した生値（未設定なら null）、`effective`=組み込み既定に管理者設定を重ねた解決結果（プロバイダ→用途→セル）。"""
    configured: dict[str, dict[str, system.ModelChoiceInfo]] | None
    effective: dict[str, dict[str, system.ModelChoiceInfo]]
    # 組み込み既定のみの解決結果（セルの値が既定と異なるかの判定基準）
    builtin: dict[str, dict[str, system.ModelChoiceInfo]]
    providers: list[str]
    usages: list[str]


class DepthProfileBaseInfo(BaseModel):
    """調べる深さの整数系基準値1項目（標準時の値）。`configured`=管理者が保存した生値（未設定なら null）、`effective`=解決結果、`default`=未設定に戻したときの実効値。"""
    configured: int | None
    effective: int
    default: int


class DepthProfileCodexReasoningInfo(BaseModel):
    """Codex 推論レベルの基準値（`sherpa.depth_profile.CODEX_REASONING_LEVELS` の1つ）。"""
    configured: str | None
    effective: str
    default: str
    options: list[str]


class CodexModeInfo(BaseModel):
    """`codex_mode`（素の Codex モード）。`configured`=管理者が保存した生値（未設定なら null）、`effective`=解決結果、`default`="standard"、`options`=選べる値。"""
    configured: str | None
    effective: str
    default: str
    options: list[str]


class DepthProfileAdminInfo(BaseModel):
    """GET・PUT /admin/settings の `depth_profile`。調べる深さ（クイック/標準/深く/最大）が掛ける倍率の基準値（クイック・標準時の値）のみを持つ（倍率表は固定）。
    `codex_reasoning` は深さで変わらない。"""
    grep_max_hits: DepthProfileBaseInfo
    read_window: DepthProfileBaseInfo
    codex_reasoning: DepthProfileCodexReasoningInfo


class ChatMaxTurnsAdminInfo(BaseModel):
    """GET・PUT /admin/settings の `chat_max_turns`（同時実行の上限）。`per_user`/`global` は `DepthProfileBaseInfo` と同型。
    `global` は予約語のため属性名は `global_`（JSON 上のキーは `global`）。"""
    per_user: DepthProfileBaseInfo
    global_: DepthProfileBaseInfo = Field(alias="global")


class AgenticBudgetAdminInfo(BaseModel):
    """GET・PUT /admin/settings の `agentic_budget`（Codex の MCP ツール結果1件あたりのバイト予算と、回答の中で画像として開いたページの区切りの数）。
    どちらも `DepthProfileBaseInfo` と同型。"""
    per_result: DepthProfileBaseInfo
    pdf_image_section_pages: DepthProfileBaseInfo


class WorkspaceAdminInfo(BaseModel):
    """GET・PUT /admin/settings の `workspace`（個人ファイル）。`max_bytes`=1 件の上限（バイト）、`ttl_days`=保持日数（0 は無期限）。どちらも `DepthProfileBaseInfo` と同型。"""
    max_bytes: DepthProfileBaseInfo
    ttl_days: DepthProfileBaseInfo


class AdminSettingsView(BaseModel):
    """GET・PUT /admin/settings（全キー常時存在）。

    response_model は付与しない（`legacy_backend.libreoffice.version` が OpenAPI に `version` を露出させるため）。
    """
    cloud: CloudInfo
    ext_keys: ExtKeysAdminInfo
    openai_endpoint: OpenaiEndpointInfo
    model_catalog: ModelCatalogAdminInfo
    arms: ArmsInfo
    legacy_backend: LegacyBackendInfo
    required_tools: list[RequiredToolInfo]
    rag_llm_render: RagLlmRenderInfo
    ocr: OcrInfo
    vlm: VlmInfo
    ollama_allowlist: OllamaAllowlistInfo
    webhook_allowlist: WebhookAllowlistInfo
    logs: dict[str, LogSettingInfo]
    codex_session_retention_days: CodexSessionRetentionInfo
    depth_profile: DepthProfileAdminInfo
    chat_max_turns: ChatMaxTurnsAdminInfo
    agentic_budget: AgenticBudgetAdminInfo
    workspace: WorkspaceAdminInfo
    # 埋め込み HTTP の同時送信数。`DepthProfileBaseInfo` と同型
    embed_parallel: DepthProfileBaseInfo
    embed_dim: EmbedDimInfo
    embed_provider: EmbedProviderInfo
    # 1 回の要求の待ち時間（秒）と 1 回の件数の上限。`min`/`max` は記入できる範囲
    search_embed_timeout_s: dict[str, float | None]
    embed_request_timeout_s: EmbedRangeInfo
    embed_batch_size: EmbedRangeInfo
    # 素の Codex モード（default="standard"）
    codex_mode: CodexModeInfo
    chat_examples: ChatExamplesAdminInfo
