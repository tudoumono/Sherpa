"""つながりの確認（システム状態画面の「実際に送って確かめる」）。アプリが実際に使う経路ごとに、決まった確認だけを流す。

各確認は実際の処理と同じ関数・同じ送り方を通す。任意の URL・コマンドは受けない。
結果には鍵・トークン・パスワード・URL の資格情報・応答の本文を出さない（理由は決まった言葉だけ）。
取り込みの係の経路は、取り込みワーカーが自分のプロセスで流す（`sherpa/ingest/connectivity_relay.py`）。
設計: docs/design/operations.md「システム状態とつながりの確認」
"""
from __future__ import annotations

import time
import uuid

from . import check_steps, connectivity_codex, connectivity_roundtrip, diagnostic_checks, model_diagnostics, ops_probes
from .connectivity_base import (  # noqa: F401  確認の共通部品（他の部品・試験がここから引く）
    _DIRECT, _PROXY, _Incomplete, _Ng, _Skip, _embed_failure_reason, classify, endpoint_of, host_of, resolve_embed, route_for,
)
from .module_entrance import install as _install_entrance

_install_entrance(__name__, "sherpa", {
    "os": "connectivity_codex",
    "subprocess": "connectivity_codex",
    "tempfile": "connectivity_codex",
    "Path": "connectivity_codex",
    "scope_sel": "connectivity_codex",
    "_CODEX_TIMEOUT_S": "connectivity_codex",
    "_CODEX_TOOLS_TIMEOUT_S": "connectivity_codex",
    "_TOOLS_TURN_ID": "connectivity_codex",
    "_TOOLS_PROMPT": "connectivity_codex",
    "_codex_failure_reason": "connectivity_codex",
    "_run_codex_once": "connectivity_codex",
    "_CodexTarget": "connectivity_codex",
    "_codex_target": "connectivity_codex",
    "_CodexRun": "connectivity_codex",
    "_codex_exec": "connectivity_codex",
    "_check_codex": "connectivity_codex",
    "_mcp_events": "connectivity_codex",
    "_check_codex_tools": "connectivity_codex",
    "_mcp_world": "connectivity_codex",
})
del _install_entrance


_ES_TIMEOUT = 5
_EMBED_DEADLINE_S = 15


class _Ctx:
    """1 回の実行で共有する設定（DB から 1 度だけ読む）。読めなければ `error` に決まった言葉を持つ。"""

    def __init__(self, unreadable_reason: str = "設定を読めなかった（DB に届かない）", *, settings: dict | None = None):
        from . import store
        self.path = "api"
        self.host = host_of
        self.sys = settings
        self.run_settings: dict | None = None
        self.error: str | None = None
        if settings is not None:
            return
        try:
            self.sys = store.get_system_settings(connect_timeout=2, statement_timeout_ms=2000)
        except Exception:
            self.error = unreadable_reason

    def need(self) -> dict:
        if self.sys is None:
            raise _Incomplete(self.error or "設定を読めなかった")
        return self.sys


def _postgres_host(ctx):
    from . import store

    try:
        import psycopg.conninfo
        info = psycopg.conninfo.conninfo_to_dict(store._dsn())
        host = info.get("host")
        if host and ctx.host is endpoint_of:
            address = f"[{host}]" if ":" in host else host
            host = endpoint_of(f"{address}:{info.get('port') or 5432}")
    except Exception:
        host = None
    return host


def _check_postgres(ctx: _Ctx, paid: bool) -> dict:
    from . import check_steps as steps, health

    steps.begin("PostgreSQL への接続", "認証", "確認用の問い合わせ")
    host = _postgres_host(ctx)
    try:
        health._ping_postgres()
    except Exception as e:
        reason = classify(e)
        if reason == "認証に失敗":
            steps.advance("PostgreSQL から応答がありました。")
        raise _Ng(reason, route=_DIRECT, host=host)
    return {"route": _DIRECT, "host": host}


