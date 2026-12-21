"""つながりの確認の保存・検索・更新・削除。確認専用の索引・ラベルだけを使う。
資料の索引（`sherpa-kb-*`）・グラフ（`Entity`・`SherpaMeta`・`world_id`）・台帳には触れない。
索引とラベルの名前に経路名を含め、別の経路の確認と互いのデータを消し合わない。
設計: docs/design/operations.md「システム状態とつながりの確認」
"""
from __future__ import annotations

import urllib.error
import uuid

from . import check_steps as steps
from .connectivity_base import _DIRECT, _Ng, _Skip, _embed_failure_reason, classify, host_of, resolve_embed, route_for

ES_PREFIX = "sherpa-check"
GRAPH_LABEL = "SherpaCheck"
_TIMEOUT = 5
_EMBED_DEADLINE_S = 15
_DOC_ID = "check"
_TEXT = "接続確認 書いて引けるかの確認用の文"
_TEXT_QUERY = "接続確認"

EMBED_STEPS = ("埋め込みの設定", "埋め込み先への接続", "埋め込みの要求", "ベクトルの確認")
_ES_STEPS = ("Elasticsearch への接続と前回分の削除", "確認用の索引作成", "文の書き込み", "書いた文の検索")
_ES_CLEANUP = ("索引の削除", "削除後の索引の確認")
_GRAPH_CLEANUP = ("ノードの削除", "削除後のノードの確認")
_UPDATED_TEXT = "更新済み 確認用の文を変更しました"


def embed_response(vecs, failure):
    """HTTP エラーの応答、応答内容の不備、通信失敗を区別する。"""
    if vecs or (failure and failure.kind in ("dimension", "invalid")):
        steps.advance("埋め込み先から応答がありました。")
        steps.advance("埋め込みの処理結果を受け取りました。")
    elif failure and failure.status:
        steps.advance("接続先から HTTP 応答がありました。")


def index_name(path: str, kind: str) -> str:
    """確認専用の索引名。`sherpa-kb-*` に拾われない接頭辞に、経路名と種類を付ける。"""
    return f"{ES_PREFIX}-{path}-{kind}"


def _es_delete(name: str) -> None:
    from .es import base
    try:
        base._req("DELETE", "/" + name, timeout=_TIMEOUT)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise


def _es_absent(name):
    from .es import base
    try:
        base._req("GET", "/" + name, timeout=_TIMEOUT)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        return base._index_not_found("/" + name, e.read())
    return False


def _cleanup(labels, remove, absent, error):
    """途中で失敗した場合も削除とその照合を独立した段階に記録する。"""
    delete, verify = labels
    try:
        remove()
    except Exception as e:
        reason = f"確認用データを消せなかった（{classify(e)}・残っている可能性）"
        if error:
            steps.record(delete, "ng", reason)
            if verify:
                steps.record(verify, "skipped", "削除に失敗したため未実施です。")
            return f"{error}・{reason}"
        return reason
    steps.record(delete, "ok", "削除の処理が完了しました。")
    if not verify:
        return error
    reason = "確認用データの消失を確認できなかった（残っている可能性）"
    try:
        if absent():
            steps.record(verify, "ok", "確認用データは残っていません。")
            return error
    except Exception as e:
        reason += f"（{classify(e)}）"
    if error:
        steps.record(verify, "ng", reason)
        return f"{error}・{reason}"
    return reason


def _es_search(name, query, expected):
    from .es import base
    res = base._req("POST", f"/{name}/_search", query, timeout=_TIMEOUT)
    if res.get("timed_out") is not False or (res.get("_shards") or {}).get("failed") != 0:
        return False
    hits = (res.get("hits") or {}).get("hits", [])
    return any(h.get("_id") == _DOC_ID and
               (expected is None or h["_source"]["text"] == expected) for h in hits)


