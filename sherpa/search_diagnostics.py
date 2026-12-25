"""検索先を読み取りだけで診断する。起点名は内部の検索用にだけ返す。"""
from __future__ import annotations

import re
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
        stages.append(_stage("起点" if kind == "neo4j" else "照合する資料", "incomplete",
                             "検索に使える対象を確認できません。公開状態と読み取り権限を確認してください。"))


def _public(world):
    if not world:
        raise ValueError("world")
    if binding.current(world):
        return nullcontext()
    record = state.read(world)
    return binding.bind(world, record["live"]) if record else nullcontext()


def _keyword_probe(path, filters):
    """公開記録が不足していても、本文や資料名を取得せずに検索要求を確認する。"""
    label = "索引のキーワード検索"
    query = {"bool": {"filter": filters, "must": [{"match": {"text": "確認"}}]}}
    body = {"size": 0, "track_total_hits": 1, "timeout": "2s", "query": query}
    try:
        reply = base._req("POST", path, body, timeout=_TIMEOUT)
        if reply["timed_out"] is False and reply["_shards"]["failed"] == 0 and "total" in reply["hits"]:
            return _stage(label, "ok", "確認用の語で検索できました。原本との一致は別に確認します。")
    except HTTPError as exc:
        return _stage(label, "ng", f"検索要求が拒否されました（HTTP {exc.code}）。")
    except Exception:
        pass
    return _stage(label, "incomplete", "検索が完了したことを確認できません。")


def _es_sample(world, path, stages, info):
    from . import documents, es_priority, path_rules, scope_sel
    from .es import search
    from .ingest import text_kind
    from .parts.read.kb_tools import base as kb_base
    from .publication import sources

    rules = path_rules.rules_for(world)
    filters = es_priority.scope_filters(rules, scope_sel.ALL)
    with sources.checking(world):
        excluded = sources.excluded(world)
        if excluded is None:
            info["source_unavailable"] = True
            stages.append(_keyword_probe(path, filters))
            stages.append(_stage("照合する資料", "incomplete", sources.unavailable_reason(world)))
            return
    search._exclude_stale(filters, excluded)
    filters.append({"exists": {"field": "text"}})
    query = {"size": 8, "_source": ["doc_id", "text"], "timeout": "2s", "track_total_hits": False,
             "query": {"bool": {"filter": filters}}}
    result = base._req("POST", path, query, timeout=_TIMEOUT)
    if result.get("timed_out") is not False or result["_shards"]["failed"]:
        stages.append(_stage("照合する資料", "incomplete", "候補の検索が完了しませんでした。"))
        return
    for hit in result["hits"]["hits"]:
        src = hit["_source"]
        did, text = src.get("doc_id"), src.get("text")
        if (not isinstance(did, str) or not documents.valid_rel_parts(did) or rules.excluded(did)
                or rules.derived_of_excluded(did) or text_kind.is_sensitive_doc_id(did)
                or not isinstance(text, str) or did not in documents.existing_rels(world, [did])):
            continue
        terms = re.findall(r"[^\W_]{2,32}", kb_base._redact(text)[:512])
        if terms:
            stages.append(_stage("照合する資料", "ok", "原本のある公開資料から検索語を選びました。"))
            return did, " ".join(terms[:6])
    stages.append(_stage("照合する資料", "incomplete", "最大8件の候補から検索可能な原本を確認できません。資料の配置、除外設定と再取り込みの要否を確認してください。"))


def _es(world, stages, info):
    server = base._req("GET", "/", timeout=_TIMEOUT)
    stages.append(_stage("接続", "ok", "HTTP 応答がありました。"))
    if not isinstance(server, dict) or not isinstance(server.get("version"), dict):
        stages.append(_stage("認証・応答", "ng", "Elasticsearch の応答を確認できません。接続先を確認してください。"))
        stages.append(_stage("全文索引", "incomplete", "索引の有無は未確認です。"))
        return
    stages.append(_stage("認証・応答", "ok", "Elasticsearch から応答がありました。"))
    if world is None:
        return
    with _public(world):
        path = f"/{base._index(world)}/_search"
        try:
            result = base._req("POST", path, {"size": 0, "track_total_hits": 1, "timeout": "2s"}, timeout=_TIMEOUT)
        except HTTPError as exc:
            if not indices.index_missing(exc, path):
                raise
            info["empty"] = True
            stages.append(_stage("全文索引", "ng", "対象の索引がありません。検索データの公開先と移行状況を確認してください。"))
            return
        hits = result["hits"]["total"]["value"]
        if result.get("timed_out") is not False or result["_shards"]["failed"] or type(hits) is not int or hits < 0:
            stages.append(_stage("全文索引", "incomplete", "検索結果が不完全なためデータの有無は未確認です。"))
        elif hits:
            stages.append(_stage("全文索引", "ok", "対象の索引に検索データがあります。"))
            return _es_sample(world, path, stages, info)
        else:
            info["empty"] = True
            stages.append(_stage("全文索引", "ng", "対象の索引はありますが空です。取り込みと公開状況を確認してください。"))


