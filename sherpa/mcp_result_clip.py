"""道具のサーバーの結果を、1 件あたりのバイト予算に収める（予算の解決と、結果の形ごとの切り詰め）。
設計: docs/design/codex.md「MCP の道具」
"""
from __future__ import annotations

import json
import re

from . import agentic_search, graph_coverage, graph_tools
from .parts.read import listing
from .mcp_context import current as _ctx


# ツール結果 1 件あたりのバイト予算・調べる深さ連動の実効上限。
# API 経路と同じ実効値解決（バイト予算＝`effective_tool_result_max_bytes`・grep ヒット上限/読み取り窓＝`depth_profile.scaled_ratio`＋`effective_base`）を使う。
# 1 run 全体の累計バイト予算・呼び出し回数の上限は Codex 経路では持たない（到達後に本文系ツールが永続的に拒否されるため）。1 件あたりの上限は CLI の remote compact 失敗（`_CONTEXT_WINDOW_EXCEEDED_CODE`）対策として残す。


def _env_int_override(var_name: str) -> int | None:
    """`SHERPA_MCP_TOOL_BUDGET_BYTES`/`_MAX_HITS`/`_WINDOW_CAP`（親が深さ連動込みで解決した実効値）。未設定/不正値（0 以下・数値でない）は None＝モジュール既定へ戻る。"""
    return _ctx().int_override(var_name)


# 原本読取ツール 7 本（`read_doc`／`read_around` を含む）。応答 1 件を Codex CLI が中央を落とす上限（約 40,000 バイト）より小さくするため、`SHERPA_MCP_READER_BUDGET_BYTES` があれば他のツールより小さい予算を使う。
_READER_BUDGET_TOOLS = frozenset({"xlsx_sheets", "xlsx_range", "docx_paragraphs", "pptx_slides", "pdf_pages", "read_doc", "read_around",
                                  "personal_read", "pdf_page_ocr", "pdf_bookmarks"})
# 検索ツール 4 本（`folder_tree`・`graph_neighbors` を含む）。同じく CLI が中央を落とさない大きさにするため、`SHERPA_MCP_SEARCH_BUDGET_BYTES` があれば他のツールより小さい予算を使う。
_SEARCH_BUDGET_TOOLS = frozenset({"ripgrep_search", "es_search", "folder_tree", "graph_neighbors", "personal_search"})


def _tool_budget_bytes(name: str) -> int | None:
    """`run_tool` へ渡す 1 件あたりのバイト予算。原本読取ツールは `SHERPA_MCP_READER_BUDGET_BYTES`、検索ツールは `SHERPA_MCP_SEARCH_BUDGET_BYTES` との小さい方（未設定なら全ツール共通の予算）。"""
    base = _env_int_override("SHERPA_MCP_TOOL_BUDGET_BYTES")
    cap_var = ("SHERPA_MCP_READER_BUDGET_BYTES" if name in _READER_BUDGET_TOOLS
               else "SHERPA_MCP_SEARCH_BUDGET_BYTES" if name in _SEARCH_BUDGET_TOOLS else None)
    if cap_var:
        cap = _env_int_override(cap_var)
        if cap:
            return min(base, cap) if base else cap
    return base


def _json_bytes(obj) -> int:
    """`handle()` の最終再シリアライズと同じ関数・同じ引数（`ensure_ascii=False`）で実バイト数を測る（`content[].text` の最終出力の保証になる）。"""
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _offset_arg(args: dict | None) -> int:
    """呼び出し引数の `offset` を int 化する。省略/不正値（負・数値でない）は 0。"""
    if not isinstance(args, dict):
        return 0
    try:
        v = int(args.get("offset") or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, v)


_PARTIAL_HIT_NOTE_WITH_OFFSET_TMPL = "先頭ヒットが長すぎるため本文を途中まで。次は offset={next_offset} から"
_PARTIAL_HIT_NOTE_NO_OFFSET = ("先頭ヒットが長すぎるため本文を途中まで"
                               "（続きは取れないため範囲を絞るか別の語で探してください）")
_TOOL_RESULT_BUDGET_TOO_SMALL_HINT = "1件も返せません。範囲を絞るか、1件あたりの上限を上げてください"


def _is_ocr_hit(h) -> bool:
    return isinstance(h, dict) and h.get("source") == "ocr"


