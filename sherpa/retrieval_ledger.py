"""取得の記録: 道具の記録から、資料ごとに「見つけた」「取得した（中身がモデルに届いた）」をまとめる。本文は持たない。
設計: docs/design/codex.md「取得の記録」「出典の記録（citations）」

- 道具の入口が、成功した読み取り・検索の最終の結果から `facts.got`（資料・行の範囲か当たった行・位置）を書く（`got_facts`）。
- ターンの終わりに、まとめた道具の記録の行を 1 件ずつの記録にそろえ（`records_from_calls`）、資料ごとにまとめる（`build`）。
  シェルで取得した分は記録しない（シェルを使ったターンは記録の欠けにする）。
"""
from __future__ import annotations

import re

GOT_MAX = 50  # 1 回の呼び出しで `facts.got` に残す資料の上限（超えた分は `got_omitted` の件数）
DOC_NAME_MAX = 1024  # 識別に使う資料名の長さの上限（超える名前は切らずに記録しない＝省いた件数）
CLIPPED_NAME_LEN = 200  # 道具の記録の行の `docs` の名前が表示用に切られる長さ（`tool_call_log.STR_MAX`）。この長さ以上の名前は識別に使わない
PERSONAL_TOOLS = ("personal_search", "personal_read")  # 個人ファイルの道具（資料フォルダの記録に入れない）
TIER_ADOPTED, TIER_RETRIEVED, TIER_FOUND = "adopted", "retrieved", "found"
KIND_FOUND, KIND_CONTENT = "found", "content"
GRAIN_LISTING, GRAIN_HIT, GRAIN_RANGE = "listing", "hit", "range"
# 記録が欠けた理由（閉じた語彙）
INCOMPLETE_TOOL = "tool_record_missing"
INCOMPLETE_GOT_OMITTED = "tool_got_omitted"
INCOMPLETE_UNTRUSTED = "sandbox_off"
INCOMPLETE_SHELL = "shell_not_recorded"  # シェルでコマンドを動かした（シェルで取得した分は記録しない）
DOC_ROWS_MAX = 300  # 資料ごとのまとめに残す資料の上限
RANGES_MAX = 20  # 1 資料に残す行の範囲の上限
_NUMBERED_LINE_RE = re.compile(r"^(\d{1,9}): ", re.MULTILINE)


def doc_key(name) -> str | None:
    """資料の識別に使う名前（`providers/codex/citations.doc_key` と同じ規則）。長すぎる名前は None（切らない）。"""
    from .providers.codex.citations import doc_key as _key
    key = _key(name)
    return key if key and len(key) <= DOC_NAME_MAX else None


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _numbered_span(text) -> tuple[int, int] | None:
    """`行番号: 本文` の形の本文の、最初と最後の行番号。"""
    if not isinstance(text, str):
        return None
    nums = [int(m.group(1)) for m in _NUMBERED_LINE_RE.finditer(text)]
    nums = [n for n in nums if n > 0]
    return (min(nums), max(nums)) if nums else None


# 道具ごとの記録の決め方（この表に無い道具は記録しない）:
# (資料を読んだと数える条件, 行を記録する条件, 行でない位置, OCR の平文を開く〔名前を原本の名前に直す〕か)。
# 切り詰めの印（`_CUT_KEYS`）が結果か当たりにあれば行は記録しない（資料だけ）。差分は切り詰めの印があれば資料も数えない。
RULES = {
    "ripgrep_search": ("hit_text", "hit_line", None, False),
    "es_search": ("hit_text", None, None, False),
    "read_doc": ("text", "start_end", None, True),
    "read_around": ("text", "numbered", None, True),
    "file_head": ("text", "newline_lines", None, False),
    "doc_outline": ("headings", None, "outline", True),
    "pdf_page_ocr": ("ocr_lines", None, "page", False),
    "pdf_pages": ("text_pages", None, "text_pages", False),
    "xlsx_range": ("office", None, "locator", False),
    "docx_paragraphs": ("office", None, "locator", False),
    "pptx_slides": ("office", None, "locator", False),
    "compare_documents": ("uncut_diff", None, None, False),
}
# 名前だけを「見つけた」として記録する道具（最終の結果に載った名前だけ・引数からは作らない）: 道具 → 結果の (欄, 要素の名前の欄) の並び。
# 並びの欄を合わせて重複を除き、同じ上限で記録する（取り込みの後に置かれた資料 `after_ingest` も一覧に載った名前）。
LISTING_RULES = {"list_docs": (("docs", "rel_path"), ("after_ingest", "rel_path")),
                 "glob_search": (("paths", None), ("after_ingest", "rel_path")),
                 "compare_documents": (("compare_conditions", None),),
                 "ripgrep_search": (("matched_docs", "doc_id"),)}
