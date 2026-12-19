"""本文の印と取得の記録の照らし合わせ: 回答の中の印（資料のパスと位置）を拾い、資料に解き、取得の記録と照らし合わせた状態を、
回答の `citations` として残す。照らし合わせは資料の単位だけ（位置は解かずに生の文字を残す）。本文・出典・根拠は変えない。
設計: docs/design/codex.md「出典の記録（citations）」

印の出どころ: 本文のインラインコード（`` `パス:位置` ``）と範囲の中のパス（`inline`）・「参照した資料:」の欄の行（位置の無い印として読む・`block`）・
出力の形 v2 の主張の `evidence_refs`（`claim`）。コードブロックの中は拾わない。
"""
from __future__ import annotations

import logging
import re

from . import retrieval_ledger as RL

_log = logging.getLogger("sherpa")

MARKS_MAX = 200  # 資料に解いて照らし合わせる印の上限（超えた分は解かずに `marks_more` の件数）
REF_MAX_LEN = 200
DOC_READ, FOUND_ONLY, NO_RECORD, UNKNOWN = "doc_read", "found_only", "no_record", "unknown"
UNRESOLVED, AMBIGUOUS, OUT_OF_SCOPE, SENSITIVE = "unresolved", "ambiguous", "out_of_scope", "sensitive"
ADOPTING = (DOC_READ,)  # 印があり中身が届いた資料（採用）
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_REF_POS_RE = re.compile(r"^(?P<path>.+?\.[A-Za-z][A-Za-z0-9]{0,15})(?::(?P<pos>\S.*))?$")
_PATH_TAIL_RE = re.compile(r":[^\s。]+(?:[,、，]\s*\d[^\s,、，。]*)*")  # 本文のパスの後ろの位置（区切りで続く数字までまとめて取る）
_BULLET_OR_ROW_RE = re.compile(r"^\s*(?:[-*・+|]|\d{1,9}[.)])")
_SENTENCE_END = "。！？!?"


def _split_ref(text: str) -> tuple[str, str | None]:
    """`パス:位置` を (パス, 位置) にする。位置が無ければ None。"""
    m = _REF_POS_RE.match(text.strip())
    if not m:
        return text.strip(), None
    return m.group("path"), (m.group("pos") or None)


def _with_loc(mk: dict, pos: str | None) -> dict:
    """印に位置の文字を解かずにそのまま `loc`（200 文字まで）として付ける。位置が無ければ None。"""
    return {**mk, "loc": pos.strip()[:REF_MAX_LEN] if pos and pos.strip() else None}


def _claim_span(body: str, start: int, end: int) -> list[int]:
    """印が付いた文・箇条・表の行の文字の位置（印の終わりまで）。"""
    line_start = body.rfind("\n", 0, start) + 1
    if _BULLET_OR_ROW_RE.match(body[line_start:start]):
        return [line_start, end]
    before = body[line_start:start].rstrip()
    if before and before[-1] in _SENTENCE_END:
        before = before[:-1]
    cut = max(before.rfind(c) for c in _SENTENCE_END)
    return [line_start + cut + 1 if cut >= 0 else line_start, end]


def inline_marks(body: str, index: dict, name_index: dict | None = None) -> list[dict]:
    """本文のインラインコードの中の資料の指定（資料らしい名前だけ）と、範囲の中のパス（後ろの `:行` も）を位置つきで拾う。コードブロックの中は拾わない。
    `index` は範囲の名前の索引（パスの照らし合わせ）、`name_index` は層に絞った名前の索引（資料らしい名前か・省略時は `index`）。"""
    from .providers.codex.citations import (
        _EXT_END_RE,
        _PATH_AFTER_BAD,
        _PATH_BEFORE_BAD,
        code_block_lines,
        index_paths,
        plausible_doc_tokens,
    )
    paths = index_paths(index)
    lines = (body or "").split("\n")
    text = "\n".join(" " * len(ln) if code else ln for ln, code in zip(lines, code_block_lines(lines)))
    found: list[tuple[int, int, str]] = []
    taken: list[tuple[int, int]] = []
    spans = []
    for m in _CODE_SPAN_RE.finditer(text):
        inner = m.group(1).strip()
        path, _pos = _split_ref(inner)
        if "://" not in inner and _EXT_END_RE.search(path):
            spans.append((m, inner, path))
    plausible = set(plausible_doc_tokens([p for _m, _i, p in spans], index if name_index is None else name_index))  # 索引の走査は 1 回だけ
    for m, inner, path in spans:
        if path not in plausible:
            continue
        found.append((m.start(), m.end(), inner))
        taken.append((m.start(), m.end()))
    for path in paths:
        if "/" not in path or path not in text:
            continue
        for m in re.finditer(re.escape(path), text):
            if any(a <= m.start() < b for a, b in taken):
                continue
            before = text[m.start() - 1] if m.start() else ""
            if (before and _PATH_BEFORE_BAD.match(before)) or _PATH_AFTER_BAD.match(text, m.end()):  # 本文の名前の拾い方と同じ境界
                continue
            tail = _PATH_TAIL_RE.match(text, m.end())
            end = tail.end() if tail else m.end()
            found.append((m.start(), end, text[m.start():end]))
    out = []
    for start, end, raw in sorted(found):
        out.append({"source": "inline", "raw": raw, "at": [start, end], "claim": _claim_span(body, start, end)})
    return out


