from __future__ import annotations

import json
from urllib.parse import urlparse

from mock_http import (
    UNHANDLED,
    _json,
    _post_json,
)
from mock_settings import (
    _default_model_catalog,
)
from mock_validation import (
    _mock_infer_openai_endpoint_kind,
    _mock_normalize_codex_reasoning,
    _mock_openai_endpoint_pending,
    _mock_validate_agentic_budget,
    _mock_validate_chat_max_turns,
    _mock_validate_depth_base,
    _mock_validate_openai_endpoint_cross,
    _mock_validate_openai_endpoint_fields,
)


def admin_settings(state, route, request, method, path, query):
    if method == "GET" and path == "/admin/log-status":
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        return _json(route, {"files": [{"name": "api.log", "bytes": 1048576, "oldest": None, "last_rotation": None}],
                             "total_bytes": 1048576, "last_error": None, "last_error_at": None,
                             "early_deletion_at": None, "over_limit": False})
    if method == "GET" and path == "/admin/settings":
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        return _json(route, state.system_settings_resp)
    if method == "PUT" and path == "/admin/settings":
        return _save_settings(state, route, request)
    if method == "POST" and path == "/admin/settings/openai-endpoint-test":
        body = _post_json(request)
        state.records["admin_openai_endpoint_test"].append(body)
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        provider = body.get("provider") or "openai"
        # 未知 provider は通信前に 422（実サーバと同じ・authz probe が安全に決定的失敗できる
        # 契約でもある＝ALLOW_PROBE_BODY 参照）。
        if provider not in ("openai", "codex", "connection"):
            return _json(route, {"detail": "provider は openai / codex / connection のいずれか"}, status=422)
        # `codex_model` は受け付けない（常にカタログ既定＝組み込み既定 "gpt-5.5"・admin が
        # カタログを実際のデプロイ名へ変更していれば反映する）。
        model = "gpt-5.5"
        if provider == "codex":
            model = ((state.system_settings_resp.get("model_catalog") or {}).get("effective", {})
                    .get("codex", {}).get("codex", {}).get("default")) or "gpt-5.5"
        # 保存前の入力値でも共有 validator を通す（不正な組み合わせは 422・実通信しない）。
        _err = _mock_validate_openai_endpoint_fields(body)
        if _err:
            return _json(route, {"detail": _err[0]}, status=422)
        # PUT と同じ「現在の実効値 + この body」のマージ後でクロス検証する（実サーバの
        # `pending = dict(sys_s); if req.X is not None: pending[X] = ...` と同じ形）。
        # `{"openai_endpoint_kind": "azure"}` 単独でも、現在の実効 base_url が空なら 422 になる。
        _oe_configured = (state.system_settings_resp.get("openai_endpoint") or {}).get("configured") or {}
        _pending = _mock_openai_endpoint_pending(_oe_configured, body)
        _kind = _mock_infer_openai_endpoint_kind(
            _pending.get("openai_endpoint_kind"), _pending.get("openai_base_url") or "")
        _cross_err = _mock_validate_openai_endpoint_cross(_kind, _pending.get("openai_base_url") or "")
        if _cross_err:
            return _json(route, {"detail": _cross_err}, status=422)
        if provider == "connection":
            return _json(route, {"ok": True, "provider": provider, "model": "", "detail": "モデル一覧を取得できました。"})
        return _json(route, {"ok": True, "provider": provider, "model": model, "detail": "接続OK"})
    if method == "POST" and path == "/admin/settings/ollama-test":
        # 実サーバ `admin_ollama_test` と同じく保存はしない。形式だけ検証し、通れば接続OK を返す。
        body = _post_json(request)
        state.records["admin_ollama_test"].append(body)
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        url = (body.get("ollama_url") or "").strip() or "http://localhost:11434"
        _op = urlparse(url)
        if _op.scheme not in ("http", "https") or not _op.hostname or _op.username or _op.path not in ("", "/"):
            return _json(route, {"detail": "Ollama の接続先は http://ホスト名:ポート の形で入力してください"},
                         status=422)
        host = f"{_op.hostname}:{_op.port or (443 if _op.scheme == 'https' else 80)}"
        return _json(route, {"ok": True, "host": host, "models": ["qwen2.5:latest"],
                             "missing": ["nomic-embed-text"], "no_tools": ["gemma3:12b"],
                             "detail": "接続OK"})
    return UNHANDLED


