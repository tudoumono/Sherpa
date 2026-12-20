"""読み取りの道具の振り分け（`run_tool`）。"""
from __future__ import annotations

from .... import image_input, path_rules
from .... import scope as scope_mod
from .. import listing as listing_mod
from . import base, graph_run, hit_search, original, page_ocr, pdf_guides, text_read


def _fit_compare_diff(result: dict, tr_max_bytes: int) -> dict:
    """比較の結果の最終形の JSON が `tr_max_bytes` を超えるときだけ、収まる最大の長さまで `diff` を切る（`truncated`・`byte_clipped`）。"""
    diff_text = result.get("diff") or ""
    if not diff_text or base._result_byte_size(result) <= tr_max_bytes:
        return result

    def _build(n: int) -> dict:
        return {**result, "diff": base._clip_utf8_bytes(diff_text, n), "truncated": True, "byte_clipped": True}

    lo, hi = 0, min(len(diff_text.encode("utf-8")), tr_max_bytes)
    best = _build(0)
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = _build(mid)
        if base._result_byte_size(cand) <= tr_max_bytes:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _run_compare_documents(args: dict, world: str, sp, layer, deadline: float | None,
                           tr_max_bytes: int) -> tuple[dict, set, list, list]:
    """`compare_documents`（2 つの資料の比較）を実行し、`run_tool` と同じ 4 つ組を返す。"""
    docs: set = set()
    cites: list = []
    cards: list = []
    # 実装本体は独立モジュール（`compare_docs.py`）。ここでは範囲・deadline を渡して呼び、① 出典（docs）への反映、② 予算クリップだけを担う
    from .... import compare_docs
    result = compare_docs.compare(world, args, scope_paths=sp, deadline=deadline, layer=layer)
    status = result.get("status")
    if status == "comparable":
        cc = result.get("compare_conditions") or {}
        for side in ("left", "right"):
            doc_id = (cc.get(side) or {}).get("doc_id")
            if doc_id:
                docs.add(doc_id)
        result = _fit_compare_diff(result, tr_max_bytes)
    elif status == "unsupported":
        for key in ("left_doc_id", "right_doc_id"):
            doc_id = result.get(key)
            if doc_id:
                docs.add(doc_id)
    elif status == "needs_disambiguation":
        src = result.get("source_doc_id")
        if src:
            docs.add(src)
    return (result, docs, cites, cards)