def _check_postgres_roundtrip(ctx: _Ctx, paid: bool) -> dict:
    import psycopg

    from . import store

    host = _postgres_host(ctx)
    check_steps.begin("PostgreSQL への接続", "書き込み", "読み取り", "更新", "削除", "削除後の確認", "変更の取り消し")
    try:
        with store._connect(connect_timeout=2, options="-c statement_timeout=2000 -c lock_timeout=1000") as conn:
            check_steps.advance("PostgreSQL に接続しました。既存の会話や利用者の権限は未確認です。")
            with conn.transaction(force_rollback=True):
                _exercise_postgres(conn, uuid.uuid4().hex)
    except (psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled):
        raise _Incomplete("PostgreSQL の処理が時間内に終わりませんでした。")
    except (_Incomplete, _Ng):
        raise
    except Exception as exc:
        raise _Ng(classify(exc), route=_DIRECT, host=host) from exc
    check_steps.advance("確認用の変更を取り消しました。")
    return {"route": _DIRECT, "host": host, "note": "専用の表のみを確認しました。既存の会話や利用者の権限は未確認です。"}


def _exercise_postgres(conn, request_id):
    params = (request_id,)
    where = " WHERE kind='postgres' AND request_id=%s"
    read = "SELECT profile FROM worker_diagnostic" + where
    inserted = conn.execute(
        "INSERT INTO worker_diagnostic (kind, request_id, profile, expires) "
        "VALUES ('postgres', %s, 'sample', now() + interval '1 minute') ON CONFLICT (kind) DO NOTHING", params)
    if inserted.rowcount != 1:
        raise _Incomplete("確認用の行が使用中です。")
    check_steps.advance("専用の表に架空のデータを1件書き込みました。")
    if conn.execute(read, params).fetchone() != {"profile": "sample"}:
        raise _Ng("書き込んだ内容と一致しません。")
    check_steps.advance("書き込んだ内容と一致しました。")
    conn.execute("UPDATE worker_diagnostic SET profile='updated'" + where, params)
    if conn.execute(read, params).fetchone() != {"profile": "updated"}:
        raise _Ng("更新後の内容と一致しません。")
    check_steps.advance("更新した内容を読み取れました。")
    if conn.execute("DELETE FROM worker_diagnostic" + where, params).rowcount != 1:
        raise _Ng("確認用の行を削除できませんでした。")
    check_steps.advance("確認用の行を1件削除しました。")
    if conn.execute(read, params).fetchone() is not None:
        raise _Ng("削除した行が残っています。")
    check_steps.advance("削除した行が残っていないことを確認しました。")


def _check_elasticsearch(ctx: _Ctx, paid: bool) -> dict:
    import json
    import urllib.error

    from . import check_steps as steps
    from .es import base as es_base

    steps.begin("Elasticsearch への接続", "稼働状態の取得")
    url = es_base._url()
    route, host = route_for(url, "http"), ctx.host(url)
    try:
        diagnostic_checks.ping_es(_ES_TIMEOUT, url=url)
        steps.advance("Elasticsearch から応答がありました。")
    except Exception as e:
        if isinstance(e, (urllib.error.HTTPError, json.JSONDecodeError)):
            steps.advance("接続先から HTTP 応答がありました。")
        if isinstance(e, json.JSONDecodeError):
            raise _Ng("Elasticsearch の応答形式が正しくありません", route=route, host=host)
        raise _Ng(classify(e), route=route, host=host)
    return {"route": route, "host": host}


def _check_neo4j(ctx: _Ctx, paid: bool) -> dict:
    from . import check_steps as steps, health
    from .ingest import world_neo4j

    steps.begin("Neo4j への接続", "認証・応答")
    host = ctx.host(world_neo4j.default_neo4j_uri())
    try:
        health._ping_neo4j()
        steps.advance("Neo4j から応答がありました。")
    except Exception as e:
        reason = classify(e)
        if reason == "認証に失敗":
            steps.advance("Neo4j から応答がありました。")
        raise _Ng(reason, route=_DIRECT, host=host)
    return {"route": _DIRECT, "host": host}