def _save_settings(state, route, request):
    body = _post_json(request)
    state.records["admin_settings_put"].append(body)
    if state.current_user.get("role") != "admin":
        return _json(route, {"detail": "管理者権限が必要です"}, status=403)
    _depth_base_err = _mock_validate_depth_base(body)
    if _depth_base_err:
        return _json(route, {"detail": _depth_base_err}, status=422)
    _chat_max_turns_err = _mock_validate_chat_max_turns(body)
    if _chat_max_turns_err:
        return _json(route, {"detail": _chat_max_turns_err}, status=422)
    _agentic_budget_err = _mock_validate_agentic_budget(body)
    if _agentic_budget_err:
        return _json(route, {"detail": _agentic_budget_err}, status=422)
    # 反映済みビューを返す（簡易: 送られたキーだけ configured/effective を更新）。
    view = json.loads(json.dumps(state.system_settings_resp))
    _apply_providers(view, body, state.ext_keys_store)
    # SET-2c: OpenAI 互換 API の接続先（簡易反映・実サーバ（sherpa/llm.py）の規則を再現する）:
    # kind 未指定なら base_url の host から推定（azure サフィックス／それ以外は custom）・
    # kind!=openai で base_url が空なら 422（PUT /admin/settings と同じクロス検証・ただし
    # 実サーバ同様、この PUT で kind/base_url のどちらかに実際に触れた時だけ再検証する＝
    # 既に保存済みの他フィールドだけを更新する PUT を巻き込んで誤って 422 にしない）。
    # kind=openai なら base_url/auth_header/api_version を常に無視する。
    if "openai_endpoint" in view:
        oe = view["openai_endpoint"]
        touches_endpoint = "openai_endpoint_kind" in body or "openai_base_url" in body
        # enum（kind/auth_header）・base_url（https/userinfo/query/port）を共有 validator で
        # 検証してから反映する。クロス検証（kind!=openai は実効 base_url 必須）は「現在の
        # 実効値 + この body」のマージ後の値で行う（`_mock_openai_endpoint_pending`／
        # `_mock_validate_openai_endpoint_cross` は POST /admin/settings/openai-endpoint-test
        # とも共有する純関数）。
        _err = _mock_validate_openai_endpoint_fields(body)
        if _err:
            return _json(route, {"detail": _err[0]}, status=422)
        pending = _mock_openai_endpoint_pending(oe["configured"], body)
        kind = _mock_infer_openai_endpoint_kind(
            pending.get("openai_endpoint_kind"), pending.get("openai_base_url") or "")
        base_url = pending.get("openai_base_url") or ""
        if touches_endpoint:
            _cross_err = _mock_validate_openai_endpoint_cross(kind, base_url)
            if _cross_err:
                return _json(route, {"detail": _cross_err}, status=422)
        for field, key in (("openai_endpoint_kind", "kind"), ("openai_base_url", "base_url"),
                          ("openai_auth_header", "auth_header"),
                          ("openai_api_version", "api_version")):
            if field in body:
                oe["configured"][key] = body[field]
        oe["effective"]["kind"] = kind
        oe["effective"]["auth_header"] = oe["configured"].get("auth_header") or "bearer"
        oe["effective"]["api_version"] = oe["configured"].get("api_version") or ""
        if kind == "openai":
            oe["effective"]["base_url"] = "https://api.openai.com/v1"
        else:
            oe["effective"]["base_url"] = base_url or "https://api.openai.com/v1"
    _apply_models(view, body)
    _apply_limits(view, body)
    state.system_settings_resp.clear()
    state.system_settings_resp.update(view)
    # 個人設定（settings_resp）側のクラウド選択も同期する。PUT /settings の A7 判定
    # （_new_agent と cloud_provider の一致確認）はこの値を参照するため、古いまま放置すると
    # 管理画面で切り替えた直後の判定が実サーバと食い違う（拒否すべきを許可・許可すべきを拒否）。
    if "cloud_provider" in body:
        state.settings_resp["cloud_provider"] = view["cloud"]["provider"]
    # 個人設定（settings_resp）側のチャット質問例も同期する（GET /settings の
    # `chat_examples` は None＝未設定／配列＝管理者の明示設定という公開契約
    # （`sherpa.chat_examples.public_examples`）を反映する）。
    if "chat_examples" in body:
        state.settings_resp["chat_examples"] = None if body["chat_examples"] is None \
            else view["chat_examples"]["effective"]
    return _json(route, view)


