"""全体設定の取得と部分更新（`GET`・`PUT /admin/settings`）。
設計: docs/design/settings.md「管理画面（システム管理）の設定」"""
from __future__ import annotations

import json

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field, StrictBool, StrictFloat, StrictInt

from sherpa import log_settings, mcp_view_record, store, workspace_limits
from sherpa.routers import embed_tuning, provider_defaults
from sherpa.store.key_policy import ImpactChanged, Permission
from sherpa.publication import references
from sherpa.store.settings import SettingsChangedError

from . import base, settings_check, settings_view


class _ModelCatalogCellReq(BaseModel):
    """`SystemSettingsReq.model_catalog[provider][usage]` の 1 セル（allowed/default）。"""
    allowed: list[str] = []
    default: str = ""


def _log_field(key: str):
    low, high = log_settings.LIMITS[key]
    return Field(default=None, ge=low, le=high)


class SystemSettingsReq(BaseModel):
    """全体設定（system_settings）の部分更新リクエスト（管理者のみ）。未指定のキーは変更せず、明示的に `null` を送るとそのキーを未設定へ戻す（コードの既定へ戻る）。"""
    arms_enabled: list[str] | None = None  # 有効アーム名（既知名のみ）。空/未指定は既定へ。
    legacy_backend: str | None = None  # 旧形式変換バックエンド: none|libreoffice|office_com。null は既定へ。
    # rag.md の LLM 成形トグル。on|off。null は既定 off へフォールバックする（`legacy_backend` と同型）。
    rag_llm_render: str | None = None
    ocr_enabled: StrictBool | None = None  # OCR の入切（既定は切・環境変数 SHERPA_OCR_ENABLED=0 のときだけ切に固定）。null は既定へ。
    vlm: dict | None = None  # 視覚読み取りの VLM 設定 {provider,model,cloud_allowed}。null は既定へ。
    # 利用者が個人設定で選べる Ollama 接続先（host:port の配列）。未設定(None)は loopback と中央の既定接続先だけ（`llm.assert_ollama_url_allowed`）。null は未設定へ戻す。
    ollama_allowlist: list[str] | None = None
    # Webhook 宛先の SSRF allowlist（host:port の配列）。`ollama_allowlist` と違い loopback も例外にせず、未設定(None)は全拒否（`webhooks.assert_webhook_url_allowed`）。null は未設定へ戻す。
    webhook_allowlist: list[str] | None = None
    # 会話ごとの Codex resume セッション（workspace/.codex-sessions/{cid}）の保持日数。未設定(None)は `CODEX_SESSION_RETENTION_DAYS_DEFAULT`（30日）、明示的な 0 は「無制限」。null は未設定へ戻す。
    # `StrictInt` で bool/文字列からの暗黙変換を拒否する（`codex_web_search` に `StrictBool` を使うのと同じ理由）。
    codex_session_retention_days: StrictInt | None = None
    log_retention_days: StrictInt | None = _log_field("log_retention_days")
    log_error_retention_days: StrictInt | None = _log_field("log_error_retention_days")
    log_usage_retention_days: StrictInt | None = _log_field("log_usage_retention_days")
    log_max_mb: StrictInt | None = _log_field("log_max_mb")
    log_total_mb: StrictInt | None = _log_field("log_total_mb")
    # クラウド AI プロバイダの中央設定。`cloud_provider` は openai だけ選べる（既定 openai・gemini/bedrock は 422）。`openai_api_key` は中央で保管する資格情報（`sherpa.keys.resolve_api_key` が唯一の真実源）で、個人設定（`user_settings`）とは別物。`ollama_url` は中央の既定値（個人設定の ollama_url が優先）。
    cloud_provider: str | None = None
    personal_api_keys_allowed: StrictBool | None = None
    # Codex の Web 検索を許可するか（既定 false）。ON の間だけ調べ方ブロックの「Web 検索」行を表示し、チャットごとの希望（`ChatReq.web_search`）を尊重する（`sherpa/providers/codex/sandbox.py::_web_search_admin_allowed` が唯一の読み手）。
    web_search_allowed: StrictBool | None = None
    # 利用者本人による外部連携 API キーの自己発行を許可するか（既定 false）。OFF に戻すたび（冪等）に利用者発行キーを一括失効する（設定変更と同一トランザクション・`store.apply_system_settings_and_revoke_if_disabled`）。
    impact_token: str | None = None
    user_api_keys_permissions: list[Permission] | None = None
    user_api_keys_allowed: StrictBool | None = None
    # 自己発行キーの 1 日あたりの呼び出し上限（既定/上限を兼ねる）。未指定は組み込みの既定値（`store.SELF_ISSUED_DAILY_QUOTA_DEFAULT_FALLBACK`）。利用者は発行時にこれ以下の値だけ指定できる。admin 発行キーは対象外。
    user_api_keys_daily_quota_default: StrictInt | None = Field(default=None, ge=1, le=1_000_000)
    # 個人設定で Codex の接続先を選んでいない利用者の既定（"openai"/"ollama"）。空・null は未設定（自動選択）。
    codex_default_model_provider: str | None = None
    openai_api_key: str | None = None
    ollama_url: str | None = None
    ollama_embed_url: str | None = None  # 埋め込みだけの接続先。空・null は中央の `ollama_url` に従う。
    # OpenAI 互換 API の接続先（ラジオ・本家以外のときの base URL・認証ヘッダ形式・API バージョン）。null は未設定へ戻す。意味検証・実効値の解決は `sherpa/llm.py` が唯一の真実源。
    openai_endpoint_kind: str | None = None  # openai(既定)/azure/custom。
    openai_base_url: str | None = None
    openai_auth_header: str | None = None  # bearer(既定)/api-key。
    openai_api_version: str | None = None
    # モデルカタログ（プロバイダ×用途ごとの「選べるモデル一覧＋既定」）。null は未設定へ戻す（組み込み既定のみ）。セル形状（allowed/default）は pydantic 型で表現し、provider/usage 名の妥当性と default∈allowed の補正は `sherpa.model_catalog.validate_catalog` が行う。
    model_catalog: dict[str, dict[str, _ModelCatalogCellReq]] | None = None
    # Ollama の許可ホスト一覧は既存の `ollama_allowlist` を使う。
    # 調べる深さ（標準/深く/最大）が掛ける倍率の基準値（標準時の値）。未指定(None)は各モジュールのコード既定値（`sherpa/depth_profile.py::BASE_SETTINGS_KEYS` が対応する定数を列挙）。null は未設定へ戻す。倍率表自体は固定でここでは編集しない。
    depth_base_grep_max_hits: StrictInt | None = Field(default=None, ge=1, le=1000)
    depth_base_read_window: StrictInt | None = Field(default=None, ge=10, le=400)
    depth_base_codex_reasoning: str | None = None
    # 埋め込み HTTP の同時送信数（`sherpa.embeddings.embed()` の有界スレッドプール）。未指定(None)は `embeddings.EMBED_PARALLEL_DEFAULT`（4）。null は未設定へ戻す。
    embed_parallel: StrictInt | None = Field(default=None, ge=1, le=16)
    # OpenAI の埋め込みの次元（64〜4096）。未指定(None)・null は 1536（これまでと同じ値）。変えると全資料の埋め込みを作り直す。Ollama には効かない。
    embed_dim: StrictInt | None = None
    # 埋め込みの接続先。"auto"（回答用に選んだクラウドに従う・既定）／"ollama"（常に中央 Ollama）。null は未設定（既定 auto）へ戻す。回答側の cloud_provider とは独立。
    embed_provider: str | None = None
    # 埋め込みの 1 回の要求の待ち時間（秒・10〜600）と 1 回に送る件数の上限（1〜200）。未指定(None)・null は既定（60 秒・50 件）。型は StrictInt、範囲は `embed_tuning` が検証する。
    search_embed_timeout_s: StrictFloat | None = Field(default=None, ge=1, le=120)
    embed_request_timeout_s: StrictInt | None = None
    embed_batch_size: StrictInt | None = None
    # 素の Codex モード。"standard"（既定・Sherpa の検索ツールと調査台帳を使う）／"plain"（Codex が自分で資料を読む・試験用）。未指定(None)は既定 "standard"。
    # 設計: docs/design/codex.md「素の Codex モード」
    codex_mode: str | None = None
    # チャット同時実行の上限（背景実行の受付・超過は 429・`sherpa/chat_turns.py::effective_limits`）。未指定(None)はコード既定値（`chat_turns.MAX_TURNS_PER_USER`/`MAX_TURNS_GLOBAL`）。null は未設定へ戻す。
    chat_max_turns_per_user: StrictInt | None = Field(default=None, ge=1, le=16)
    chat_max_turns_global: StrictInt | None = Field(default=None, ge=1, le=64)
    # Codex の MCP ツール結果 1 件あたりのバイト予算。未指定(None)はコード既定（262144・`agentic_search.effective_tool_result_max_bytes()` が唯一の解決点）。null は未設定へ戻す。撤去済みの旧キー（`agentic_max_tools_per_turn`/`agentic_budget_total`/`depth_base_max_turns`）は送られても無視する。
    agentic_budget_per_result: StrictInt | None = Field(default=None, ge=1024, le=8 * 1024 * 1024)
    # 回答の中で画像として開いたページの区切りの数（`mcp_view_record`）。未指定(None)・null は既定（5）。
    pdf_image_section_pages: StrictInt | None = Field(
        default=None, ge=mcp_view_record.SECTION_PAGES_MIN, le=mcp_view_record.SECTION_PAGES_MAX)
    # 個人ファイル（workspace）の 1 件あたりの上限（バイト）と保持日数（0 は無期限）。未指定(None)は `workspace_limits` の既定（10 MiB・90 日）。null は未設定へ戻す。
    workspace_max_bytes: StrictInt | None = Field(
        default=None, ge=workspace_limits.MAX_BYTES_MIN, le=workspace_limits.MAX_BYTES_MAX)
    workspace_ttl_days: StrictInt | None = Field(
        default=None, ge=workspace_limits.TTL_DAYS_MIN, le=workspace_limits.TTL_DAYS_MAX)
    # チャット画面のクイック入力例（ウェルカム画面のチップ）のカスタマイズ `{enabled, items}`。意味検証は `sherpa.chat_examples.validate`（`_validate_chat_examples` が 422 へ変換）。null は未設定へ戻す（既定＝表示・組み込み 4 例）。
    chat_examples: dict | None = None