def _partial_first_hit(base: dict, hits: list, max_bytes: int, *, offset: int, allow_next_offset: bool, n_body: int):
    """先頭ヒット 1 件すら丸ごとは残せないときの最終手段。先頭ヒットの `text` だけを UTF-8 バイト単位で縮め、位置情報（`text` 以外の全キー）付きの 1 件を残す。
    続きの位置は先頭が本文の当たりのときだけ `offset+1`（OCR の当たりは続きの offset では取れない）。削った OCR の当たりの数は `ocr_hits_clipped`。
    位置情報だけでも収まらなければ `tool_result_budget_too_small` の誤りを返す。"""
    first = hits[0]
    has_text_field = isinstance(first, dict) and isinstance(first.get("text"), str)
    body = first["text"] if has_text_field else (first if isinstance(first, str) else "")
    body_bytes = body.encode("utf-8")
    continues = allow_next_offset and not _is_ocr_hit(first)
    ocr_cut = len(hits) - n_body - (1 if _is_ocr_hit(first) else 0)

    def _build(byte_len: int) -> dict:
        r = dict(base)
        if has_text_field:
            item = dict(first)
            item["text"] = agentic_search._clip_utf8_bytes(body, byte_len)
        elif isinstance(first, str):
            item = agentic_search._clip_utf8_bytes(body, byte_len)
        else:
            item = first  # 文字列でも text 付き dict でもない＝縮められる本文が無い
        r["hits"] = [item]
        r["truncated"] = True
        r["partial_hit"] = True
        if ocr_cut:
            r["ocr_hits_clipped"] = ocr_cut
        if continues:
            r["next_offset"] = offset + 1
            r["note"] = _PARTIAL_HIT_NOTE_WITH_OFFSET_TMPL.format(next_offset=offset + 1)
        else:
            r.pop("next_offset", None)
            r["note"] = _PARTIAL_HIT_NOTE_NO_OFFSET
        return r

    lo, hi, best = 0, len(body_bytes), -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if _json_bytes(_build(mid)) <= max_bytes:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return _build(best) if best >= 0 else _budget_too_small(offset)


def _budget_too_small(offset: int) -> dict:
    return {"error": "tool_result_budget_too_small", "hint": _TOOL_RESULT_BUDGET_TOO_SMALL_HINT, "offset": offset}


def _clip_hits_field(result: dict, max_bytes: int, *, offset: int, allow_next_offset: bool):
    """`hits` を持つ結果（`ripgrep_search`/`es_search`）を `max_bytes` に収める。`truncated=true` は常に付ける。`hits` が無ければ None。
    削る順（ここ 1 か所で決める）: ① 打ち切りで探せていない文書 `truncated_docs` を末尾から（総件数 `truncated_docs_total` は残す）
    ② ヒットを末尾から（本文と OCR の当たりを分けて数え、削った OCR の当たりは `ocr_hits_clipped`・続きの `next_offset` は本文の当たりの数だけで作る。
    `next_offset` は `allow_next_offset`（ripgrep_search）のときだけ） ③ 先頭のヒットの本文を途中まで（`_partial_first_hit`）。
    守ること: JSON の断片にしない（どこまで削っても収まらなければ構造のままの誤り）。"""
    hits = result.get("hits")
    if not isinstance(hits, list):
        return None
    n = len(hits)
    # OCR の当たりは本文の当たりの後ろに並び、最初のページにだけある（offset は本文の当たりだけを数える）
    n_body = sum(1 for h in hits if not _is_ocr_hit(h))
    docs = result.get("truncated_docs") if isinstance(result.get("truncated_docs"), list) else []
    docs_total = result.get("truncated_docs_total") or len(docs)

    def _build(n_docs: int, k: int) -> dict:
        r = dict(result)
        if n_docs < len(docs):
            r["truncated_docs"] = docs[:n_docs]
            r["truncated_docs_total"] = docs_total
        r["hits"] = hits[:k]
        r["truncated"] = True
        if k < n and n_body < n:
            r["ocr_hits_clipped"] = n - max(k, n_body)   # 削った OCR の当たりの数（続きでは取れない）
        if not allow_next_offset:
            r.pop("next_offset", None)
        elif k < n_body:
            r["next_offset"] = offset + k
        # 本文の当たりを削っていない（OCR の当たりの中で切った・何も削っていない）ときは、元の next_offset（無ければ無し）をそのまま残す。
        return r

    def _largest(fits, hi: int) -> int:
        lo, best = 0, -1
        while lo <= hi:
            mid = (lo + hi) // 2
            if fits(mid):
                best, lo = mid, mid + 1
            else:
                hi = mid - 1
        return best

    # ① 打ち切りの文書の一覧 ② ヒット ③ 先頭のヒットの本文
    n_docs = _largest(lambda d: _json_bytes(_build(d, n)) <= max_bytes, len(docs))
    if n_docs >= 0:
        return _build(n_docs, n), True
    k = _largest(lambda m: _json_bytes(_build(0, m)) <= max_bytes, n)
    if k > 0 or (k == 0 and n == 0):
        return _build(0, k), True
    base = {key: v for key, v in _build(0, 0).items() if key not in ("hits", "ocr_hits_clipped")}   # 外した OCR は途中まで返す側で数える
    out = _partial_first_hit(base, hits, max_bytes, offset=offset, allow_next_offset=allow_next_offset,
                             n_body=n_body) if n else _budget_too_small(offset)
    return out, True