def _apply_providers(view, body, ext_keys_store):
    if "arms_enabled" in body:
        val = body["arms_enabled"] or None
        view["arms"]["configured"] = val
        view["arms"]["enabled"] = val if val else view["arms"]["env_default"]
    if "legacy_backend" in body and "legacy_backend" in view:
        # Med4（RV 2026-07-08）: null（未設定へ戻す）時は "none" 固定でなく view の default
        # （env 既定・呼び出し元が system_settings= で libreoffice 等に上書き可）へ倒す
        # （arms_enabled の env_default フォールバックと同じ流儀）。
        val = body["legacy_backend"]
        view["legacy_backend"]["configured"] = val
        view["legacy_backend"]["effective"] = val if val else view["legacy_backend"].get("default", "none")
    if "vlm" in body and "vlm" in view:
        # ⑤: null（未設定へ戻す）は default（env/既定）へ、それ以外は送られた値を effective に反映（簡易）。
        val = body["vlm"]
        view["vlm"]["configured"] = val
        base = dict(view["vlm"].get("default") or {})
        view["vlm"]["effective"] = {**view["vlm"]["effective"], **base, **(val or {})} if val \
            else {**view["vlm"]["effective"], **base}
    # クラウド AI プロバイダの中央設定（簡易反映・key_set は値の有無のみ）。
    if "cloud" in view:
        if "cloud_provider" in body:
            view["cloud"]["provider"] = body["cloud_provider"] or "openai"
            # FBK-1 RV1: PUT された生値をそのまま反映する（null で送られたら未選択に戻る・
            # 実サーバは cloud_provider を送らない限り raw を書き換えない=ここも "cloud_provider"
            # in body のときだけ触る）。
            view["cloud"]["provider_raw"] = body["cloud_provider"] or None
        if "personal_api_keys_allowed" in body:
            view["cloud"]["personal_api_keys_allowed"] = bool(body["personal_api_keys_allowed"])
            if not body["personal_api_keys_allowed"]:
                # A6: OFF 保存は個人キーを一括削除する（簡易反映）。
                view["cloud"]["personal_keys_in_use_count"] = 0
        if "web_search_allowed" in body:
            # WEB-1: 破壊的副作用は無い（チャットの Web 検索行の表示条件のみ）。
            view["cloud"]["web_search_allowed"] = bool(body["web_search_allowed"])
        for field, flag in (("openai_api_key", "openai_key_set"),):
            if field in body:
                view["cloud"][flag] = bool(body[field])
        if "ollama_url" in body:
            view["cloud"]["ollama_url"] = body["ollama_url"] or "http://localhost:11434"
        # 実サーバは vlm.openai_key_present を毎回動的に計算する（`vision_arm._openai_key()`）
        # ため、中央 OpenAI キーの有無が変わったらここも追従させる（キー削除後に VLM の
        # キー未設定警告が古いままにならないことを e2e で固定するため）。
        if "openai_api_key" in body and "vlm" in view:
            view["vlm"]["openai_key_present"] = bool(body["openai_api_key"])
    # 利用者による API キー自己発行の許可トグル（personal_api_keys_allowed と同じ簡易
    # 反映＝OFF 保存で件数を0にし、未失効の利用者発行キーを一括失効する）。
    if "ext_keys" in view and "user_api_keys_allowed" in body:
        view["ext_keys"]["user_api_keys_allowed"] = bool(body["user_api_keys_allowed"])
        if not body["user_api_keys_allowed"]:
            view["ext_keys"]["self_issued_active_count"] = 0
            for row in ext_keys_store:
                if row.get("owner_uid") is not None and row.get("revoked_at") is None:
                    row["revoked_at"] = "2026-08-25T00:00:00+00:00"
    if "ext_keys" in view and "user_api_keys_daily_quota_default" in body:
        val = body["user_api_keys_daily_quota_default"]
        view["ext_keys"]["daily_quota_default"]["configured"] = val
        view["ext_keys"]["daily_quota_default"]["effective"] = val or 100