_CLOUD_SECRET_KEYS = frozenset({"openai_api_key"})


# GET・PUT /admin/settings には response_model を付けない。`legacy_backend.libreoffice.version` を含むため、response_model を付けると OpenAPI に `version` が露出して `test_openapi_surface_has_no_version_parameter` に反する。この 2 ルートは `sherpa.api_models.settings_view.AdminSettingsView` を TypeAdapter 契約のみで固定する。
@base.extras_router.get("/admin/settings", tags=["管理者:全体設定"])
def admin_settings_get(request: Request):
    """全体設定（取り込みアーム・旧形式変換バックエンド）の現行値＋実効値を返す（admin のみ）。`legacy_backend.libreoffice` に soffice の検出状態（有無＋バージョン）を含める。"""
    base._require_admin(base._current_user(request))
    return settings_view._admin_settings_view()


def _validated_ingest_and_access_updates(provided: dict) -> dict:
    """設定の保存の検証の前段（取り込み・接続先の許可・保持日数・クラウドの選択・許可トグル・既定の AI）。"""
    updates: dict = {}
    if "arms_enabled" in provided:
        updates["arms_enabled"] = settings_check._validate_arms_enabled(provided["arms_enabled"])
    if "legacy_backend" in provided:
        updates["legacy_backend"] = settings_check._validate_legacy_backend(provided["legacy_backend"])
    if "rag_llm_render" in provided:
        updates["rag_llm_render"] = settings_check._validate_rag_llm_render(provided["rag_llm_render"])
    if "vlm" in provided:
        updates["vlm"] = settings_check._validate_vlm(provided["vlm"])
    if "ollama_allowlist" in provided:
        updates["ollama_allowlist"] = settings_check._validate_ollama_allowlist(provided["ollama_allowlist"])
    if "webhook_allowlist" in provided:
        updates["webhook_allowlist"] = settings_check._validate_webhook_allowlist(provided["webhook_allowlist"])
    if "codex_session_retention_days" in provided:
        updates["codex_session_retention_days"] = settings_check._validate_codex_session_retention_days(
            provided["codex_session_retention_days"])
    # クラウド AI プロバイダの中央設定。
    if "cloud_provider" in provided:
        updates["cloud_provider"] = settings_check._validate_cloud_provider(provided["cloud_provider"])
    if "personal_api_keys_allowed" in provided:
        raise HTTPException(422, "個人 API キーの設定は廃止されました。保存済みの値は変更されません。")
    for key in ("web_search_allowed", "user_api_keys_allowed", "ocr_enabled"):
        if key in provided:
            updates[key] = provided[key]  # StrictBool が型検証済み（非 bool は pydantic が 422 にする）。
    if "user_api_keys_permissions" in provided:
        updates["user_api_keys_permissions"] = sorted(set(provided["user_api_keys_permissions"] or []))
    if "user_api_keys_daily_quota_default" in provided:
        # StrictInt・範囲（1〜1,000,000）は pydantic Field が型検証済み。
        updates["user_api_keys_daily_quota_default"] = provided["user_api_keys_daily_quota_default"]
    updates.update({key: provided[key] for key in log_settings.DEFAULTS if key in provided})
    updates.update(provider_defaults.validated(provided))
    return updates


