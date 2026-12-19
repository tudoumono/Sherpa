"""システム系エンドポイント: `/healthz`・`/`（ルート）・`/config`・`/settings*`（ユーザー設定系）。
`healthz_router`/`settings_router`/`root_router` の 3 router を、api.py が元のエンドポイント位置にそれぞれ `app.include_router(...)` する（ルート表 golden の定義順を保つため）。
`sherpa.api` を import しない。
設計: docs/design/settings.md「個人設定に残るもの」
"""
from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

from sherpa import agent_constructs, chat_examples, keys, llm, model_catalog, required_tools, store
from sherpa.agents import (
    AGENT_PROVIDERS,
    _web_search_admin_allowed,
    provider_info,
)
from sherpa.deps import _current_user
from sherpa.api_models import system

_log = logging.getLogger("sherpa")


# /config・/settings*（設定）。router に tags を持たせない（各デコレータの tags と二重になりルート表 golden が一致しなくなる）。
settings_router = APIRouter()


# チャットで閉じた頭脳（保存させない。保存済みの値はチャット時に選び直しを案内する）。
_CLOSED_CHAT_AGENTS = frozenset({"heuristic", "gemini", "bedrock", "openai", "ollama"})


class SettingsReq(BaseModel):
    """個人設定の PUT ボディ。未指定のフィールドは変更しない。
    プロバイダ/モデルの選択・`codex_reasoning`・`codex_web_search`・`search_helper`・`system_prompt`・閉じたプロバイダ（gemini/bedrock）のキー・モデル欄は個人設定に無い。これらを送っても未知フィールドとして無視される（422 にならず保存もされない）。
    """
    agent: str | None = None
    # Codex CLI が接続するモデル提供元（openai / ollama）。Codex 構成のみ有効。
    codex_model_provider: str | None = None
    openai_api_key: str | None = None
    ollama_url: str | None = None


# 接続先（OpenAI／Azure OpenAI／その他 OpenAI 互換）を個人設定画面へ読み取り専用で表示するための補助。判定は `sherpa/llm.py::openai_base_url`/`openai_endpoint_kind` が唯一の真実源。実行時例外（DB 不達等）は安全側（openai・ホスト名なし）に倒す。
_INVALID_SAVED_BASE_URL_LABEL = "(不正な保存値)"


def _openai_base_url_host(system_settings: dict | None = None) -> str:
    """`llm.openai_base_url()` からホスト名だけを取り出す（パス・クエリ・認証情報は含めない）。
    `system_settings`（省略可）は `llm.openai_base_url()` へそのまま渡す（`_public_settings` が 1 応答内の単一スナップショットを渡し、kind と host が別世代にならないようにする）。
    表示前に `llm.assert_openai_base_url_allowed()` で再検証する（空白・バックスラッシュ混入の値は `urlsplit` が `hostname` にそのまま含めるため）。不合格なら固定文字列（`_INVALID_SAVED_BASE_URL_LABEL`）を返す。
    """
    try:
        url = llm.openai_base_url(system_settings)
    except Exception:
        return ""
    if not url:
        return ""
    try:
        llm.assert_openai_base_url_allowed(url)
    except ValueError:
        return _INVALID_SAVED_BASE_URL_LABEL
    except Exception:
        return ""
    try:
        from urllib.parse import urlsplit
        return urlsplit(url).hostname or ""
    except Exception:
        return ""


def _openai_endpoint_kind(system_settings: dict | None = None) -> str:
    """`llm.openai_endpoint_kind()` の値。例外時は "openai"（既定）に倒す。`system_settings`（省略可）は `_openai_base_url_host` と同じ理由でそのまま渡す。"""
    try:
        return llm.openai_endpoint_kind(system_settings) or "openai"
    except Exception:
        return "openai"


