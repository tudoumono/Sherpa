from __future__ import annotations

from urllib.parse import urlparse

_OPENAI_ENDPOINT_KINDS = frozenset({"openai", "azure", "custom"})
_OPENAI_AUTH_HEADERS = frozenset({"bearer", "api-key"})


def _mock_validate_openai_base_url(base: str) -> str | None:
    """`sherpa/llm.py::assert_openai_base_url_allowed` の簡易再現。

    純関数（I/O なし）＝`PUT /admin/settings` と `POST /admin/settings/openai-endpoint-test` の
    両モックが同じ判定を共有する契約（enum・https・userinfo・query・port の各検証を実バックエンドと
    揃え、e2e が本来 422 になるはずの入力を素通りさせない）。妥当なら `None`、不正ならエラー文言。
    """
    try:
        p = urlparse(base)
    except ValueError:
        return "不正な接続先 URL です（解析できません）"
    if not p.hostname:
        return "接続先 URL にホスト名がありません"
    if p.username or p.password:
        return "接続先 URL にユーザー情報（user:pass@）を含められません"
    try:
        _ = p.port   # 遅延評価＝明示アクセスしないと非数値/範囲外ポートが素通りする（urlparse の仕様）。
    except ValueError:
        return "接続先 URL のポート番号が不正です"
    if p.query or p.fragment:
        return "接続先 URL にクエリ/フラグメントを含められません（API バージョンは別欄で設定してください）"
    if p.scheme != "https":
        return "接続先 URL は https:// のみ許可されます（API キーを平文送信しないため）"
    return None


def _mock_validate_openai_endpoint_fields(body: dict) -> tuple[str, str] | None:
    """`PUT /admin/settings` の openai_endpoint_* 4項目と `POST /admin/settings/openai-endpoint-test`
    の同名 4 フィールドの両方から呼べる共通検証（純関数）。不正なら `(422 用の理由文字列, フィールド名)`
    を返し、妥当なら `None`。enum（kind/auth_header）・base_url（`_mock_validate_openai_base_url`）を
    body に含まれるものだけ検証する（実サーバの部分更新と同じ＝未指定キーは検証しない・クロス検証
    （kind!=openai は実効 base_url 必須）は別関数 `_mock_validate_openai_endpoint_cross` が
    マージ後の値で行う）。
    """
    kind = body.get("openai_endpoint_kind")
    if kind is not None and kind not in _OPENAI_ENDPOINT_KINDS:
        return f"openai_endpoint_kind は openai/azure/custom のいずれかです: {kind!r}", "openai_endpoint_kind"
    auth_header = body.get("openai_auth_header")
    if auth_header is not None and auth_header not in _OPENAI_AUTH_HEADERS:
        return f"openai_auth_header は bearer/api-key のいずれかです: {auth_header!r}", "openai_auth_header"
    base_url = body.get("openai_base_url")
    if base_url:
        err = _mock_validate_openai_base_url(base_url)
        if err:
            return err, "openai_base_url"
    return None


def _mock_openai_endpoint_pending(configured: dict, body: dict) -> dict:
    """`PUT /admin/settings` の実サーバ側 `_eff_kind`/`_eff_base` 計算
    （`sherpa/routers/extras/settings.py::admin_settings_put`）・接続テストの `pending`
    （`admin_openai_endpoint_test`）が両方とも行う「現在の実効値 + この1回の body の該当フィールド
    で上書き」を、mock 側でも同じ形（long キー）で組み立てる（PUT/POST 共有・純関数）。

    `configured`（mock の view: `openai_endpoint.configured`・短縮キー kind/base_url/auth_header/
    api_version）を long キー（`openai_endpoint_kind` 等）へ変換したものを土台にし、`body` に
    含まれるフィールドだけで上書きする（未指定キーは現在値を維持＝部分更新）。
    """
    pending = {
        "openai_endpoint_kind": configured.get("kind"),
        "openai_base_url": configured.get("base_url"),
        "openai_auth_header": configured.get("auth_header"),
        "openai_api_version": configured.get("api_version"),
    }
    for field in ("openai_endpoint_kind", "openai_base_url", "openai_auth_header", "openai_api_version"):
        if field in body:
            pending[field] = body[field]
    return pending


def _mock_infer_openai_endpoint_kind(explicit_kind: str | None, base_url: str) -> str:
    """kind 未指定なら base_url の host から推定する（`sherpa/llm.py::openai_endpoint_kind()` の
    host 推定の簡易再現・PUT/POST 共有）。"""
    if explicit_kind:
        return explicit_kind
    if base_url:
        host = base_url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
        return "azure" if host.endswith((".openai.azure.com", ".services.ai.azure.com")) else "custom"
    return "openai"


def _mock_validate_openai_endpoint_cross(kind: str, base_url: str) -> str | None:
    """`llm.assert_openai_endpoint_consistent()` と同じクロス検証（kind が openai 以外なら実効
    base_url が必須）を PUT/POST 共有の純関数として切り出す。マージ後
    （`_mock_openai_endpoint_pending`）の値で判定すること＝`{"openai_endpoint_kind": "azure"}`
    単独の送信でも、現在の実効 base_url が空なら 422（body 単体でなく実効値で見る）。"""
    if kind != "openai" and not base_url:
        return "接続先が「OpenAI 本家」以外のときは、接続先 URL（openai_base_url）が必要です"
    return None


