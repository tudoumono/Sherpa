from __future__ import annotations


def _default_model_catalog() -> dict:
    """組み込み既定の使えるモデル一覧（呼ぶたびに独立した新しい辞書を返す）。"""
    return {
        "openai": {
            "chat": {"allowed": ["gpt-5.5", "gpt-5.4-mini"], "default": "gpt-5.5"},
            "extract": {"allowed": ["gpt-5.5", "gpt-5.4-mini"], "default": "gpt-5.5"},
            "embed": {"allowed": ["text-embedding-3-small", "text-embedding-3-large"],
                      "default": "text-embedding-3-small"},
            "subsearch": {"allowed": ["gpt-5.4-mini", "gpt-4o-mini"], "default": "gpt-5.4-mini"},
        },
        "ollama": {
            "chat": {"allowed": ["qwen2.5"], "default": "qwen2.5"},
            "extract": {"allowed": ["qwen2.5"], "default": "qwen2.5"},
            "subsearch": {"allowed": ["qwen2.5"], "default": "qwen2.5"},
            "embed": {"allowed": ["bge-m3", "nomic-embed-text"], "default": "bge-m3"},
        },
        "codex": {"codex": {"allowed": ["gpt-5.5"], "default": "gpt-5.5"}},
    }


# 組み込みの質問例4例（実サーバ `sherpa/chat_examples.py::DEFAULT_ITEMS`／
# `web/chat/state.js::DEFAULT_EXAMPLES` と一致させる）。
_CHAT_EXAMPLES_DEFAULT = (
    '消費税率を変更すると、影響がありそうな箇所を教えてください。',
    '夜間バッチが異常終了しました。原因の候補を教えてください。',
    '消費税の端数処理の仕様を教えてください。',
    '登録されている資料の内容を要約した概要資料を作ってください。',
)

