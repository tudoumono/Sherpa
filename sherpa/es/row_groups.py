"""表の行・本文をまとまりにして、索引に入れる断片を組み立てる。"""
from __future__ import annotations

import itertools
import json
import re
from pathlib import Path

from .. import json_io
from ..ingest import ocr_router
from . import rag_chunks


# 表の行のまとまり（ベクトルを 1 本だけ付ける単位）。設計: docs/design/rag.md「表の行・本文のまとまり」
_ROW_GROUP_KINDS = frozenset({"table_record", "coordinate_record"})
_ROW_GROUP_MAX_ROWS = 20
_ROW_GROUP_CELL_MAX_CHARS = 32      # 1 つの値の上限（超えた分は切る）
_ROW_GROUP_ROW_MAX_BYTES = 300      # 値を並べた 1 行の上限（UTF-8）
_ROW_GROUP_HEAD_MAX_BYTES = 600     # 出所・列名の行それぞれの上限
_ROW_GROUP_MAX_BYTES = 7600         # まとまり 1 本の上限（埋め込みの 1 窓＝約 8000 バイトに収める）
_ROW_GROUP_SEP = " | "
_ROW_GROUP_STATE_MAX_CHARS = 60     # 状態・重なりの行の値の上限（超えた分は切るが、末尾の括弧書き・閉じ括弧は残す）
_ROW_GROUP_QUOTE_MAX_CHARS = 14     # 部分的な状態の対象として引用する文字数の上限
_ROW_GROUP_KEEP_HEAD_MIN_CHARS = 8  # 状態の行を詰めるときに、括弧書きの手前に残す文字数の下限
_ROW_GROUP_PLAIN_MIN_BYTES = 6      # 状態を残すために通常の値を切り詰めるときの、1 つの値の下限（UTF-8）
# 本文のまとまり（表の行でない連続するチャンクにベクトルを 1 本）。設計: docs/design/rag.md「表の行・本文のまとまり」
_BODY_GROUP_MAX_CHARS = 1000        # まとまり 1 本の上限（文字）。UTF-8 で 4000 バイト以下＝埋め込みの 1 窓に収める
_BODY_GROUP_TEXT_KINDS = frozenset({"paragraph", "heading"})   # 見出しと段落は同じ種類として束ねる
_BODY_GROUP_TAIL_DROP = ("出所:", "出所：", "文書:", "見出し:", "## ", "### ")
_A1_RE = re.compile(r"^\$?([A-Z]{1,3})\$?(\d{1,7})$")


def _a1_cells(cell_range) -> list:
    """`"A2"`／`"A2:C5"` を `[(列番号, 行番号), ...]` にする。読めなければ空。"""
    if not isinstance(cell_range, str):
        return []
    out = []
    for part in cell_range.split(":"):
        m = _A1_RE.match(part.strip().upper())
        if m is None:
            return []
        col = 0
        for ch in m.group(1):
            col = col * 26 + (ord(ch) - 64)
        out.append((col, int(m.group(2))))
    return out


def _a1_name(col: int, row: int) -> str:
    letters = ""
    while col:
        col, rem = divmod(col - 1, 26)
        letters = chr(65 + rem) + letters
    return f"{letters}{row}"


def _row_group_locator(rows: list) -> dict | None:
    """まとまりの行の citation のセル範囲の外枠（シート名つき）。セル範囲で表せない行があれば先頭の行の locator。"""
    cells = []
    for row in rows:
        for citation in row.get("citations") or []:
            locator = citation.get("locator") if isinstance(citation, dict) else None
            found = _a1_cells(locator.get("cell_range")) if isinstance(locator, dict) else []
            if not found:
                return rag_chunks._chunk_locator(rows[0])
            cells.extend(found)
    if not cells:
        return rag_chunks._chunk_locator(rows[0])
    cols = [c for c, _ in cells]
    nums = [r for _, r in cells]
    out = {**(rag_chunks._chunk_locator(rows[0]) or {}),
           "cell_range": f"{_a1_name(min(cols), min(nums))}:{_a1_name(max(cols), max(nums))}"}
    sheet = (rows[0].get("region_context") or {}).get("sheet") if isinstance(rows[0].get("region_context"), dict) else None
    if isinstance(sheet, str) and sheet:
        out["sheet"] = sheet
    return out


