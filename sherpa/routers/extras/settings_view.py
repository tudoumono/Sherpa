"""全体設定の表示（`GET`・`PUT /admin/settings` に共通の応答）と、表示に使う実効値の解決。
設計: docs/design/settings.md「管理画面（システム管理）の設定」"""
from __future__ import annotations

from sherpa import (
    chat_examples,
    depth_profile,
    log_settings,
    mcp_view_record,
    model_catalog,
    required_tools,
    store,
    webhooks,
    workspace_limits,
)
from sherpa.agents import _web_search_admin_allowed
from sherpa.providers.codex import sandbox as codex_sandbox
from sherpa.routers import embed_tuning, provider_defaults


# 会話ごとの Codex resume セッションの保持日数の既定。未設定（None）はこの既定日数にフォールバックし、`0` は明示的な「無制限」（未設定と 0 を区別する・`effective_codex_session_retention_days`）。
CODEX_SESSION_RETENTION_DAYS_DEFAULT = 30


def effective_codex_session_retention_days(system_settings: dict | None) -> int:
    """`codex_session_retention_days` の実効値（`api._sweep_expired_codex_sessions` と `GET /admin/settings` の表示が呼ぶ唯一の判定）。未設定（None・キー欠落）は `CODEX_SESSION_RETENTION_DAYS_DEFAULT`、明示的な `0` だけが無制限。壊れた保存値（負値・非 int）は既定日数に倒す。"""
    if not isinstance(system_settings, dict):
        return CODEX_SESSION_RETENTION_DAYS_DEFAULT
    raw = system_settings.get("codex_session_retention_days")
    if raw is None:
        return CODEX_SESSION_RETENTION_DAYS_DEFAULT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return CODEX_SESSION_RETENTION_DAYS_DEFAULT
    if value < 0:
        return CODEX_SESSION_RETENTION_DAYS_DEFAULT
    return value


# 全体設定（system_settings・admin のみ）。

def _effective_openai_endpoint(sysset: dict) -> tuple:
    """OpenAI 互換 API の接続先の実効値（種別・base URL・認証ヘッダ形式・API バージョン）。解決できない保存値は固定文字列へ倒す。"""
    from sherpa import llm
    # `sysset["openai_base_url"]`/`sysset["openai_endpoint_kind"]` は JSONB のため非文字列の破損値がありうる。`llm.openai_endpoint_kind()`/`llm.openai_base_url()` は判定より先に型検査して不正なら `ValueError` を送出するため、両方を同じ try で解決する。管理画面が生値を確認・修正できるよう、表示は落とさず固定文字列へ倒す（`system.py::_INVALID_SAVED_BASE_URL_LABEL` と同じ）。`openai_auth_header_style()`/`openai_api_version()` も内部で `openai_endpoint_kind()` を呼ぶため同じ try に含める。
    try:
        eff_openai_kind = llm.openai_endpoint_kind(sysset)
        eff_openai_base_url = llm.openai_base_url(sysset)
        eff_openai_auth_header = llm.openai_auth_header_style(sysset)
        eff_openai_api_version = llm.openai_api_version(sysset)
    except ValueError:
        eff_openai_kind = "(不正な保存値)"
        eff_openai_base_url = "(不正な保存値)"
        eff_openai_auth_header = "(不正な保存値)"
        eff_openai_api_version = "(不正な保存値)"
    return eff_openai_kind, eff_openai_base_url, eff_openai_auth_header, eff_openai_api_version