def block_marks(groups) -> list[dict]:
    """「参照した資料:」の欄の行（候補群）を位置の無い印として読む（行の指定があれば位置にする）。"""
    out = []
    for g in groups or []:
        if isinstance(g, str) or not g:
            continue
        parts = [sub for sub in g[1:] if sub]   # 個人ファイルを外して空になった片は除く
        first = next((sub for sub in [g[0], *parts] if sub), None)
        if first is None:
            continue
        out.append({"source": "block", "raw": str(first[0]), "groups": [g[0], *parts]})
    return out


def claim_marks(claims) -> list[dict]:
    """出力の形 v2 の主張の `evidence_refs` を印にする。"""
    out = []
    for i, c in enumerate(claims or []):
        refs = c.get("evidence_refs") if isinstance(c, dict) else None
        for r in refs if isinstance(refs, list) else []:
            if isinstance(r, str) and r.strip():
                out.append({"source": "claim", "raw": r.strip(), "claim_index": i})
    return out


_CLASS_STATE = {"ambiguous": AMBIGUOUS, "out_of_scope": OUT_OF_SCOPE, "sensitive": SENSITIVE}


def _resolve_marks(marks: list[dict], world: str, scope_paths, layer, *, limit=None, index=None, known=None, st=None,
                   scope_idx=None, walked=None) -> tuple[list[dict], int]:
    """印を資料に解く。欄の 1 行は今の出典と同じ採り方（行全体の候補で決まればそれだけ・決まらなければ区切った各片）で、先に片の単位に分ける。
    片ごとに 1 つの印を作り（解けない片も `doc=None` と理由つきで残す）、位置はその片から取る。`limit` は片の単位で数え、上限の外の片は解かない。
    戻り値は (解いた印, 上限で省いた片の数)。"""
    from .providers.codex import citations, personal_tools
    from .providers.codex.citations import UNVERIFIED_PATH_MAX_LEN, doc_key
    walked = walked if walked is not None else citations.name_walker(world, scope_paths, layer)
    # 対応表の入力は表示用に切られうるので、切られうる長さの入力は使わない（元の候補で解き直す）
    known_map = {doc_key(m["input"], world): (doc_key(m.get("doc_id"), world), m.get("class")) for m in known or []
                 if m.get("input") and len(m["input"]) < UNVERIFIED_PATH_MAX_LEN and doc_key(m["input"], world)}

    def _detail(groups):
        detail = citations.resolve_referenced_docs_detail([groups], world, scope_paths, layer, index=index, walked=walked)
        return personal_tools.drop_shadowed(st, detail) if st is not None else detail

    def _lookup(sub):
        for c in sub:
            key = doc_key(c, world)
            if key and key in known_map:
                return known_map[key]
        return None

    def _resolve_sub(sub):
        hit = _lookup(sub)
        if hit is not None:
            return hit
        d = _detail([sub])
        if d["verified"]:
            return doc_key(d["verified"][0], world), None
        return None, (d["mappings"][-1]["class"] if d["mappings"] else "hidden")

    def _units(group, within: bool) -> list[tuple]:
        """欄の 1 行を片の単位 (片, 行全体か, 先に解いた結果) に分ける。上限の外（`within` が偽）の行は解かずに分ける。"""
        whole, parts = group[0], group[1:]
        if not parts or any(len(c) >= UNVERIFIED_PATH_MAX_LEN for sub in group for c in sub):
            return [(whole, True, None)] if whole else []   # 対応表で使えない長さの片がある行は分割しない
        if whole:
            hit = _lookup(whole) if known_map else (_resolve_sub(whole) if within else None)
            if hit is not None and hit[0]:
                return [(whole, True, hit)]
        return [(sub, False, None) for sub in parts]

    def _unresolved(mk, cls, raw=None):
        return {**mk, **({"raw": raw} if raw is not None else {}), "doc": None, "state": _CLASS_STATE.get(cls, UNRESOLVED),
                **({"raw": ""} if cls == "hidden" else {})}

    def _inline(mk, path):
        _kept, outside = citations.screen_by_layer([path], world, layer)
        if outside:
            return [{**mk, "state": OUT_OF_SCOPE, "doc": None}]
        if scope_idx is not None and citations.same_name_ambiguous(path, scope_idx):
            return [{**mk, "state": AMBIGUOUS, "doc": None}]
        detail = _detail([[path]])
        if detail["verified"]:
            return [{**mk, "doc": doc_key(d, world)} for d in detail["verified"]]
        return [_unresolved(mk, detail["mappings"][-1]["class"] if detail["mappings"] else "hidden")]

    out: list[dict] = []
    more = 0
    for mk in marks:
        group = mk.pop("groups", None)
        path, pos = _split_ref(mk["raw"])
        mk = _with_loc(mk, pos)
        if group is None:
            if limit is not None and len(out) >= limit:
                more += 1
                continue
            got = _inline(mk, path)
            room = len(got) if limit is None else limit - len(out)
            out += got[:room]
            more += len(got) - len(got[:room])
            continue
        for sub, whole, pre in _units(group, limit is None or len(out) < limit):
            if limit is not None and len(out) >= limit:
                more += 1
                continue
            doc, cls = pre if pre is not None else _resolve_sub(sub)
            piece = mk if whole else {**_with_loc(mk, _split_ref(str(sub[0]))[1]), "raw": str(sub[0])}
            if doc and citations.screen_by_layer([doc], world, layer)[1]:  # 本文の印と同じ層の確かめ
                out.append({**piece, "doc": None, "state": OUT_OF_SCOPE})
            else:
                out.append({**piece, "doc": doc} if doc else _unresolved(piece, cls))
    return out, more