# S1（2026-07-08-設定分離とUI整備.md）: GET /admin/settings の既定応答（全体設定の現行値＋実効値）。
# admin-settings.html の描画・保存 e2e 用。configured=None＝未設定（既定/env に従う）状態。
SYSTEM_SETTINGS_VIEW = {
    "logs": {
        key: {"configured": None, "effective": default, "default": default, "min": low, "max": high}
        for key, default, low, high in [
            ("log_retention_days", 30, 1, 3650), ("log_error_retention_days", 90, 1, 3650),
            ("log_usage_retention_days", 30, 1, 3650), ("log_max_mb", 50, 1, 1024), ("log_total_mb", 2048, 10, 1048576)]
    },
    # クラウド AI プロバイダの中央設定。既定は openai・個人キー許可 OFF（既定 false）・キーは未設定。
    "cloud": {
        "provider": "openai",
        # FBK-1 RV1（2026-09-01）: 生の保存値（未選択＝一度も PUT されていなければ None）。
        # 既定モックは「クラウドを一度も選んでいない」状態＝None（`provider` は既定込みの実効値）。
        "provider_raw": None,
        "providers": ["openai"],
        # 保存済みの cloud_provider が閉じたプロバイダのときだけその名前（未選択扱い・画面が警告する）。
        "retired_provider": None,
        "personal_api_keys_allowed": False,
        "openai_key_set": False,
        "ollama_url": "http://localhost:11434",
        "personal_keys_in_use_count": 0,
        # WEB-1: Codex の Web 検索を管理者が許可しているか（既定 false）。
        "web_search_allowed": False,
    },
    # 利用者による API キー自己発行の許可トグル（既定 false・個別テストが `system_settings=`
    # 上書きで true に切り替える）。
    "ext_keys": {"user_api_keys_allowed": False, "user_api_keys_permissions": [], "self_issued_active_count": 0,
                "daily_quota_default": {"configured": None, "effective": 100, "default": 100},
                "codex_default_model_provider": {"configured": None, "effective": "ollama", "default": "auto"}},
    # SET-2c: OpenAI 互換 API の接続先（本家／Azure OpenAI／その他 OpenAI 互換）。既定は本家・未設定。
    "openai_endpoint": {
        "configured": {"kind": None, "base_url": None, "auth_header": None, "api_version": None},
        "effective": {"kind": "openai", "base_url": "https://api.openai.com/v1",
                     "auth_header": "bearer", "api_version": ""},
        "kinds": ["openai", "azure", "custom"],
        "auth_headers": ["bearer", "api-key"],
    },
    # 使えるモデル一覧＋用途別既定。`effective`/`builtin` は独立した辞書（同一オブジェクトを共有
    # しない＝PUT ハンドラが `effective` を in-place 更新しても `builtin`（組み込み既定の基準値）が
    # 巻き込まれない）。
    "model_catalog": {
        "configured": None,
        "effective": _default_model_catalog(),
        "builtin": _default_model_catalog(),
        "providers": ["openai", "ollama", "codex"],
        "usages": ["chat", "embed", "subsearch", "codex", "render"],
    },
    "arms": {
        # known_arm_names() はソート済み（markitdown 系は 2026-08 撤去＝現行3本: ooxml/pdf_text/vision）。
        "known": ["ooxml", "pdf_text", "vision"],
        "enabled": ["ooxml", "pdf_text"],
        "configured": None,
        "env_default": ["ooxml", "pdf_text"],
        # pypdf・markitdown[all] は requirements.txt に同梱既定（2026-07-08）＝通常は全アーム available（未導入案内は
        # 出ない）。markitdown_ocr（VLM）も既定ローカル（ollama）＝設定として使える扱い。
        "available": {"ooxml": True, "pdf_text": True, "markitdown": True, "markitdown_ocr": True},
    },
    # ⑤（feedback-batch-2026-07-08）: 視覚読み取り（markitdown_ocr）の VLM 設定。既定＝ローカル（Ollama）・
    # クラウド（OpenAI）は cloud_allowed=true（管理者が明示許可）のときだけ有効。
    "vlm": {
        "configured": None,
        "effective": {"provider": "ollama", "model": "qwen2.5vl", "cloud_allowed": False,
                      "ollama_url": "http://localhost:11434"},
        "default": {"provider": "ollama", "model": "qwen2.5vl", "cloud_allowed": False},
        "available": True,
        "providers": ["ollama", "openai"],
        "openai_key_present": False,
    },
    # W0/W1/W2'（2026-07-08-旧Office変換2系統.md）: 旧形式（.doc/.xls/.ppt）変換バックエンド。既定＝soffice 未検出・
    # office_com は URL 未設定かつ direct（powershell）未検出＝unavailable（不達）。
    "legacy_backend": {
        "configured": None,
        "effective": "none",
        "default": "none",
        "options": ["none", "libreoffice", "office_com"],
        "libreoffice": {"available": False, "version": None},
        "office_com": {"configured_url": False, "mode": "unavailable", "powershell": False,
                       "available": False, "versions": None},
    },
    "required_tools": [
        {"id": "libreoffice", "label": "LibreOffice", "installed": False, "version": None,
         "used_by": ["古い形式（.doc / .xls / .ppt）の変換"], "how_to_install": "sudo apt-get install -y libreoffice",
         "detail": None},
        {"id": "chromium", "label": "Chromium", "installed": True, "version": None,
         "used_by": ["スライドの PDF / PowerPoint 出力"], "how_to_install": "npx playwright install chromium",
         "detail": None},
    ],
    # L5（2026-09-02-RAG表現の全形式展開と文脈保持.md §8.6-1）: rag.md の LLM 成形トグル。既定 on。
    "rag_llm_render": {"configured": None, "effective": True, "default": True, "options": ["on", "off"]}, "ocr": {"configured": None, "effective": False, "default": False, "env_override": None},
    # R2a-S2（2026-07-13 横断レビュー対応）: Ollama 接続先の SSRF allowlist。既定（未設定）は
    # loopback のみ許可＝配下 effective は空（loopback 自体は暗黙許可のためここには出ない）。
    "ollama_allowlist": {"configured": None, "effective": []},
    # PART-6（2026-09-05-Webhook通知.md W3）: Webhook 宛先の SSRF allowlist。`ollama_allowlist` と
    # 同型（既定 loopback のみ許可＝配下 effective は空）。
    "webhook_allowlist": {"configured": None, "effective": []},
    # R1b（2026-07-13 横断レビュー対応・Codex ネイティブ resume・決定5）→ 初期構成の既定
    # （決定2026-09-19）: Codex resume セッションの保持日数。既定（未設定）は 30 日
    # （明示的な 0 だけ無制限）。フェーズ7-1（response_model 実測）で発見した実ドリフト
    # 是正＝旧モックはこのキーを欠いていた（実 GET /admin/settings は常に持つ）。
    "codex_session_retention_days": {"configured": None, "effective": 30, "default": 30},
    # SC-6c（調べる深さの基準値・調べ方ブロック §3.2）: 既定（未設定）は各モジュールの env 既定値
    # （`sherpa/agentic_search.py`・Codex は `SHERPA_CODEX_REASONING` 既定 "low"）。
    "depth_profile": {
        "grep_max_hits": {"configured": None, "effective": 30, "default": 30},
        "read_window": {"configured": None, "effective": 40, "default": 40},
        "codex_reasoning": {"configured": None, "effective": "low", "default": "low",
                            "options": ["minimal", "low", "medium", "high", "xhigh"]},
    },
    # チャット同時実行の上限（`sherpa/chat_turns.py::effective_limits`）。既定（未設定）は env 既定値
    # （`MAX_TURNS_PER_USER`=2／`MAX_TURNS_GLOBAL`=8）。depth_profile の各項目と同型。
    # 埋め込み HTTP の同時送信数。既定（未設定）は
    # `sherpa/embeddings.py::EMBED_PARALLEL_DEFAULT`（4）。env フォールバックは持たない。
    "embed_parallel": {"configured": None, "effective": 4, "default": 4},
    "embed_dim": {"configured": None, "effective": 1536, "default": 1536, "min": 64, "max": 4096, "applies": True},
    "embed_provider": {"configured": None, "effective": "auto", "default": "auto", "options": ["auto", "ollama"], "ollama_model": "bge-m3"},
    "search_embed_timeout_s": {"configured": None, "effective": 10, "default": 10, "min": 1, "max": 120},
    "embed_request_timeout_s": {"configured": None, "effective": 60, "default": 60, "min": 10, "max": 600},
    "embed_batch_size": {"configured": None, "effective": 50, "default": 50, "min": 1, "max": 200},
    # 素の Codex モード（docs/archive/2026-09-24-素のCodexモード.md §1.1）。
    "codex_mode": {"configured": None, "effective": "standard", "default": "standard", "options": ["standard", "plain"]},
    "chat_max_turns": {
        "per_user": {"configured": None, "effective": 2, "default": 2},
        "global": {"configured": None, "effective": 8, "default": 8},
    },
    # 個人ファイル（workspace）の 1 件あたりの上限（バイト）と保持日数（`sherpa/workspace_limits.py`）。
    "workspace": {
        "max_bytes": {"configured": None, "effective": 10485760, "default": 10485760},
        "ttl_days": {"configured": None, "effective": 90, "default": 90},
    },
    # BUDGET-1（2026-09-02-RAG表現の全形式展開と文脈保持.md §3.4）: agentic search の tool-result
    # バイト予算（1件あたり）。既定（未設定）はコード既定（精度優先・262144
    # ＝`sherpa/agentic_search.py::TOOL_RESULT_MAX_BYTES` と一致）。モデルの窓由来の上限との min()（旧 BUDGET-2・管理画面のモデル窓登録表）
    # は撤去済み（`sherpa/api_models/settings_view.py::AgenticBudgetAdminInfo` と同じ形＝`window`/`model_windows`
    # キーは応答に含まれない）。
    "agentic_budget": {
        "per_result": {"configured": None, "effective": 262144, "default": 262144},
        "pdf_image_section_pages": {"configured": None, "effective": 5, "default": 5}},
    # チャット画面のクイック入力例（`sherpa/chat_examples.py`）。既定（未設定）は表示・組み込み4例
    # （`GET /settings` の非 admin 向け `chat_examples` は None を返す＝下記 SETTINGS_RESP 参照）。
    "chat_examples": {
        "configured": None,
        "effective": list(_CHAT_EXAMPLES_DEFAULT),
        "default": list(_CHAT_EXAMPLES_DEFAULT),
        "max_items": 8,
        "max_item_length": 200,
    },
}


