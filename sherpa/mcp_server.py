"""Sherpa MCP サーバの道具の入口（`handle`・自前実装）。Codex に Sherpa の read-only ツール（grep / 精読 / グラフ近傍 / ES）を MCP で渡す。
HTTP の窓口（`sherpa/mcp_http/`）が鍵の文脈で呼ぶ。
設計: docs/design/codex.md「MCP の道具」／docs/design/interfaces.md「MCP の道具」
ツールの実装は `tool_dispatch.run_tool`（読み取り部品 `parts/read/kb_tools/` への振り分け）を API 経路と共用する。

- world / scope / layer は文脈（`SHERPA_MCP_WORLD` / `SHERPA_MCP_SCOPE` / `SHERPA_MCP_LAYER` と同じ名前の値）で固定する（Codex には選ばせない）。
- `serve()`・`python -m sherpa.mcp_server` は改行区切り JSON-RPC 2.0 の調べ用の入口（製品の経路からは使わない）。
- `ask_user` は Codex にも公開する。質問カードはラッパー（`agents._run_authoring`）が届け、ここは「届いた・調査をやめて要約せよ」のツール結果を返すだけ。
  1 実行 1 回の上限は道具の文脈（`mcp_context.McpContext`）ごとに数える。
- `SHERPA_MCP_ASK_DISABLED=1`（確認ID 付き再送）では `ask_user` を tools/list から外す。それでも呼ばれたら初回でも `_ASK_RESULT_AGAIN` を返す（質問カードを出さないまま調査を打ち切らせない）。
- 道具 1 回ごとに期限（`SHERPA_MCP_TOOL_DEADLINE_SEC`・既定 120 秒）を付ける。1 つの文脈の呼び出しは 1 件ずつ処理するため、1 件が止まると同じ文脈の後続の呼び出しも待たされる。
  `ripgrep_search`／`graph_neighbors` は期限までに見つけた分を `deadline_exceeded: true`・`notice` つきで返し、それ以外で期限を超えた道具は `{"error": "tool_deadline_exceeded"}`（`isError`）の通常の結果にする。
- 呼び出しの記録（`SHERPA_MCP_CALL_LOG_DIR`）の各行に、その呼び出しの事実（`facts`: 読んだ資料・一覧にした資料・ask_user の質問・障害の閉じたコード・打ち切りの種類）を本文なしで書く。
  親（`providers/codex/turn_candidates.py`）が実行のたびに記録を読み、読んだ資料を出典へ・ask_user を確認カードへ合流させる。
"""
from __future__ import annotations

import json
import sys
import time

from . import documents, mcp_context, mcp_guidance, research_deadline
from . import (agentic_search, grep_tool, image_input, path_rules, proxy_bypass,
               mcp_personal, mcp_same_call, mcp_view_record, retrieval_ledger, scope, scope_infer, scope_sel, store, tool_call_log, tool_dispatch, tool_names); from .es import base as es_base
from .ingest.world_neo4j import GraphSchemaEraError
from .parts.read.kb_tools import base as kb_tools_base, doc_paths as kb_doc_paths
from .mcp_context import current as _ctx
from .mcp_result_clip import (_clip_tool_result, _env_int_override, _tool_budget_bytes, attach_continuation, fit_final,
                              result_budget)
PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "sherpa", "version": "0.1.0"}

# 読取系ツールの分類。`providers/codex/provider.py` の出典収集がこのタプルを import して使う。`LISTED_DOC_TOOLS`（シート一覧・PDF のしおりと縮小一覧）は sources_verified に数えない。
READ_DOC_TOOLS = ("read_doc", "read_around", "doc_outline",
                  "xlsx_range", "docx_paragraphs", "pptx_slides", "pdf_pages", "pdf_page_image", "pdf_page_ocr", "file_head")
LISTED_DOC_TOOLS = ("xlsx_sheets", "pdf_bookmarks", "pdf_thumbnails")
COMPARE_DOC_ID_ARGS = ("left_doc_id", "right_doc_id", "source_doc_id")

# ask_user は検索ツールではなく、ここでは Codex に返すツール結果だけを持つ。1 実行 1 回まで（回数は文脈の `ask_state` で数える）。
_ASK_RESULT_FIRST = "質問はユーザーに届きました。追加調査はせず、ここまでに確認できたことを省略せずまとめて終了してください。"
_ASK_RESULT_AGAIN = "既に質問済みです。調査を続けて回答をまとめてください。"

# 道具 1 回あたりの期限（秒）。Codex CLI の MCP 道具の待ち上限（300 秒）より必ず短くする。
_TOOL_DEADLINE_DEFAULT_SEC = 120.0
_TOOL_DEADLINE_MAX_SEC = 280.0

# 素の Codex モード（`plain`）で公開するツールの全体。`_tool_defs()`・`handle()` のどちらもこの集合だけを見る。
_PLAIN_TOOLSET = frozenset({"graph_neighbors", "ask_user"})


def _toolset() -> str:
    """MCP が公開するツールの絞り込み（`SHERPA_MCP_TOOLSET`）。`"plain"` は最小構成、`"personal"` は個人ファイルの道具と ask_user だけ。それ以外（`"plan"` を含む）はフル公開。"""
    return _ctx().toolset