def resolve(marks: list[dict], world: str, scope_paths, layer, index=None, known=None, st=None,
            scope_idx=None, walked=None) -> list[dict]:
    """印を資料に解く（今の参照の確かめと同じ・実在・範囲・層・秘匿・`st` があれば読んだ個人ファイルと同じ名前の共有資料を外す）。解けなければ状態を付ける。
    欄の 1 行に資料が複数並ぶときは片ごとの印に分け、位置はその片から取る。`known` は先に済んだ参照の確かめの対応付け（`mappings`・原本の木を歩き直さない）。
    `scope_idx`（範囲の名前の索引）があれば、ファイル名だけの本文の印は今の出典と同じ同名の判定（`same_name_ambiguous`）を先に通す。"""
    return _resolve_marks(marks, world, scope_paths, layer, index=index, known=known, st=st, scope_idx=scope_idx,
                          walked=walked)[0]


def resolve_capped(marks: list[dict], limit: int, world: str, scope_paths, layer, **kw) -> tuple[list[dict], int]:
    """`resolve` と同じに解き、欄の行を片に分けた後の印の数で上限 `limit` を数える（上限の外の片は解かない）。戻り値は (解いた印, 省いた印の数)。"""
    return _resolve_marks(marks, world, scope_paths, layer, limit=limit, **kw)


def match(marks: list[dict], records: list[dict], record_complete: bool) -> None:
    """解けた印を取得の記録と資料の単位で照らし合わせ、状態を付ける（行の単位では照らさない）。
    中身が届いた資料は `doc_read`。届いていなければ、記録が欠けているときは `unknown`・そろっていれば `found_only`／`no_record`。"""
    content = RL.content_by_doc(records)
    named = {r["doc"] for r in records}
    for mk in marks:
        if "state" in mk:
            continue
        if mk["doc"] in content:
            mk["state"] = DOC_READ
        else:
            mk["state"] = UNKNOWN if not record_complete else (FOUND_ONLY if mk["doc"] in named else NO_RECORD)


def ledger_for_turn(st) -> tuple[list[dict], list[str]]:
    """ターンの道具の記録を 1 件ずつの記録にそろえる。戻り値は (記録, 欠けの理由)。
    シェルで取得した分は記録しないので、シェルでコマンドを動かしたターンは欠けにする。"""
    records, incomplete = RL.records_from_calls(st.call_log, trusted=st.codex_home is not None)
    if st._tool_use.parent_shell_events:
        incomplete.append(RL.INCOMPLETE_SHELL)
    return records, incomplete