def _check_embed(ctx: _Ctx, paid: bool) -> dict:
    from . import check_steps as steps, embeddings, llm

    steps.begin(*connectivity_roundtrip.EMBED_STEPS)
    sys_s = ctx.need()
    ec = resolve_embed(sys_s).cfg
    provider = ec.get("provider")
    if provider == "ollama":
        host, route = ctx.host(ec.get("url")), _DIRECT  # 実際の送信が `llm.no_proxy_requests()` で常に直結
    else:
        try:
            url = llm.openai_url("embeddings", system_settings=sys_s)
            host, route = ctx.host(url), route_for(url, "https")
        except Exception:
            host, route = None, None
    dim = ec.get("dim")
    note = f"{provider} / {ec.get('model')} / " + (f"{dim}次元" if dim is not None else "次元は未測定")
    steps.advance("埋め込みの設定を取得しました。")
    if provider == "openai" and not paid:
        raise _Skip("有料のため流していない", paid=True, route=route, host=host)
    timeout_s = embeddings.request_timeout(ec)
    deadline_s = max(_EMBED_DEADLINE_S, timeout_s)   # 次元の測定も本番の送信も、管理画面で決めた 1 回の待ち時間まで待つ
    if dim is None:  # 次元を測れていない Ollama: 接続先へ問い合わせ、応答の次元を表示する（次元の不一致は判定しない）
        vecs, failure = embeddings.reach_with_failure(["接続の確認"], ec, deadline_s=deadline_s)
        connectivity_roundtrip.embed_response(vecs, failure)
        if not vecs or not hasattr(vecs[0], "__len__") or not len(vecs[0]):
            raise _Ng("次元を測れなかった: " + _embed_failure_reason(failure, None, timeout_s), route=route, host=host)
        embeddings.remember_ollama_dim(ec["url"], ec["model"], len(vecs[0]))
        note += f"（応答 {len(vecs[0])}次元）"
        return {"route": route, "host": host, "note": note, "paid": False}
    vecs, failure = embeddings.embed_with_failure(["接続の確認"], ec, deadline_s=deadline_s)
    connectivity_roundtrip.embed_response(vecs, failure)
    if not vecs:
        reason = _embed_failure_reason(failure, dim, timeout_s)
        if provider == "openai" and failure and failure.status:
            code = model_diagnostics.http_code(failure.status)
            if failure.deployment_not_found and llm.openai_endpoint_kind(sys_s) == "azure":
                code = "deployment"
            if code:
                reason = model_diagnostics.GUIDE[code][0]
        raise _Ng(reason, route=route, host=host, paid=provider == "openai")
    got = len(vecs[0]) if hasattr(vecs[0], "__len__") else None
    if not embeddings.is_valid_vector(vecs[0], dim):
        reason = (f"次元が合わない（設定 {dim}・応答 {got}）" if got != dim
                  else "応答のベクトルが正しくない（数でない値・すべて 0 など）")
        raise _Ng(reason, route=route, host=host, paid=provider == "openai")
    return {"route": route, "host": host, "note": note, "paid": provider == "openai"}


def _probe(ctx, paid, kind):
    connectivity_codex._plan("AI の応答", "画像の数字の照合" if kind == "image" else "確認用の道具の呼び出し",
                             *([] if kind == "image" else ["回答の照合"]))
    target = connectivity_codex._codex_target(ctx, paid)
    if kind == "image":
        from . import image_input
        base = target.provider._ollama_base_url
        if not image_input.codex_image_input(target.sys_s, ollama=base is not None, ollama_url=base):
            raise _Skip("このモデルへの画像送信は許可されていません", paid=False,
                        route=target.route, host=target.host)
    run = connectivity_codex._codex_exec(target, probe=kind, timeout_s=connectivity_codex._CODEX_TOOLS_TIMEOUT_S)
    if run.code is None:
        raise target.deadline(connectivity_codex._CODEX_TOOLS_TIMEOUT_S)
    if run.code != 0 or not run.answered:
        raise target.ng(connectivity_codex._codex_failure_reason(run.text))
    return {"route": target.route, "host": target.host, "note": target.note, "paid": target.is_paid}


_EXTRA_CHECKS = (
    ("store_roundtrip_postgres", "PostgreSQL で読み書きできるか（確認専用の表）", False, _check_postgres_roundtrip),
    ("sample_tools", "確認用の道具の定義・引数・結果を使った回答", None, lambda ctx, paid: _probe(ctx, paid, "tool")),
    ("image", "Codex の画像入力", None, lambda ctx, paid: _probe(ctx, paid, "image")),
    ("sandbox", "Bash・資料の読み取り・作業領域と権限", False, ops_probes.sandbox_check),
    ("convert", "旧形式のファイル変換", False, ops_probes.conversion_check),
    *((f"degrade_{kind}", label + "（模擬）から架空資料の読取・回答へ", None,
       lambda ctx, paid, fault=kind: _probe(ctx, paid, fault)) for kind, label in ops_probes.FAULTS.items()),
)