def _tool_defs() -> list:
    """公開ツール定義（schema は agentic_search と共通）。ES はインデックスがある時だけ公開し、`read_doc`/`doc_outline`/`glob_search` は常に公開する。
    並びは「構造を掴む→通読→精読」（ripgrep_search の直後に glob_search、read_around の直前に doc_outline・read_doc）。
    `SHERPA_MCP_ASK_DISABLED=1` の実行では ask_user を外す。探す対象（層）が限定されている間は `graph_neighbors` を外す（`run_tool` の拒否と多層防御）。
    `graph_resolve`・`graph_impact` は層が資料のみ（docs）のときだけ外す（ソース限定の層では出す）。plain には出さない。
    `_toolset()` が `"plain"` のときは `_PLAIN_TOOLSET`（graph_neighbors・ask_user）だけ、`"personal"` のときは個人ファイルの道具と ask_user だけを返す（出す条件は同じ）。`handle()` 側も同じ集合だけを許可する。
    範囲に確かに無いと分かった種類（Excel・Word・PowerPoint・PDF）の読取の道具は出さない（`_absent_kind_tools`）。
    """
    absent = _absent_kind_tools()
    if _layer() == "docs":
        absent.add("name_lookup")
    return mcp_guidance.descriptions(
        [d for d in _tool_defs_raw() if d["name"] not in absent],
        gpt6=_ctx().get(mcp_guidance.PROFILE_ENV) == "gpt6", local=tool_names.mcp_prefixed(),
        standard=_toolset() not in ("plain", mcp_personal.TOOLSET))


# 資料の種類（拡張子）ごとの原本の読取の道具。範囲にその種類の資料が確かに無いターンでは公開しない。
_KIND_TOOLS = {
    (".xlsx", ".xlsm", ".xls"): ("xlsx_sheets", "xlsx_range"),
    (".docx", ".doc"): ("docx_paragraphs",),
    (".pptx", ".ppt"): ("pptx_slides",),
    (".pdf",): ("pdf_pages", "pdf_bookmarks", "pdf_thumbnails", "pdf_page_image", "pdf_page_ocr"),
}


# 台帳に無い種類があるとき、範囲の実ファイルを確かめる時間の上限（秒）。超えたら確かめきれない＝隠さない。
_KIND_WALK_SECONDS = 3.0


def _absent_kind_tools() -> set:
    """範囲に確かに無いと分かった種類の読取の道具の名前。分からなければ隠さない（空集合）。
    ① 共有資料を読まないターン（個人ファイルだけ・素の Codex・範囲が未選択）は何も読まず空集合
    ② 範囲に「範囲の外でも読む」を足す ③ 台帳の名前の拡張子で有る種類を決める
    ④ 台帳に無い種類だけ、範囲の実ファイルを期限つきで歩いて確かめる（取り込みの後に置かれた資料を拾う）
    """
    if _toolset() in ("plain", mcp_personal.TOOLSET):
        return set()
    sp = _scope()
    if scope_sel.is_none(sp):
        return set()
    world = _world()
    try:
        names = store.list_document_names(world)
        if not scope_sel.is_all(sp):
            sp = path_rules.rules_for(world).extend_scope(scope_sel.normalize(sp))
            names = [n for n in names if scope.in_scope(n, sp)]
    except Exception:
        return set()
    present = _reader_extensions(names)
    missing = {exts: tools for exts, tools in _KIND_TOOLS.items() if present.isdisjoint(exts)}
    if not missing:
        return set()
    walked = _walked_extensions(world, sp)
    if walked is None:
        return set()
    return {t for exts, tools in missing.items() if walked.isdisjoint(exts) for t in tools}


_READER_EXTENSIONS = frozenset(ext for group in _KIND_TOOLS for ext in group)


def _reader_extensions(names) -> set[str]:
    """道具の選択だけに使う拡張子を集める。"""
    found = set()
    for name in names:
        _, dot, suffix = str(name).rpartition(".")
        ext = dot + suffix.lower()
        if ext in _READER_EXTENSIONS:
            found.add(ext)
            if found == _READER_EXTENSIONS:
                break
    return found


def _walked_extensions(world: str, sp) -> set[str] | None:
    """範囲内の実ファイルを文脈ごとに一度だけ確認し、走査不完全なら None。"""
    k = scope_sel.key(sp)
    key = ("reader_kinds", world, k if isinstance(k, str) else tuple(k))
    walks = _ctx().after_ingest_walks
    if key not in walks:
        skipped: dict = {}
        try:
            rels = documents.scope_rel_set(world, sp, deadline=time.monotonic() + _KIND_WALK_SECONDS,
                                           skipped=skipped)
            walks[key] = None if documents.walk_incomplete(skipped) else _reader_extensions(rels)
        except Exception:
            walks[key] = None
    return walks[key]