@path_rules.filtered_tool
def run_tool(name: str, args: dict, world: str, scope_paths,
            deadline: float | None = None, layer=None,
            max_hits: int | None = None, window_cap: int | None = None,
            tool_result_max_bytes: int | None = None,
            graph_only: bool = False, partial_on_deadline: bool = False,
            should_stop=None) -> tuple[dict, set, list, list]:
    """ツールを実行し `(結果, 触れた doc_id 集合, 引用候補, 候補カード)` を返す。範囲外・未解決・秘匿は安全に error にする。tool result の本文は秘密を伏せて返す。
    引用候補＝`{doc_id, span, quote, ext}`（grep／ES ヒット由来）。候補カード＝`graph_neighbors` 由来の原因候補（troubleshoot の UI／エクスポート用）。
    - `layer`（省略可・`"docs"|"code"|"both"`・既定 both）: `scope_paths` と同じ会話ターン全体の硬いフィルタ。`ripgrep_search`／`glob_search`／`es_search`／`list_docs` の対象を絞り、`read_around`／`read_doc`／`doc_outline` は層外の doc_id を範囲外と同じく拒否する。`graph_neighbors` は層で結果を絞れない（言及エッジが木を跨ぐ）ため、層が限定されている間はツール自体を拒否する（層外の名前・経路が漏れる迂回路になるため）。
    - `max_hits`（省略可）: 調べる深さが計算した grep／ES のヒット上限の実効値（`grep_search` の `max_hits`／`es.search.search` の `k` へ渡す）。
    - `window_cap`（省略可）: `read_around` の読み取り窓の既定値と `max(200, READ_WINDOW)` クランプの `READ_WINDOW` 部分を置き換える（200 の下限は維持）。`read_doc` の 1 ページ幅にも `max(200, window_cap or READ_WINDOW)` を使う。read_doc は 1 行ずつバイト予算を累積し、超える直前の行で止めてそこを `end_line` にする（超過時は `text_truncated: true`）。`doc_outline` は見出し件数（`_OUTLINE_MAX_HEADINGS`）で打ち切り（`truncated`）、最終形の JSON が予算を超えれば見出しを末尾から落とす（`truncated`・`byte_clipped`）。読み込みが `_READ_AROUND_FILE_CAP_BYTES` に達したら `file_truncated: true` を返す。`ripgrep_search` も `_GREP_FILE_CAP_BYTES` で打ち切ったファイル由来のヒットに `hits[i].file_truncated: true` を付ける。
    - `ripgrep_search` のページング: `args["offset"]`（省略時 0・負値は 0）を `grep_tool.grep_search` へそのまま渡す（巻き戻さない）。1 ページのヒット数 `used_max_hits` は `max_hits` と `MAX_HITS_ABS_MAX - offset` の小さい方（`offset` はクランプせず、件数を縮める側で絶対上限を守る）。`offset >= MAX_HITS_ABS_MAX` なら検索せず空を返す。`next_offset` は `offset+used_max_hits < MAX_HITS_ABS_MAX` のときだけ付く。`es_search` は offset ページングを持たず、上限（断片の数）に当たると `truncated:true` と `fetched_chunks`（取得した断片の数）・`returned_docs`（返した資料の数）・`fetch_cap`（この呼び出しの `used_max_hits`）を返す。`max_hits` は調べる深さが決める内部の値で AI は渡せない。
    - ヒットの本文: 両ツールとも `hits[i].text` は `tool_result_max_bytes` を実際に返すヒット数で均等割りしたバイト数（下限 `_HIT_TEXT_MIN_BYTES`）に収め、`ripgrep_search` は見出し行＋一致行の前後を残して離れた箇所を省略の印（行の位置つき）でつなぎ（`grep_tool.clip_hit_text`）、`es_search` は検索語が本文にあれば一致した所の周辺（無ければ先頭から）を残し、切ったヒットに `text_truncated: true`（一致が見つかれば `match_line`＝read_doc の `start_line` に渡す行の目安。ハイライトの断片には付けない）を付ける（親返しの rag doc 群は別予算配分で、`_resolve_parent_return` が独自に付ける）。`view` を組んだ後に直列化後の実バイト数を測り、`tr_max_bytes` 超過なら per_hit を詰めて再構築する（最大 4 回）。それでも収まらなければ呼び出し元の外側クリップに委ねる。
    - `deadline`（省略可・`time.monotonic()` 系の絶対期限）: ツリー走査を伴うツール（`ripgrep_search`／`list_docs`／`glob_search`／`es_search`）へそのまま渡し、実行中の呼び出しを打ち切る。超過時は `grep_tool.GrepDeadlineExceeded`／`scope_infer.ScopeWalkDeadlineExceeded` を送出する（呼び出し元が 504 相当へ再分類する）。`graph_neighbors` の起点名の grep にも渡す。`graph_resolve`・`graph_impact` は入口で確かめ、Neo4j の 1 回の問い合わせの待ちを残りの時間までに縮める（過ぎたら同じ例外）。
    - `partial_on_deadline`（省略可・既定 False）: 真のとき、`ripgrep_search` と `graph_neighbors`（起点名の grep）は期限切れで例外にせず、期限までに見つけた分を `deadline_exceeded: true`・`truncated: true`・平文の `notice` つきで返す（MCP 経路）。偽なら期限切れは例外。
    - `tool_result_max_bytes`（省略可）: run 開始時に 1 回解決したツール結果 1 件あたりのバイト予算。本関数内のバイトクリップは全てこの実効値を使う。
    - `should_stop`（省略可）: `pdf_page_ocr` の待ちをやめるかを聞く関数（窓口が鍵を閉じたら真）。
    - `graph_only`（省略可）: 真のとき `graph_neighbors` は `lens_service.neighbor_cards_graph_only`（grep をせず、起点は名前の一致で直接引く）を使う（MCP が `SHERPA_MCP_TOOLSET=plain` のときだけ）。
    設計: docs/design/codex.md「MCP の道具」
    """
    if name in base._READ_DEADLINE_TOOLS:
        base._raise_if_past(deadline)
    sp = scope_mod.normalize_scope_paths(scope_paths)  # 全体は `scope.ALL`・空は未選択
    rules = path_rules.rules_for(world)  # 管理者の優先・除外。「範囲の外でも読む」は以降の全ツールの範囲に足し、足し込み済みの範囲にする（下の検索が足し直さない）
    sp = rules.fixed_scope(sp)
    args = args or {}
    docs: set = set()
    cites: list = []
    cards: list = []
    if scope_mod.is_none(sp):  # 未選択は共有資料の道具を一切動かさない（指定の漏れで全体を見ない）
        return ({"error": base.SCOPE_NOT_SELECTED_ERROR, "message": base.SCOPE_NOT_SELECTED_MESSAGE}, docs, cites, cards)
    # run 単位で snapshot 済みの値（無ければコード既定）
    tr_max_bytes = tool_result_max_bytes if tool_result_max_bytes is not None else base.TOOL_RESULT_MAX_BYTES
    if name in base._READ_DEADLINE_TOOLS and any(rules.excluded(v) for k, v in args.items() if isinstance(v, str) and (k == "doc_id" or name == "compare_documents")):
        return (path_rules.excluded_result(), docs, cites, cards)  # 管理者が検索から外している資料は、名前を挙げられても読まない（理由は伝える）
    if name in ("pdf_page_image", "pdf_thumbnails") and not image_input.mcp_image_input():
        return ({"error": "この構成では画像を読めません", "error_code": "image_input_disabled",
                 "next": image_input.pdf_page_image_next("")}, docs, cites, cards)
    if name == "glob_search":
        sp, prefix_error = base._narrow_scope_by_prefix(sp, args.get("path_prefix"))   # 絞り込みは利用者の範囲の内側だけ（広げない）
        if prefix_error:
            return ({"error": prefix_error}, docs, cites, cards)
    if name in ("list_docs", "name_lookup", "glob_search"):
        result, listed = listing_mod.list_tool(name, args, world, sp, layer, deadline, rules, tr_max_bytes)
        return (result, listed, cites, cards)
    if name == "folder_tree":
        # フォルダは文書ではない（`docs`＝doc_id 集合には何も足さない・出典／引用の対象外）
        from .... import folder_tree as folder_tree_mod
        result = folder_tree_mod.build(world, args, scope_paths=sp, deadline=deadline, layer=layer,
                                       tool_result_max_bytes=tr_max_bytes, rules=rules)
        return (result, docs, cites, cards)
    if name in ("ripgrep_search", "es_search"):
        return hit_search._run_search(name, args, world, sp, layer, deadline, max_hits, tr_max_bytes,
                                      partial_on_deadline)
    if name in ("graph_resolve", "graph_impact"):
        return graph_run._run_graph_query(name, args, world, sp, layer, tr_max_bytes, deadline)
    if name == "graph_neighbors":
        return graph_run._run_graph_neighbors(args, world, sp, layer, deadline, tr_max_bytes, graph_only,
                                              partial_on_deadline)
    if name == "read_around":
        return text_read._run_read_around(args, world, sp, layer, deadline, window_cap, tr_max_bytes)
    if name == "read_doc":
        return text_read._run_read_doc(args, world, sp, layer, deadline, window_cap, tr_max_bytes)
    if name == "doc_outline":
        return text_read._run_doc_outline(args, world, sp, layer, deadline, tr_max_bytes)
    if name == "compare_documents":
        return _run_compare_documents(args, world, sp, layer, deadline, tr_max_bytes)
    if name in ("xlsx_sheets", "xlsx_range", "docx_paragraphs", "pptx_slides", "pdf_pages", "pdf_page_image"):
        return original._run_original_reader(name, args, world, sp, layer, deadline, tr_max_bytes)
    if name == "file_head":
        return original._run_file_head(args, world, sp, layer, tr_max_bytes, deadline=deadline)
    if name == "pdf_page_ocr":
        return page_ocr.run_page_ocr(args, world, sp, layer, deadline, tr_max_bytes, should_stop)
    if name == "pdf_bookmarks":
        return pdf_guides.run_pdf_bookmarks(args, world, sp, layer, deadline, tr_max_bytes)
    if name == "pdf_thumbnails":
        return pdf_guides.run_pdf_thumbnails(args, world, sp, layer, deadline=deadline)
    return ({"error": f"unknown tool: {name}"}, docs, cites, cards)