def build(marks: list[dict], records: list[dict], incomplete, marks_more: int = 0) -> dict | None:
    """印と記録から回答の `citations` を作る（印が無く記録も無ければ None）。"""
    ledger = RL.build(records, incomplete)
    match(marks, records, ledger["record_complete"])
    adopted = {m["doc"] for m in marks if m.get("state") in ADOPTING}
    kinds = {}
    for rec in records:
        if rec.get("kind") == RL.KIND_CONTENT:
            if rec.get("tool") in RL.ROW_DOCS_TOOLS:
                kinds.setdefault(rec["doc"], "snippet")
            else:
                kinds[rec["doc"]] = "read"
    by_doc: dict[str, list[int]] = {}
    shown = []
    for i, mk in enumerate(marks):
        row = {"i": i, "source": mk["source"], "ref": mk["raw"][:REF_MAX_LEN], "doc": mk.get("doc"), "state": mk["state"]}
        for key in ("loc", "at", "claim", "claim_index"):
            if mk.get(key) is not None:
                row[key] = mk[key]
        shown.append(row)
        if mk.get("doc"):
            by_doc.setdefault(mk["doc"], []).append(i)
    for d in ledger["docs"]:
        if d["doc"] in kinds:
            d["content_kind"] = kinds[d["doc"]]
        if d["doc"] in adopted:
            d["tier"] = RL.TIER_ADOPTED
        d["marks"] = by_doc.get(d["doc"], [])
    payload = {**ledger, "marks": shown}
    if marks_more:
        payload["marks_more"] = marks_more
    return payload if (marks or ledger["docs"]) else None


def add_read_results(cit: dict, calls) -> None:
    """読み取りの失敗とページ画像の取得を記録する。画像の生成は本文の取得や画像の入力には数えない。"""
    from .tool_call_log import OPEN_TOOLS
    results = {}
    for row in calls.rows:
        if row.get("tool") not in OPEN_TOOLS:
            continue
        image = row["tool"] == "pdf_page_image" and row.get("status") == "ok"
        if not image and row.get("status") != "error":
            continue
        for item in row.get("docs") or []:
            path = item.get("doc") if isinstance(item, dict) else None
            if not isinstance(path, str) or len(path) >= RL.CLIPPED_NAME_LEN or RL.doc_key(path) != path:
                continue
            if path not in results and len(results) >= RL.DOC_ROWS_MAX:
                cit["docs_more"] = cit.get("docs_more", 0) + 1
                continue
            doc = results.setdefault(path, {"doc": path, "loc": []})
            if image:
                doc["image"] = True
                loc = item.get("range")
                if isinstance(loc, str) and re.fullmatch(r"ページ [1-9]\d* の画像", loc) and loc not in doc["loc"] and len(doc["loc"]) < RL.RANGES_MAX:
                    doc["loc"].append(loc)
            else:
                doc["failed"] = True
    if results:
        cit["read_results"] = list(results.values())


def for_turn(ctx, st, layer, body: str, groups, claims, known=None, indexes=None) -> dict | None:
    """回答の印を拾い、資料に解き、ターンの取得の記録と照らし合わせて、回答の `citations` を作る（例外は投げない・失敗したら None）。
    `groups` は回答の「参照した資料:」の欄の行だけ（計画書の結論・道具の読みは渡さない）。`indexes` は今の出典が作った名前の索引（あれば使い回す）。
    ① 取得の記録をそろえる ② 本文・欄・主張から印を拾う ③ 資料に解く ④ 記録と照らし合わせて状態を付ける"""
    try:
        records, incomplete = ledger_for_turn(st)
        from .providers.codex.citations import scope_name_indexes
        scope_idx, name_idx = indexes if indexes else (None, None)
        if name_idx is None and any(c in (body or "") for c in "`/"):
            scope_idx, name_idx = scope_name_indexes(ctx.world, st.sp, layer)
        marks = inline_marks(body, scope_idx or {}, name_idx or {}) + block_marks(groups) + claim_marks(claims)
        if marks and name_idx is None:
            scope_idx, name_idx = scope_name_indexes(ctx.world, st.sp, layer)  # 空の索引も 1 ターン 1 回だけ作って共有する
        marks, marks_more = resolve_capped(marks, MARKS_MAX, ctx.world, st.sp, layer, index=name_idx, known=known, st=st,
                                           scope_idx=scope_idx)
        cit = build(marks, records, incomplete, marks_more=marks_more)
        if st.call_log is not None and st.codex_home is not None:
            if cit is None:
                cit = {**RL.build([], incomplete), "marks": []}
            add_read_results(cit, st.call_log)
        return cit if cit and (cit["docs"] or cit["marks"] or cit.get("read_results")) else None
    except Exception as exc:
        _log.warning("citation marks failed: %s", type(exc).__name__)
        return None