_CHECKS = (
    ("postgres", "会話・ユーザーの保存先（PostgreSQL）", False, _check_postgres),
    ("elasticsearch", "全文検索（Elasticsearch）", False, _check_elasticsearch),
    ("neo4j", "つながりの検索（Neo4j）", False, _check_neo4j),
    ("embed", "埋め込み（意味での検索）", None, _check_embed),
    ("store_roundtrip_es", "全文検索に書いて引けるか", False, connectivity_roundtrip.check_es),
    ("store_roundtrip_vector", "意味での検索に書いて引けるか", None, connectivity_roundtrip.check_vector),
    ("store_roundtrip_graph", "つながりの検索に書いて引けるか", False, connectivity_roundtrip.check_graph),
    ("codex", "Codex（回答を作る AI の実行）", None, connectivity_codex._check_codex),
    ("codex_tools", "Codex から道具を呼べるか", None, connectivity_codex._check_codex_tools),
)

# 経路ごとに流す確認。取り込みの係は索引とグラフへ書く唯一の経路。
_PATH_CHECKS = {
    "api": ("postgres", "elasticsearch", "neo4j", "embed"),
    "ingest": ("postgres", "elasticsearch", "neo4j", "embed",
               "store_roundtrip_es", "store_roundtrip_vector", "store_roundtrip_graph"),
    "codex": ("codex", "codex_tools"),
}


def _result(cid, label, paid):
    return {"id": cid, "label": label, "status": "incomplete", "route": None, "host": None,
            "elapsed_ms": 0, "reason": None, "paid": bool(paid)}


def _selected(path):
    extras = {"api": ("sandbox", "store_roundtrip_postgres"), "codex": ("image", "sample_tools"),
              "ingest": ("convert", "store_roundtrip_postgres")}
    wanted = (*_PATH_CHECKS[path], *extras[path])
    checks = _CHECKS + _EXTRA_CHECKS
    return [c for c in checks if c[0] in wanted or (path == "codex" and c[0].startswith("degrade_"))]


def selected_checks(path):
    return [{"id": cid, "label": label} for cid, label, _, _ in _selected(path)]


def run_checks(include_paid: bool = False, *, path: str = "api", ids: list[str] | None = None,
               settings: dict | None = None, run_settings: dict | None = None) -> list[dict]:
    """このプロセスで、経路 `path`（`_PATH_CHECKS`）の確認を流して結果の配列を返す。例外は呼び出し元へ出さない。"""
    ctx = _Ctx(settings=settings)
    ctx.run_settings = run_settings
    ctx.path = path
    if ids is not None:
        ctx.host = endpoint_of
    wanted = _PATH_CHECKS[path]
    out = []
    checks = _CHECKS if ids is None else _selected(path)
    for cid, label, paid, fn in checks:
        if cid not in (wanted if ids is None else ids):
            continue
        r = _result(cid, label, paid)
        t0 = time.monotonic()
        with check_steps.capture(r):
            try:
                got = fn(ctx, include_paid)
                r["status"] = "ok"
                for k in ("route", "host", "note"):
                    if got.get(k) is not None:
                        r[k] = got[k]
                if "paid" in got:
                    r["paid"] = bool(got["paid"])
            except _Skip as s:
                r.update(status="skipped", reason=s.reason, route=s.route, host=s.host)
                r["paid"] = bool(s.paid or paid)
            except _Incomplete as s:
                r.update(status="incomplete", reason=str(s))
            except _Ng as s:
                # 旧一括 API の時間切れは従来の失敗判定を維持する。
                timed_out = ids is not None and isinstance(s, connectivity_codex.CheckDeadline)
                r.update(status="incomplete" if timed_out else "ng", reason=s.reason, route=s.route, host=s.host)
                if s.paid is not None:
                    r["paid"] = s.paid
            except Exception as e:
                r.update(status="ng", reason=classify(e))
        if ids is not None and cid in {"store_roundtrip_es", "store_roundtrip_vector", "store_roundtrip_graph"} and r["host"]:
            from .es import base
            from .ingest import world_neo4j
            url = world_neo4j.default_neo4j_uri() if cid == "store_roundtrip_graph" else base._url()
            r["host"] = endpoint_of(url)
        r["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        out.append(r)
    return out


def incomplete_rows(path: str, reason: str) -> list[dict]:
    """経路 `path` の確認をすべて「確かめきれなかった」にした結果の配列。"""
    rows = []
    for cid, label, paid, _fn in _CHECKS:
        if cid in _PATH_CHECKS[path]:
            r = _result(cid, label, paid)
            r["reason"] = reason
            rows.append(r)
    return rows