def _cloud_view(sysset: dict) -> dict:
    """設定の表示の `cloud`（クラウド AI プロバイダの中央設定）。"""
    from sherpa import keys
    # key_set はキー値そのものではなく有無のみ。`provider` は現在の選択、`providers` は選べる値の一覧（画面の `<select>` 用）。
    return {
        "provider": keys.selected_cloud_provider(sysset),
        # 生の保存値（一度も PUT されていなければ None）。UI が「admin が実際に操作したか」を判別する（`provider` は既定込みの実効値のため区別できない）。
        "provider_raw": keys.cloud_provider_raw(sysset),
        "providers": list(keys.CLOUD_PROVIDERS),
        "personal_api_keys_allowed": keys.personal_keys_allowed(sysset),
        "openai_key_set": bool(sysset.get("openai_api_key")),
        "retired_provider": keys.retired_cloud_provider(sysset),
        "ollama_url": sysset.get("ollama_url") or keys.DEFAULT_OLLAMA_URL,
        # 個人秘密キーを保存中のユーザー数。
        "personal_keys_in_use_count": store.count_users_with_personal_keys(),
        # Codex の Web 検索を管理者が許可しているか（既定 false）。チャットの調べ方ブロック（web/chat/menus.js）は、これと現在の頭脳（Codex＋OpenAI直結）が揃ったときだけ Web 検索行を表示する。
        "web_search_allowed": _web_search_admin_allowed(sysset),
    }


def _ext_keys_view(sysset: dict) -> dict:
    """設定の表示の `ext_keys`（利用者本人による外部連携 API キー自己発行と外部からの簡易回答の既定）。"""
    # 許可トグルは既定 false。`self_issued_active_count` は OFF で保存する前の確認ダイアログ用（失効/期限切れは除く）。`daily_quota_default` は自己発行キーの 1 日あたり呼び出し上限の既定/上限（`configured`＝管理者の生値・`effective`＝未設定時のフォールバック込みの適用値・`default`＝組み込みのフォールバック値）。
    return {
        "user_api_keys_allowed": bool(sysset.get("user_api_keys_allowed") or False),
        "user_api_keys_permissions": sysset.get("user_api_keys_permissions") or [],
        "self_issued_active_count": store.count_self_issued_active_api_keys(),
        "daily_quota_default": {
            "configured": sysset.get("user_api_keys_daily_quota_default"),
            "effective": store.resolve_self_issued_daily_quota_cap(sysset),
            "default": store.SELF_ISSUED_DAILY_QUOTA_DEFAULT_FALLBACK,
        },
        # 個人設定で接続先を選んでいない利用者の Codex の接続先（`effective` は未設定のときの自動選択込み）。
        "codex_default_model_provider": provider_defaults.codex_info(sysset),
    }


def _openai_endpoint_view(sysset: dict, effective: tuple) -> dict:
    """設定の表示の `openai_endpoint`（OpenAI 互換 API の接続先の生値と実効値）。"""
    # 本家／Azure OpenAI／その他 OpenAI 互換。`configured` は admin が保存した生値（未設定なら None）、`effective` は `sherpa/llm.py` による解決結果。base URL は管理画面の入力欄そのものなので伏せない（個人設定の読み取り専用表示はホスト名のみ）。
    eff_openai_kind, eff_openai_base_url, eff_openai_auth_header, eff_openai_api_version = effective
    return {
        "configured": {
            "kind": sysset.get("openai_endpoint_kind"),
            "base_url": sysset.get("openai_base_url"),
            "auth_header": sysset.get("openai_auth_header"),
            "api_version": sysset.get("openai_api_version"),
        },
        "effective": {
            "kind": eff_openai_kind,
            "base_url": eff_openai_base_url,
            "auth_header": eff_openai_auth_header,
            "api_version": eff_openai_api_version,
        },
        "kinds": ["openai", "azure", "custom"],
        "auth_headers": ["bearer", "api-key"],
    }


def _model_catalog_view(sysset: dict) -> dict:
    """設定の表示の `model_catalog`（使えるモデル一覧＋用途別既定）。"""
    # 管理画面は「選択中のクラウドプロバイダ＋Ollama＋Codex」の列だけを描く。`effective` は組み込み既定に管理者設定を重ねた解決結果（セル単位）、`configured` は管理者が保存した生値（未設定なら null）。
    return {
        "configured": model_catalog.carry_legacy_extract(sysset.get("model_catalog")),
        "effective": model_catalog.get_catalog(sysset),
        # 組み込み既定のみ（管理者設定を重ねない）。管理画面がセルの値が既定と異なるかを判定する基準。
        "builtin": model_catalog.get_catalog({}),
        "providers": list(model_catalog.PROVIDERS),
        "usages": list(model_catalog.USAGES),
    }