def _es_write_read(name, mapping, doc, query, text):
    from .es import base
    stage = "確認専用の索引を用意できなかった"
    try:
        _es_delete(name)
        steps.advance("前回の確認用の索引を片付けました。")
        base._req("PUT", "/" + name, mapping, timeout=_TIMEOUT)
        steps.advance("確認用の索引を作成しました。")
        stage = "書けなかった"
        url = f"/{name}/_doc/{_DOC_ID}?refresh=true"
        base._req("PUT", url, doc, timeout=_TIMEOUT)
        steps.advance("確認用の文を保存しました。")
        stage = "書いた文を引けなかった"
        if not _es_search(name, query, _TEXT if text else None):
            return stage
        steps.advance("書いた文を検索できました。")
        if text:
            stage = "確認用の文を更新できなかった"
            base._req("PUT", url, {**doc, "text": _UPDATED_TEXT}, timeout=_TIMEOUT)
            steps.advance("同じ文書の内容を変更しました。")
            stage = "更新した文を引けなかった"
            if not _es_search(name, _text_query("更新"), _UPDATED_TEXT):
                return stage
            steps.advance("検索結果の本文が更新後の文と一致しました。")
    except Exception as e:
        return f"{stage}（{classify(e)}）"
    return None


def _text_query(word):
    return {"query": {"match": {"text": word}}, "size": 1}


def _es_cycle(path: str, kind: str, mapping: dict, doc: dict, query: dict, *, note: str | None = None,
              paid: bool = False) -> dict:
    from .es import base
    url = base._url()
    route, host = route_for(url, "http"), host_of(url)
    name = index_name(path, kind)
    labels = _ES_CLEANUP if kind == "text" else (_ES_CLEANUP[0], None)
    error = None
    try:
        error = _es_write_read(name, mapping, doc, query, kind == "text")
    finally:
        error = _cleanup(labels, lambda: _es_delete(name), lambda: _es_absent(name), error)
    if error:
        raise _Ng(error, route=route, host=host, paid=paid)
    out = {"route": route, "host": host, "paid": paid}
    if note:
        out["note"] = note
    return out


def check_es(ctx, paid: bool) -> dict:
    """語の一致の検索: 確認専用の索引（本物と同じ日本語の解析）に 1 文を書き、語で引く。"""
    from .es import indices
    steps.begin(*_ES_STEPS, "文の更新", "更新した文の検索", *_ES_CLEANUP)
    return _es_cycle(ctx.path, "text", indices._mapping(None, "kuromoji"),
                     {"doc_id": _DOC_ID, "text": _TEXT},
                     _text_query(_TEXT_QUERY))


def check_vector(ctx, paid: bool) -> dict:
    """意味での検索: 今の埋め込みの設定で 1 文をベクトルにし、その次元の確認専用の索引に書いて kNN で引く。OpenAI の埋め込みは有料。"""
    from . import embeddings; from .es import base, indices
    steps.begin(*EMBED_STEPS, *_ES_STEPS, _ES_CLEANUP[0])
    sys_s = ctx.need()
    ec = resolve_embed(sys_s).cfg
    provider = ec.get("provider")
    is_paid = provider == "openai"
    url = base._url()
    steps.advance("埋め込みの設定を取得しました。")
    if is_paid and not paid:
        raise _Skip("有料のため流していない", paid=True, route=route_for(url, "http"), host=host_of(url))
    deadline_s = max(_EMBED_DEADLINE_S, embeddings.request_timeout(ec))
    note = f"{provider} / {ec.get('model')}"
    if ec.get("dim") is None:
        vecs, failure = embeddings.reach_with_failure([_TEXT], ec, deadline_s=deadline_s)
    else:
        vecs, failure = embeddings.embed_with_failure([_TEXT], ec, deadline_s=deadline_s)
    embed_response(vecs, failure)
    if not vecs or not hasattr(vecs[0], "__len__") or not len(vecs[0]):
        raise _Ng("文をベクトルにできなかった: " + _embed_failure_reason(failure, ec.get("dim")),
                  route=route_for(url, "http"), host=host_of(url), paid=is_paid)
    dim = len(vecs[0])
    qb = embeddings.vector_to_es_bytes(vecs[0])
    if qb is None:
        raise _Ng("応答のベクトルが正しくない（数でない値・すべて 0 など）",
                  route=route_for(url, "http"), host=host_of(url), paid=is_paid)
    steps.advance("確認用のベクトルを用意しました。")
    return _es_cycle(ctx.path, "vector", indices._mapping(dim, "kuromoji"),
                     {"doc_id": _DOC_ID, "text": _TEXT, "embedding": qb},
                     {"knn": {"field": "embedding", "query_vector": qb, "k": 1, "num_candidates": 10}, "size": 1},
                     note=f"{note} / {dim}次元", paid=is_paid)