# 調べる深さの基準値（`sherpa/routers/extras/settings.py::SystemSettingsReq` の StrictInt+Field(ge,le)
# と同じ範囲）。整数以外・bool・範囲外はすべて 422（実 API の pydantic 検証を模す）。
_DEPTH_BASE_INT_BOUNDS = {
    "embed_parallel": (1, 16),
    "depth_base_grep_max_hits": (1, 1000),
    "depth_base_read_window": (10, 400),
}
_DEPTH_BASE_CODEX_REASONING_LEVELS = ("minimal", "low", "medium", "high", "xhigh")

# チャット同時実行の上限（`sherpa/routers/extras/settings.py::SystemSettingsReq` の StrictInt+Field(ge,le)
# と同じ範囲）。`_mock_validate_depth_base_int` を共用する（型/範囲の判定形は depth_base_* と同じ）。
_CHAT_MAX_TURNS_INT_BOUNDS = {
    "chat_max_turns_per_user": (1, 16),
    "chat_max_turns_global": (1, 64),
}


def _mock_validate_chat_max_turns(body: dict):
    """`admin_settings_put` の chat_max_turns_* 検証を模す純関数（`_mock_validate_agentic_budget`
    と同型）。問題なければ None、あれば実 API と同形の `detail`。"""
    for key, (lo, hi) in _CHAT_MAX_TURNS_INT_BOUNDS.items():
        if key not in body:
            continue
        val = body[key]
        if val is None:
            continue   # 未設定へ戻す（有効な選択）
        err = _mock_validate_depth_base_int(key, val, lo, hi)
        if err:
            return err
    return None

# BUDGET-1（2026-09-02-RAG表現の全形式展開と文脈保持.md §3.4）: agentic search の tool-result
# バイト予算（`sherpa/routers/extras/settings.py::SystemSettingsReq` の StrictInt+Field(ge,le) と
# 同じ範囲）。`_mock_validate_depth_base_int` を共用する（型/範囲の判定形は depth_base_* と同じ）。
_AGENTIC_BUDGET_INT_BOUNDS = {
    "agentic_budget_per_result": (1024, 8 * 1024 * 1024), "pdf_image_section_pages": (1, 50),
}


def _mock_validate_agentic_budget(body: dict):
    """`admin_settings_put` の agentic_budget_* 検証を模す純関数（`_mock_validate_depth_base` と
    同型）。問題なければ None、あれば実 API と同形の `detail`。"""
    for key, (lo, hi) in _AGENTIC_BUDGET_INT_BOUNDS.items():
        if key not in body:
            continue
        val = body[key]
        if val is None:
            continue   # 未設定へ戻す（有効な選択）
        err = _mock_validate_depth_base_int(key, val, lo, hi)
        if err:
            return err
    return None


def _mock_normalize_codex_reasoning(val):
    """`depth_base_codex_reasoning` の正規化（実 API の `_validate_depth_base_codex_reasoning`
    と同じ `strip().lower()`）。文字列以外・None はそのまま返す（型検証は呼び出し側の責務）。"""
    return val.strip().lower() if isinstance(val, str) else val


def _mock_validate_depth_base_int(key: str, val, lo: int, hi: int):
    """整数項目1つ分の pydantic 風エラー detail（実 API の StrictInt+Field(ge,le) と同形の
    リスト）。問題なければ None。"""
    if isinstance(val, bool) or not isinstance(val, int):
        return [{"type": "int_type", "loc": ["body", key],
                 "msg": "Input should be a valid integer", "input": val}]
    if val < lo:
        return [{"type": "greater_than_equal", "loc": ["body", key],
                 "msg": f"Input should be greater than or equal to {lo}", "input": val, "ctx": {"ge": lo}}]
    if val > hi:
        return [{"type": "less_than_equal", "loc": ["body", key],
                 "msg": f"Input should be less than or equal to {hi}", "input": val, "ctx": {"le": hi}}]
    return None


def _mock_validate_depth_base(body: dict):
    """`admin_settings_put` の depth_base_* 検証を模す純関数（PUT ハンドラ共有）。問題なければ
    None、あれば実 API と同形の `detail`（整数6項目の型/範囲違反と `depth_base_codex_reasoning`
    の型違反は pydantic 風のリスト、語彙不一致だけは実装の `HTTPException` と同じ文字列）を返す。
    語彙判定は正規化後（`strip().lower()`）の値で行う——大文字・前後空白も実 API と同じく受理する。"""
    for key, (lo, hi) in _DEPTH_BASE_INT_BOUNDS.items():
        if key not in body:
            continue
        val = body[key]
        if val is None:
            continue   # 未設定へ戻す（有効な選択）
        err = _mock_validate_depth_base_int(key, val, lo, hi)
        if err:
            return err
    if "depth_base_codex_reasoning" in body:
        val = body["depth_base_codex_reasoning"]
        if val is not None:
            if not isinstance(val, str):
                return [{"type": "string_type", "loc": ["body", "depth_base_codex_reasoning"],
                         "msg": "Input should be a valid string", "input": val}]
            if _mock_normalize_codex_reasoning(val) not in _DEPTH_BASE_CODEX_REASONING_LEVELS:
                options = "/".join(_DEPTH_BASE_CODEX_REASONING_LEVELS)
                return f"depth_base_codex_reasoning は {options} のいずれかで指定してください"
    return None