# S3（mock 契約ドリフト対策）: 以下は元ハンドラ内のインライン応答を定数へホイストしたもの
# （挙動不変）。機械可読レジストリ MOCKED（mock_api.py）と合わせて、実 API との形状突合
# （tests/api/test_mock_api_contract.py）の対象にしやすくする。

HEALTH_SUMMARY_RESP = {"status": "ok", "checked_at": "2026-07-01T09:00:00+00:00"}

CONFIG_RESP = {"agent": "codex", "label": "Codex", "model": "gpt-5.5"}
# GET /config の実応答は agent ごとにラベルが変わる（`sherpa/providers/__init__.py::provider_info`）。
# ハンドラ側（PUT /settings 後の GET /config）が `settings_resp["agent"]` から動的に組み立てるための
# 表示名テーブル（`SETTINGS_RESP.constructs_available` のラベルと揃える・実サーバの厳密な文言とは
# 別物＝あくまでモックの表示整合性のため）。
_CONFIG_AGENT_LABELS = {
    "heuristic": "利用できないAI", "openai": "OpenAI",
    "ollama": "ローカル（Ollama）", "codex": "Codex",
}


# チャットで閉じた頭脳（実サーバ `sherpa/routers/system.py::_CLOSED_CHAT_AGENTS`・保存させない）。
_CLOSED_CHAT_AGENTS = ("heuristic", "gemini", "bedrock", "openai", "ollama")
# codex_model_provider の allowlist（実サーバ `agent_constructs.CODEX_MODEL_PROVIDERS`）。
_CODEX_MODEL_PROVIDERS = ("openai", "ollama")