_CUT_MARK = "…"


def _cut_bytes(text: str, limit: int) -> str:
    """UTF-8 で `limit` バイトに収まるよう末尾を切る（文字の途中では切らない）。切ったときは末尾に「…」を付ける。"""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit - len(_CUT_MARK.encode("utf-8"))].decode("utf-8", "ignore") + _CUT_MARK


def _cut_value(v: str) -> str:
    """束の中のセルの値を上限の文字数で切る。切ったときは末尾に「…」を付ける。"""
    return v if len(v) <= _ROW_GROUP_CELL_MAX_CHARS else v[:_ROW_GROUP_CELL_MAX_CHARS - 1] + _CUT_MARK


_STATE_BRACKET_RE = re.compile(r"【(非表示・取り消し線|取り消し線|非表示)(?:（続き）)?：(.*?)】", re.DOTALL)
_STATE_TAIL_RE = re.compile(r"（[^（）]{1,30}）$|」$")
# 行の部品の種類: 通常の値／観測の行の値（切らずに残す）／切らない固定部分（区切り・位置・見出し）／部分的な状態の書き添え／値の中の状態の括り（括りごと残す）
_PLAIN, _KEEP, _SEP, _NOTE, _INLINE = 0, 1, 2, 3, 4


# 部品は `(文字, 種類, 組)`。`組` は状態と対象・観測の行と見出しを一組として外す単位（無ければ None）。


def _value_parts(v: str, observed_group: int | None, groups) -> list:
    """束の中の 1 つの値を `[(文字, 種類, 組)]` にする。
    観測の行（描画が付けた状態・重なり・関係の行。`observed_group` を持つ）は上限を広げ、末尾の括弧書き（覆われているかは未確定）を残す。
    通常の値は `_cut_value` で切る。値の中の状態の括り（`【取り消し線：…】` など）は、見える範囲に収まるものを括りごと一組の部品にし、
    収まらないものは `（一部「…」に取り消し線）` の書き添えにする（セル全体の状態にはしない。括りを途中で切らない）。
    """
    if observed_group is not None:
        if len(v) > _ROW_GROUP_STATE_MAX_CHARS:
            tail = m.group(0) if (m := _STATE_TAIL_RE.search(v)) else ""
            v = v[:_ROW_GROUP_STATE_MAX_CHARS - len(tail) - 1] + _CUT_MARK + tail
        return [(v, _KEEP, observed_group)]
    brackets = list(_STATE_BRACKET_RE.finditer(v))
    if not brackets:
        return [(_cut_value(v), _PLAIN, None)]
    if len(v) <= _ROW_GROUP_CELL_MAX_CHARS:
        shown, limit = v, len(v)
    else:
        limit = next((m.start() for m in brackets if m.start() < _ROW_GROUP_CELL_MAX_CHARS - 1 < m.end()),
                     _ROW_GROUP_CELL_MAX_CHARS - 1)
        shown = v[:limit] + _CUT_MARK
    parts: list = []
    pos = 0
    hidden: list = []
    for m in brackets:
        if m.end() > limit:
            hidden.append(m)
            continue
        if m.start() > pos:
            parts.append((shown[pos:m.start()], _PLAIN, None))
        parts.append((shown[m.start():m.end()], _INLINE, next(groups)))
        pos = m.end()
    if pos < len(shown):
        parts.append((shown[pos:], _PLAIN, None))
    notes: list = []
    for m in hidden:
        quote = m.group(2).strip()
        if len(quote) > _ROW_GROUP_QUOTE_MAX_CHARS:
            quote = quote[:_ROW_GROUP_QUOTE_MAX_CHARS - 1] + _CUT_MARK
        note = f"（一部「{quote}」に{m.group(1)}）"
        if note not in notes:
            notes.append(note)
    return parts + [(n, _NOTE, next(groups)) for n in notes]


