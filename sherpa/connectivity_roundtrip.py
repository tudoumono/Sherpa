"""つながりの確認の「書く → 引く → 消す」。確認専用の索引・ラベルだけに 1 件書き、引けることを見て消す。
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
_ES_STEPS = ("Elasticsearch への接続と前回分の削除", "確認用の索引作成", "文の書き込み", "書いた文の検索", "索引の削除")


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


def _es_cycle(path: str, kind: str, mapping: dict, doc: dict, query: dict, *, note: str | None = None,
              paid: bool = False) -> dict:
    """① 前回の残りを消す ② 確認専用の索引を作る ③ 1 件書く ④ 引く ⑤ 索引ごと消す。⑤ は途中で失敗しても必ず試みる。"""
    from .es import base
    url = base._url()
    route, host = route_for(url, "http"), host_of(url)
    name = index_name(path, kind)
    stage, err, found = "確認専用の索引を用意できなかった", None, False
    try:
        _es_delete(name)
        steps.advance("接続先に前回の確認用の索引は残っていません。")
        base._req("PUT", "/" + name, mapping, timeout=_TIMEOUT)
        steps.advance("確認用の索引を作成しました。")
        stage = "書けなかった"
        base._req("PUT", f"/{name}/_doc/{_DOC_ID}?refresh=true", doc, timeout=_TIMEOUT)
        steps.advance("確認用の文を保存しました。")
        stage = "引けなかった"
        res = base._req("POST", f"/{name}/_search", query, timeout=_TIMEOUT)
        found = any(h.get("_id") == _DOC_ID for h in ((res.get("hits") or {}).get("hits") or []))
        if found:
            steps.advance("書いた文を検索できました。")
    except Exception as e:
        err = _Ng(f"{stage}（{classify(e)}）", route=route, host=host, paid=paid)
    finally:
        try:
            _es_delete(name)
            leftover = False
        except Exception:
            leftover = True
    left = "確認専用の索引を消せなかった（残っている可能性）"
    if not found:
        steps.record("索引の削除", "ng" if leftover else "ok", left if leftover else "確認用の索引は残っていません。")
    if leftover:
        cause = err.reason if err else "" if found else "書いた文を引けなかった"
        raise _Ng(f"{cause}・{left}" if cause else left, route=route, host=host, paid=paid)
    if err is not None:
        raise err
    if not found:
        raise _Ng("書いた文を引けなかった", route=route, host=host, paid=paid)
    out = {"route": route, "host": host, "paid": paid}
    if note:
        out["note"] = note
    return out


def check_es(ctx, paid: bool) -> dict:
    """語の一致の検索: 確認専用の索引（本物と同じ日本語の解析）に 1 文を書き、語で引く。"""
    from .es import indices
    steps.begin(*_ES_STEPS)
    return _es_cycle(ctx.path, "text", indices._mapping(None, "kuromoji"),
                     {"doc_id": _DOC_ID, "text": _TEXT},
                     {"query": {"match": {"text": _TEXT_QUERY}}, "size": 1})


def check_vector(ctx, paid: bool) -> dict:
    """意味での検索: 今の埋め込みの設定で 1 文をベクトルにし、その次元の確認専用の索引に書いて kNN で引く。OpenAI の埋め込みは有料。"""
    from . import embeddings; from .es import base, indices
    steps.begin(*EMBED_STEPS, *_ES_STEPS)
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


def check_graph(ctx, paid: bool) -> dict:
    """グラフ: 確認専用のラベルのノード 1 件を書き、読み、消す。"""
    from neo4j import GraphDatabase

    from .ingest import world_neo4j
    steps.begin("Neo4j への接続と前回分の削除", "ノードの書き込み", "書いたノードの読み取り", "ノードの削除")
    env = world_neo4j._env()
    host = host_of(env["uri"])
    token = uuid.uuid4().hex
    drop = f"MATCH (n:{GRAPH_LABEL} {{path:$p}}) DETACH DELETE n"
    stage, err, found, leftover = "つながらない", None, False, False
    try:
        with GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]),
                                  connection_timeout=_TIMEOUT,
                                  connection_acquisition_timeout=_TIMEOUT) as driver:
            with driver.session() as session:
                try:
                    stage = "前回の残りを片付けられなかった"
                    session.run(drop, p=ctx.path).consume()
                    steps.advance("接続先に前回の確認用ノードは残っていません。")
                    stage = "書けなかった"
                    session.run(f"CREATE (n:{GRAPH_LABEL} {{path:$p, token:$t}})", p=ctx.path, t=token).consume()
                    steps.advance("確認用のノードを作成しました。")
                    stage = "読めなかった"
                    row = session.run(f"MATCH (n:{GRAPH_LABEL} {{path:$p, token:$t}}) RETURN n.token AS t",
                                      p=ctx.path, t=token).single()
                    found = bool(row) and row["t"] == token
                    if found:
                        steps.advance("書いたノードを読み取れました。")
                finally:
                    try:
                        session.run(drop, p=ctx.path).consume()
                    except Exception:
                        leftover = True
                    if not found:
                        steps.record("ノードの削除", "ng" if leftover else "ok",
                                     "確認用のノードが残った可能性があります。" if leftover else "確認用のノードは残っていません。")
    except Exception as e:
        err = _Ng(f"{stage}（{classify(e)}）", route=_DIRECT, host=host)
    if leftover:
        left = "確認専用のノードを消せなかった（残っている可能性）"
        cause = err.reason if err else "" if found else "書いたノードを読めなかった"
        raise _Ng(f"{cause}・{left}" if cause else left, route=_DIRECT, host=host)
    if err is not None:
        raise err
    if not found:
        raise _Ng("書いたノードを読めなかった", route=_DIRECT, host=host)
    return {"route": _DIRECT, "host": host}