# 道具の記録の行の資料（`docs`）を「見つけた」に使う道具（結果の当たりから作られる行だけ。読み取りの道具の行は引数から作られるので使わない）
ROW_DOCS_TOOLS = ("ripgrep_search", "es_search")
_CUT_KEYS = ("text_truncated", "truncated", "byte_clipped", "file_truncated", "section_truncated", "partial_hit",
             "partial_line", "next_char", "start_char", "line_overflowed", "fragment")


def _cut(d) -> bool:
    return isinstance(d, dict) and any(d.get(k) for k in _CUT_KEYS)


def _line_range(rule: str, result: dict) -> str | None:
    """切り詰めの無い結果の、全部届いた行の範囲（`開始-終了`）。分からなければ None。"""
    if rule == "start_end":
        s, e = result.get("start_line"), result.get("end_line")
        ok = _is_int(s) and _is_int(e) and 0 < s <= e
        return f"{s}-{e}" if ok else None
    if rule == "numbered":
        span = _numbered_span(result.get("text"))
        return f"{span[0]}-{span[1]}" if span else None
    if rule == "newline_lines":
        n = result["text"].count("\n") if isinstance(result.get("text"), str) else 0
        return f"1-{n}" if n > 0 else None
    return None


# 原本の読み取りの道具の結果のうち、本文を持つ値（欄, 行ごとの値の名前〔None は欄の値そのもの〕）。様式名・番号・案内は見ない
_CONTENT_FIELDS = {
    "xlsx_range": (("rows", None),),
    "pptx_slides": (("slides", "texts"), ("slides", "tables"), ("slides", "notes")),
    "docx_paragraphs": (("paragraphs", "text"), ("tables", "rows"), ("headers_footers", "text"), ("textboxes", None),
                        ("footnotes", "text"), ("endnotes", "text")),
}


def _filled(v) -> bool:
    """本文の値が空でないか（文字は空白以外があるとき・数などの値はあるとき・list は 1 つでも空でないとき）。"""
    stack = [v]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            stack += x
        elif isinstance(x, str):
            if x.strip():
                return True
        elif x is not None and not isinstance(x, dict):
            return True
    return False


def _has_content(name: str, result: dict) -> bool:
    """原本の読み取りの結果に、本文を持つ値が 1 つでもあるか。"""
    if name in ("xlsx_range", "pptx_slides") and isinstance(result.get("diagram"), dict):
        shapes = result["diagram"].get("shapes")
        if isinstance(shapes, list) and any(isinstance(s, dict) and isinstance(s.get("label"), str)
                                            and s["label"].strip() for s in shapes):
            return True
    for key, sub in _CONTENT_FIELDS[name]:
        rows = result.get(key)
        for row in rows if isinstance(rows, list) else []:
            if _filled(row if sub is None else (row.get(sub) if isinstance(row, dict) else None)):
                return True
    return False


def _text_pages(result: dict) -> list[int]:
    """`pdf_pages` の結果のうち、空でない本文が届いたページの番号（文字の層の無いページ・案内だけのページは入れない）。"""
    return [p["no"] for p in result.get("pages") or []
            if isinstance(p, dict) and _is_int(p.get("no")) and isinstance(p.get("text"), str) and p["text"].strip()]


def _read_counts(rule: str, name: str, result: dict) -> bool:
    """表の「資料を読んだと数える条件」を満たすか。"""
    if rule == "text":  # 行番号の接頭辞（`N: `）を除いた本文に空白以外がある
        return isinstance(result.get("text"), str) and bool(_NUMBERED_LINE_RE.sub("", result["text"]).strip())
    if rule == "headings":
        return isinstance(result.get("headings"), list) and bool(result["headings"])
    if rule == "ocr_lines":
        return _is_int(result.get("line_count")) and result["line_count"] > 0
    if rule == "text_pages":
        return bool(_text_pages(result))
    if rule == "office":
        return isinstance(result.get("locator"), str) and bool(result["locator"]) and _has_content(name, result)
    if rule == "uncut_diff":
        return not _cut(result) and isinstance(result.get("diff"), str) and bool(result["diff"].strip())
    return False


def _positions(rule: str | None, result: dict) -> list[dict]:
    """表の「行でない位置」。ページは本文が届いたページごと。"""
    if rule == "outline":
        return [{"loc": "outline"}]
    if rule == "page" and _is_int(result.get("page")):
        return [{"loc": f"p.{result['page']}"}]
    if rule == "text_pages":
        return [{"loc": f"p.{n}"} for n in _text_pages(result)]
    if rule == "locator":
        return [{"loc": result["locator"][:120]}]
    return [{}]