def _arms_view(sysset: dict) -> dict:
    """設定の表示の `arms`（取り込みアームの既知・実効・生値・既定・導入状況）。"""
    from sherpa.ingest import arms as ingest_arms
    return {
        "known": ingest_arms.known_arm_names(),
        "enabled": ingest_arms.enabled_arm_names(),  # 実効（system_settings 反映済）。
        "configured": sysset.get("arms_enabled"),  # 全体設定の生値（未設定=None＝既定）。
        "env_default": ingest_arms.env_default_arm_names(),  # 未設定に戻したときの実効（既定）。
        "available": ingest_arms.arm_availability(),  # 各アームがこの端末で実際に使えるか（未導入案内用）。
    }


def _legacy_backend_view(sysset: dict) -> dict:
    """設定の表示の `legacy_backend`（旧形式変換バックエンドと、LibreOffice・office_com の検出状態）。"""
    from sherpa.ingest.arms.legacy_convert import settings, soffice, office_probe
    return {
        "configured": sysset.get("legacy_backend"),  # 生値（未設定=None＝既定に従う）。
        "effective": settings.legacy_backend_name(),  # system>既定（none|libreoffice|office_com）。
        "default": settings.env_default_backend(),  # 未設定に戻したときの実効（既定）。
        "options": list(settings.BACKEND_OPTIONS),  # 選択肢（none|libreoffice|office_com）。
        "libreoffice": {
            "available": soffice.soffice_available(),  # soffice 検出の有無。
            "version": soffice.soffice_version(),  # 検出時のバージョン（未検出は None）。
        },
        # office_com の到達性と動作形態。mode="direct"（同一マシン・URL 未設定かつ powershell 検出＝既定）｜"http"（別ホストのワーカー・URL 設定済み）｜"unavailable"（どちらも無し）。configured_url で「URL 未設定」と「設定済みだが不達」を UI が区別できる。versions は healthz の各 Office バージョン（不達/未検出なら None）。
        "office_com": {
            "configured_url": office_probe.office_com_configured(),
            "mode": office_probe.office_com_mode(),
            "powershell": office_probe.powershell_available(),
            "available": office_probe.office_com_available(),
            "versions": (office_probe.office_com_healthz() or {}).get("versions"),
        },
    }


def _vlm_view(sysset: dict) -> dict:
    """設定の表示の `vlm`（視覚読み取りの VLM 設定）。"""
    from sherpa.ingest.arms import vision_arm
    # 既定＝ローカル（Ollama）。クラウド（OpenAI）は cloud_allowed=true（管理者が明示許可）のときだけ有効。
    return {
        "configured": sysset.get("vlm"), "invalid": vision_arm.invalid_vlm_provider() is not None,  # configured は生値（未設定=None＝既定へ）。
        # 解決結果（provider/model/cloud_allowed/ollama_url）。provider/model/ollama_url は system>既定（ollama_url は中央の Ollama 接続先）。
        "effective": vision_arm.vlm_config(),
        "default": vision_arm.env_default_vlm(),  # 未設定に戻したときの実効（cloud は常に false）。
        "available": vision_arm.vlm_usable(),  # 実効的に使えるか（ネットワーク I/O なし）。
        "providers": list(vision_arm._KNOWN_PROVIDERS),  # ローカル(ollama)/クラウド(openai)。
        "openai_key_present": bool(vision_arm._openai_key()),  # クラウド選択時のキー未設定案内用。
    }