_PARTIAL_LINE_NOTE_TMPL = "行の途中まで。続きは start_line={line}・start_char={next_char} から"
_PARTIAL_LINE_NOTE_NO_START_CHAR = "行の途中まで（この行の続きは、この道具では読めません）"
# 行の途中から読む引数（`start_char`）を持つ道具。ほかの道具には行の続きの位置を案内しない
_START_CHAR_TOOLS = frozenset({"read_doc"})


def _clip_read_doc_partial_first_line(result: dict, max_bytes: int, first_line: str, start_line: int, *,
                                      start_char_ok: bool):
    """`_clip_read_doc_field` で 1 行も丸ごとは残せないときの最終手段。先頭行の本文を文字単位で縮める（毎回 1 文字以上進める）。
    返した分だけを読んだ扱いにし、`partial_line=true` を付ける。`start_char_ok`（道具が `start_char` を持つ）なら
    `next_char`（その行の続きの位置）と続きの案内を付け、持たなければ続きは読めないと書く。
    """
    m = re.match(r"\d+: ", first_line)
    prefix = m.group(0) if m else ""
    content = first_line[len(prefix):]
    base = result.get("start_char") if isinstance(result.get("start_char"), int) else 0

    def _build(n_chars: int) -> dict:
        r = dict(result)
        r["text"] = prefix + content[:n_chars]
        r["truncated"] = True
        r["end_line"] = start_line
        if n_chars < len(content):
            r["partial_line"] = True
            if start_char_ok:
                r["next_char"] = base + n_chars
                r["note"] = _PARTIAL_LINE_NOTE_TMPL.format(line=start_line, next_char=base + n_chars)
            else:
                r.pop("next_char", None)
                r["note"] = _PARTIAL_LINE_NOTE_NO_START_CHAR
        else:
            r.pop("next_char", None)
            r.pop("partial_line", None)
        return r

    lo, hi, best = 1, len(content), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if _json_bytes(_build(mid)) <= max_bytes:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if best < 1:
        return None
    return _build(best), True


def _clip_read_doc_field(result: dict, max_bytes: int, name: str | None = None):
    """`text`＋`end_line`（`read_doc` の形）を持つ結果を、行境界を保ったまま `max_bytes` に収める。`end_line`/`total_lines` を残し、`truncated=true` を付ける（続きは `start_line=end_line+1`）。
    1 行も残せない場合は `_clip_read_doc_partial_first_line` に委譲する。`text`/`end_line` の両方を持たない結果には適用できない（`None`）。
    """
    text = result.get("text")
    end_line = result.get("end_line")
    if not isinstance(text, str) or not isinstance(end_line, int):
        return None
    lines = text.split("\n") if text else []
    n = len(lines)
    start_line = result.get("start_line")
    if not isinstance(start_line, int):
        start_line = end_line - n + 1  # 行数から逆算（start_line を持たない読取系向けの近似）

    def _build(k: int) -> dict:
        r = dict(result)
        r["text"] = "\n".join(lines[:k])
        r["truncated"] = True
        r["end_line"] = start_line + k - 1 if k > 0 else start_line - 1
        return r

    lo, hi, best_k = 0, n, -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if _json_bytes(_build(mid)) <= max_bytes:
            best_k = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if best_k > 0:
        return _build(best_k), True
    if n == 0:
        return None
    return _clip_read_doc_partial_first_line(result, max_bytes, lines[0], start_line,
                                             start_char_ok=name in _START_CHAR_TOOLS)


# 構造が分からない結果、または 0 件/0 行まで削っても収まらない極端なケース向けの最終防衛線。続きの位置を保証できないことを明示する。
_CLIP_FALLBACK_NOTE = "結果が大きすぎるため先頭のみ。範囲を絞って再実行してください"