def _tool_defs_raw(with_es: bool | None = None) -> list:
    if _toolset() in ("plain", mcp_personal.TOOLSET):
        defs = mcp_personal.tool_defs(_toolset())
        if _layer() in (None, "both") and _toolset() == "plain":
            defs.append({"name": "graph_neighbors", "description": agentic_search._DESC_GRAPH_PLAIN,
                        "inputSchema": agentic_search._PARAMS_GRAPH_PLAIN})
        if not _ask_disabled():
            defs.append({"name": "ask_user", "description": agentic_search._DESC_ASK,
                        "inputSchema": agentic_search._PARAMS_ASK})
        return defs
    defs = [
        {"name": "list_docs", "description": agentic_search._DESC_LIST_DOCS,
         "inputSchema": agentic_search._PARAMS_LIST_DOCS},
        # 台帳ベースの土台系ツール（ES/graph の可用性に依存しない）。常に公開する。
        {"name": "folder_tree", "description": agentic_search._DESC_FOLDER_TREE, "inputSchema": agentic_search._PARAMS_FOLDER_TREE},
        {"name": "name_lookup", "description": agentic_search._DESC_NAME_LOOKUP, "inputSchema": agentic_search._PARAMS_NAME_LOOKUP},
        {"name": "ripgrep_search", "description": agentic_search._DESC_SEARCH,
         "inputSchema": agentic_search._PARAMS_SEARCH},
        {"name": "glob_search", "description": agentic_search._DESC_GLOB,
         "inputSchema": agentic_search._PARAMS_GLOB},
        {"name": "doc_outline", "description": agentic_search._DESC_OUTLINE,
         "inputSchema": agentic_search._PARAMS_OUTLINE},
        {"name": "read_doc", "description": agentic_search._DESC_READ_DOC,
         "inputSchema": agentic_search._PARAMS_READ_DOC},
        {"name": "read_around", "description": agentic_search._DESC_READ,
         "inputSchema": agentic_search._PARAMS_READ},
        # ES/graph の可用性に依存しない土台系ツール。常に公開する。
        {"name": "compare_documents", "description": agentic_search._DESC_COMPARE,
         "inputSchema": agentic_search._PARAMS_COMPARE},
        # `file_head`（テキスト・コード）は層に関係なく常に公開する。Office/PDF の 5 本（下）は探す対象がソースに限定されている間は外す（`run_tool` の拒否と多層防御）。
        {"name": "file_head", "description": agentic_search._DESC_FILE_HEAD,
         "inputSchema": agentic_search._PARAMS_FILE_HEAD},
    ]
    if _layer() != "code":
        defs.append({"name": "xlsx_sheets", "description": agentic_search._DESC_XLSX_SHEETS,
                     "inputSchema": agentic_search._PARAMS_XLSX_SHEETS})
        defs.append({"name": "xlsx_range", "description": agentic_search._DESC_XLSX_RANGE,
                     "inputSchema": agentic_search._PARAMS_XLSX_RANGE})
        defs.append({"name": "docx_paragraphs", "description": agentic_search._DESC_DOCX_PARAGRAPHS,
                     "inputSchema": agentic_search._PARAMS_DOCX_PARAGRAPHS})
        defs.append({"name": "pptx_slides", "description": agentic_search._DESC_PPTX_SLIDES,
                     "inputSchema": agentic_search._PARAMS_PPTX_SLIDES})
        defs.append({"name": "pdf_pages", "description": image_input.pdf_pages_description(agentic_search._DESC_PDF_PAGES),
                     "inputSchema": agentic_search._PARAMS_PDF_PAGES})
        defs.append({"name": "pdf_bookmarks", "description": agentic_search._DESC_PDF_BOOKMARKS,
                     "inputSchema": agentic_search._PARAMS_PDF_BOOKMARKS})
        defs += image_input.pdf_page_image_defs([
            {"name": "pdf_thumbnails", "description": agentic_search._DESC_PDF_THUMBNAILS, "inputSchema": agentic_search._PARAMS_PDF_THUMBNAILS},
            {"name": "pdf_page_image", "description": agentic_search._DESC_PDF_PAGE_IMAGE, "inputSchema": agentic_search._PARAMS_PDF_PAGE_IMAGE}])
        # 画像を読めない構成でも出す（OCR の入切でも一覧を変えない＝切なら呼ばれたときに ocr_off を返す）
        defs.append({"name": "pdf_page_ocr", "description": agentic_search._DESC_PDF_PAGE_OCR,
                     "inputSchema": agentic_search._PARAMS_PDF_PAGE_OCR})
    if _layer() in (None, "both"):
        defs.append({"name": "graph_neighbors", "description": agentic_search._DESC_GRAPH,
                     "inputSchema": agentic_search._PARAMS_GRAPH})
    if _layer() != "docs":
        # 影響の調査（起点の候補 → 識別子から構造の辺だけを逆向きにたどる）。言及の辺を使わないので、ソース限定の層でも出す（資料のみの層では外す）。
        defs.append({"name": "graph_resolve", "description": agentic_search._DESC_GRAPH_RESOLVE,
                     "inputSchema": agentic_search._PARAMS_GRAPH_RESOLVE})
        defs.append({"name": "graph_impact", "description": agentic_search._DESC_GRAPH_IMPACT,
                     "inputSchema": agentic_search._PARAMS_GRAPH_IMPACT})
    if not _ask_disabled():
        # ask_user を Codex にも公開する（description・schema は agentic と共通）。
        defs.append({"name": "ask_user", "description": agentic_search._DESC_ASK,
                     "inputSchema": agentic_search._PARAMS_ASK})
    if _layer() != "code" and (es_base.available() if with_es is None else with_es):   # `with_es` は ES への到達を確かめずに定義を見たいとき（引数の検査）に渡す
        # ripgrep_search の直後に挿む。名前で位置を探す（index 決め打ちにしない）。
        _idx = next(i for i, d in enumerate(defs) if d["name"] == "ripgrep_search") + 1
        defs.insert(_idx, {"name": "es_search", "description": agentic_search._DESC_ES,
                           "inputSchema": agentic_search._PARAMS_ES_SEARCH})
    defs += mcp_personal.tool_defs(_toolset())  # 個人ファイルを使うターンだけ
    return defs


def _world() -> str:
    return _ctx().world