def _depth_profile_view(sysset: dict) -> dict:
    """設定の表示の `depth_profile`（調べる深さの基準値）。"""
    from sherpa import agentic_search
    # 標準時の値。`effective` は `depth_profile.effective_base()`（system_settings→コード既定）の解決結果、`default` はコード既定（未設定に戻したときの実効値）。倍率表自体は固定でここでは編集しない。
    return {
        "grep_max_hits": {
            "configured": sysset.get("depth_base_grep_max_hits"),
            "effective": depth_profile.effective_base(sysset, "grep_max_hits", agentic_search.MAX_HITS),
            "default": agentic_search.MAX_HITS,
        },
        "read_window": {
            "configured": sysset.get("depth_base_read_window"),
            "effective": depth_profile.effective_base(sysset, "read_window", agentic_search.READ_WINDOW),
            "default": agentic_search.READ_WINDOW,
        },
        "codex_reasoning": {
            "configured": sysset.get("depth_base_codex_reasoning"),
            "effective": depth_profile.effective_base(
                sysset, "codex_reasoning", depth_profile.CODEX_REASONING_DEFAULT),
            "default": depth_profile.CODEX_REASONING_DEFAULT,
            "options": list(depth_profile.CODEX_REASONING_LEVELS),
        },
    }


def _chat_max_turns_view(sysset: dict) -> dict:
    """設定の表示の `chat_max_turns`（同時実行の上限）。"""
    from sherpa import chat_turns
    # 背景実行の受付・超過は 429・`sherpa/chat_turns.py::effective_limits`。`effective` はターン受付が実際に使う値（`effective_limits()` を直接呼ぶ）、`default` はコード既定。
    return {
        "per_user": {
            "configured": sysset.get("chat_max_turns_per_user"),
            "effective": chat_turns.effective_limits()[0],
            "default": chat_turns.MAX_TURNS_PER_USER,
        },
        "global": {
            "configured": sysset.get("chat_max_turns_global"),
            "effective": chat_turns.effective_limits()[1],
            "default": chat_turns.MAX_TURNS_GLOBAL,
        },
    }


def _workspace_view(sysset: dict) -> dict:
    """設定の表示の `workspace`（個人ファイルの 1 件あたりの上限と保持日数）。"""
    # `effective` は `workspace_limits` が実際に使う値、`default` はコード既定。
    return {
        "max_bytes": {
            "configured": sysset.get("workspace_max_bytes"),
            "effective": workspace_limits.max_bytes(),
            "default": workspace_limits.MAX_BYTES_DEFAULT,
        },
        "ttl_days": {
            "configured": sysset.get("workspace_ttl_days"),
            "effective": workspace_limits.ttl_days(),
            "default": workspace_limits.TTL_DAYS_DEFAULT,
        },
    }


def _chat_examples_view(sysset: dict) -> dict:
    """設定の表示の `chat_examples`（チャット画面のクイック入力例）。"""
    # ウェルカム画面のチップ。`configured` は生値（未設定なら null）、`effective` は実際に表示される内容（非表示なら空リスト）、`default` は組み込み既定の 4 例（フロントの `web/chat/state.js::DEFAULT_EXAMPLES` と一致させる必要があり、ずれの確認用に返す）。
    return {
        "configured": sysset.get("chat_examples"),
        "effective": chat_examples.effective_examples(sysset),
        "default": list(chat_examples.DEFAULT_ITEMS),
        "max_items": chat_examples.MAX_ITEMS,
        "max_item_length": chat_examples.MAX_ITEM_LENGTH,
    }