def _graph_write_read(session, path, remove):
    source, target, updated = (uuid.uuid4().hex for _ in range(3))
    start = f"(a:{GRAPH_LABEL} {{path:$p, token:$a}})"
    end = f"(n:{GRAPH_LABEL} {{path:$p, token:$t}})"
    edge = f"{start}-[:CHECK_LINK]->{end}"
    params = {"p": path, "a": source, "t": target}
    stage = "前回の残りを片付けられなかった"
    try:
        remove()
        steps.advance("前回の確認用ノードを片付けました。")
        stage = "ノードを書けなかった"
        session.run(f"CREATE {start}, {end}", **params).consume()
        steps.advance("確認用のノードを 2 件作成しました。")
        stage = "書いたノードを読めなかった"
        row = session.run(f"MATCH {end} RETURN n.token AS t", p=path, t=target).single()
        if not row or row["t"] != target:
            return stage
        steps.advance("書いたノードを読み取れました。")
        stage = "ノード間の関係を作成できなかった"
        row = session.run(f"MATCH {start}, {end} CREATE (a)-[r:CHECK_LINK]->(n) "
                          "RETURN count(r) AS created", **params).single()
        if not row or row["created"] != 1:
            return stage
        steps.advance("ノード間に関係を作成しました。")
        stage = "関係をたどれなかった"
        row = session.run(f"MATCH {edge} RETURN n.token AS t", **params).single()
        if not row or row["t"] != target:
            return stage
        steps.advance("関係をたどって相手のノードを読み取れました。")
        stage = "ノードを更新できなかった"
        row = session.run(f"MATCH {end} SET n.token = $new RETURN n.token AS t",
                          p=path, t=target, new=updated).single()
        if not row or row["t"] != updated:
            return stage
        steps.advance("相手のノードの値を変更しました。")
        stage = "更新したノードを読めなかった"
        row = session.run(f"MATCH {edge} RETURN n.token AS t", p=path, a=source, t=updated).single()
        if not row or row["t"] != updated:
            return stage
        steps.advance("関係をたどった先の値が更新後の値と一致しました。")
    except Exception as e:
        return f"{stage}（{classify(e)}）"
    return None


def _graph_cycle(session, path):
    nodes = f"MATCH (n:{GRAPH_LABEL} {{path:$p}})"

    def remove():
        session.run(f"{nodes} DETACH DELETE n", p=path).consume()

    def absent():
        row = session.run(f"{nodes} RETURN count(n) AS remaining", p=path).single()
        return row is not None and row["remaining"] == 0

    error = None
    try:
        error = _graph_write_read(session, path, remove)
    finally:
        error = _cleanup(_GRAPH_CLEANUP, remove, absent, error)
    return error


def check_graph(ctx, paid: bool) -> dict:
    """確認用ノードを関係で結び、更新前後にたどり、削除後に残数を照合する。"""
    from neo4j import GraphDatabase

    from .ingest import world_neo4j
    steps.begin("Neo4j への接続と前回分の削除", "ノードの書き込み", "書いたノードの読み取り",
                "関係の作成", "関係の探索", "ノードの更新", "更新したノードの読み取り", *_GRAPH_CLEANUP)
    env = world_neo4j._env()
    host = host_of(env["uri"])
    try:
        with GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]),
                                  connection_timeout=_TIMEOUT,
                                  connection_acquisition_timeout=_TIMEOUT) as driver:
            with driver.session() as session:
                error = _graph_cycle(session, ctx.path)
    except Exception as e:
        raise _Ng(f"つながらない（{classify(e)}）", route=_DIRECT, host=host) from None
    if error:
        raise _Ng(error, route=_DIRECT, host=host)
    return {"route": _DIRECT, "host": host}