def _recompute_construct_id(resp: dict) -> str:
    """`resp["agent"]`/`resp["codex_model_provider"]` から construct_id を導出する
    （実サーバ `sherpa/agent_constructs.py::construct_id`/`effective_agent` と同じ規則）。codex は
    codex_model_provider（既定 openai）で codex_openai/codex_ollama を区別する。空でない未知の値・
    文字列以外の非 None 値（`False`/`0`/`{}`/`[]` 等・PUT /settings の型/allowlist 検証をすり抜けた
    壊れた既存データ相当）は実サーバと同じく一覧に無い "codex_invalid" を返す（一覧外の値を
    codex_openai へ丸めない＝画面に実際と異なる構成が動いているという食い違いを見せない・
    `str(x or "")` 単独の truthiness 判定は falsy な非文字列を「未設定」に化けさせるため使わない）。
    それ以外は `constructs_available`（標準3）から agent が一致する id を探し、見つからなければ
    agent 名そのものを返す（選べない保存値は生値のまま保つ）。"""
    agent = resp.get("agent") or ""
    if agent == "codex":
        raw = resp.get("codex_model_provider")
        if raw is None or raw == "":
            provider = ""
        elif not isinstance(raw, str):
            return "codex_invalid"
        else:
            provider = raw.strip().lower()
        if not provider or provider == "openai":
            return "codex_openai"
        if provider == "ollama":
            return "codex_ollama"
        return "codex_invalid"
    for c in resp.get("constructs_available") or []:
        if c.get("agent") == agent:
            return c["id"]
    return agent


# GET /settings の実形状（sherpa/routers/system.py::_public_settings）。
SETTINGS_RESP = {"agent": "codex",   # construct_id="codex_openai" と一致させる（実サーバは両方同じ raw agent から導出）
                 "web_search_available": False,
                 "openai_key_set": True,
                 # S3（2026-08-18-AzureOpenAI対応）: 既定（env 未設定）は openai・ホスト名なし
                 # （画面は注記を出さない）。Azure 表示は tests/e2e 側で settings= 上書きにより検証する。
                 "openai_endpoint_kind": "openai", "openai_base_url_host": "",
                 "ollama_url": "http://localhost:11434",
                 # 実行構成（sherpa/agent_constructs.py）: 画面はこの一覧だけを描画する（標準2件）。
                 "codex_model_provider": "",
                 "construct_id": "codex_openai",
                 # 既定モックは「個人キー許可＝true・選択中プロバイダ＝openai」にそろえる
                 # （A6/A7 導入前から存在する大多数の e2e がキー入力欄の可視を前提にしているため）。
                 # A6 が false のときの挙動（キー欄が隠れる）は個別テストが `settings=` 上書きで検証する。
                 "cloud_provider": "openai", "personal_api_keys_allowed": True,
                 # 既定は利用者発行を許可しない（個別テストが
                 # `settings={**SETTINGS_RESP, "user_api_keys_allowed": True}` で上書き）。
                 "user_api_keys_allowed": False,
                 "user_api_keys_daily_quota_default": 100,
                 "constructs_available": [
                     {"id": "codex_openai", "agent": "codex", "codex_model_provider": "openai",
                      "label": "Codex 調査（OpenAI）", "hint": "Codex が自分で資料を探して調べる・モデルは OpenAI"},
                     {"id": "codex_ollama", "agent": "codex", "codex_model_provider": "ollama",
                      "label": "Codex 調査（Ollama）", "hint": "Codex が自分で資料を探して調べる・モデルは Ollama"},
                 ],
                 # チャット画面のクイック入力例（`sherpa/chat_examples.py::public_examples`）。
                 # None＝未設定（フロントは組み込み既定 `web/chat/state.js::DEFAULT_EXAMPLES` を使う）。
                 "chat_examples": None}