def _apply_models(view, body):
    # model_catalog: 全置換の契約（実サーバ `model_catalog.get_catalog`）を模す。
    # 組み込み既定（`builtin`）を土台に、送られた `configured` を丸ごと重ねて `effective` を
    # 再構築する（送られなかったセル/プロバイダは組み込み既定へ戻る＝部分的な `configured`
    # で1セルだけを未設定へ戻すリセットが正しく反映されるようにする・単純な「送られたセル
    # だけ上書き」だと、消えたセルが古い effective に残ってしまい false green になる）。
    if "model_catalog" in body and "model_catalog" in view:
        val = body["model_catalog"]
        view["model_catalog"]["configured"] = val
        base = _default_model_catalog()
        if val:
            for provider, usages in val.items():
                base.setdefault(provider, {})
                for usage, cell in usages.items():
                    base[provider][usage] = cell
        view["model_catalog"]["effective"] = base
    # 決定 2026-08-24 #4: Ollama 許可ホスト一覧。
    if "ollama_allowlist" in body and "ollama_allowlist" in view:
        val = body["ollama_allowlist"]
        view["ollama_allowlist"]["configured"] = val
        view["ollama_allowlist"]["effective"] = sorted(val) if val else []
    # PART-6（2026-09-05-Webhook通知.md W3）: Webhook 宛先の許可ホスト一覧（同型）。
    if "webhook_allowlist" in body and "webhook_allowlist" in view:
        val = body["webhook_allowlist"]
        view["webhook_allowlist"]["configured"] = val
        view["webhook_allowlist"]["effective"] = sorted(val) if val else []
    # SC-6c: 調べる深さの基準値（簡易反映・null は default へ戻す）。
    if "depth_profile" in view:
        for _key, _put in (("grep_max_hits", "depth_base_grep_max_hits"),
                           ("read_window", "depth_base_read_window")):
            if _put in body:
                _val = body[_put]
                view["depth_profile"][_key]["configured"] = _val
                view["depth_profile"][_key]["effective"] = (
                    _val if _val is not None else view["depth_profile"][_key]["default"])
        if "depth_base_codex_reasoning" in body:
            # 検証済み（ここに来る時点で _mock_validate_depth_base 通過済み）につき
            # 正規化後の値（実 API の _validate_depth_base_codex_reasoning と同じ
            # strip().lower() 後の値）を state へ反映する。
            _val = _mock_normalize_codex_reasoning(body["depth_base_codex_reasoning"])
            view["depth_profile"]["codex_reasoning"]["configured"] = _val
            view["depth_profile"]["codex_reasoning"]["effective"] = (
                _val if _val is not None else view["depth_profile"]["codex_reasoning"]["default"])
    if "embed_parallel" in body:
        value = body["embed_parallel"]
        parallel = view["embed_parallel"]
        parallel["configured"] = value
        parallel["effective"] = value if value is not None else parallel["default"]
    if "embed_provider" in body:
        _raw = body["embed_provider"]
        _val = _raw.strip().lower() if isinstance(_raw, str) else _raw
        ep = view["embed_provider"]
        ep["configured"] = _val
        ep["effective"] = _val if _val is not None else ep["default"]
    if "codex_mode" in body:
        # 実 API の _validate_codex_mode と同じ正規化（null は既定の "standard" へ）。
        _raw = body["codex_mode"]
        _val = _raw.strip().lower() if isinstance(_raw, str) else _raw
        mode = view["codex_mode"]
        mode["configured"] = _val
        mode["effective"] = _val if _val is not None else mode["default"]
    for key, info in view.get("logs", {}).items():
        if key in body:
            info["configured"] = body[key]
            info["effective"] = body[key] if body[key] is not None else info["default"]
    if "codex_session_retention_days" in body:
        value = body["codex_session_retention_days"]
        retention = view["codex_session_retention_days"]
        retention["configured"] = value
        retention["effective"] = value if value is not None else retention["default"]
    # 同時実行の上限（簡易反映・null は default へ戻す・depth_profile と同型）。


def _apply_limits(view, body):
    if "chat_max_turns" in view:
        for _key, _put in (("per_user", "chat_max_turns_per_user"),
                           ("global", "chat_max_turns_global")):
            if _put in body:
                _val = body[_put]
                view["chat_max_turns"][_key]["configured"] = _val
                view["chat_max_turns"][_key]["effective"] = (
                    _val if _val is not None else view["chat_max_turns"][_key]["default"])
    # 個人ファイルの上限・保持日数（簡易反映・null は default へ戻す）。
    if "workspace" in view:
        for _key, _put in (("max_bytes", "workspace_max_bytes"), ("ttl_days", "workspace_ttl_days")):
            if _put in body:
                _val = body[_put]
                view["workspace"][_key]["configured"] = _val
                view["workspace"][_key]["effective"] = (
                    _val if _val is not None else view["workspace"][_key]["default"])
    # BUDGET-1（§3.4）: agentic search の tool-result バイト予算（簡易反映・null は default
    # へ戻す・depth_profile と同型）。
    if "agentic_budget" in view:
        for _key, _put in (("per_result", "agentic_budget_per_result"), ("pdf_image_section_pages",) * 2):
            if _put in body:
                _val = body[_put]
                view["agentic_budget"][_key]["configured"] = _val
                view["agentic_budget"][_key]["effective"] = (
                    _val if _val is not None else view["agentic_budget"][_key]["default"])
    # チャット画面のクイック入力例（簡易反映・null は default（組み込み4例）へ戻す・
    # enabled=false／items=[] は effective=[] ＝非表示）。
    if "chat_examples" in body and "chat_examples" in view:
        val = body["chat_examples"]
        view["chat_examples"]["configured"] = val
        if val is None:
            view["chat_examples"]["effective"] = list(view["chat_examples"]["default"])
        else:
            view["chat_examples"]["effective"] = (val.get("items") or []) if val.get("enabled", True) else []
