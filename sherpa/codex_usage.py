"""Codex を起こす入口のどれかが使える構成か。道具のサーバー（HTTP の窓口）の確かめ（`health`・起動のログ・`make doctor`）が使う。
入口: ① 会話の回答（システムの既定・有効な利用者の設定の実効の頭脳が Codex）② 外部 API の Codex ジョブ（頭脳は Codex に固定・
有効な外部 API の鍵があるか、終わっていないジョブがある）。管理画面のつながりの確認は、押したときに自分で窓口の有無を出すので数えない。
設計: docs/design/operations.md「システム状態とつながりの確認」
"""
from __future__ import annotations

_TIMEOUT_SEC = 2

_JOBS_OPEN_SQL = (
    "SELECT (EXISTS (SELECT 1 FROM api_keys WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now())) "
    "OR EXISTS (SELECT 1 FROM codex_jobs WHERE status IN ('queued', 'running'))) AS open")
_ACTIVE_USERS_SQL = ("SELECT us.agent, us.codex_model_provider "
                     "FROM users u LEFT JOIN user_settings us ON us.user_id = u.uid WHERE u.status = 'active'")


def codex_backends(sys_s: dict, rows: list[dict], job_settings: dict | None = None) -> set[str]:
    """Codex を起こす入口ごとの `codex_model_provider` の集合。空なら Codex を使っていない。
    `rows` は有効な利用者の `agent`・`codex_model_provider`、`job_settings` は外部 API のジョブが使える構成のときのジョブの設定（`read_job_settings`）。
    判定の途中の例外はそのまま出す（呼び出し元が判定できないとして扱う）。"""
    from . import agent_constructs
    kinds: set[str] = set()
    if agent_constructs.effective_agent(None, system_settings=sys_s) == "codex":
        kinds.add(agent_constructs.codex_model_provider(None, system_settings=sys_s))
    for row in rows:
        settings = {"agent": row.get("agent"), "codex_model_provider": row.get("codex_model_provider")}
        if agent_constructs.effective_agent(settings, system_settings=sys_s) == "codex":
            kinds.add(agent_constructs.codex_model_provider(settings, system_settings=sys_s))
    if job_settings is not None:
        kinds.add(agent_constructs.codex_model_provider(job_settings, system_settings=sys_s))
    return kinds


def read_active_user_rows(conn) -> list[dict]:
    """有効な利用者の `agent`・`codex_model_provider`（読み取りだけ）。"""
    return [dict(r) for r in conn.execute(_ACTIVE_USERS_SQL).fetchall()]


def read_job_settings(conn) -> dict | None:
    """外部 API の Codex ジョブが使える構成なら、ジョブが使う設定（システムの設定・頭脳は Codex）。使えなければ None（読み取りだけ）。"""
    from . import store
    row = conn.execute(_JOBS_OPEN_SQL).fetchone()
    if not row or not row["open"]:
        return None
    return {**store.get_system_run_settings(), "agent": "codex"}


def codex_in_use() -> bool:
    """今の設定（DB）で Codex を起こす入口のどれかが使えるか。読めない・判定できないときは真。"""
    from . import store
    from .store.db import _connect
    try:
        with _connect(connect_timeout=_TIMEOUT_SEC, options=f"-c statement_timeout={_TIMEOUT_SEC * 1000}") as c:
            rows, job = read_active_user_rows(c), read_job_settings(c)
        return bool(codex_backends(store.get_system_settings(), rows, job))
    except Exception:
        return True