def _clip_graph_neighbors(result: dict, max_bytes: int):
    """`graph_neighbors` の結果を、`coverage`・`error_code` などの固定欄を残したまま `neighbors` の末尾から削って収める。
    削った件数は `coverage` に `card_cap`（`omitted` へ加算）として足す。0 件まで削っても収まらなければ `None`。
    """
    neighbors = result.get("neighbors")
    if not isinstance(neighbors, list):
        return None
    kept = list(neighbors)
    offset = result.get("offset") if isinstance(result.get("offset"), int) else 0
    unverified_cards = (result.get("unverified") or {}).get("cards", 0)
    up = result.get("coverage") or {}
    unknown = not up.get("complete", True) and up.get("omitted") is None  # 上流が部分結果で総数が不明

    def _cov(dropped: int) -> dict:
        cov = {"complete": False, "limits": [dict(x) for x in up.get("limits", [])],
               "omitted": None if unknown else (0 if up.get("complete", True) else up["omitted"]) + dropped}
        if "depth" in up:
            cov["depth"] = dict(up["depth"])
        if {"kind": graph_coverage.KIND_CARD_CAP, "stage": graph_coverage.STAGE_CARDS} not in cov["limits"]:
            cov["limits"].append({"kind": graph_coverage.KIND_CARD_CAP, "stage": graph_coverage.STAGE_CARDS})
        return cov

    count = None if unknown else result.get("count", len(neighbors))
    while True:
        dropped = len(neighbors) - len(kept)
        r = dict(result)
        r["neighbors"] = kept
        if dropped:
            r["coverage"] = _cov(dropped)
            r["truncated"] = True
            r["count"] = count
            # 続きは最初に落とした近傍から。確認できず除いたカードがある・取得が部分結果のときは元の位置を数えられないので、続きの位置は付けない
            if unverified_cards or unknown or not kept:
                r.pop("next_offset", None)
            else:
                r["next_offset"] = offset + len(kept)
        if _json_bytes(r) <= max_bytes:
            return r, True
        if not kept:
            break
        kept.pop()
    # 近傍を 0 件にしても収まらない: 固定欄だけの最小形、それも入らなければ明示のエラー（`hit` に分類させない）
    minimal = {"neighbors": [], "truncated": True, "count": count, "coverage": _cov(len(neighbors))}
    if offset:
        minimal["offset"] = offset
    if result.get("error_code"):
        minimal["error_code"] = result["error_code"]
    if _json_bytes(minimal) <= max_bytes:
        return minimal, True
    err = {"error": "tool_result_budget_too_small"}
    return (err, True) if _json_bytes(err) <= max_bytes else None


def _clip_tool_result(result, name: str | None = None, args: dict | None = None, max_bytes: int | None = None):
    """1 件あたりのバイト予算を超えた結果を切り詰める（`SHERPA_MCP_TOOL_BUDGET_BYTES` 優先・無ければ `effective_tool_result_max_bytes`）。
    `run_tool` 自身が収まりを保証するため、ここに来るのは通常その保証が効かない極端なケースだけの最終防衛線。
    `name`・`args` は `handle()` が渡す（`next_offset` の付与可否と基準位置の判定に使う）。省略時は `next_offset` を付けず `offset=0`。
    `max_bytes` を渡すとその値を予算にする（省略は道具の予算）。
    期限切れの部分結果（`deadline_exceeded`）には `next_offset` を付けない。
    ① `hits` を持つ結果 → `_clip_hits_field`。
    ② `text`＋`end_line` を持つ結果 → `_clip_read_doc_field`。
    ③ どちらでもない、または削っても収まらない → 直列化済み JSON の先頭の断片を `text` に残す（fail-open・`note` で続きの位置を保証できないと明示）。
    戻り値は `(result_or_clipped, clipped: bool)`。
    """
    if not isinstance(result, dict):
        return result, False
    max_bytes = max_bytes or _tool_budget_bytes(name) or agentic_search.effective_tool_result_max_bytes()
    size = _json_bytes(result)
    if size <= max_bytes:
        return result, False

    structured = _clip_hits_field(result, max_bytes, offset=_offset_arg(args),
                                  allow_next_offset=(name == "ripgrep_search" and not result.get("deadline_exceeded")))
    if structured is None and result.get("error") == "unknown_argument":
        fitted = fit_unknown_arguments(name, result, max_bytes)
        structured = (fitted, True) if _json_bytes(fitted) <= max_bytes else None
    if structured is None and result.get("error"):
        structured = _drop_large_fields(result, max_bytes)
    if structured is None and name == "list_docs":
        fitted = dict(result)
        listing.fit_list_docs(fitted, max_bytes)
        structured = (fitted, True) if _json_bytes(fitted) <= max_bytes else None
    if structured is None and name in graph_tools.TOOL_NAMES:
        structured = graph_tools.fit_to_bytes(result, max_bytes)
    if structured is None and name == "graph_neighbors":
        structured = _clip_graph_neighbors(result, max_bytes)
    if structured is None:
        structured = _clip_read_doc_field(result, max_bytes, name)
    if structured is not None:
        return structured

    raw = json.dumps(result, ensure_ascii=False)

    def _wrapped_bytes(text: str) -> int:
        clipped = size - len(text.encode("utf-8"))
        envelope = json.dumps({"truncated": True, "clipped_bytes": clipped, "text": text,
                               "note": _CLIP_FALLBACK_NOTE}, ensure_ascii=False)
        return len(envelope.encode("utf-8"))

    # 二分探索: `raw` の UTF-8 バイト接頭辞長 `mid` を調整し、包んだ最終形が `max_bytes` 以下になる最大の `mid` を探す。空 text でも収まらない極端な予算では空文字のまま返す。
    lo, hi, best = 0, size, ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = agentic_search._clip_utf8_bytes(raw, mid)
        if _wrapped_bytes(candidate) <= max_bytes:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    best = _cut_before_open_string(best)
    clipped_bytes = size - len(best.encode("utf-8"))
    return {"truncated": True, "clipped_bytes": clipped_bytes, "text": best,
            "note": _CLIP_FALLBACK_NOTE}, True


