"""Codex の道具 `graph_resolve`（起点の候補を並べる）・`graph_impact`（識別子から構造の依存だけを逆向きにたどる）。

2 段で使う: `graph_resolve` で同名を含む候補（`canonical_id`・種別・所属パス・表示名・修飾名）を見て起点を選び、
`graph_impact` へ `canonical_id` を渡す。名前の曖昧さは呼び出し側が解く（`graph_neighbors` の名前の完全一致とは別の経路）。
`graph_impact` は構造の辺（COPIES・CONTAINS・INVOKES・ACCESSES・BUILT_FROM）だけをたどり、言及（DOCUMENTS）は影響に数えず
関連文書として別に返す（層が both のときだけ）。データの流れ（FLOWS_TO・ファイル受け渡しなど）で届く先は影響に混ぜず `flow_candidates` に別に返す。層がソースに限定されている間も使える（コード同士の閉じた辺だけ・資料は一切返さない）。
未探索（時間切れ・件数の天井・深さ・返却件数）は `coverage`（`graph_coverage.py` の欄）で申告する。
契約: docs/design/interfaces.md「graph_resolve・graph_impact」・docs/proposals/2026-10-04-アナライザとグラフの改善.md S6・docs/proposals/2026-10-16-データフロー層.md §4。
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import os
import stat
import time
from collections import Counter
from pathlib import Path

from . import graph_coverage, graph_impact_view, layer as layer_mod, mcp_context, path_rules, scope, scope_sel
from .graph_coverage import Coverage
from .graph_fit import _FIELD_STAGE, fit_to_bytes  # noqa: F401  最後の防衛線（`graph_tools.fit_to_bytes` の名前で呼ばれる）
from .grep_tool import GrepDeadlineExceeded
from .ingest import text_kind, world_neo4j_sources
from .ingest.model import NODE_LABELS
from .ingest.world_neo4j import FLOW_DEPTH_DEFAULT, GraphQueryOverloadError, GraphSchemaEraError, node_period

_log = logging.getLogger("sherpa")

TOOL_NAMES = ("graph_resolve", "graph_impact")

# 資料のみの調査（層 docs）では使えない（ソースの名前・経路が層外へ出るため）。層 code・both では使える。
LAYER_REJECT_MESSAGE = "指定した探す対象（層）では関係グラフの照会は使えません"
INVALID_ARGS_ERROR = "graph_invalid_args"
START_NOT_FOUND_ERROR = "graph_start_not_found"

RESOLVE_LIMIT_DEFAULT = 20
RESOLVE_LIMIT_MAX = 50
IMPACT_DEPTH_DEFAULT = 5
IMPACT_LIMIT_DEFAULT = 50
EVIDENCE_LIMIT_DEFAULT = 3   # 辺ごとに返す根拠（sources）の件数（外部 API の `evidence_limit` と同じ型・0〜10）
EVIDENCE_LIMIT_MAX = 10
IMPACT_LIMIT_MAX = 200
RELATED_DOCS_LIMIT = 20
OUT_DIR_ENV = "SHERPA_MCP_TMP_DIR"   # 作業フォルダの `.tmp/`（絶対パス）。MCP サーバの起動側が渡す。無ければ全件のファイルは書かない
IMPACT_FILE_DIR = "graph_impact"
IMPACT_SUMMARY_FOLDERS_MAX = 30
FLOW_FILE_PREFIX = "flow"      # 流れの候補の全件ファイル名の接頭辞（影響先は `impact`）
FLOW_DEPTH_MAX = 10
GRAPH_PAGE_BYTES = 12000       # 1 応答の目標バイト数（Codex CLI の出力上限 約 40,000 バイト・サーバのバイト予算より小さく置く）
PAGE_PARTS = ("impact", "flow", "related_documents")   # ページ送りの対象（影響先・流れの候補・関連資料）
PAGE_TOKEN_TTL_S = 1800        # 続きの世代の記憶（本文は持たない）の期限
PAGE_TOKEN_MAX = 64            # 同じく件数の上限（古いものから捨てる）
PAGE_EXPIRED_ERROR = "graph_page_expired"
PAGE_MISMATCH_ERROR = "graph_page_mismatch"
GENERATION_MISMATCH_ERROR = "graph_generation_mismatch"

_KINDS = tuple(sorted(NODE_LABELS))


def _invalid(message: str) -> dict:
    return {"error": INVALID_ARGS_ERROR, "message": message}


def _int_arg(args: dict, key: str, default: int, lo: int, hi: int):
    """整数引数を `[lo, hi]` に丸めて返す。未指定は既定値・整数でなければ `None`（呼び出し側が入力の誤りにする）。"""
    raw = args.get(key)
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return None
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return None
    return max(lo, min(hi, v))


def json_bytes(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


# `run` の間だけ入る管理者の優先・除外（`_sensitive_path` が除外の資料を結果に出さないために見る）
_RULES: contextvars.ContextVar = contextvars.ContextVar("graph_tools_path_rules", default=path_rules.EMPTY)


def _sensitive_path(path) -> bool:
    """秘匿名のファイル（`text_kind.is_sensitive_doc_id`）、または管理者が検索から外している資料か。パスが無いノードは対象外。"""
    return bool(path) and (text_kind.is_sensitive_doc_id(str(path)) or _RULES.get().excluded(str(path)))


def _node_view(n: dict) -> dict:
    out = {"canonical_id": n["canonical_id"], "kind": n["label"], "name": n["name"], "path": n["path"]}
    if n.get("qualified_name"):
        out["qualified_name"] = n["qualified_name"]
    return {**out, **node_period(n)}


def _flag_truncated(result: dict, coverage: dict) -> None:
    """時間切れ・天井・深さ・返却件数の上限で一部しか返していないとき `truncated:true`（利用統計の打ち切りの内訳と同じ印）。"""
    kinds = {lim["kind"] for lim in coverage["limits"]}
    if kinds & {graph_coverage.KIND_TIMEOUT, graph_coverage.KIND_ROW_CAP, graph_coverage.KIND_DEPTH,
                graph_coverage.KIND_RESULT_CAP}:
        result["truncated"] = True


def _failure(field: str, error_code: str) -> dict:
    """Neo4j の障害（`graph_neighbors` と同じ形）。接続系は `coverage` にも `graph_unavailable` を載せる。"""
    result: dict = {field: []}
    if error_code == graph_coverage.KIND_GRAPH_UNAVAILABLE:
        cov = Coverage()
        cov.add(graph_coverage.KIND_GRAPH_UNAVAILABLE)
        result["coverage"] = cov.as_dict()
    result["error_code"] = error_code
    return result


def _open_driver():
    from neo4j import GraphDatabase

    from .ingest import world_neo4j
    env = world_neo4j._env()
    return GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]))


def run(name: str, args: dict, world: str, scope_paths, layer=None, max_bytes: int | None = None, head_of=None) -> dict:
    """管理者の優先・除外（`path_rules`）を当てた `_run`。除外の資料は起点・経路・根拠・関連資料のどれにも出さず、「範囲の外でも読む」優先は範囲に足す。
    `head_of(パス)`（省略可）は影響先のファイルの先頭（読めない・読ませないときは None）。"""
    rules = path_rules.rules_for(world)
    token = _RULES.set(rules)
    try:
        return path_rules.filter_output(_run(name, args, world, rules.extend_scope(scope_paths), layer, max_bytes, head_of),
                                        world)
    finally:
        _RULES.reset(token)


def _run(name: str, args: dict, world: str, scope_paths, layer=None, max_bytes: int | None = None, head_of=None) -> dict:
    """`graph_resolve`／`graph_impact` を実行して結果の辞書を返す（層 docs の拒否は呼び出し側）。

    `GraphSchemaEraError`（旧世代のグラフ）は再送出する（呼び出し側が `graph_reingest_required` のツール結果へ変換する）。
    期限切れ（`GrepDeadlineExceeded`）も再送出する（呼び出し側が期限切れの結果へ変換する）。
    それ以外の Neo4j の障害は捕捉して `error_code`（接続系は `graph_unavailable`・他は `graph_internal_error`）で返す。
    `max_bytes`（省略可）はツール結果 1 件のバイト予算。`graph_impact` の 1 ページはこの 8 割と `GRAPH_PAGE_BYTES` の小さい方に収める。
    """
    args = args or {}
    code_only = layer == "code"
    sp = scope.normalize_scope_paths(scope_paths)  # 全体は `scope.ALL`・空は未選択（どのフォルダにも当たらない）
    if name == "graph_resolve":
        parsed = _parse_resolve(args)
        field = "candidates"
    else:
        parsed = _parse_impact(args)
        field = "impact"
    if "error" in parsed:
        return parsed
    if world_neo4j_sources.graph_withheld(world, sp):
        return _failure(field, graph_coverage.KIND_GRAPH_UNAVAILABLE)
    driver = None
    try:
        driver = _open_driver()
        with driver.session() as s:
            if name == "graph_resolve":
                result = _resolve(s, world, sp, code_only, **parsed)
            else:
                result = _impact(s, world, sp, code_only, layer in (None, "both"), _out_dir(), **parsed,
                                 page_bytes=page_bytes_for(max_bytes), head_of=head_of)
            if name == "graph_impact":
                if "exploration" not in result:   # ページを組む前に打ち切った応答だけ、ここで取り込み時の失敗を足す
                    _attach_plugin_failures(s, world, result, _FIELD_STAGE[field])
                _add_exploration(result)
            else:
                _attach_plugin_failures(s, world, result, _FIELD_STAGE[field])
            return result
    except (GraphSchemaEraError, GrepDeadlineExceeded):
        raise
    except Exception as exc:
        from neo4j.exceptions import ConfigurationError, DriverError, TransientError
        recoverable = not isinstance(exc, ConfigurationError) and isinstance(exc, (DriverError, TransientError))
        _log.warning("graph_tools: %s の取得に失敗（回復%s）: %s errno=%s", name, "可" if recoverable else "不可",
                     type(exc).__name__, getattr(exc, "errno", None))
        return _failure(field, "graph_unavailable" if recoverable else "graph_internal_error")
    finally:
        if driver is not None:
            try:
                driver.close()
            except Exception:
                pass


# 1 ページの目標から先に引く、道具のサーバーが足す続きの呼び出し（`continue_with`）の分（バイト）。
_CONTINUE_ROOM_BYTES = 512


def page_bytes_for(max_bytes: int | None) -> int:
    """`graph_impact` の 1 ページの目標バイト数（`GRAPH_PAGE_BYTES` から続きの呼び出しの分を引いた値と、サーバのバイト予算の 8 割の小さい方）。"""
    cap = GRAPH_PAGE_BYTES - _CONTINUE_ROOM_BYTES
    return cap if not max_bytes else max(512, min(cap, int(max_bytes * 0.8)))


def _exploration(cov: dict) -> dict:
    """`exploration`（指定条件内の探索を終えられたか）。転送の都合（`result_cap`＝続きのページが残る）は含めない。
    それは `transfer`（結果を最後まで渡せたか）が答える。"""
    stages = (graph_coverage.STAGE_IMPACT, graph_coverage.STAGE_FLOW, graph_coverage.STAGE_DOCS)
    limits = [lim for lim in cov["limits"]
              if not (lim["kind"] == graph_coverage.KIND_RESULT_CAP and lim.get("stage") in stages)]
    depth = cov.get("depth") if isinstance(cov.get("depth"), dict) else {}
    return {"complete": not limits, "limits": limits, "depth_truncated": depth.get("truncated")}


def _add_exploration(result: dict) -> None:
    """ページを組む前に打ち切った応答（起点・探索の過負荷）へ `exploration` を足す。"""
    if isinstance(result.get("coverage"), dict) and "error" not in result and "exploration" not in result:
        result["exploration"] = _exploration(result["coverage"])


def _out_dir() -> Path | None:
    raw = mcp_context.current().get(OUT_DIR_ENV).strip()
    return Path(raw) if raw and os.path.isabs(raw) else None


def _attach_plugin_failures(session, world: str, result: dict, stage: str) -> None:
    """取り込み時に失敗した FW プラグインを `coverage.limits`（`plugin_failed`・プラグイン名つき）へ足す。`coverage` を持たない失敗応答には付けない。"""
    from .ingest import world_neo4j
    cov = result.get("coverage")
    if isinstance(cov, dict):
        graph_coverage.attach_plugin_failures(
            cov, lambda: world_neo4j.read_plugin_failures(session, world), stage,
            read_unparsed=lambda: world_neo4j.read_unparsed_sources(session, world))


# ---- graph_resolve ----

def _parse_resolve(args: dict) -> dict:
    name = str(args.get("name") or "").strip()
    path = str(args.get("path") or "").strip()
    kind = str(args.get("kind") or "").strip()
    if not name and not path:
        return _invalid("name（名前の一部）か path（所属パスの一部）のどちらかを指定してください")
    if kind and kind not in NODE_LABELS:
        return _invalid(f"kind は {', '.join(_KINDS)} のいずれか")
    limit = _int_arg(args, "limit", RESOLVE_LIMIT_DEFAULT, 1, RESOLVE_LIMIT_MAX)
    if limit is None:
        return _invalid("limit は整数で")
    return {"name": name, "path": path, "kind": kind, "limit": limit}


def _resolve(session, world, sp, code_only, *, name, path, kind, limit) -> dict:
    from .ingest import world_neo4j
    cov = Coverage()
    try:
        # 上限＋1 件だけ取る（超えたら件数は分からない）。資料（層 code では除く）と秘匿名のファイルのノードは Cypher の側で除く
        rows = world_neo4j.list_world_candidates(session, name, world, sp, kind=kind or None, path_part=path or None,
                                                 limit=limit + 1, exclude_documents=code_only)
    except GraphQueryOverloadError as e:
        cov.add(graph_coverage.kind_of_overload(e.reason), graph_coverage.STAGE_ANCHOR)
        result = {"candidates": [], "count": None, "coverage": cov.as_dict(omitted=None)}
        _flag_truncated(result, result["coverage"])
        return result
    capped = len(rows) > limit
    shown = rows[:limit]
    if capped:
        cov.add(graph_coverage.KIND_RESULT_CAP, graph_coverage.STAGE_ANCHOR)
    candidates = [{**_node_view(r), "match": r["match"],
                   **({"deleted": True} if r.get("deleted") else {"not_latest": True} if r.get("not_latest")
                      else {"superseded": True} if r.get("latest") is False else {})}
                  for r in shown]
    # 超過の有無だけ分かる（総数は取らない）ので、上限に達したときは count・omitted を null にする
    result = {"candidates": candidates, "count": None if capped else len(shown),
              "coverage": cov.as_dict(omitted=None)}
    _flag_truncated(result, result["coverage"])
    return result


# ---- graph_impact ----

def _parse_impact(args: dict) -> dict:
    cid = str(args.get("canonical_id") or "").strip()
    if not cid:
        return _invalid("canonical_id（graph_resolve の candidates[].canonical_id）を指定してください")
    from .impact_service import IMPACT_MAX_DEPTH_ABS_MAX
    depth = _int_arg(args, "depth", IMPACT_DEPTH_DEFAULT, 1, IMPACT_MAX_DEPTH_ABS_MAX)
    limit = _int_arg(args, "limit", IMPACT_LIMIT_DEFAULT, 1, IMPACT_LIMIT_MAX)
    ev = _int_arg(args, "evidence_limit", EVIDENCE_LIMIT_DEFAULT, 0, EVIDENCE_LIMIT_MAX)
    flow = _int_arg(args, "flow_depth", FLOW_DEPTH_DEFAULT, 0, FLOW_DEPTH_MAX)
    if depth is None or limit is None or ev is None or flow is None:
        return _invalid("depth・limit・evidence_limit・flow_depth は整数で")
    offset = _offset_arg(args)
    if offset is None:
        return _invalid("offset は 0 以上の整数で（前の応答の transfer.next_offset をそのまま渡す）")
    part = str(args.get("part") or "impact").strip()
    if part not in PAGE_PARTS:
        return _invalid(f"part は {', '.join(PAGE_PARTS)} のいずれか")
    if part == "flow" and flow == 0:
        return _invalid("part=flow は flow_depth を 1 以上にしたときだけ使えます")
    gen = args.get("generation")
    if gen is not None and not isinstance(gen, str):
        return _invalid("generation は前の応答の generation をそのまま渡す文字列で")
    return {"canonical_id": cid, "depth": depth, "limit": limit, "evidence_limit": ev, "flow_depth": flow,
            "offset": offset, "part": part, "generation": (gen or "").strip() or None}


def _offset_arg(args: dict):
    """`offset` を 0 以上の整数として返す。未指定は 0・負数や整数でないものは `None`（丸めない＝続きの位置を取り違えない）。"""
    raw = args.get("offset")
    if raw is None or raw == "":
        return 0
    if isinstance(raw, bool):
        return None
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(raw, float) and raw != v:
        return None
    return v if v >= 0 else None


def _confirm_of(edge: dict) -> dict:
    """辺の確かさ（期を見分けた資料フォルダの構造エッジだけ）。`confirm`・条件つきの理由 `assumption`（配列）。"""
    if not edge.get("confirm"):
        return {}
    return {"confirm": edge["confirm"], **({"assumption": list(edge["assumption"])} if edge.get("assumption") else {})}


def _route_confirm(edges: list) -> dict:
    """経路の確かさ。経路の辺に条件つきが 1 本でもあれば `conditional`（理由は和集合）。確かさを持つ辺が無ければ何も付けない。"""
    marked = [e for e in edges if e.get("confirm")]
    if not marked:
        return {}
    cond = [e for e in marked if e["confirm"] == "conditional"]
    if not cond:
        return {"confirm": "confirmed"}
    return {"confirm": "conditional", "assumption": sorted({a for e in cond for a in e.get("assumption") or []})}


def _route_doc(doc, sp, code_only=False):
    """辺の参照元の資料パス。秘匿名・範囲外は返さない（`None`）。層 code では、ソースでない（アナライザが担当しない拡張子の）パスも返さない。"""
    if not doc or _sensitive_path(doc) or not scope.in_scope(doc, sp):
        return None
    if code_only and not layer_mod.in_layer(doc, "code"):
        return None
    return doc


SOURCE_FIELDS = ("via", "doc_id", "file", "line", "rule", "locator", "evidence_text")  # 辺の根拠で返してよい欄（`from_def` は別に組む）


def source_view(src, doc_ok):
    """辺の根拠 1 件を、返してよい欄（`SOURCE_FIELDS`・`from_def{file, key}`）だけで組み直す。`graph_neighbors`・`graph_impact` が共有する。
    根拠の資料（`doc_id`・`file`・`from_def.file`）のどれかが `doc_ok`（実在・範囲・非秘匿・層の検査）を通らなければ根拠ごと `None`
    （`locator`・`evidence_text` は `doc_id` の資料の中の位置・抜粋なので、`doc_id` が通っていれば返す）。"""
    if not isinstance(src, dict) or not (doc_ok(src.get("doc_id")) and doc_ok(src.get("file") or src.get("doc_id"))):
        return None
    out = {k: src[k] for k in SOURCE_FIELDS if k in src}
    fd = src.get("from_def")
    if fd is not None:
        if not isinstance(fd, dict) or (fd.get("file") and not doc_ok(fd["file"])):
            return None
        out["from_def"] = {k: fd[k] for k in ("file", "key") if k in fd}
    return out


def _safe_sources(sources, sp, code_only=False):
    """辺の根拠（`sources`）のうち、参照元の資料（`doc_id`・`file`・`from_def.file`）が秘匿名・範囲外でないものだけ残す。
    外れた根拠は除き、その件数は `sources_overflow_count` に足さない（存在を漏らさない）。"""
    views = (source_view(s, lambda d: bool(_route_doc(d, sp, code_only))) for s in sources or [])
    return [v for v in views if v is not None]


def _edge_evidence(raw_edges: list, cids: list, sp, evidence_limit: int, code_only=False) -> list:
    """代表経路の辺ごとの根拠（`route` と同じ並び）。`via`・`line`・`rule`・`sources`（先頭 `evidence_limit` 件）・`sources_overflow_count`。"""
    from .ingest.world_neo4j import edge_view, limit_edge_sources
    out = []
    for i, raw in enumerate(raw_edges):
        e = edge_view(raw)
        if "sources" in e:
            e["sources"] = _safe_sources(e["sources"], sp, code_only)
            if _RULES.get().exclude_paths:
                e["sources_overflow_count"] = 0  # 保存済みの超過の数に除外の根拠が混ざっているか分からない＝捨てて、見える根拠の返す上限の超過だけを数える
        ev = {"from": cids[i], "to": cids[i + 1], **{k: e[k] for k in ("via", "line", "rule", "confirm", "assumption") if k in e}}
        if "sources" in e:
            ev.update({k: v for k, v in limit_edge_sources([e], evidence_limit)[0].items()
                       if k in ("sources", "sources_overflow_count")})
        out.append(ev)
    return out


def _inherited(it: dict) -> dict:
    """影響先が最新の時点で前の期から引き継いだ版なら `{"inherited": True}`（削除は確かめていない）。"""
    return {"inherited": True} if it.get("inherited") else {}


def _impact_item(it: dict, sp, evidence_limit: int, code_only=False) -> dict:
    """影響先 1 件。`evidence_limit` が 0 のときは一覧用の軽い形（識別子・種別・名前・パス・段数と、経路の辺の種類を順に並べた `via`）にして、
    `trace`・`route` は付けない（根拠が要る対象は `evidence_limit` を上げて取る）。
    それ以外は代表の経路の辺（根拠つき）を `_edges` に持つ（ページを組むときに辺の表 `edges` と番号の並び `route` に置き換える）。"""
    cids, edges = it["trace_cids"], it["edges"]
    if evidence_limit == 0:
        return {"canonical_id": it["canonical_id"], "kind": it["label"], "name": it["name"], "path": it["path"],
                "distance": len(it["trace"]) - 1, "via": [e["type"] for e in edges], **node_period(it), **_inherited(it),
                **_route_confirm(edges)}
    route = [{"from": cids[i], "to": cids[i + 1], "type": e["type"], "doc": _route_doc(e.get("doc"), sp, code_only),
              "line": e.get("line"), **_confirm_of(e)} for i, e in enumerate(edges)]
    evidence = _edge_evidence(edges, cids, sp, evidence_limit, code_only)
    return {"canonical_id": it["canonical_id"], "kind": it["label"], "name": it["name"], "path": it["path"],
            "distance": len(it["trace"]) - 1, "trace": it["trace"],
            "_edges": [graph_impact_view.edge_entry(r, ev) for r, ev in zip(route, evidence)],
            **node_period(it), **_inherited(it), **_route_confirm(edges)}


def _extra_edges(raw: list, sp, code_only: bool) -> list:
    """たどりで見えた構造の辺を、辺の表の行の形（根拠なし）にする。"""
    return [{"from": a, "to": b, "type": e["type"], "doc": _route_doc(e.get("doc"), sp, code_only), "line": e.get("line"),
             **_confirm_of(e)} for a, b, e in raw]


def _flow_candidate_item(it: dict, sp, evidence_limit: int, code_only=False) -> dict:
    """流れの候補 1 件（`_impact_item` と同じ形＋代表経路の `FLOWS_TO` の本数 `flow_edges`）。"""
    out = _impact_item(it, sp, evidence_limit, code_only)
    out["flow_edges"] = sum(1 for e in it["edges"] if e.get("type") == "FLOWS_TO")
    return out


def _impact_summary(items: list, flow_total: int | None = None) -> dict:
    """影響先全件の要約（総件数・種別別・フォルダ別（先頭のフォルダ）・段数別）。流れをたどったときは候補の総件数 `flow_total` も足す。"""
    def folder(path):
        return "(不明)" if not path else path.split("/", 1)[0] if "/" in path else "(直下)"

    folders = Counter(folder(it["path"]) for it in items)
    top = folders.most_common(IMPACT_SUMMARY_FOLDERS_MAX)
    by_folder = dict(sorted(top, key=lambda kv: (-kv[1], kv[0])))
    if len(folders) > len(top):
        by_folder["(その他)"] = sum(folders.values()) - sum(n for _, n in top)
    by_distance = Counter(it["distance"] for it in items)
    out = {"total": len(items), "by_kind": dict(sorted(Counter(it["kind"] for it in items).items())),
           "by_folder": by_folder, "by_distance": {str(k): by_distance[k] for k in sorted(by_distance)}}
    if flow_total is not None:
        out["flow_total"] = flow_total
    return out


def _write_impact_file(out_dir: Path, key: str, items: list, prefix: str = "impact") -> str | None:
    """影響先（`prefix` が `flow` なら流れの候補）の全件を 1 行 1 件の JSON Lines で `<out_dir>/graph_impact/` に書き、作業フォルダからの相対パスを返す。
    書けなければ None（結果の本体は先頭の件数だけで返す）。`out_dir` は解決済みのパスで渡すこと。
    守ること: `out_dir` はモデルのシェルが入れ替えられるので、リンクをたどらずに 1 回開き、その下の作成・書き込み・置き換えは開いた物を基準に行う。
    ① `out_dir` を解決して別の場所になる（途中にリンクがある）なら書かない ② `out_dir`・`graph_impact` をリンクをたどらずに開く
    ③ 一時ファイルを新規作成（O_EXCL・O_NOFOLLOW）して書き、同じ置き場の中で置き換える。
    """
    try:
        real_out = os.path.realpath(out_dir)
        if real_out != os.path.abspath(out_dir):
            return None
        nofollow_dir = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        out_fd = os.open(real_out, nofollow_dir)
        try:
            try:
                os.mkdir(IMPACT_FILE_DIR, dir_fd=out_fd)
            except FileExistsError:
                if stat.S_ISLNK(os.stat(IMPACT_FILE_DIR, dir_fd=out_fd, follow_symlinks=False).st_mode):
                    return None
            target_fd = os.open(IMPACT_FILE_DIR, nofollow_dir, dir_fd=out_fd)
        finally:
            os.close(out_fd)
        try:
            name = f"{prefix}-{hashlib.sha1(key.encode('utf-8')).hexdigest()[:12]}.jsonl"
            tmp = f".{name}.{os.getpid()}.part"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=target_fd)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    for it in items:
                        f.write(json.dumps(it, ensure_ascii=False) + "\n")
                os.rename(tmp, name, src_dir_fd=target_fd, dst_dir_fd=target_fd)
            except BaseException:
                try:
                    os.unlink(tmp, dir_fd=target_fd)
                except OSError:
                    pass
                raise
        finally:
            os.close(target_fd)
        return f"{Path(real_out).name}/{IMPACT_FILE_DIR}/{name}"
    except OSError as e:
        _log.warning("graph_impact: 全件のファイルを書けませんでした: %s errno=%s", type(e).__name__, e.errno)
        return None


# ---- ページ送り ----
# 設計: docs/05-グラフ語彙.md §6「graph_impact のページ送り」。結果の本文はサーバに保持しない（呼ぶたびに同じ探索をやり直し、安定した並びの
# `offset` 以降を返す）。続きの取り違えは世代つきの印（`generation`）で検出する。記憶するのは世代の文字列だけ（期限・件数の上限つき）。

def _scope_mark(world, sp, code_only, canonical_id, depth, flow_depth) -> str:
    """続きの印に結ぶ範囲（資料フォルダ・検索範囲・層・起点・深さ）。別の範囲・別の条件の続きを受け付けないための印。"""
    raw = json.dumps([world, canonical_id, depth, flow_depth, bool(code_only), scope_sel.key(sp)], ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def _remember_generation(mark: str, generation: str) -> None:
    tokens = mcp_context.current().page_tokens   # 範囲の印 → (世代, 記録時刻)。道具の文脈ごと
    tokens[mark] = (generation, time.monotonic())
    tokens.move_to_end(mark)
    while len(tokens) > PAGE_TOKEN_MAX:
        tokens.popitem(last=False)


def _recall_generation(mark: str) -> str | None:
    tokens = mcp_context.current().page_tokens
    hit = tokens.get(mark)
    if hit is None:
        return None
    if time.monotonic() - hit[1] > PAGE_TOKEN_TTL_S:
        tokens.pop(mark, None)
        return None
    return hit[0]


def _check_continuation(token: str | None, offset: int, mark: str, current: str) -> dict | None:
    """続きの呼び出しの検査。通れば `None`、通らなければ正常な空結果と区別できる `error` つきの辞書。
    `token`（前の応答の `generation`）があればそれを、無ければ同じ範囲で最後に返した世代の記憶を使う（`offset` が 0 のときは検査しない）。"""
    if token:
        gen, _, tok_mark = token.rpartition(".")
        if tok_mark != mark:
            return {"error": PAGE_MISMATCH_ERROR,
                    "message": "generation は別の起点・深さ・範囲の応答のものです。offset を 0 にして generation を付けずに呼び直してください"}
        expected = gen
    elif offset > 0:
        expected = _recall_generation(mark)
        if expected is None:
            return {"error": PAGE_EXPIRED_ERROR,
                    "message": "続きの元が見つからないか期限切れです。offset を 0 にして呼び直してください"}
    else:
        return None
    if expected != current:
        return {"error": GENERATION_MISMATCH_ERROR,
                "message": "取り込みが更新され、前のページとは別の世代になりました。offset を 0 にして generation を付けずに呼び直し、"
                           "最初から取り直してください（世代の違うページは合わせない）"}
    return None


def _transfer_info(part: str, total: int, offset: int, returned: int) -> dict:
    nxt = offset + returned
    more = nxt < total
    return {"part": part, "total": total, "offset": offset, "returned": returned,
            "next_offset": nxt if more else None, "has_more": more, "complete": not more}


def _slim_item(it: dict, budget: int, final: bool = True) -> dict:
    """1 件だけで `budget` を超える要素を、黙って捨てずに軽い形にして返す（根拠の `sources` → 経路・根拠 → 要素ごとの順に落とす）。
    落としたことは `item_slimmed` で示す（詳細は evidence_limit を下げるか、その canonical_id を graph_neighbors・原本で確かめる）。
    守ること: 識別子（パス・名前・canonical_id）の文字列は途中で切らない。収まらなければ要素ごと外し、並びの位置に
    `item_slimmed: omitted` と大きさだけの印を置く（ページの位置と続きの offset はずれない）。`final` が偽なら印にせず経路を外した形で返す
    （ページ全体で収まるかは呼び出し側が決める）。"""
    if "_edges" in it:
        lighter = {**it, "_edges": [{k: v for k, v in e.items() if k not in ("sources", "sources_overflow_count")}
                                    for e in it["_edges"]], "item_slimmed": "sources"}
        lighter.pop("head", None)
        if _item_bytes(lighter) + 1 <= budget:
            return lighter
    if isinstance(it.get("mentions"), list):   # 関連資料の行: 収まる先頭の言及だけ残し、残りの数を出す
        mentions = list(it["mentions"])
        while mentions:
            mentions.pop()
            lighter = {**it, "mentions": mentions, "mentions_omitted": len(it["mentions"]) - len(mentions),
                       "item_slimmed": "mentions"}
            if json_bytes(lighter) + 1 <= budget:
                return lighter
    keep = ("canonical_id", "kind", "name", "path", "distance", "via", "line", "target", "flow_edges", "confirm", "assumption")
    out = {k: it[k] for k in keep if k in it}
    if isinstance(it.get("mentions"), list):   # 関連資料の行は、言及を外しても数だけは残す
        out.update(mentions=[], mentions_omitted=len(it["mentions"]) + (it.get("mentions_omitted") or 0))
    out["item_slimmed"] = "route"
    if final and json_bytes(out) + 1 > budget:
        out = {"item_slimmed": "omitted", "bytes": json_bytes(it),
               **({k: out[k] for k in ("mentions_omitted",) if k in out})}
    return out


def _item_bytes(it: dict, seen: set | None = None) -> int:
    """要素 1 件の大きさ。経路の辺は表の番号の分と、`seen`（このページで表に入れた辺の印）に無い辺の表の行の分を数え、`seen` に足す。
    ファイルの先頭の行（`head`）は数えない（ページに収まらないときは影響先より先に削る）。"""
    if "_edges" not in it:
        return json_bytes(it)
    seen = set() if seen is None else seen
    size = json_bytes({k: v for k, v in it.items() if k not in ("_edges", "head")}) + 4 * len(it["_edges"]) + 10
    for e in it["_edges"]:
        k = graph_impact_view.edge_key(e)
        if k not in seen:
            seen.add(k)
            size += json_bytes(e) + 1
    return size


def _take_page(items: list, offset: int, limit: int, budget: int) -> list:
    """`items[offset:]` の先頭から、件数 `limit` と 1 応答のバイト `budget` に収まる分だけを取る。1 件目は大きくても軽い形で必ず返す。"""
    page: list = []
    used = 0
    seen: set = set()
    for it in items[offset:offset + limit]:
        size = _item_bytes(it, set(seen)) + 1
        if used + size > budget:
            if page:
                break
            it = _slim_item(it, budget, final=False)
            size = _item_bytes(it, set(seen)) + 1
        _item_bytes(it, seen)
        page.append(it)
        used += size
    return page


def _doc_sort_key(d: dict):
    return (d["path"] or "", d["target"]["canonical_id"], d["canonical_id"], d.get("via") or "", d.get("line") or 0)


def _overload_result(e: GraphQueryOverloadError, stage: str, start: dict | None = None, depth: int | None = None) -> dict:
    """ページを組む前の問い合わせ（起点・世代・探索）が過負荷のときの応答（空・内部障害にせず未完了として申告する・未解決は付けない）。"""
    cov = Coverage()
    cov.add(graph_coverage.kind_of_overload(e.reason), stage)
    result = {} if start is None else {"start": _node_view(start)}
    result.update({"impact": [], "count": None, "coverage": cov.as_dict(
        omitted=None, depth=None if depth is None else {"requested": depth, "truncated": None})})
    _flag_truncated(result, result["coverage"])
    return result


def _traversal_limits(cov: Coverage, info: dict, flow_depth: int) -> tuple:
    """深さの先の打ち切り（構造・流れ）を `cov` へ足し、`(truncated, flow_truncated)` を返す（None＝判定できなかった）。"""
    truncated = info.get("depth_truncated", False)  # None＝判定できなかった（不明）
    if truncated is None:
        cov.add(info["depth_check_limit"], graph_coverage.STAGE_IMPACT)
    elif truncated:
        cov.add(graph_coverage.KIND_DEPTH, graph_coverage.STAGE_IMPACT)
    flow_truncated = False
    if flow_depth > 0:
        flow_truncated = info.get("flow_depth_truncated", False)
        if flow_truncated is None:
            cov.add(info["flow_depth_check_limit"], graph_coverage.STAGE_FLOW)
        elif flow_truncated:
            cov.add(graph_coverage.KIND_DEPTH, graph_coverage.STAGE_FLOW)
    return truncated, flow_truncated


def _impact_lists(raw: list, canonical_id: str, sp, evidence_limit: int, code_only: bool) -> tuple:
    """探索の結果を、影響先と流れの候補の一覧（安定した並び）に分ける。"""
    # 起点自身は影響先に数えない（循環で戻る経路）
    # 経路のどのノードも秘匿名のファイルに属さないものだけ返す（途中のノードの名前も出さない）
    raw = [it for it in raw if it["canonical_id"] != canonical_id
           and not any(_sensitive_path(p) for p in it["trace_paths"])]
    structure = [it for it in raw if it.get("origin") != "flow"]
    flow_raw = [it for it in raw if it.get("origin") == "flow"]

    def _sorted(items):
        return sorted(items, key=lambda x: (x["distance"], x["name"] or "", x["path"] or "", x["canonical_id"]))

    items = _sorted(_impact_item(it, sp, evidence_limit, code_only) for it in structure)
    flow_items = _sorted(_flow_candidate_item(it, sp, evidence_limit, code_only) for it in flow_raw)
    return items, flow_items


def _related_docs(session, world, sp, canonical_id: str, items: list, wanted: bool) -> tuple:
    """起点と影響先を指す関連資料（`wanted` のときだけ読む）。戻りは `(docs, 過負荷)`。"""
    from .ingest import world_neo4j
    docs: list = []
    docs_overload = None
    if wanted:
        try:
            docs = world_neo4j.world_related_documents(
                session, [canonical_id] + [it["canonical_id"] for it in items], world, sp)
        except GraphQueryOverloadError as e:
            docs_overload = e
        for d in docs:
            d.pop("_target_path")
        docs.sort(key=_doc_sort_key)
    return graph_impact_view.group_related(docs), docs_overload


def _write_result_files(out_dir: Path, world, sp, code_only, canonical_id, depth, flow_depth, evidence_limit, limit,
                        items: list, flow_list: list) -> tuple:
    """1 ページに収まらない影響先・流れの候補の全件をファイルに書く。戻りは `(result_file, flow_result_file)`。"""
    def rows(lst):   # ファイルの 1 行は単独で読めるよう、経路は辺の表の番号でなく辺そのものの並び
        return [{k: v for k, v in it.items() if k not in ("_edges", "head")} | {"route": it["_edges"]} if "_edges" in it
                else it for it in lst]

    result_file = flow_result_file = None
    if len(items) > limit:
        key = json.dumps([world, canonical_id, depth, evidence_limit, code_only, scope_sel.key(sp)], ensure_ascii=False)
        result_file = _write_impact_file(out_dir, key, rows(items))
    if len(flow_list) > limit:
        key = json.dumps([world, canonical_id, depth, flow_depth, evidence_limit, code_only, scope_sel.key(sp)], ensure_ascii=False)
        flow_result_file = _write_impact_file(out_dir, key, rows(flow_list), FLOW_FILE_PREFIX)
    return result_file, flow_result_file


def _start_unresolved(session, world, sp, code_only, start: dict, cov: Coverage):
    """起点の名前に一致する未解決の参照（影響の起点の解決と同じ完全一致）。過負荷なら `cov` へ足して None。"""
    from .ingest import world_neo4j
    try:
        unresolved = path_rules.scrub_unresolved(world_neo4j.read_unresolved(session, world, [start["name"]], sp, fold_case=False), _RULES.get())
        unresolved["items"] = [u for u in unresolved["items"] if _route_doc(u.get("path"), scope.ALL, code_only)]
        return unresolved
    except GraphQueryOverloadError as e:
        cov.add(graph_coverage.kind_of_overload(e.reason), graph_coverage.STAGE_IMPACT)
        return None


class _PageCtx:
    """1 ページの応答を組む材料（呼ぶたびに同じ値。ページの中身 `pages` は別に持つ）。欄は `__slots__` の名前だけ。"""

    __slots__ = (
        "start", "token",                                                   # 起点・続きの印
        "part", "offset", "limit", "depth", "flow_depth", "evidence_limit",  # 呼び出しの条件
        "cov", "items", "lists", "first", "included",                       # 一覧と申告
        "truncated", "flow_truncated", "all_known",                         # 深さの先の打ち切り
        "result_file", "flow_result_file", "unresolved", "extra_edges",     # 付ける欄
        "head_of", "heads_incomplete",                                      # ファイルの先頭の行
        "view", "view_note",                                                # たどった辺の見え方・見分けられなかったときの注記
    )

    def __init__(self, **values):
        for name, value in values.items():
            setattr(self, name, value)


def _assemble_page(ctx: _PageCtx, pages: dict) -> dict:
    """いまの `pages` から応答を組む（ページの範囲・coverage・転送の状態は `pages` の長さから毎回作り直す）。"""
    part, included, lists = ctx.part, ctx.included, ctx.lists
    starts_at = {p: (ctx.offset if p == part else 0) for p in included}
    info_by = {p: _transfer_info(p, len(lists[p]), starts_at[p], len(pages[p])) for p in included}
    c = ctx.cov.copy()
    remaining = 0
    stage_of = {"impact": graph_coverage.STAGE_IMPACT, "flow": graph_coverage.STAGE_FLOW,
                "related_documents": graph_coverage.STAGE_DOCS}
    for p in included:
        if info_by[p]["has_more"]:
            c.add(graph_coverage.KIND_RESULT_CAP, stage_of[p])
            remaining += info_by[p]["total"] - info_by[p]["offset"] - info_by[p]["returned"]
    total_flow = len(lists["flow"])
    res: dict = {"start": _node_view(ctx.start), "count": len(ctx.items), "generation": ctx.token}
    if ctx.view:
        res["view"] = ctx.view
    if ctx.view_note:
        res["view_note"] = ctx.view_note
    if part == "impact":
        res["impact"] = pages["impact"]
    if ctx.first:
        res["summary"] = _impact_summary(ctx.items, total_flow if ctx.flow_depth > 0 else None)
    res["coverage"] = c.as_dict(omitted=remaining if ctx.all_known else None,
                                depth={"requested": ctx.depth, "truncated": ctx.truncated},
                                flow={"requested": ctx.flow_depth, "truncated": ctx.flow_truncated} if ctx.flow_depth > 0 else None)
    if ctx.flow_depth > 0 and "flow" in included:
        res["flow_candidates"] = pages["flow"]
    if part == "flow":
        res["flow_total"] = total_flow
    tr = dict(info_by[part])
    tr["complete"] = all(info_by[p]["complete"] for p in included)
    if ctx.first:
        others = {p: {k: info_by[p][k] for k in ("total", "returned", "next_offset")}
                  for p in included if p != part and info_by[p]["has_more"]}
        if others:
            tr["other_parts"] = others
    res["transfer"] = tr
    res["exploration"] = _exploration(res["coverage"])
    if ctx.evidence_limit == 0:
        res["list_form"] = "light"
    if "related_documents" in included:
        res["related_documents"] = pages["related_documents"]
        if info_by["related_documents"]["has_more"]:
            res["related_documents_omitted"] = (info_by["related_documents"]["total"]
                                                - info_by["related_documents"]["returned"])
    if ctx.result_file:
        res["result_file"] = ctx.result_file
    if ctx.flow_result_file:
        res["flow_result_file"] = ctx.flow_result_file
    if ctx.unresolved is not None:
        res["unresolved"] = ctx.unresolved
    if ctx.heads_incomplete:
        res["heads_incomplete"] = True
    graph_impact_view.apply_table(res, ctx.start["canonical_id"], ctx.extra_edges)
    _flag_truncated(res, res["coverage"])
    return res


def _fill_first_page(ctx: _PageCtx, pages: dict, avail: int) -> None:
    """先頭のページへ、残りのバイトを関連資料・流れの候補・影響先の順に割り当てて詰める。"""
    included, lists, limit = ctx.included, ctx.lists, ctx.limit
    # 関連資料に 1/6、流れの候補に残りの 1/3、影響先にその残りを割り当てる。使い切らなかった分は、まだ続きのある流れの候補・関連資料へ回す
    shares = {"related_documents": avail // 6}
    shares["flow"] = (avail - shares["related_documents"]) // 3 if "flow" in included else 0
    for p in ("related_documents", "flow"):
        if p in included and lists[p]:
            pages[p] = _take_page(lists[p], 0, RELATED_DOCS_LIMIT if p == "related_documents" else limit, shares[p])
    used = {p: json_bytes(pages[p]) for p in ("related_documents", "flow")}
    pages["impact"] = _take_page(ctx.items, 0, limit, avail - sum(used.values()))
    spare = avail - sum(used.values()) - json_bytes(pages["impact"])
    for p in ("flow", "related_documents"):
        cap = RELATED_DOCS_LIMIT if p == "related_documents" else limit
        if spare > 0 and p in included and (len(pages[p]) < min(len(lists[p]), cap)
                                            or any("item_slimmed" in x for x in pages[p])):
            pages[p] = _take_page(lists[p], 0, cap, shares[p] + spare - 64)
            spare = avail - sum(json_bytes(pages[q]) for q in PAGE_PARTS)


def _paged_result(ctx: _PageCtx, page_bytes: int) -> dict:
    """1 応答を `page_bytes` に収めて組む。"""
    part = ctx.part
    pages: dict[str, list] = {p: [] for p in PAGE_PARTS}
    # ① 固定の欄の大きさを測り、残りのバイトを関連資料・流れの候補・影響先の順に割り当てる ② 実際に組んだ応答が収まるまで末尾を削る
    avail = max(0, page_bytes - json_bytes(_assemble_page(ctx, pages)) - 64)
    if ctx.first:
        _fill_first_page(ctx, pages, avail)
    else:
        pages[part] = _take_page(ctx.lists[part], ctx.offset, ctx.limit, avail)
    if ctx.head_of is not None and part == "impact":
        pages[part], ctx.heads_incomplete = _with_heads(pages[part], ctx.head_of)
    result = _assemble_page(ctx, pages)
    order = ["related_documents", "flow", "head", "impact"]   # 収まらないときは、付随の一覧 → ファイルの先頭の行 → 要求された一覧の順に削る
    while json_bytes(result) > page_bytes:
        victim = next((p for p in order if (p == "head" and any("head" in it for it in pages[part]))
                       or (p in ctx.included and len(pages[p]) > (1 if p == part else 0))), None)
        if victim is None:
            break
        if victim == "head":
            graph_impact_view.strip_last_head(pages[part])
        else:
            pages[victim].pop()
        result = _assemble_page(ctx, pages)
    # 要求された一覧が 1 件だけで超えるときは、その 1 件を上限に収まるまで軽くする（捨てない）
    room = page_bytes - json_bytes(result) + json_bytes(pages[part][0]) if pages[part] else 0
    while json_bytes(result) > page_bytes and pages[part] and room > 64:
        room //= 2
        pages[part][0] = _slim_item(ctx.lists[part][ctx.offset], room)
        result = _assemble_page(ctx, pages)
    return result


def _with_heads(page: list, head_of) -> tuple[list, bool]:
    """ページの影響先に、ファイルの先頭の行 `head` を写しで添える（読めないものには付けない）。期限で読むのをやめたら `(ページ, True)`。"""
    out = list(page)
    for i, it in enumerate(out):
        if "_edges" not in it:
            continue
        text = head_of(it["path"])
        if text == graph_impact_view.HEAD_STOPPED:
            return out, True
        head = graph_impact_view.clip_head(text)
        if head:
            out[i] = {**it, "head": head}
    return out, False


def _impact(session, world, sp, code_only, with_documents, out_dir=None, *, canonical_id, depth, limit,
            evidence_limit, flow_depth=0, offset=0, part="impact", generation=None,
            page_bytes=GRAPH_PAGE_BYTES, head_of=None) -> dict:
    from .ingest import world_neo4j
    try:
        starts = world_neo4j.get_world_entities(session, [canonical_id], world, sp)
    except GraphQueryOverloadError as e:  # 起点の取得の時間切れ・天井も、空・内部障害にせず未完了として申告する（未解決は付けない）
        return _overload_result(e, graph_coverage.STAGE_ANCHOR)
    if code_only:
        starts = [r for r in starts if r["label"] != "Document"]
    starts = [r for r in starts if not _sensitive_path(r["path"])]  # 秘匿名のファイルは存在しない扱い（存在を漏らさない）
    if not starts:
        return {"error": START_NOT_FOUND_ERROR, "canonical_id": canonical_id,
                "message": "この資料フォルダ・範囲に該当する識別子がありません（graph_resolve で確かめてください）"}
    start = starts[0]
    mark = _scope_mark(world, sp, code_only, canonical_id, depth, flow_depth)
    try:
        gen_before = world_neo4j.read_generation(session, world) or "none"
    except GraphQueryOverloadError as e:
        return _overload_result(e, graph_coverage.STAGE_ANCHOR, start)
    bad = _check_continuation(generation, offset, mark, gen_before)
    if bad is not None:
        return bad
    cov = Coverage()
    info: dict = {}
    try:
        raw = world_neo4j.world_impact(session, [canonical_id], world, sp, depth, info=info, detail=True,
                                       **({"flow_depth": flow_depth} if flow_depth > 0 else {}))
    except GraphQueryOverloadError as e:
        return _overload_result(e, graph_coverage.STAGE_IMPACT, start, depth)
    truncated, flow_truncated = _traversal_limits(cov, info, flow_depth)
    items, flow_items = _impact_lists(raw, canonical_id, sp, evidence_limit, code_only)
    docs, docs_overload = _related_docs(session, world, sp, canonical_id, items,
                                        with_documents and (part == "related_documents" or (part == "impact" and offset == 0)))
    lists = {"impact": items, "flow": flow_items if flow_depth > 0 else [], "related_documents": docs}
    if offset > len(lists[part]):
        return {"error": INVALID_ARGS_ERROR, "total": len(lists[part]),
                "message": f"offset {offset} が {part} の総数 {len(lists[part])} を超えています"}
    gen_after = world_neo4j.read_generation(session, world) or "none"
    if gen_after != gen_before:   # 探索の途中で取り込みが更新された＝この応答の中身は 1 つの世代に決められない
        return {"error": GENERATION_MISMATCH_ERROR,
                "message": "探索の途中で取り込みが更新されました。offset を 0 にして generation を付けずに呼び直してください"}
    token = f"{gen_before}.{mark}"
    _remember_generation(mark, gen_before)   # 世代の再確認の後・全件ファイルを書く前に覚える

    result_file = flow_result_file = None
    if out_dir is not None and part == "impact" and offset == 0:
        result_file, flow_result_file = _write_result_files(out_dir, world, sp, code_only, canonical_id, depth, flow_depth,
                                                            evidence_limit, limit, items, lists["flow"])
    unresolved = None
    if part == "impact" and offset == 0 and not cov.has(graph_coverage.KIND_TIMEOUT, graph_coverage.KIND_ROW_CAP):
        unresolved = _start_unresolved(session, world, sp, code_only, start, cov)
    if docs_overload is not None:   # 関連資料の過負荷は、未解決を読んだ後に足す
        cov.add(graph_coverage.kind_of_overload(docs_overload.reason), graph_coverage.STAGE_DOCS)
    graph_coverage.attach_plugin_failures(
        cov, lambda: world_neo4j.read_plugin_failures(session, world), graph_coverage.STAGE_IMPACT,
        read_unparsed=lambda: world_neo4j.read_unparsed_sources(session, world))

    first = part == "impact" and offset == 0
    ctx = _PageCtx(
        start=start, token=token, part=part, offset=offset, limit=limit, depth=depth, flow_depth=flow_depth,
        evidence_limit=evidence_limit, cov=cov, items=items, lists=lists, first=first,
        included=["impact"] + (["flow"] if flow_depth > 0 else []) + (["related_documents"] if with_documents else [])
        if first else [part],
        truncated=truncated, flow_truncated=flow_truncated,
        all_known=truncated is False and flow_truncated is False,   # 深さの先が残る・不明なら件数は確定しない
        result_file=result_file, flow_result_file=flow_result_file, unresolved=unresolved,
        extra_edges=_extra_edges(info.get("structure_edges") or [], sp, code_only) if evidence_limit else [],
        head_of=head_of if evidence_limit else None, heads_incomplete=False, view=info.get("view"),
        view_note=info.get("view_note"))
    return _paged_result(ctx, page_bytes)

