"""検索先を読み取りだけで診断する。起点名は内部の検索用にだけ返す。"""
from __future__ import annotations

from contextlib import nullcontext
from urllib.error import HTTPError

from .connectivity_base import classify
from .es import base, indices
from .ingest import world_neo4j as graph
from .publication import binding, state

_TIMEOUT = 3


def _stage(label, status, detail):
    return {"label": label, "status": status, "detail": detail}


def _failed(stages, kind, exc):
    code = getattr(exc, "code", None)
    auth = code in (401, 403) or str(code).startswith("Neo.ClientError.Security.") or type(exc).__name__ == "AuthError"
    reached = auth or isinstance(exc, HTTPError)
    invalid = isinstance(exc, ValueError) or type(exc).__name__ == "ConfigurationError"
    if not stages:
        if invalid and not reached:
            stages.append(_stage("接続", "incomplete", "接続設定または応答形式を確認してください。"))
        elif reached:
            stages.append(_stage("接続", "ok", "接続先から応答がありました。"))
        else:
            stages.append(_stage("接続", "ng", f"{classify(exc)}。接続先・ポート・サービスの稼働を確認してください。"))
    if len(stages) == 1:
        if auth:
            stages.append(_stage("認証・応答", "ng", "認証またはアクセスを拒否されました。資格情報と権限を確認してください。"))
        elif reached:
            stages.append(_stage("認証・応答", "ng", f"HTTP {code}。接続先とサービスの状態を確認してください。"))
        else:
            stages.append(_stage("認証・応答", "incomplete", "サービスの応答を確認できません。"))
    if len(stages) == 2:
        details = "読み取り権限を確認してください。" if auth else "対象の登録フォルダ、公開先と読み取り権限を確認してください。"
        stages.append(_stage("グラフ" if kind == "neo4j" else "全文索引", "incomplete", "データの有無は未確認です。" + details))
    else:
        stages.append(_stage("起点", "incomplete", "検索に使える起点を確認できません。"))


def _public(world):
    if not world:
        raise ValueError("world")
    if binding.current(world):
        return nullcontext()
    record = state.read(world)
    return binding.bind(world, record["live"]) if record else nullcontext()


def _es(world, stages):
    info = base._req("GET", "/", timeout=_TIMEOUT)
    stages.append(_stage("接続", "ok", "HTTP 応答がありました。"))
    if not isinstance(info, dict) or not isinstance(info.get("version"), dict):
        stages.append(_stage("認証・応答", "ng", "Elasticsearch の応答を確認できません。接続先を確認してください。"))
        stages.append(_stage("全文索引", "incomplete", "索引の有無は未確認です。"))
        return
    stages.append(_stage("認証・応答", "ok", "Elasticsearch から応答がありました。"))
    with _public(world):
        path = f"/{base._index(world)}/_search"
        try:
            result = base._req("POST", path, {"size": 0, "track_total_hits": 1, "timeout": "2s"}, timeout=_TIMEOUT)
        except HTTPError as exc:
            if not indices.index_missing(exc, path):
                raise
            stages.append(_stage("全文索引", "ng", "対象の索引がありません。検索データの公開先と移行状況を確認してください。"))
            return
        hits = result["hits"]["total"]["value"]
        if result.get("timed_out") is not False or result["_shards"]["failed"] or type(hits) is not int or hits < 0:
            stages.append(_stage("全文索引", "incomplete", "検索結果が不完全なためデータの有無は未確認です。"))
        elif hits:
            stages.append(_stage("全文索引", "ok", "対象の索引に検索データがあります。"))
        else:
            stages.append(_stage("全文索引", "ng", "対象の索引はありますが空です。取り込みと公開状況を確認してください。"))


def _graph_data(session, world, stages):
    from neo4j import Query

    match = ("OPTIONAL MATCH (gm:SherpaMeta {world_id:$w}) WITH gm "
             "MATCH (n:Entity {world_id:$w}) "
             f"WHERE {graph._generation_pred('n')} ")
    w = binding.storage(world)
    metadata = session.run(Query(match + "RETURN gm.schema_era AS era LIMIT 1", timeout=_TIMEOUT), w=w).single()
    if metadata is None:
        other = session.run(Query("MATCH (n:Entity {world_id:$w}) RETURN 1 LIMIT 1", timeout=_TIMEOUT), w=w).single()
        detail = ("同じ保存先に別世代のノードがありますが、公開世代にはありません。公開状況を確認してください。"
                  if other else "対象の保存先にノードがありません。移行先とグラフの構築・公開状況を確認してください。")
        stages.append(_stage("グラフ", "ng", detail))
        return
    if metadata["era"] != graph.GRAPH_SCHEMA_ERA:
        stages.append(_stage("グラフ", "ng", "データはありますが保存形式が異なります。グラフの再構築を確認してください。"))
        return
    stages.append(_stage("グラフ", "ok", "対象の公開世代にグラフのノードがあります。"))
    scope, path, params = graph.resolve_visibility(world)
    query = (match + "AND coalesce(n.status,'active')='active' AND n.name IS NOT NULL AND trim(n.name) <> '' "
             f"AND {scope} AND {graph.x_node(world, 'n')} "
             f"WITH n, {path} AS visible_path WHERE {graph._not_sensitive_path('n', path='visible_path')} "
             "RETURN n.name AS name LIMIT 1")
    row = session.run(Query(query, timeout=_TIMEOUT), w=w, prefixes=[], **params).single()
    if row and isinstance(row["name"], str) and row["name"].strip():
        stages.append(_stage("起点", "ok", "グラフ内に検索に使える名前があります。"))
        return row["name"]
    stages.append(_stage("起点", "incomplete", "検索に使える名前がありません。除外設定と取り込み内容を確認してください。"))


def _neo4j(world, stages):
    from neo4j import GraphDatabase, READ_ACCESS

    env = graph._env()
    with GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]), connection_timeout=_TIMEOUT,
                              connection_acquisition_timeout=_TIMEOUT, max_transaction_retry_time=0) as driver:
        driver.verify_connectivity()
        stages.append(_stage("接続", "ok", "Neo4j に接続できました。"))
        stages.append(_stage("認証・応答", "ok", "Neo4j の接続確認に成功しました。"))
        with _public(world), driver.session(default_access_mode=READ_ACCESS) as session:
            return _graph_data(session, world, stages)


def inspect_storage(kind: str, world: str) -> dict:
    """対象の公開データを確認し、診断表示と内部用の起点名を分けて返す。"""
    check = {"neo4j": _neo4j, "elasticsearch": _es}[kind]
    stages = []
    seed = None
    try:
        seed = check(world, stages)
    except Exception as exc:
        _failed(stages, kind, exc)
    stages[0]["label"] = ("Neo4j" if kind == "neo4j" else "Elasticsearch") + " への接続"
    return {"stages": stages, "seed": seed}