def _cut_before_open_string(fragment: str) -> str:
    """JSON の先頭の断片が文字列の途中で終わっていれば、その文字列の始まりの手前で切る。
    守ること: パスや名前などの文字列を途中で切った形で返さない。"""
    in_string = escaped = False
    opened = -1
    for i, ch in enumerate(fragment):
        if escaped:
            escaped = False
        elif ch == "\\" and in_string:
            escaped = True
        elif ch == '"':
            in_string = not in_string
            if in_string:
                opened = i
    return fragment[:opened] if in_string else fragment


# 続きの呼び出し（`continue_with`）の分として予算から先に引く、引数の JSON に足すバイト数（道具の名前・続きの位置・世代の印の分）。
_CONTINUE_RESERVE_EXTRA = 256


def continuation_reserve(args) -> int:
    """結果に続きの呼び出しを足す分として、道具の本体と切り詰めの予算から先に引くバイト数。"""
    try:
        return _json_bytes(args if isinstance(args, dict) else {}) + _CONTINUE_RESERVE_EXTRA
    except (TypeError, ValueError):
        return _CONTINUE_RESERVE_EXTRA


def result_budget(name: str, args) -> int | None:
    """道具の本体と切り詰めに渡す予算（道具の予算から続きの呼び出しの分を引いた値）。予算が未設定なら None。
    引く分が予算の半分を超えるときは引かない（続きの呼び出しは収まるときだけ付く）。"""
    budget = _tool_budget_bytes(name)
    if not budget:
        return None
    reserve = continuation_reserve(args)
    return budget if reserve > budget // 2 else budget - reserve


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _continuation_target(name: str, args: dict, result: dict) -> tuple[str, dict] | None:
    """結果の続きの位置の欄から、続きを取る道具の名前と引数を組む。続きの位置が無ければ None。
    ① `transfer.next_offset`（graph_impact）② `next_offset` ③ `next_line`（read_doc の start_line に渡す位置）
    ④ `end_line` が `total_lines` より前（read_doc の続きのページ）⑤ `next_range`（xlsx_range）。"""
    tr = result.get("transfer")
    if isinstance(tr, dict) and _is_int(tr.get("next_offset")):
        return name, {**args, "offset": tr["next_offset"], "part": tr.get("part"), "generation": result.get("generation")}
    if _is_int(result.get("next_offset")):
        return name, {**args, "offset": result["next_offset"], "generation": result.get("generation")}
    if _is_int(result.get("next_line")):
        return "read_doc", {"doc_id": args.get("doc_id"), "start_line": result["next_line"],
                            "start_char": result.get("next_char") if _is_int(result.get("next_char")) else None}
    end, total = result.get("end_line"), result.get("total_lines")
    if _is_int(end) and _is_int(result.get("next_char")):
        return name, {**{k: v for k, v in args.items() if k not in ("start_line", "start_char")},
                      "start_line": end, "start_char": result["next_char"]}
    if _is_int(end) and _is_int(total) and end < total:
        return name, {**{k: v for k, v in args.items() if k not in ("start_line", "start_char")}, "start_line": end + 1}
    if isinstance(result.get("next_range"), str):
        return name, {**args, "range": result["next_range"]}
    return None