def _validated_tuning_updates(provided: dict) -> dict:
    """設定の保存の検証の中段（調べる深さ・埋め込み・Codex・同時実行・予算・個人ファイル・入力例）。"""
    updates: dict = {}
    # 調べる深さの基準値（整数 2 項目は StrictInt+Field(ge,le) で範囲検証済み）。
    for _k in ("depth_base_grep_max_hits", "depth_base_read_window"):
        if _k in provided:
            updates[_k] = provided[_k]
    if "depth_base_codex_reasoning" in provided:
        updates["depth_base_codex_reasoning"] = settings_check._validate_depth_base_codex_reasoning(
            provided["depth_base_codex_reasoning"])
    updates.update(embed_tuning.validated_updates(provided))
    if "search_embed_timeout_s" in provided:
        updates["search_embed_timeout_s"] = provided["search_embed_timeout_s"]
    if "codex_mode" in provided:
        updates["codex_mode"] = settings_check._validate_codex_mode(provided["codex_mode"])
    # チャット同時実行の上限（2 項目とも StrictInt+Field(ge,le) で範囲検証済み）。
    for _k in ("chat_max_turns_per_user", "chat_max_turns_global"):
        if _k in provided:
            updates[_k] = provided[_k]
    # Codex の MCP ツール結果 1 件あたりのバイト予算と、画像として開いたページの区切りの数（StrictInt+Field(ge,le) で範囲検証済み）。
    for _k in ("agentic_budget_per_result", "pdf_image_section_pages"):
        if _k in provided:
            updates[_k] = provided[_k]
    # 個人ファイルの上限・保持日数（StrictInt+Field(ge,le) で範囲検証済み）。
    for _k in ("workspace_max_bytes", "workspace_ttl_days"):
        if _k in provided:
            updates[_k] = provided[_k]
    if "chat_examples" in provided:
        updates["chat_examples"] = settings_check._validate_chat_examples(provided["chat_examples"])
    return updates