def _admin_settings_view() -> dict:
    """GET/PUT 共通の応答。現行値（system_settings の生値）と実効値（既定込みの解決結果）を返す。`configured` は生値（未設定なら null）、`env_default`/`default` は未設定に戻したときの値で、UI の既定表示に使う。"""
    # 守ること: 遅延 import は設定を読む前にこの順で全部走らせる（各補助関数は同じモジュールを引き直す）。
    from sherpa import agentic_search, chat_turns, keys, llm  # noqa: F401
    from sherpa.ingest import arms as ingest_arms  # noqa: F401
    from sherpa.ingest import llm_render, ocr_switch
    from sherpa.ingest.arms import vision_arm; from sherpa.ingest.arms.legacy_convert import settings, soffice, office_probe  # noqa: F401
    sysset = store.get_system_settings()
    eff_openai_endpoint = _effective_openai_endpoint(sysset)
    return {
        "cloud": _cloud_view(sysset),
        "ext_keys": _ext_keys_view(sysset),
        "openai_endpoint": _openai_endpoint_view(sysset, eff_openai_endpoint),
        "model_catalog": _model_catalog_view(sysset),
        "arms": _arms_view(sysset),
        "legacy_backend": _legacy_backend_view(sysset),
        # 外部の道具の導入状況（sherpa/required_tools.py・短時間キャッシュ）。
        "required_tools": required_tools.snapshot(),
        "rag_llm_render": llm_render.admin_view(sysset),
        "ocr": ocr_switch.admin_view(sysset),
        "vlm": _vlm_view(sysset),
        # Ollama 接続先の SSRF allowlist。loopback（localhost・127.0.0.0/8・::1）と中央の既定接続先は常に許可されるため、ここに登録するのはそれ以外に利用者へ選ばせる接続先だけ（`llm.assert_ollama_url_allowed`）。
        "ollama_allowlist": {
            "configured": sysset.get("ollama_allowlist"),  # 生値（未設定=None＝loopback と中央の既定接続先だけ許可）。
            # 実際に許可される非 loopback 接続先（中央の既定接続先＋DB の admin allowlist・env は初回シード時の一度きりの追加を除き影響しない・`llm._allowlisted_hosts()`）。host:port のみで秘密情報は含まない。
            "effective": sorted(f"{h}:{p}" for h, p in llm._allowlisted_hosts(sysset)),
        },
        # Webhook 宛先の SSRF allowlist。`ollama_allowlist` と型は同じだが loopback を暗黙許可せず、ここに出る host:port が許可先の全て（`webhooks.assert_webhook_url_allowed`）。
        "webhook_allowlist": {
            "configured": sysset.get("webhook_allowlist"),
            "effective": sorted(f"{h}:{p}" for h, p in webhooks._allowlisted_hosts(sysset)),
        },
        # 会話ごとの Codex resume セッションの保持日数。未設定は既定 30 日、明示的な 0 だけが「無制限」（`effective_codex_session_retention_days`・`api._sweep_expired_codex_sessions`）。
        "logs": log_settings.view(sysset),
        "codex_session_retention_days": {
            "configured": sysset.get("codex_session_retention_days"),  # 生値（未設定=None）。
            "effective": effective_codex_session_retention_days(sysset),
            "default": CODEX_SESSION_RETENTION_DAYS_DEFAULT,
        },
        # 素の Codex モード。`effective` は `codex_sandbox.codex_mode()`（実行時に provider.py が見るのと同じ値）。plain では下の depth_profile は Codex に渡らない（設定自体は残す）。
        "codex_mode": {
            "configured": sysset.get("codex_mode"),
            "effective": codex_sandbox.codex_mode(sysset),
            "default": "standard",
            "options": list(codex_sandbox.CODEX_MODES),
        },
        "depth_profile": _depth_profile_view(sysset),
        # 埋め込み HTTP の同時送信数（`embeddings.embed()` が `_window_batches` を並列送信する本数）。
        **embed_tuning.view(sysset),
        "chat_max_turns": _chat_max_turns_view(sysset),
        # Codex の MCP ツール結果 1 件あたりのバイト予算（管理者設定）。`effective` は `agentic_search.effective_tool_result_max_bytes()`（settings > コード既定）の解決結果、`default` はコード既定（精度優先）。
        "agentic_budget": {
            "per_result": {
                "configured": sysset.get("agentic_budget_per_result"),
                "effective": agentic_search.effective_tool_result_max_bytes(sysset),
                "default": agentic_search.TOOL_RESULT_MAX_BYTES,
            },
            # 回答の中で画像として開いたページの区切りの数。`effective` は回答の側が道具のサーバーへ渡す値。
            "pdf_image_section_pages": {
                "configured": sysset.get(mcp_view_record.SECTION_PAGES_SETTING),
                "effective": mcp_view_record.effective_section_pages(sysset),
                "default": mcp_view_record.SECTION_PAGES_DEFAULT,
            },
        },
        "workspace": _workspace_view(sysset),
        "chat_examples": _chat_examples_view(sysset),
    }