def continuation_call(name: str, args, result, schema_props, prefixed: bool) -> dict | None:
    """打ち切られた結果に続きの位置があれば、続きを取る呼び出し `{"tool", "arguments"}` を返す（無ければ None）。
    `schema_props(道具の名前)` は道具の型の引数名の集合（出していない道具は None）。型に無い引数を使う呼び出しは返さない。
    守ること: 引数は呼び出しの引数に続きの位置を足すだけ（範囲・資料を広げる引数を作らない）。"""
    if not isinstance(result, dict) or result.get("error") or result.get("deadline_exceeded"):
        return None
    target = _continuation_target(name, args if isinstance(args, dict) else {}, result)
    if target is None:
        return None
    tool, arguments = target
    props = schema_props(tool)
    if props is None:
        return None
    arguments = {k: v for k, v in arguments.items() if v is not None and not (k == "generation" and k not in props)}
    if any(k not in props for k in arguments):
        return None
    from .tool_names import tool_ref
    return {"tool": tool_ref(tool, prefixed), "arguments": arguments}


def attach_continuation(name: str, args, result, budget: int | None, schema_props, prefixed: bool):
    """結果に続きの呼び出し `continue_with` を足す。足すと `budget` を超えるときは足さない。"""
    hint = continuation_call(name, args, result, schema_props, prefixed)
    if hint is None:
        return result
    out = {**result, "continue_with": hint}
    return out if not budget or _json_bytes(out) <= budget else result


# ページの画像・縮小一覧の道具。成功の結果は本文を持たず、長さの決まっていない欄を `mcp_view_record` が切るので、最後の保証でも縮めない
# （区切りの知らせの付いた結果を切り詰めに置き換えない）。誤りの結果は縮める。
_VIEW_TOOLS = frozenset({"pdf_page_image", "pdf_thumbnails"})


def fit_final(name: str, args, result):
    """道具の結果を外へ出す直前の大きさの保証。道具の予算を超えていれば構造を保って切り詰める（`_clip_tool_result`）。戻りは `(結果, 切ったか)`。
    守ること: 予算の対象外の道具（一覧）も誤りもここを通す。ページの画像・縮小一覧の成功の結果だけは縮めない。"""
    budget = _tool_budget_bytes(name)
    if not budget or not isinstance(result, dict) or _json_bytes(result) <= budget:
        return result, False
    if name in _VIEW_TOOLS and not result.get("error"):
        return result, False
    return _clip_tool_result({k: v for k, v in result.items() if k != "continue_with"}, name, args, max_bytes=budget)


def fit_unknown_arguments(name, body: dict, budget: int | None = None) -> dict:
    """引数のエラーの結果を予算に収める。収まらない引数名は丸ごと外し、外した数を `arguments_omitted` に残す（名前は途中で切らない）。"""
    budget = budget or (_tool_budget_bytes(name) if isinstance(name, str) else None)
    names = body.get("arguments")
    if not budget or not isinstance(names, list) or _json_bytes(body) <= budget:
        return body
    kept: list = []
    for n in names:
        if _json_bytes({**body, "arguments": [*kept, n], "arguments_omitted": len(names) - len(kept) - 1}) <= budget:
            kept.append(n)
    return {**body, "arguments": kept, "arguments_omitted": len(names) - len(kept)}


def _drop_large_fields(result: dict, max_bytes: int):
    """誤りの結果を、大きい欄から丸ごと外して予算に収める（外した欄の名前と大きさを `omitted_fields` に残す・文字列は途中で切らない）。
    誤りの欄 `error` を外すときは閉じた値 `result_too_large` に置き換える。収まらなければ None。"""
    r = dict(result)
    dropped: dict = {}
    while True:
        out = {**r, "omitted_fields": dropped} if dropped else r
        if _json_bytes(out) <= max_bytes:
            return out, True
        movable = [k for k in r if not (k == "error" and r[k] == "result_too_large")]
        if not movable:
            return None
        k = max(movable, key=lambda x: _json_bytes(r[x]))
        dropped[k] = _json_bytes(r.pop(k))
        if k == "error":
            r["error"] = "result_too_large"