def _validated_connection_updates(provided: dict) -> dict:
    """設定の保存の検証の後段（中央の秘密キー・中央の Ollama・OpenAI 互換 API の接続先・モデルカタログ）。"""
    updates: dict = {}
    for _k in _CLOUD_SECRET_KEYS:
        if _k in provided:
            updates[_k] = settings_check._validate_secret_key(provided[_k], _k)
    if "ollama_url" in provided:
        updates["ollama_url"] = settings_check._validate_central_ollama_url(provided["ollama_url"])
    # OpenAI 互換 API の接続先（4 キー）。
    if "openai_endpoint_kind" in provided:
        updates["openai_endpoint_kind"] = settings_check._validate_openai_endpoint_kind(provided["openai_endpoint_kind"])
    if "openai_base_url" in provided:
        updates["openai_base_url"] = settings_check._validate_openai_base_url(provided["openai_base_url"])
    if "openai_auth_header" in provided:
        updates["openai_auth_header"] = settings_check._validate_openai_auth_header(provided["openai_auth_header"])
    if "openai_api_version" in provided:
        updates["openai_api_version"] = settings_check._validate_openai_api_version(provided["openai_api_version"])
    # kind/base のクロス検証（kind が openai 以外なら base_url も必要）はここでは行わない。`store.set_system_settings()` が advisory lock 取得後に同一コネクションから実効値を読んで検証する（`OpenAIEndpointSettingsConflict` の except 節）。
    if "model_catalog" in provided:
        updates["model_catalog"] = settings_check._validate_model_catalog(provided["model_catalog"])
    return updates