def _public_settings(s: dict) -> dict:
    # key_set は「今この設定で実際に使えるキーがあるか」を `keys.resolve_api_key`の結果で判定する。この関数内の system_settings 依存の解決（キー・agent 既定選択・cloud_provider・construct_id の A7 判定・モデルカタログ）は同じスナップショットで行う。
    sys_s = store.get_system_settings()
    openai_key = keys.resolve_api_key("openai", s, system_settings=sys_s)
    saved_agent = s["agent"]
    return {"agent": saved_agent or agent_constructs.default_agent(sys_s),
            # web_search の管理者許可は `system_settings.web_search_allowed`（管理画面「プロバイダ＋接続先」タブ）が唯一の真実源で、ここでは調べ方ブロックの Web 検索行の表示条件（web/chat/menus.js）にだけ使う。実行に使うかどうかは `ChatReq.web_search` だけで決まる。
            "web_search_available": _web_search_admin_allowed(sys_s),
            # 判定を provider 選択・health と同じ `agent_constructs.is_real_api_key` に揃える（プレースホルダ文字列でなければ真）。
            "openai_key_set": agent_constructs.is_real_api_key(openai_key),
            # 接続先の種類（openai/azure/custom）とホスト名のみ（キー・パスは出さない）。ユーザーごとには変わらない。
            "openai_endpoint_kind": _openai_endpoint_kind(sys_s),
            "openai_base_url_host": _openai_base_url_host(sys_s),
            "ollama_url": s["ollama_url"],
            # 4 構成（agent_constructs）: 現在の構成と、この環境で選べる構成の一覧。画面はこの一覧だけを描画する。
            "codex_model_provider": s.get("codex_model_provider") or "",
            "construct_id": agent_constructs.construct_id(s, system_settings=sys_s),
            "constructs_available": agent_constructs.available_constructs(system_settings=sys_s),
            "cloud_provider": keys.selected_cloud_provider(sys_s),
            "personal_api_keys_allowed": keys.personal_keys_allowed(sys_s),
            # 個人設定の「外部連携」欄を出し分けるフラグ（既定 false・personal_api_keys_allowed と同型）。
            "user_api_keys_allowed": bool(sys_s.get("user_api_keys_allowed") or False),
            # 自己発行キーの 1 日あたり呼び出し上限（既定/上限・管理者統制）。発行フォームのプレースホルダ表示用。
            "user_api_keys_daily_quota_default": store.resolve_self_issued_daily_quota_cap(sys_s),
            # チャット画面のクイック入力例（管理者設定・`sherpa/chat_examples.py`）。None＝未設定（フロントの既定を使う）。配列（空含む）＝管理者が明示設定済み（空配列＝非表示）。
            "chat_examples": chat_examples.public_examples(sys_s)}


@settings_router.get("/config", tags=["設定"], response_model=system.ConfigResponse)
def config_get(request: Request):
    """利用可能な AI プロバイダ情報（現在の設定を踏まえた provider_info）を返す。"""
    u = _current_user(request)
    return provider_info(store.get_settings(u["uid"]))


@settings_router.get("/settings", tags=["設定"], response_model=system.SettingsResponse)
def settings_get(request: Request):
    """現在ユーザーの設定を返す（API キーは有無のみ・値は返さない）。"""
    u = _current_user(request)
    return _public_settings(store.get_settings(u["uid"]))


@settings_router.put("/settings", tags=["設定"], response_model=system.SettingsResponse)
def settings_put(req: SettingsReq, request: Request):
    """現在ユーザーの設定を更新する（未指定フィールドは変更しない）。
    `agent` は許可された頭脳のみ。個人キーと個人の Ollama 接続先は 422。
    """
    u = _current_user(request)
    uid = u["uid"]
    if "ollama_url" in req.model_fields_set:
        raise HTTPException(422, "Ollama の接続先は管理画面で設定してください")
    if "openai_api_key" in req.model_fields_set:
        raise HTTPException(422, keys.LEGACY_KEY_MESSAGE)
    if req.agent and (req.agent not in AGENT_PROVIDERS or req.agent in _CLOSED_CHAT_AGENTS):
        raise HTTPException(422, "agent は codex のみ"
                                 "（Gemini・AWS Bedrock・AI なしの定型応答はチャットでは廃止しました）")
    # 標準 MVP は 4 構成だけを見せる。env で有効化していない外部 AI は保存させない。
    if req.agent and agent_constructs.runtime_blocked(req.agent):
        raise HTTPException(422, "この AI はこの環境では利用できません（管理者が有効化していません）")
    if req.agent == "codex":
        _codex_msg = required_tools.codex_cli_missing_message()
        if _codex_msg:
            raise HTTPException(422, _codex_msg)
    if req.codex_model_provider and req.codex_model_provider not in agent_constructs.CODEX_MODEL_PROVIDERS:
        raise HTTPException(422, "codex_model_provider は openai / ollama のいずれか")
    fields = {k: v for k, v in req.model_dump().items() if v is not None}
    store.update_settings(uid, **fields)
    try:
        # API key の before/after は <set>/<unset>/<cleared> のみ記録する（値は保存しない）。
        _audit_settings_update(uid, fields)
    except Exception:
        _log.warning("audit write failed for settings.updated (best-effort)")
    return _public_settings(store.get_settings(uid))