def _graph_data(session, world, stages, info):
    from neo4j import Query

    match = ("OPTIONAL MATCH (gm:SherpaMeta {world_id:$w}) WITH gm "
             "MATCH (n:Entity {world_id:$w}) "
             f"WHERE {graph._generation_pred('n')} ")
    w = binding.storage(world)
    metadata = session.run(Query(match + "RETURN gm.schema_era AS era LIMIT 1", timeout=_TIMEOUT), w=w).single()
    if metadata is None:
        other = session.run(Query("MATCH (n:Entity {world_id:$w}) RETURN 1 LIMIT 1", timeout=_TIMEOUT), w=w).single()
        if not other:
            info["empty"] = True
        detail = ("同じ保存先に別世代のノードがありますが、公開世代にはありません。公開状況を確認してください。"
                  if other else "対象の保存先にノードがありません。移行先とグラフの構築・公開状況を確認してください。")
        stages.append(_stage("グラフ", "ng", detail))
        return
    stages.append(_stage("グラフ", "ok", "対象の公開世代にグラフのノードがあります。"))
    if metadata["era"] != graph.GRAPH_SCHEMA_ERA:
        detail = "保存形式の記録がありません。" if not metadata["era"] else "保存形式が現在のアプリと異なります。"
        stages.append(_stage("グラフの保存形式", "ng", detail + "「登録フォルダ」で対象を確認し、「グラフのみ再構築」を実行してください。"))
        return
    stages.append(_stage("グラフの保存形式", "ok", "現在のアプリで読める保存形式です。"))
    scope, path, params = graph.resolve_visibility(world)
    query = (match + "AND coalesce(n.status,'active')='active' AND n.name IS NOT NULL AND trim(n.name) <> '' "
             f"AND {scope} AND {graph.x_node(world, 'n')} "
             f"WITH gm, n, {path} AS visible_path WHERE {graph._not_sensitive_path('n', path='visible_path')} "
             "WITH gm, n LIMIT 64 "
             f"WITH n, EXISTS {{ MATCH (m:Entity {{world_id:$w}})-[e:{graph._IMPACT_REL}]->(n) "
             f"WHERE {graph._generation_pred('m')} AND {graph._generation_pred('e')} }} AS linked "
             "RETURN n.name AS name, n.canonical_id AS cid ORDER BY linked DESC LIMIT 1")
    row = session.run(Query(query, timeout=_TIMEOUT), w=w, prefixes=[], **params).single()
    if row and isinstance(row["name"], str) and row["name"].strip() and row.get("cid"):
        stages.append(_stage("起点", "ok", "グラフ内に検索に使える名前があります。"))
        return row["name"], row["cid"]
    stages.append(_stage("起点", "incomplete", "検索に使える名前がありません。除外設定と取り込み内容を確認してください。"))


def _neo4j(world, stages, info):
    from neo4j import GraphDatabase, READ_ACCESS

    env = graph._env()
    with GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]), connection_timeout=_TIMEOUT,
                              connection_acquisition_timeout=_TIMEOUT, max_transaction_retry_time=0) as driver:
        driver.verify_connectivity()
        stages.append(_stage("接続", "ok", "Neo4j に接続できました。"))
        stages.append(_stage("認証・応答", "ok", "Neo4j の接続確認に成功しました。"))
        if world is None:
            return
        with _public(world), driver.session(default_access_mode=READ_ACCESS) as session:
            return _graph_data(session, world, stages, info)


def inspect_storage(kind: str, world: str | None) -> dict:
    """対象の公開データを確認し、診断表示と内部用の起点名を分けて返す。"""
    if kind not in {"elasticsearch", "neo4j"}:
        raise KeyError(kind)
    info = {}
    stages = []
    seed = None
    try:
        seed = _es(world, stages, info) if kind == "elasticsearch" else _neo4j(world, stages, info)
    except Exception as exc:
        _failed(stages, kind, exc)
    stages[0]["label"] = ("Neo4j" if kind == "neo4j" else "Elasticsearch") + " への接続"
    return {"stages": stages, "seed": seed, **info}