def _reject_settings_conflict(u: dict, updates: dict, e: Exception):
    """保存の拒否（`OpenAIEndpointSettingsConflict`）を 422 にする。理由のある拒否は監査に deny を残す。"""
    reason = getattr(e, "audit_reason", None)
    if reason:
        # 拒否の監査に入れるのは更新したキーの名前だけ（キー・URL の値を入れない）。
        try:
            store.audit(u["uid"], "system_settings.updated", "system_settings", None,
                        detail={"keys": sorted(updates)}, outcome="deny", reason=reason,
                        severity="warning")
        except Exception:
            base._log.critical("audit write failed for system_settings.updated (deny)")
            raise HTTPException(500, "全体設定の保存の監査記録に失敗しました")
    raise HTTPException(422, str(e))


class _EmbedSwitchRefused(ValueError):
    """保存で埋め込みの接続先が黙って替わる（`ai_targets.embed_switch_blocked`）ときの断り。"""
    audit_reason = "embed_target_would_change"


def _refuse_silent_embed_switch(u: dict, updates: dict) -> None:
    """埋め込みの接続先が自動のまま Ollama から替わる保存を断る。同じ保存で埋め込みの接続先を選んでいれば通す。"""
    from sherpa import ai_targets
    if updates.get("embed_provider") is not None:
        return
    try:
        before = store.get_system_settings()
    except Exception:
        base._log.critical("system_settings.updated refused: current settings unreadable – keys=%s", list(updates))
        raise HTTPException(500, "全体設定の保存中にエラーが発生しました")
    after = ai_targets.settings_after(before, updates)
    if after is not None and ai_targets.embed_switch_blocked(before, after):
        _reject_settings_conflict(u, updates, _EmbedSwitchRefused(ai_targets.EMBED_SWITCH_BLOCKED_MESSAGE))


def _save_settings_updates(u: dict, updates: dict, expected=None, impact_token=None) -> None:
    """検証済みの `updates` を保存・監査する。"""
    try:
        # `user_api_keys_allowed` を実効 OFF（false または明示 null）にする更新は、設定の適用・利用者発行キーの一括失効・監査を同一トランザクションで行う（失効の失敗も設定変更ごと rollback する）。それ以外の更新は `store.set_system_settings` と同じ結果。
        store.apply_system_settings_and_revoke_if_disabled(
            u["uid"], updates, secret_keys=_CLOUD_SECRET_KEYS & set(updates),
            **({"impact_token": impact_token} if impact_token else {}),
            **({"expected": expected} if expected is not None else {}))
    except ImpactChanged:
        raise HTTPException(409, "対象が変わりました。影響を再確認してください。")
    except SettingsChangedError:
        if log_settings.DEFAULTS.keys() & updates.keys():
            raise HTTPException(409, "全体設定が更新されています。再読み込みして保存内容を確認してください。")
        raise HTTPException(409, "通知の許可先が更新されています。再読み込みしてください。")
    except store.OpenAIEndpointSettingsConflict as e:
        _reject_settings_conflict(u, updates, e)
    except Exception:
        base._log.critical("system_settings.updated failed (fail-closed) – keys=%s", list(updates))
        raise HTTPException(500, "全体設定の保存中にエラーが発生しました")