def _result_docs(name: str, result: dict) -> list:
    """結果が実際に読んだ資料（比べ読みは比べた左右・読み取りは結果の `doc_id`）。引数からは取らない。"""
    if name == "compare_documents":
        if result.get("status") != "comparable":
            return []
        cc = result.get("compare_conditions") if isinstance(result.get("compare_conditions"), dict) else {}
        return [(cc.get(side) or {}).get("doc_id") for side in ("left", "right") if isinstance(cc.get(side), dict)]
    return [result.get("doc_id")]


def got_facts(name: str, result, origin=None) -> tuple[list[dict], int]:
    """成功した読み取り・検索の最終の結果から、表（`RULES`）に従って中身がモデルに届いた資料と位置（`facts.got`）を作る。戻り値は (行, 上限で省いた件数)。
    資料は結果から取る。`origin` は OCR の平文を原本の名前に直す関数。本文は入れない。迷う所は行を記録しない。"""
    rule = RULES.get(name)
    if rule is None or not isinstance(result, dict) or result.get("error"):
        return [], 0
    doc_rule, line_rule, pos_rule, opens_ocr = rule
    cut = _cut(result)

    def _doc(d):
        return doc_key(((origin(d) if (origin and opens_ocr) else None) or d)) if isinstance(d, str) and d else None
    out: list[dict] = []
    dropped = 0
    if doc_rule == "hit_text":
        for h in result.get("hits") or []:
            if not isinstance(h, dict) or not (isinstance(h.get("text"), str) and h["text"].strip()):  # 本文が空に縮んだ当たりは届いていない
                continue
            d = _doc(h.get("doc_id"))
            if d is None:
                dropped += 1
                continue
            row = {"doc": d}
            if line_rule == "hit_line" and not cut and not _cut(h) and _is_int(h.get("line")) and h["line"] > 0:
                row["r"] = f"hit:{h['line']}"
            out.append(row)
    elif _read_counts(doc_rule, name, result):
        names = _result_docs(name, result)
        docs = [d for d in (_doc(x) for x in names) if d]
        dropped += sum(1 for x in names if isinstance(x, str) and x) - len(docs)
        r = _line_range(line_rule, result) if (line_rule and not cut and len(docs) == 1) else None
        for d in docs:
            for pos in (_positions(pos_rule, result) if len(docs) == 1 else [{}]):
                out.append({"doc": d, **pos, **({"r": r} if r else {}), **({"part": True} if cut else {})})
    return out[:GOT_MAX], max(0, len(out) - GOT_MAX) + dropped


def found_facts(name: str, result) -> tuple[list[str], int]:
    """一覧の道具（`LISTING_RULES`）の最終の結果に名前が載った資料（`facts.found`）。戻り値は (資料, 上限で省いた件数)。"""
    rule = LISTING_RULES.get(name)
    if rule is None or not isinstance(result, dict) or result.get("error"):
        return [], 0
    names: list[str] = []
    dropped = 0
    values = []
    for key, sub in rule:
        if key == "compare_conditions":  # 比べ読みは結果に載った左右だけ
            vals = [] if result.get("status") != "comparable" else _result_docs(name, result)
        else:
            vals = result.get(key) or []
        values += [(v, sub) for v in (vals if isinstance(vals, list) else [])]
    for v, sub in values:
        raw = v.get(sub) if (sub and isinstance(v, dict)) else v
        d = doc_key(raw) if isinstance(raw, str) and raw else None
        if d is None:
            dropped += 1 if isinstance(raw, str) and raw else 0
        elif d not in names:
            names.append(d)
    return names[:GOT_MAX], max(0, len(names) - GOT_MAX) + dropped


def _parse_r(r) -> tuple[str, list]:
    """`facts.got` の `r` を (粒度, 行の範囲) にする。"""
    if isinstance(r, str):
        m = re.fullmatch(r"hit:(\d{1,9})", r)
        if m:
            n = int(m.group(1))
            return GRAIN_HIT, [[n, n]]
        m = re.fullmatch(r"(\d{1,9})-(\d{1,9})", r)
        if m and 0 < int(m.group(1)) <= int(m.group(2)):
            return GRAIN_RANGE, [[int(m.group(1)), int(m.group(2))]]
    return GRAIN_RANGE, []