def _scope():
    return _ctx().scope


def _layer():
    """探す対象（層フィルタ）。未設定は `None`（`agentic_search.run_tool` が both 扱い）。"""
    return _ctx().layer


def _ask_disabled() -> bool:
    """確認ID 付き再送の実行ではラッパーが ask_user を無視するため、サーバ側でも隠す。"""
    return _ctx().ask_disabled


def _fact(key: str, value) -> None:
    """今の呼び出しの事実（呼び出しの記録の行の `facts`）に 1 つ足す。質問（`ask`）と障害（`fault`）は最初の 1 つ、それ以外は並べる。
    資料本文・回答本文は入れない。
    """
    facts = _ctx().call_facts
    if key in ("ask", "fault"):
        facts.setdefault(key, value)
    else:
        facts.setdefault(key, []).append(value)


# 道具の障害を親が観測するための閉じたコード。呼び出しの記録の事実（`tool_call_log.call_facts`）で渡す。本文・資料名は書かない。
_FAULT_CODES = frozenset({
    agentic_search.GRAPH_REINGEST_ERROR_CODE, "graph_unavailable",
    "es_unavailable", "es_query_failed", "es_query_rejected", "read_io_failed"})


def _fact_fault(result) -> None:
    """ツール結果が既知の障害コードを持つときだけ、事実の `fault` に入れる。
    コードは `error`（`isError`）・`error_code`（内部で障害を捕捉）・`degrade_reason`（`es_search` の縮退）のいずれかで、閉集合に含まれる値のときだけ（自由文は入れない）。
    """
    if not isinstance(result, dict):
        return
    for key in ("error", "error_code", "degrade_reason"):
        code = result.get(key)
        if isinstance(code, str) and code in _FAULT_CODES:
            _fact("fault", code)
            return


def _coverage_detail(name: str, args) -> dict:
    """呼出しの内容（検索語 `query`・資料 `doc`・読んだ範囲 `range`）を引数から写す。本文は含めない（文字列の引数だけ）。"""
    if not isinstance(args, dict):
        return {}

    def _s(key):
        v = args.get(key)
        return v.strip() if isinstance(v, str) and v.strip() else None

    def _n(key):
        v = args.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    detail: dict = {}
    if name in ("ripgrep_search", "es_search"):
        detail["query"] = _s("query")
    elif name == "graph_neighbors":
        detail["query"] = _s("name")
    elif name == "graph_resolve":
        detail["query"] = _s("name") or _s("path")
    elif name == "graph_impact":
        detail["query"] = _s("canonical_id")
    elif name == "glob_search":
        detail["query"] = _s("pattern")
    elif name in ("list_docs", "folder_tree", "name_lookup"):
        detail["query"] = _s("name_pattern") or _s("path_prefix") or _s("name")
    elif name == "compare_documents":
        pair = [x for x in (_s("left_doc_id") or _s("source_doc_id") or _s("path"), _s("right_doc_id")) if x]
        detail["doc"] = " ⇔ ".join(pair) if pair else None
    elif name in READ_DOC_TOOLS or name in LISTED_DOC_TOOLS:
        detail["doc"] = _s("doc_id")
        if name == "read_doc":
            detail["range"] = f"{_n('start_line') or 1} 行目" + (f"の {_n('start_char')} 文字目" if _n("start_char") else "") + "から"
        elif name == "read_around":
            line, window = _n("line"), _n("window")
            if line is not None:
                detail["range"] = f"{line} 行目の前後" + (f" {window} 行" if window is not None else "")
        elif name == "xlsx_range":
            detail["range"] = "!".join(x for x in (_s("sheet"), _s("range")) if x) or None
        elif name == "docx_paragraphs":
            start, count = _n("start"), _n("count")
            detail["range"] = f"段落 {start or 0} 番から" + (f" {count} 件" if count is not None else "")
        elif name == "pptx_slides":
            detail["range"] = f"スライド {_s('pages') or '1-10'}"
        elif name == "pdf_pages":
            detail["range"] = f"ページ {_s('pages') or '1-5'}"
        elif name == "pdf_page_image":
            detail["range"] = f"ページ {_n('page') or '?'} の画像"
        elif name == "pdf_page_ocr":
            detail["range"] = f"ページ {_n('page') or '?'} の OCR"
        elif name == "pdf_bookmarks":
            detail["range"] = "しおり"
        elif name == "pdf_thumbnails":
            detail["range"] = f"ページ {_s('pages') or '先頭から'} の縮小一覧"
        elif name == "file_head":
            mb = _n("max_bytes")
            detail["range"] = f"先頭 {mb if mb is not None else 65536} バイト"
    # 検索語・グラフの名前は、個人ファイルを使ったターン（`SHERPA_MCP_COVERAGE_NO_QUERY`）では記録しない。
    if _ctx().coverage_no_query:
        detail.pop("query", None)
    return {k: v for k, v in detail.items() if v}


# `list_docs`/`folder_tree`（一覧のみ）と `ask_user`（制御系）はバイト予算の対象外。
# ページの画像・縮小一覧は本文を持たず、長さの決まっていない欄は `mcp_view_record` が切るので対象外（区切りの知らせの付いた結果を切り詰めに置き換えない）。
_BUDGET_EXEMPT_TOOLS = frozenset({"list_docs", "folder_tree", "pdf_page_image", "pdf_thumbnails"})