def _log_settings_before(request: Request, updates: dict) -> dict:
    """変更前のログ設定全体と照合して、容量の組み合わせを検証する。"""
    previous = request.headers.get("x-slouch-logs-before")
    if previous is None:
        before = log_settings.configured(store.get_system_settings())
    else:
        try:
            before = json.loads(previous)
        except ValueError:
            raise HTTPException(422, "変更前のログ設定を確認してください。")
        if (not isinstance(before, dict) or before != log_settings.configured(before)
                or any(v is not None and type(v) is not int for v in before.values())):
            raise HTTPException(422, "変更前のログ設定を確認してください。")
    after = {key: updates.get(key, before[key]) or default for key, default in log_settings.DEFAULTS.items()}
    if after["log_max_mb"] > after["log_total_mb"]:
        raise HTTPException(422, "ログの分割サイズは合計の容量上限以下にしてください。")
    return before


@base.extras_router.put("/admin/settings", tags=["管理者:全体設定"])
def admin_settings_put(req: SystemSettingsReq, request: Request):
    """全体設定を部分更新する（admin のみ・検証・監査・fail-closed）。応答は GET と同形。
    未指定キーは変更せず、`null` は未設定へ戻す（コードの既定へ戻る）。検証:
    - arms_enabled: 既知アーム名のみ。legacy_backend: none|libreoffice|office_com。rag_llm_render: on|off。vlm: provider/model/cloud_allowed の型。
    - ollama_allowlist/webhook_allowlist: 各エントリを host:port に正規化して保存（不正は 422）。
    - codex_session_retention_days: 0 以上の整数（0=無制限）。
    - openai_endpoint_kind/base_url/auth_header/api_version: 種別・URL 妥当性・ヘッダ形式を検証し、kind が openai 以外なら実効 base_url が空でないことも確認する。
      接続先（kind/base_url/auth_header）を変える保存は、保存済みの中央キーが残るなら新しいキーも要る（無ければ 422・拒否を監査に残す）。
    - codex_default_model_provider: ollama/openai のみ（空文字・null で未設定）。
    - depth_base_*: 整数 2 項目は範囲検証済み。depth_base_codex_reasoning は定義済みの推論レベルのみ。
    - chat_max_turns_per_user/chat_max_turns_global: 1〜16／1〜64。agentic_budget_per_result: 1024〜8MiB。pdf_image_section_pages: 1〜50。
    - workspace_max_bytes: 1MiB〜1GiB。workspace_ttl_days: 0〜3650（0=無期限）。
    - chat_examples: `{enabled, items}`（items は最大 8 件・各 1〜200 文字）。codex_mode: standard/plain のみ。
    - 埋め込みの接続先が自動で今 Ollama を使い、取り込み済みの資料があるとき、埋め込みの接続先が替わる保存は 422（同じ保存で embed_provider を選べば通す）。
    設定変更と監査は同一トランザクションで行い、監査に失敗すれば設定変更も取り消されて 500 を返す。
    """
    u = base._current_user(request)
    base._require_admin(u)
    provided = req.model_dump(exclude_unset=True)
    # ① 検証（前段→中段→後段の順・鍵の並びはこの順のまま監査とログに出る）
    updates: dict = {}
    updates.update(_validated_ingest_and_access_updates(provided))
    updates.update(_validated_tuning_updates(provided))
    updates.update(_validated_connection_updates(provided))
    # ② 埋め込みの接続先が黙って替わる保存を断る ③ 保存・監査
    if updates:
        _refuse_silent_embed_switch(u, updates)
        expected = None
        if "webhook_allowlist" in updates:
            previous = request.headers.get("x-slouch-webhook-before")
            if previous is not None:
                try:
                    hosts = json.loads(previous)
                except ValueError:
                    raise HTTPException(422, "変更前の許可先を確認してください。")
                if hosts is not None and (not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts)):
                    raise HTTPException(422, "変更前の許可先を確認してください。")
                expected = {"webhook_allowlist": hosts}
        if log_settings.DEFAULTS.keys() & updates.keys():
            expected = {**(expected or {}), **_log_settings_before(request, updates)}
        with references.protect(updates):
            _save_settings_updates(u, updates, expected, req.impact_token)
    return settings_view._admin_settings_view()