def records_from_calls(merged, *, trusted: bool) -> tuple[list[dict], list[str]]:
    """まとめた道具の記録（`tool_call_log.MergedCallLog`・役割つき）から 1 件ずつの取得の記録を作る。戻り値は (記録, 欠けの理由)。
    `trusted=False`（記録の置き場がシェルから書ける構成）は記録を作らず、欠けとする。"""
    if merged is None:
        return [], [INCOMPLETE_TOOL]
    if not trusted:
        return [], [INCOMPLETE_UNTRUSTED]
    incomplete: list[str] = []
    if merged.missing:
        incomplete.append(INCOMPLETE_TOOL)
    records: list[dict] = []
    for row in merged.rows:
        tool = row.get("tool")
        if tool in PERSONAL_TOOLS or row.get("status") == "error":
            continue
        facts = row.get("facts") if isinstance(row.get("facts"), dict) else {}
        base = {"rid": f"t:{row['proc']}-{row['seq']}", "via": "tool", "actor": row.get("role", "undetermined"),
                "tool": tool, "attempt": row.get("attempt")}
        got_docs: set[str] = set()
        unnamed = 0  # 識別に使えない名前（長すぎる・切り詰めた）の数
        for g in facts.get("got") or []:
            d = doc_key(g.get("doc")) if isinstance(g, dict) else None
            if d is None:
                unnamed += 1
                continue
            grain, ranges = _parse_r(g.get("r"))
            loc = g.get("loc") if isinstance(g.get("loc"), str) and g["loc"] else None
            records.append({**base, "doc": d, "kind": KIND_CONTENT, "grain": grain, "ranges": ranges,
                            "loc": loc, "partial": bool(g.get("part"))})
            got_docs.add(d)
        named = [d.get("doc") for d in row.get("docs") or [] if isinstance(d, dict)] if tool in ROW_DOCS_TOOLS else []
        unnamed += sum(1 for d in named if isinstance(d, str) and len(d) >= CLIPPED_NAME_LEN)
        named = [d for d in named if isinstance(d, str) and len(d) < CLIPPED_NAME_LEN]   # 表示用に切られた名前は識別に使わない
        named += [d for d in facts.get("listed") or []] + [d for d in facts.get("found") or []]
        for raw in named:
            d = doc_key(raw)
            if d is None:
                unnamed += 1
            elif d not in got_docs:
                got_docs.add(d)
                records.append({**base, "doc": d, "kind": KIND_FOUND, "grain": GRAIN_LISTING, "ranges": [],
                                "loc": None, "partial": False})
        omitted = [facts.get(k) for k in ("got_omitted", "found_omitted")]
        if (unnamed or any(_is_int(v) and v > 0 for v in omitted)) and INCOMPLETE_GOT_OMITTED not in incomplete:
            incomplete.append(INCOMPLETE_GOT_OMITTED)
    return records, incomplete


def merge_ranges(ranges) -> list[list[int]]:
    """行の範囲を、重なる・隣り合うものをまとめて開始の順に並べる。"""
    out: list[list[int]] = []
    for s, e in sorted((r[0], r[1]) for r in ranges if len(r) == 2 and _is_int(r[0]) and _is_int(r[1]) and 0 < r[0] <= r[1]):
        if out and s <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def build(records: list[dict], incomplete) -> dict:
    """1 件ずつの記録を資料ごとにまとめる。`docs` は取得した資料を先・見つけただけの資料を後ろに、最初に出た順で並べる。
    `record_complete` が偽のときは「開いていない」と断定しない（印の状態は `unknown`）。"""
    by_doc: dict[str, dict] = {}
    for rec in records:
        row = by_doc.setdefault(rec["doc"], {"doc": rec["doc"], "tier": TIER_FOUND, "read": [], "loc": [],
                                             "via": [], "actors": [], "first_rid": rec["rid"], "_ranges": []})
        if rec["kind"] == KIND_CONTENT:
            row["tier"] = TIER_RETRIEVED
            row["_ranges"] += rec.get("ranges") or []
            if rec.get("loc") and rec["loc"] not in row["loc"]:
                row["loc"].append(rec["loc"])
        for key, val in (("via", rec.get("via")), ("actors", rec.get("actor"))):
            if val and val not in row[key]:
                row[key].append(val)
    docs = []
    for row in by_doc.values():
        merged = merge_ranges(row.pop("_ranges"))
        row["read"] = merged[:RANGES_MAX]
        if len(merged) > RANGES_MAX:
            row["read_more"] = len(merged) - RANGES_MAX
        docs.append(row)
    docs.sort(key=lambda r: r["tier"] != TIER_RETRIEVED)
    reasons = sorted(set(incomplete or ()))
    out = {"v": 1, "record_complete": not reasons, "docs": docs[:DOC_ROWS_MAX]}
    if reasons:
        out["incomplete"] = reasons
    if len(docs) > DOC_ROWS_MAX:
        out["docs_more"] = len(docs) - DOC_ROWS_MAX
    return out


def content_by_doc(records: list[dict]) -> dict[str, list[dict]]:
    """取得した（中身が届いた）記録を資料ごとに集める（印の照らし合わせ用）。"""
    out: dict[str, list[dict]] = {}
    for rec in records:
        if rec.get("kind") == KIND_CONTENT:
            out.setdefault(rec["doc"], []).append(rec)
    return out