def _ok(rid, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _err(rid, code: int, msg: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}


def _tool_deadline_sec() -> float:
    """`SHERPA_MCP_TOOL_DEADLINE_SEC`（秒）。未設定・不正値・0 以下は既定、上限は `_TOOL_DEADLINE_MAX_SEC`。"""
    raw = _ctx().get("SHERPA_MCP_TOOL_DEADLINE_SEC").strip()
    try:
        v = float(raw) if raw else _TOOL_DEADLINE_DEFAULT_SEC
    except ValueError:
        return _TOOL_DEADLINE_DEFAULT_SEC
    if not (v > 0) or v == float("inf"):
        return _TOOL_DEADLINE_DEFAULT_SEC
    return min(v, _TOOL_DEADLINE_MAX_SEC)


def _fact_reads(name: str, args: dict, result) -> None:
    """成功した読取の呼び出しで読んだ資料を事実に入れる（本文は入れない）。"""
    if name in READ_DOC_TOOLS:
        d = args.get("doc_id")
        if isinstance(d, str) and d:
            _fact("read", d)
    elif name in LISTED_DOC_TOOLS:
        d = args.get("doc_id")
        if isinstance(d, str) and d:
            _fact("listed", d)
    elif name == "compare_documents" and isinstance(result, dict) and result.get("status") == "comparable":
        for d in compare_read_doc_ids(args, result):
            _fact("read", d)


def compare_read_doc_ids(args: dict, result: dict) -> list:
    """比べられた `compare_documents` が読んだ資料（引数で名指しした doc_id と、結果の比べた 2 つの doc_id）。"""
    out = [args.get(k) for k in COMPARE_DOC_ID_ARGS]
    cond = result.get("compare_conditions") if isinstance(result, dict) else None
    if isinstance(cond, dict):
        out += [(cond.get(side) or {}).get("doc_id") for side in ("left", "right") if isinstance(cond.get(side), dict)]
    return list(dict.fromkeys(d for d in out if isinstance(d, str) and d))


def _fact_got(name: str, result) -> None:
    """Codex へ返す最終の結果から、道具ごとの表（`retrieval_ledger.RULES`・`LISTING_RULES`）に従って、中身が届いた資料と位置を事実 `got`・
    最終の結果に名前が載った資料を事実 `found` に入れる（本文は入れない）。上限で省いた件数は `got_omitted`・`found_omitted`。"""
    for key, table, make in (("got", retrieval_ledger.RULES,
                              lambda: retrieval_ledger.got_facts(name, result, origin=kb_doc_paths._ocr_origin)),
                             ("found", retrieval_ledger.LISTING_RULES, lambda: retrieval_ledger.found_facts(name, result))):
        if name not in table:
            continue
        items, omitted = make()
        for item in items:
            _fact(key, item)
        if omitted:
            _ctx().call_facts[f"{key}_omitted"] = omitted


def _refused(name) -> bool:
    """今の道具の形（plain・個人ファイルだけ）では出していない道具か。"""
    if (name == "es_search" and _layer() == "code") or (name == "name_lookup" and _layer() == "docs"):
        return True
    return (_toolset() == "plain" and name not in _PLAIN_TOOLSET) or mcp_personal.refused(name, _toolset())


def _run_tool_kwargs(name: str, args) -> dict:
    """`run_tool` に渡す、文脈で決まる引数（調べる深さ連動の hits/window・バイト予算（続きの呼び出しの分を引いた値）・層・個人ファイルの文脈）。"""
    return {"layer": _layer(), "max_hits": _env_int_override("SHERPA_MCP_TOOL_MAX_HITS"),
            "window_cap": _env_int_override("SHERPA_MCP_TOOL_WINDOW_CAP"),
            "tool_result_max_bytes": result_budget(name, args), "graph_only": _toolset() == "plain",
            "partial_on_deadline": True, "personal_ctx": mcp_personal.context(name, _toolset())}


def _research_deadline_passed() -> bool:
    """鍵の文脈の調べる時間の期限を過ぎたか。"""
    return research_deadline.passed(research_deadline.parse(_ctx().get(research_deadline.ENV)))


def run_tool_ahead(params: dict, deadline: float, should_stop) -> tuple | None:
    """窓口が、文脈の錠の外で先に道具の本体だけを動かす（待つだけの道具用）。出していない道具なら動かさず None。
    戻り値を `ctx.run_tool_hook` で返すと、`handle` は記録・切り詰めまでを今までどおりに通す。"""
    name = params.get("name")
    if _refused(name) or name == "ask_user" or _unknown_arguments(name, params.get("arguments")):
        return None
    if _research_deadline_passed():  # 期限の後は先に動かさない（`handle` が書く段の文で断る）
        return None
    return tool_dispatch.run_tool(name, params.get("arguments") or {}, _world(), _scope(), deadline=deadline,
                                  should_stop=should_stop, **_run_tool_kwargs(name, params.get("arguments") or {}))


def _schema_props(name) -> set | None:
    """道具の型の引数名の集合。今の道具の形で出していない道具は None。"""
    if _refused(name):
        return None
    schema = next((d.get("inputSchema") or {} for d in _tool_defs_raw(with_es=True) if d["name"] == name), None)
    return None if schema is None else set(schema.get("properties", {}))


def _unknown_arguments(name, args) -> list:
    """道具の定義（inputSchema）に無い引数名。黙って無視すると、効いていない絞り込みを効いたものと思わせるため断る。"""
    if not isinstance(args, dict):
        return []
    schema = next((d.get("inputSchema") or {} for d in _tool_defs_raw(with_es=True) if d["name"] == name), None)
    return [] if schema is None else agentic_search.unknown_args(args, schema)


def _handle_tool_call(rid, params: dict) -> dict:
    """`tools/call` 1 件を処理して応答を返す（ask_user・通常の道具）。"""
    name = params.get("name")
    args = params.get("arguments") or {}
    if _refused(name):
        # plain は graph_neighbors・ask_user だけ。個人ファイルの道具は個人ファイルを使うターンだけ。個人ファイルだけの形は個人ファイルの道具・ask_user だけ。出していない道具は存在しない道具と同じエラーで拒む（fail-closed）。
        err_body = {"error": f"unknown tool: {name}"}
        return _ok(rid, {"content": [{"type": "text", "text": json.dumps(err_body, ensure_ascii=False)}],
                         "isError": True})
    if name != "ask_user" and _research_deadline_passed():
        # 調べる時間の期限の後は Sherpa の道具を動かさず、書く段の文を返す（同じ鍵の子にも効く）。
        _fact("limits", research_deadline.REFUSED_CODE)
        return _ok(rid, {"content": [{"type": "text", "text": json.dumps(research_deadline.refusal_body(), ensure_ascii=False)}],
                         "isError": True})
    unknown = _unknown_arguments(name, args)
    if unknown:
        err_body = {"error": "unknown_argument", "arguments": unknown,
                    "message": "この道具が受け付けない引数です。道具の定義にある引数だけを渡してください"}
        return _ok(rid, {"content": [{"type": "text", "text": json.dumps(err_body, ensure_ascii=False)}],
                         "isError": True})
    if name == "ask_user":
        # ask_user は質問であって検索ツールではない。質問カードの表示はラッパー（`agents._run_authoring`）が行い、ここは「届いた・追加調査せず要約して終了せよ」を返すだけ（2 回目以降は別文言で調査続行を促す）。
        # 確認ID 付き再送では初回でも `_ASK_RESULT_AGAIN` を返す（質問カードを出さないまま調査を打ち切らせない）。
        if _ask_disabled():
            return _ok(rid, {"content": [{"type": "text", "text": _ASK_RESULT_AGAIN}], "isError": False})
        _ctx().ask_state["count"] += 1
        if _ctx().ask_state["count"] == 1:
            text = _ASK_RESULT_FIRST
            # 初回の質問は常に事実へも入れる（親は `codex_question is None` のときだけ事実の分を使う）。
            _q = agentic_search._question_from_args(args)
            if isinstance(_q, dict):
                _fact("ask", _q)
        else:
            text = _ASK_RESULT_AGAIN
        return _ok(rid, {"content": [{"type": "text", "text": text}], "isError": False})
    deadline = time.monotonic() + _tool_deadline_sec() - _ctx().queue_wait_sec
    try:
        # 調べる深さ連動込みの実効 hits/window（`SHERPA_MCP_TOOL_MAX_HITS`/`_WINDOW_CAP`）とバイト予算を `run_tool()` の内部クリップにも渡す。env 未設定/不正値は `None`＝`run_tool()` の既定。後段の `_clip_tool_result` は最終形を保証する多層防御。
        result, _docs, _cites, _cards = (_ctx().run_tool_hook or tool_dispatch.run_tool)(
            name, args, _world(), _scope(), deadline=deadline, **_run_tool_kwargs(name, args))
    except (grep_tool.GrepDeadlineExceeded, scope_infer.ScopeWalkDeadlineExceeded):
        # 期限を超えた道具は JSON-RPC のエラーにせず通常の道具の失敗として返し、サーバーは次の行へ進む。
        err_body = {"error": "tool_deadline_exceeded", "notice": kb_tools_base.DEADLINE_STOPPED_NOTICE}
        _fact("limits", "search_truncated")
        return _ok(rid, {"content": [{"type": "text", "text": json.dumps(err_body, ensure_ascii=False)}],
                         "isError": True})
    except GraphSchemaEraError as e:
        # `graph_neighbors` が検知した旧世代グラフは、JSON-RPC のプロトコルエラーにせず通常のツール結果（`isError` あり・`content[].text` に機械可読コード）で返す。`providers/codex/mcp.py::_graph_schema_era_from_item` が `GraphSchemaEraError` を再構成する。
        err_body = {"error": agentic_search.GRAPH_REINGEST_ERROR_CODE,
                    "world": e.world, "stored_era": e.stored_era}
        _fact_fault(err_body)  # 子が受け取った障害も親が観測できるようにする
        return _ok(rid, {"content": [{"type": "text", "text": json.dumps(err_body, ensure_ascii=False)}],
                         "isError": True})
    is_error = bool(isinstance(result, dict) and result.get("error"))
    _fact_fault(result)
    # `run_tool()` 自身が内部で行った打ち切りを事実へ記録する（API 経路の `agentic_search._SEARCH_TRUNCATED_TOOLS`/`_BYTE_CLIP_TOOLS` と同じ判定キー・語彙）。`_tool_result_clipped_recorded` は 1 回の呼び出しで `tool_result_clipped` を二重に書かないためのフラグ。
    _tool_result_clipped_recorded = False
    if isinstance(result, dict):
        if name in agentic_search._SEARCH_TRUNCATED_TOOLS and (result.get("truncated") or result.get("candidates_truncated")):
            _fact("limits", "search_truncated")
        if name in agentic_search._BYTE_CLIP_TOOLS and (result.get("text_truncated") or result.get("byte_clipped")):
            _fact("limits", "tool_result_clipped")
            _tool_result_clipped_recorded = True
    if not is_error:
        _fact_reads(name, args, result)
    result = mcp_view_record.annotate(_ctx().view_record, name, result, _ctx().int_override(mcp_view_record.SECTION_PAGES_ENV))
    if name not in _BUDGET_EXEMPT_TOOLS:
        result, _clipped = _clip_tool_result(result, name=name, args=args, max_bytes=result_budget(name, args))
        _ctx().outer_clipped = bool(_clipped)
        if _clipped and not _tool_result_clipped_recorded:
            _fact("limits", "tool_result_clipped")
        # `_clip_tool_result` が結果を `{"error": ...}` へ置き換えることがあるため、クリップ後に error 形へ変わった分もここで拾い直す。
        is_error = is_error or bool(isinstance(result, dict) and result.get("error"))
    # MCP 標準＝content[].text。Codex が読む本文は run_tool の結果（外へ出る最後の網として、管理者の除外の資料を落とす・個人ファイルの道具にはかけない）。
    if name not in mcp_personal.TOOL_NAMES:
        result = path_rules.recount_returned_docs(path_rules.filter_output(result, _world()))
        if not is_error:
            _fact_got(name, result)
    result = attach_continuation(name, args, result, _tool_budget_bytes(name), _schema_props, tool_names.mcp_prefixed())
    text = json.dumps(result, ensure_ascii=False)
    return _ok(rid, {"content": [{"type": "text", "text": text}], "isError": is_error})


def _fit_response(params: dict, resp):
    """道具の応答を外へ出す前の最後の大きさの確かめ（成功・誤り・拒否・混雑のどれも、ここを必ず通る）。
    道具の予算を超える本文は構造を保って縮める（`mcp_result_clip.fit_final`）。縮めたら外側の切り詰めの印と事実を残す。
    守ること: 個々の分岐で縮めない（出口はここ 1 か所）。"""
    name = params.get("name") if isinstance(params.get("name"), str) else ""
    try:
        text = resp["result"]["content"][0]["text"]
        body = json.loads(text)
    except (KeyError, IndexError, TypeError, ValueError):
        return resp
    fitted, clipped = fit_final(name, params.get("arguments") or {}, body)
    compact = (name in ("es_search", "graph_impact") and not resp["result"].get("isError")
               and isinstance(fitted, dict) and not fitted.get("error"))
    if not clipped and not compact:
        return resp
    if clipped:
        if not _ctx().outer_clipped and "tool_result_clipped" not in _ctx().call_facts.get("limits", []):
            _fact("limits", "tool_result_clipped")
        _ctx().outer_clipped = True
        for key in ("got", "found", "got_omitted", "found_omitted"):  # 届いた資料は縮めた後の結果から作り直す
            _ctx().call_facts.pop(key, None)
        if name not in mcp_personal.TOOL_NAMES and not (isinstance(fitted, dict) and fitted.get("error")):
            _fact_got(name, fitted)
    text = json.dumps(fitted, ensure_ascii=False, separators=(",", ":") if compact else None)
    result = dict(resp["result"], content=[{"type": "text", "text": text}])
    return {**resp, "result": result}


def _same_call_reply(params: dict, resp) -> dict | None:
    """同じ呼び出し、または同じ原本の同じ本文なら、短い返しの応答を返す。全文を返すときは None。"""
    name = params.get("name")
    args = params.get("arguments") or {}
    result_obj = resp.get("result") if isinstance(resp, dict) else None
    try:
        text = result_obj["content"][0]["text"]
    except (KeyError, IndexError, TypeError):
        return None
    key = tool_call_log.args_key(name, args) if isinstance(name, str) else None
    label = tool_names.tool_ref(name, tool_names.mcp_prefixed()) if isinstance(name, str) else ""
    short = mcp_same_call.check(_ctx().same_calls, name, args, key, text, bool(result_obj.get("isError")), label, ctx=_ctx())
    short_text = json.dumps(short, ensure_ascii=False) if short is not None else None
    budget = _tool_budget_bytes(name) if isinstance(name, str) else None
    if short_text is None or (budget and len(short_text.encode("utf-8")) > budget):
        return None   # 予算に収まらない短い返しは送らず、予算内に収めた元の応答を返す
    return _ok(resp.get("id"), {"content": [{"type": "text", "text": short_text}], "isError": False})


def _record_tool_call(rid, params: dict, run=None) -> dict:
    """道具の入口。呼び出しを処理し、終わったら 1 行を自分のプロセス専用のファイルへ追記する（書けなくても道具は失敗させない）。
    ① 開始時刻を取る ② 道具を処理する ③ 同じ呼び出しなら短い返しに差し替える ④ 結果（短くする前）・件数・資料と範囲・かかった時間・事実を 1 行にして書く。
    """
    ctx = _ctx()
    ts, t0 = ctx.call_started or (time.time(), time.monotonic())
    raised = None
    ctx.outer_clipped = False
    ctx.read_version = None
    ctx.call_facts = {}
    tool_dispatch.pop_hit_scores()
    tool_dispatch.pop_hit_ranks()
    try:
        resp = _fit_response(params, (run or _handle_tool_call)(rid, params))
    except Exception as exc:  # 例外の呼び出しも 1 行残してから、従来どおり serve に応答させる
        resp, raised = None, exc
    hit_scores = tool_dispatch.pop_hit_scores()
    hit_ranks = tool_dispatch.pop_hit_ranks()
    short = _same_call_reply(params, resp) if raised is None else None
    directory = ctx.call_log_dir
    if directory is None:
        if raised is not None:
            raise raised
        return short or resp
    try:
        name = params.get("name")
        args = params.get("arguments") or {}
        result_obj = resp.get("result") if isinstance(resp, dict) else None
        is_error = raised is not None or bool(isinstance(result_obj, dict) and result_obj.get("isError"))
        body = None
        try:
            text = result_obj["content"][0]["text"]
            body = json.loads(text) if isinstance(text, str) else None
        except (KeyError, IndexError, TypeError, ValueError):
            body = None
        if ctx.call_log_writer is None or str(ctx.call_log_writer.directory) != directory:
            ctx.call_log_writer = tool_call_log.CallLogWriter(directory, pid=ctx.log_id, turn=ctx.turn_id, flush_at_exit=ctx.log_id is None)
        detail = _coverage_detail(name, args) if isinstance(name, str) else {}
        seq = ctx.call_log_writer.next_seq()
        entry = {
            "v": tool_call_log.SCHEMA_VERSION,
            "turn": ctx.turn_id,
            "conv": ctx.conversation_id,
            "attempt": ctx.int_or_none("SHERPA_MCP_ATTEMPT_NO"),
            "proc": ctx.call_log_writer.pid,
            "seq": seq,
            "call_id": f"{ctx.call_log_writer.pid}:{seq}",
            "ts": ts,
            "tool": name if isinstance(name, str) else "",
            "ms": max(0, round((time.monotonic() - t0) * 1000)),
        }
        entry.update(tool_call_log.summarize_result(entry["tool"], args, body, is_error, detail,
                                                         scores=hit_scores, ranks=hit_ranks))
        if raised is not None:
            entry["error_kind"] = "tool_exception"
        entry.update(tool_call_log.call_marks(ctx.outer_clipped, raised))
        if short is not None:
            same = json.loads(short["result"]["content"][0]["text"]).get("same_as_call")
            if same is not None:
                entry["same_as_call"] = same
        args_key = tool_call_log.args_key(entry["tool"], args)
        if args_key is not None:
            entry["args_key"] = args_key
        arg_summary = {k: tool_call_log.clip(v) for k, v in detail.items() if k in ("query", "doc", "range")}
        if isinstance(args, dict):
            for key in ("depth", "limit", "offset"):
                v = args.get(key)
                if isinstance(v, int) and not isinstance(v, bool):
                    arg_summary[key] = v
        if arg_summary:
            entry["args"] = arg_summary
        if ctx.call_facts:
            entry["facts"] = ctx.call_facts
        if not ctx.call_log_writer.append(entry):
            ctx.warn_once("call_log_write_failed_once", "[sherpa-mcp] call log write failed")
        if name in tool_call_log.GRAPH_TOOLS:  # グラフの結果の行は影響一覧の素材として別ファイルへ（ログには出さない）
            view = tool_call_log.graph_view(name, body)
            if view is not None:
                ctx.call_log_writer.append_graph({k: entry[k] for k in ("v", "turn", "proc", "seq", "call_id", "ts", "tool", "attempt")}
                                              | view)
    except Exception as e:  # 記録の失敗で道具の応答を落とさない
        ctx.warn_once("call_log_write_failed_once", f"[sherpa-mcp] call log failed: {type(e).__name__}")
    if raised is not None:
        raise raised
    return short or resp


def handle(req: dict, ctx: mcp_context.McpContext | None = None) -> dict | None:
    """JSON-RPC 1 件を処理して応答 dict を返す。通知（id 無し）は None＝応答しない。`ctx` を渡すとその文脈で処理する（省略は既定の文脈）。"""
    if ctx is not None:
        with mcp_context.use(ctx):
            return handle(req)
    method = req.get("method")
    rid = req.get("id")
    is_notification = "id" not in req
    if method == "initialize":
        # protocolVersion はクライアント要求をそのまま返す（未指定なら既定）。
        pv = (req.get("params") or {}).get("protocolVersion") or PROTOCOL_VERSION
        return _ok(rid, {"protocolVersion": pv, "capabilities": {"tools": {}},
                         "serverInfo": SERVER_INFO})
    if method == "tools/list":
        return _ok(rid, {"tools": _tool_defs()})
    if method == "tools/call":
        return _record_tool_call(rid, req.get("params") or {})
    if is_notification:  # notifications/initialized 等は応答しない
        return None
    return _err(rid, -32601, f"method not found: {method}")


def serve(stdin=None, stdout=None) -> None:
    """stdin から改行区切り JSON-RPC を読み、stdout に応答を書く。文脈は起動時の環境変数から作った既定の文脈。
    調べ用の入口: 製品の経路からは使わない（調べの台本 `scripts/reports/slow_turn_report.py` だけが `python -m sherpa.mcp_server` で使う）。"""
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue  # 壊れた行は黙って捨てる（プロトコルを落とさない）
        try:
            resp = handle(req)
        except Exception as e:  # ツール例外でもサーバは落とさない（その応答だけ error）
            resp = _err(req.get("id"), -32603, f"{type(e).__name__}: {e}")
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    proxy_bypass.apply({})  # 設定 DB には繋がない（親が組んだ NO_PROXY を使う）
    with mcp_context.use(mcp_context.DEFAULT):
        serve()