def _audit_settings_update(uid: str, fields: dict) -> None:
    """settings 更新の監査（API key は状態のみ・値は保存しない）。"""
    secret_keys = {"openai_api_key"}
    changed: dict = {}
    for k, v in fields.items():
        if k in secret_keys:
            changed[k] = "<set>" if v else "<cleared>"
        elif k == "ollama_url" and v:
            # 多層防御: userinfo 付き URL は保存前に拒否されるが、監査ログ側でも念のため除去する（`llm._redact_url_for_error` と同じロジック）。
            changed[k] = llm._redact_url_for_error(v) or "<不正なURL>"
        else:
            changed[k] = v
    store.audit(uid, "settings.updated", "settings", f"settings:{uid}",
                detail={"changed_fields": list(fields.keys()), "changes": changed},
                outcome="success")


# /healthz。router に tags を持たせない（settings_router と同じ）。
healthz_router = APIRouter()

# 未 ready 中に未認証 /healthz が重なると、全リクエストが advisory lock に並んで各自 DDL 全文を実行し滞留しうる。再初期化はプロセス内 single-flight（非ブロッキング）にし、進行中なら試行せず即 503 を返す（sync endpoint は threadpool で並行実行されるため lock が要る）。
_schema_init_inflight = threading.Lock()

# env→system_settings シード再試行の single-flight。schema が ready のままシードだけ一時失敗した場合も、次の healthz で再試行できるようにする。
_seed_retry_inflight = threading.Lock()


@healthz_router.get("/healthz", tags=["システム"])
def healthz():
    """死活監視用エンドポイント（schema readiness 連動）。DB のスキーマが未適用なら一度だけ初期化を試み、それでも ready でなければ 503、ready なら 200 を返す。
    """
    if not store.schema_ready() and _schema_init_inflight.acquire(blocking=False):
        try:
            store.init_schema()
        except Exception:
            pass
        finally:
            _schema_init_inflight.release()
    # schema が ready のたびに env→system_settings のシードを再試行する（冪等・single-flight）
    if store.schema_ready() and _seed_retry_inflight.acquire(blocking=False):
        try:
            from sherpa.startup import env_seed, env_seed_prefs  # 循環回避のため関数内 import
            env_seed._seed_settings_from_env()
            env_seed._seed_ollama_url_from_env()
            env_seed._seed_openai_endpoint_from_env()
            env_seed_prefs._seed_depth_profile_from_env()
            env_seed_prefs._seed_screen_settings_from_env()
            env_seed_prefs._seed_user_agent_from_env()
            env_seed._seed_vlm_ollama_url_from_env()
            model_catalog.seed_catalog_once()
        except Exception:
            pass
        finally:
            _seed_retry_inflight.release()
    if not store.schema_ready():
        return JSONResponse(status_code=503, content={"ok": False, "detail": "schema not ready"})
    return {"ok": True}


# /（ルート）。

root_router = APIRouter()


@root_router.get("/", tags=["システム"])
def _root():
    """ルートアクセスをトップ画面（/ui/home.html・運営掲示板）へ redirect する。"""
    return RedirectResponse("/ui/home.html")