def _shrink_keep(text: str, over: int) -> str:
    """残す部品を `over` バイト以上短くする。末尾の括弧書き・閉じ括弧は残し、手前を切る（切れなければそのまま）。"""
    tail = m.group(0) if (m := _STATE_TAIL_RE.search(text)) else ""
    head = text[:len(text) - len(tail)]
    mark = len(_CUT_MARK.encode("utf-8"))
    keep, saved = len(head), -mark
    while keep > _ROW_GROUP_KEEP_HEAD_MIN_CHARS and saved < over:
        keep -= 1
        saved += len(head[keep].encode("utf-8"))
    return text if keep == len(head) else head[:keep] + _CUT_MARK + tail


def _summary(count: int) -> str:
    """外した状態・観測の件数の要約。"""
    return f"（ほか{count}件）"


def _cut_share(text: str, limit: int) -> str:
    """`limit` バイトに収める。「…」も入らない幅なら空にする。"""
    if len(text.encode("utf-8")) <= limit:
        return text
    return _cut_bytes(text, limit) if limit >= len(_CUT_MARK.encode("utf-8")) else ""


def _fit_row(parts: list) -> str:
    """部品を連結して 1 行の上限（`_ROW_GROUP_ROW_MAX_BYTES`）に収める。
    ① 収まるならそのまま ② 状態の部品が無ければ従来どおり末尾を切る ③ 観測の行を詰める（括弧書きは残す）
    ④ なお収まらなければ、組（状態と対象・観測の行と見出し）を後ろから外し、外した件数の要約を、外す前に予算へ確保して残す
    ⑤ 通常の値を残りの幅へ均等に切る。通常の値の下限を守って収まる範囲では、状態を外さない。守れないほど幅が広い行は、状態を全部外して件数にし、残りは末尾を切る。
    """
    line = "".join(t for t, _k, _g in parts)
    if len(line.encode("utf-8")) <= _ROW_GROUP_ROW_MAX_BYTES:
        return line
    if not any(g is not None for _t, _k, g in parts):
        return _cut_bytes(line, _ROW_GROUP_ROW_MAX_BYTES)
    parts = list(parts)
    limit = _ROW_GROUP_ROW_MAX_BYTES

    def fixed_bytes(dropped: set) -> int:
        return sum(len(t.encode("utf-8")) for t, k, g in parts if k != _PLAIN and g not in dropped)

    plain = [i for i, (t, k, _g) in enumerate(parts) if k == _PLAIN and t]
    floor = _ROW_GROUP_PLAIN_MIN_BYTES * len(plain)
    for i in sorted((i for i, (_t, k, _g) in enumerate(parts) if k == _KEEP), key=lambda j: -len(parts[j][0])):
        over = fixed_bytes(set()) + floor - limit
        if over <= 0:
            break
        parts[i] = (_shrink_keep(parts[i][0], over), _KEEP, parts[i][2])
    groups = sorted({g for _t, _k, g in parts if g is not None})

    def cost(count: int) -> int:
        dropped = set(groups[len(groups) - count:]) if count else set()
        return fixed_bytes(dropped) + (len(_summary(count).encode("utf-8")) if count else 0)

    count = next((c for c in range(len(groups) + 1) if cost(c) + floor <= limit), None)
    fits = count is not None
    count = len(groups) if count is None else count
    summary_at = -1   # 挿入した要約の部品の添字（原本の値が同じ文字でも取り違えない）
    if count:
        dropped = set(groups[len(groups) - count:])
        summary_at = next(i for i, p in enumerate(parts) if p[2] in dropped)
        parts = [(_summary(count), _KEEP, None) if i == summary_at else ("", _SEP, None) if p[2] in dropped else p
                 for i, p in enumerate(parts)]
    if not fits:
        # 通常の値の下限を守れないほど幅が広い行: 状態を全部外して件数にし、残りは従来どおり末尾を切る（要約は切らない）。
        body = "".join(t for i, (t, _k, _g) in enumerate(parts) if i != summary_at)
        return _cut_bytes(body, limit - len(_summary(count).encode("utf-8"))) + _summary(count)
    plain = [i for i, (t, k, _g) in enumerate(parts) if k == _PLAIN and t]
    free = max(limit - fixed_bytes(set()), 0)
    shares: dict = {}
    for n, i in enumerate(sorted(plain, key=lambda j: len(parts[j][0].encode("utf-8")))):
        size = len(parts[i][0].encode("utf-8"))
        shares[i] = min(size, free // (len(plain) - n))
        free -= shares[i]
    return "".join(_cut_share(t, shares[i]) if i in shares else t for i, (t, _k, _g) in enumerate(parts))


def _row_fields(row: dict, text: str) -> list:
    """行の本文（`列名: 値` の並び）を `[(列名, 値, 観測の行か), ...]` にする。Excel の付記の行は除き、続きの行は前の値へつなぐ。
    観測の行（描画が付けた状態・重なり・関係の行）かどうかは、描画が JSONL に記録した行番号（`observation_lines`）で決める（見出しと値の見た目では決めない）。
    `列名: 値` の行が無ければ rag.md の本文を値 1 つとして返す（列名は空）。
    """
    body = row.get("body")
    numbers = row.get("observation_lines")
    observed = {n for n in numbers if isinstance(n, int) and not isinstance(n, bool)} if isinstance(numbers, list) else set()
    fields: list = []
    for number, line in enumerate((body if isinstance(body, str) else "").split("\n")):
        m = rag_chunks._BODY_FIELD_RE.match(line)
        if m is not None:
            fields.append(None if "のExcel" in m.group(1) else [m.group(1).strip(), m.group(2), number in observed])
        elif number in observed and line.strip():
            fields.append(["", line, True])
        elif fields and fields[-1] is not None and line.strip():
            fields[-1][1] += " " + line
    fields = [(k, " ".join(v.split()), o) for k, v, o in (f for f in fields if f is not None)]
    return fields or [("", " ".join(text.split()), False)]


def _row_group_columns(fields: list) -> list:
    """列の並び（同じ列名が何度も出る表は何番目かで区別する）。"""
    seen: dict = {}
    out = []
    for name, *_rest in fields:
        seen[name] = seen.get(name, 0) + 1
        out.append((name, seen[name]))
    return out


_COORD_DEFAULT_LABEL = "記載値"   # 項目のラベルが無いセルに取り込みが付ける名前


def _row_position(row: dict) -> str:
    """見出しの無い配置の行（`coordinate_record`）の位置。セル範囲、無ければページと表の中の行・列。"""
    citations = row.get("citations") or []
    loc = citations[0].get("locator") if citations and isinstance(citations[0], dict) else None
    if not isinstance(loc, dict):
        return ""
    if isinstance(loc.get("cell_range"), str) and loc["cell_range"]:
        return loc["cell_range"]
    grid = loc.get("grid") if isinstance(loc.get("grid"), dict) else {}
    parts = [f"p{loc['page']}" if isinstance(loc.get("page"), int) else "",
             f"r{grid['row']}c{grid.get('column')}" if isinstance(grid.get("row"), int) else ""]
    return " ".join(p for p in parts if p)


def _row_group_line(row: dict, fields: list, columns: list | None) -> str:
    """1 行を束の 1 行にする。値・行の長さは上限で切る（状態と対象・観測の行は `_value_parts`・`_fit_row` が組で残し、外した分は件数で示す）。
    表の行は値だけを見出しの列の順に区切り文字で並べる（見出しに無い列の観測の行は後ろに足し、見出しを添える）。
    見出しの無い配置の行（`columns is None`）は、列名の代わりにセルの位置と項目のラベルを値に添える。
    `fields` の要素は `(列名, 値, 観測の行か)`（観測の行かを省いた `(列名, 値)` も受ける）。
    """
    groups = itertools.count()
    parts: list = []

    def add(key: str, v: str, observed: bool, *, heading: bool) -> None:
        group = next(groups) if observed else None
        if heading and key:
            parts.append((f"{key}: ", _SEP, group))
        parts.extend(_value_parts(v, group, groups))

    if columns is None:
        position = _row_position(row)
        if position:
            parts.append((position, _SEP, None))
        for n, (k, v, *rest) in enumerate(fields):
            if n:
                parts.append((_ROW_GROUP_SEP, _SEP, None))
            elif position:
                parts.append((" ", _SEP, None))
            add(k, v, bool(rest and rest[0]), heading=k != _COORD_DEFAULT_LABEL)
        return _fit_row(parts)
    by_col = {c: (v, bool(rest and rest[0])) for c, (_k, v, *rest) in zip(_row_group_columns(fields), fields)}
    cells = [(c[0], *by_col.pop(c, ("", False)), False) for c in columns] + [(c[0], *by_col[c], True) for c in by_col]
    while cells and not cells[-1][1]:
        cells.pop()
    for n, (k, v, observed, extra) in enumerate(cells):
        if n:
            parts.append((_ROW_GROUP_SEP, _SEP, None))
        add(k, v, observed, heading=extra and observed)
    return _fit_row(parts)


def _row_group_head_lines(row: dict, text: str, fields: list) -> tuple:
    """まとまりの先頭の行（出所・列名）と列の並び。出所は rag.md の本文の `出所:` の行、無ければ領域の見出しとシート名。
    見出しの無い配置の行（`coordinate_record`）は列名の行を作らず、列の並びは None（各行が位置とラベルを持つ）。
    """
    first = text.split("\n", 1)[0].strip()
    source = first if first.startswith("出所") else rag_chunks._chunk_region_text(row)
    if row.get("content_type") == "coordinate_record":
        columns = None
        header = ""
    else:
        columns = _row_group_columns(fields)
        header = "列: " + _ROW_GROUP_SEP.join(name for name, _n in columns) if any(name for name, _n in columns) else ""
    lines = [_cut_bytes(x, _ROW_GROUP_HEAD_MAX_BYTES) for x in (source, header) if x]
    return lines, columns


def _body_group_kind(kind) -> str | None:
    """本文のまとまりで同じ種類として束ねる区分。表の行・画像は束ねない（None）。"""
    if kind in _ROW_GROUP_KINDS or kind in ocr_router.RASTER_ELEMENT_TYPES:
        return None
    return "text" if kind in _BODY_GROUP_TEXT_KINDS else kind


def _body_group_line(text: str) -> str:
    """本文のまとまりの 2 件目以降の文字。先頭と重なる出所・見出しの行を除く。"""
    return "\n".join(ln for ln in text.split("\n") if ln.strip() and not ln.startswith(_BODY_GROUP_TAIL_DROP))


def _row_group_identifier_meta(group: list) -> dict:
    """まとまりの構成行の識別子。`row_group_identifier_values`＝全行の識別子の集合（kNN の exact が引く）、
    `row_group_identifier_rows`＝識別子を持つ行ごとの `{chunk_id, values}`（当たった行へ戻す）。識別子が無ければ空。
    """
    rows = []
    for _i, body, _t, _r, _l in group:
        values = list(dict.fromkeys(rag_chunks._str_list(body.get("identifier_values")) + rag_chunks._str_list(body.get("record_identity_values"))))
        if values:
            rows.append({"chunk_id": body["chunk_id"], "values": values})
    if not rows:
        return {}
    return {"row_group_identifier_values": list(dict.fromkeys(v for r in rows for v in r["values"])),
            "row_group_identifier_rows": rows}


def _row_group_entries(group: list, head_lines: list):
    """連続する表の行・本文のチャンク `[(es_id, body, text, row, line), ...]` を `(es_id, body, text, skip_embed)` で返す。
    先頭だけがまとまりの文字（`head_lines`＋各件の `line`）でベクトルを取り、`vector_text`・`row_group` と、構成行の識別子（`row_group_identifier_values`／`row_group_identifier_rows`）を持つ。
    表の行は出所・列名の行＋各行の値だけの行、本文は先頭の本文＋2 件目以降の本文（`_body_group_line`）。
    2 件目以降はベクトルを取らず、先頭の chunk_id（`row_group_head_chunk_id`）を持つ。1 件だけのまとまりは rag.md の本文のまま埋め込む。
    """
    head_id, head_body, head_text, _head_row, _line = group[0]
    if len(group) == 1:
        yield head_id, head_body, head_text, False
        return
    vector_text = "\n".join(head_lines + [line for *_x, line in group])
    row_group = {"chunk_ids": [b["chunk_id"] for _i, b, _t, _r, _l in group], "rows": len(group)}
    locator = _row_group_locator([row for _i, _b, _t, row, _l in group])
    if locator is not None:
        row_group["locator"] = locator
    group_meta = {"vector_text": vector_text, "row_group": row_group, **_row_group_identifier_meta(group)}
    yield head_id, {**head_body, **group_meta}, vector_text, False
    for es_id, body, text, _row, _l in group[1:]:
        yield es_id, {**body, "row_group_head_chunk_id": head_body["chunk_id"]}, text, True


def _iter_rag_chunk_entries(rag_path: Path, rel: str, anchors: dict, base_meta: dict):
    """事前に `_rag_chunks_validate()` が `reason=None` を返した `rag_path` をもう一度走査し、`(id, body, text, skip_embed)` を 1 件ずつ yield する。検証済みの `rag_path`／`anchors` でのみ呼ぶ。
    `text` は埋め込みの文字。表の行は連続する行を、表の行でないチャンクは同じ領域・同じ節・同じ種類の連続するチャンクを
    `_BODY_GROUP_MAX_CHARS` 字までまとまりに束ね、先頭だけがまとまりの文字を持ち、残りは `skip_embed`（`_row_group_entries`）。持つメモリはまとまり 1 つ分まで。
    """
    group: list = []
    head_lines: list = []
    columns: list = []
    group_bytes = 0
    body_group: list = []
    body_chars = 0
    with json_io.open_text_maybe_gzip(rag_path) as f:
        for raw_line in rag_chunks.iter_capped_lines(f):
            line = raw_line.strip()
            if not line:
                continue
            row = json.loads(line)
            cid = row["chunk_id"]
            text = anchors[cid]
            body = {**base_meta, "chunk_id": cid, "text": text}
            locator = rag_chunks._chunk_locator(row)
            if locator is not None:
                body["locator"] = locator
            body.update(rag_chunks._chunk_context_meta(row))  # 隣接キー（無ければ何も足さない）
            body.update(rag_chunks._chunk_structure_meta(row))  # 構造の欄（無ければ何も足さない）
            es_id = rag_chunks._rag_chunk_es_id(rel, cid)
            kind = row.get("content_type")
            if kind not in _ROW_GROUP_KINDS:
                yield from _row_group_entries(group, head_lines) if group else ()
                group = []
                body_kind = _body_group_kind(kind)
                section = tuple(row.get("section_path") or ())
                if body_group:
                    head = body_group[0][3]
                    body_line = _body_group_line(text)
                    if (body_kind != _body_group_kind(head.get("content_type"))
                            or row.get("parent_id") != head.get("parent_id")
                            or section != tuple(head.get("section_path") or ())
                            or body_chars + len(body_line) + 1 > _BODY_GROUP_MAX_CHARS):
                        yield from _row_group_entries(body_group, [])
                        body_group = []
                if body_kind is None:
                    yield es_id, body, text, False
                    continue
                if not body_group:
                    body_line = text
                    body_chars = len(text)
                else:
                    body_chars += len(body_line) + 1
                body_group.append((es_id, body, text, row, body_line))
                continue
            yield from _row_group_entries(body_group, []) if body_group else ()
            body_group = []
            fields = _row_fields(row, text)
            if group:
                head = group[0][3]
                row_line = _row_group_line(row, fields, columns)
                if (row.get("parent_id") != head.get("parent_id") or kind != head.get("content_type")
                        or len(group) >= _ROW_GROUP_MAX_ROWS
                        or group_bytes + len(row_line.encode("utf-8")) + 1 > _ROW_GROUP_MAX_BYTES):
                    yield from _row_group_entries(group, head_lines)
                    group = []
            if not group:
                head_lines, columns = _row_group_head_lines(row, text, fields)
                row_line = _row_group_line(row, fields, columns)
                group_bytes = len("\n".join(head_lines).encode("utf-8"))
            group.append((es_id, body, text, row, row_line))
            group_bytes += len(row_line.encode("utf-8")) + 1
    if group:
        yield from _row_group_entries(group, head_lines)
    if body_group:
        yield from _row_group_entries(body_group, [])


def _validate_rag_chunks(rag_path: Path, md_path: Path | None, rel: str, base_meta: dict) -> tuple:
    """`{rel}.rag_chunks.jsonl`（証跡サイドカー）と `{rel}.rag.md`（RAG 正本）を突き合わせて検証し、ES bulk 用の `(ids, bodies, texts, reason)` を返す（一括版。`index_world()` は有界メモリ版の `_load_rag_md_anchors`／`_rag_chunks_validate`／`_iter_rag_chunk_entries` を直接使う）。
    `reason` が None なら使ってよい（チャンク 0 件も正常）。`reason` が付けばファイル全体を無効とみなし、呼び出し側は 40 行チャンクへ縮退する（部分採用はしない）。`reason` の語彙:
    - `rag_md_missing`: jsonl はあるのに対になる rag.md が無い。
    - `rag_md_no_anchors`: rag.md にアンカー（`<!-- chunk:{chunk_id} -->`）が 1 つも無い（旧形式を含む）。
    - `rag_md_duplicate_anchor`: 同じ chunk_id のアンカーが複数ある。
    - `rag_md_anchor_missing`: jsonl の chunk_id に対応するアンカーが rag.md に無い。
    - `rag_md_anchor_surplus`: jsonl のどの chunk_id とも対応しないアンカーが余っている。
    - `invalid_utf8`／`invalid_json`／`row_not_object`: 非空行が UTF-8 として不正、JSON として壊れている、dict でない。
    - `missing_chunk_id`: 必須フィールドが欠落／空。
    - `source_rel_path_mismatch`: 行の `source_rel_path` が `rel`（原本）と食い違う。
    - `duplicate_chunk_id`: 同一ファイル内で `chunk_id` が重複。
    - `line_too_large`／`too_many_rows`／`search_text_too_long`: `_RAG_CHUNKS_LINE_CAP_BYTES`（1 行）／`_RAG_CHUNKS_MAX_ROWS`／`_RAG_CHUNK_SEARCH_TEXT_MAX_CHARS` 超過。
    - `rag_md_too_large`（`_RAG_MD_FILE_CAP_BYTES` 超過）／`rag_md_stat_failed`／`rag_md_invalid_utf8`／`rag_md_read_failed`: rag.md 側の読み取り失敗。
    jsonl は 1 行ずつ（1 行の上限付き）読み、rag.md は上限付きで一括読みする。索引本文・埋め込み対象は rag.md をアンカー分割した本文で、`line` は立てない。
    """
    anchors, reason = rag_chunks._load_rag_md_anchors(md_path)
    if reason is not None:
        return [], [], [], reason
    seen, reason = rag_chunks._rag_chunks_validate(rag_path, anchors, rel)
    if reason is not None:
        return [], [], [], reason
    ids, bodies, texts = [], [], []
    for cid_key, body, text, _skip in _iter_rag_chunk_entries(rag_path, rel, anchors, base_meta):
        ids.append(cid_key)
        bodies.append(body)
        texts.append(text)
    return ids, bodies, texts, None
