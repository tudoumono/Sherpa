"""保守評価の原本位置と、保存した回答の主張・本文中の出典を照合する。"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from sherpa import citation_marks

_LINE = re.compile(r"(?:行|L)?(\d{1,9})(?:[-–〜]L?(\d{1,9}))?(?:行目?)?")
_PARAGRAPH = re.compile(r"(?:段落|paragraph)\s*(\d{1,9})|第?(\d{1,9})段落")
_CELL = re.compile(r"(?:シート「([^」]+)」\s*|([^!]+)!)([A-Za-z]+\d+(?::[A-Za-z]+\d+)?)")
_EXCLUDED = ("other_generation", "superseded")
_SENTENCE = re.compile(r"[^。｡\r\n\u2028\u2029]+")


def _same_location(loc: str, at: dict) -> bool:
    """原本の位置が同一のときだけ一致。行と段落、シートとセル範囲を混同しない。"""
    if at["type"] == "line":
        m = _LINE.fullmatch(loc)
        return bool(m and int(m[1]) == at["start"] and int(m[2] or m[1]) == at.get("end", at["start"]))
    if at["type"] == "paragraph":
        m = _PARAGRAPH.fullmatch(loc)
        return bool(m and int(m[1] or m[2]) == at["index"])
    if at["type"] == "cell":
        m = _CELL.fullmatch(loc)
        return bool(m and (m[1] or m[2]) == at["sheet"] and m[3].upper() == at["range"])
    return False


def _reference(mark: dict) -> tuple[str, str]:
    raw = mark.get("raw") or mark.get("ref") or ""
    name, _, loc = raw.strip().replace("#L", ":L").partition(":")
    return (mark.get("doc") or name).replace("\\", "/").removeprefix("./"), (mark.get("loc") or loc).strip()


def sentences(text: str) -> tuple[str, ...]:
    """句点・行を境界にする。値、識別子、否定の位置を保つ。"""
    units = (unicodedata.normalize("NFKC", s) for s in _SENTENCE.findall(text))
    parts = (re.sub(r"^\s*[-*・]\s+", "", s) for s in units)
    return tuple(" ".join(s.split()) for s in parts if s.strip())


@dataclass
class Observations:
    text: list[str] = field(default_factory=list)
    supports: dict = field(default_factory=lambda: defaultdict(list))
    unknown: set = field(default_factory=set)
    named: set = field(default_factory=set)
    located: set = field(default_factory=set)
    excluded: dict = field(default_factory=lambda: {role: set() for role in _EXCLUDED})
    other_top: bool = False
    unresolved: bool = False
    unverified: set[str] = field(default_factory=set)


def _references(q: dict) -> dict[str, list[dict]]:
    by_path = defaultdict(list)
    for ev in q["gold"]["evidence"]:
        path = ev["path"]
        for form in {path, path.removeprefix(q["registered_dir"] + "/")}:
            by_path[form].append(ev)
    return by_path


def _comparison(q: dict, text, eid: str) -> bool:
    """旧版・別世代は、正解のその主張が明示的に要求した箇所だけに限る。"""
    return any(sentences(c["text"]) == text and any(eid in group for group in c["supported_by"])
               for c in q["gold"]["claims"])


def _record(obs: Observations, q, paths, marks, text=None) -> set[str]:
    """同一の主張か本文の同一の文に付いた出典の集合。"""
    located = set()
    for mark in marks:
        path, loc = _reference(mark)
        top = path.removeprefix(q["registered_dir"] + "/").partition("/")[0]
        other_top = q.get("as_of") and top in q["top_folders"] and top != q["as_of"]
        for ev in paths.get(path, []):
            eid = ev["id"]
            obs.named.add(eid)
            if ev["role"] in _EXCLUDED:
                if text is None and eid in obs.located and (not loc or _same_location(loc, ev["at"])):
                    other_top = False
                    continue
                if not (_comparison(q, text, eid) and _same_location(loc, ev["at"])):
                    obs.excluded[ev["role"]].add(eid)
                    continue
                other_top = False
            if eid in obs.unverified or ("state" in mark and mark["state"] != citation_marks.DOC_READ):
                obs.unresolved = True
            elif _same_location(loc, ev["at"]):
                located.add(eid)
        if other_top:
            obs.other_top = True
    obs.located.update(located)
    return located


def _body_units(body: str, marks: list[dict]):
    """出典の印を取り除き、同じ文にある印だけを返す。"""
    by_start = {m["at"][0]: m for m in marks if m.get("source") == "inline" and m.get("at")}
    positions = sorted(by_start)
    for match in _SENTENCE.finditer(body):
        start, end = match.span()
        refs, pieces = [], []
        for pos in positions:
            if start <= pos < end:
                mark = by_start[pos]
                stop = mark["at"][1]
                if stop <= end and body[pos:stop].strip("`") == (mark.get("ref") or mark.get("raw")):
                    pieces.append(body[start:pos])
                    start = stop
                    refs.append(mark)
        for text in sentences("".join(pieces) + body[start:end]):
            yield text, refs


def observe(q: dict, answer: dict, body: str) -> Observations:
    paths = _references(q)
    obs = Observations()
    for row in answer.get("source_rows") or []:
        if row.get("group") not in ("回答の根拠", "その他の参考資料") or row.get("reason") == "検索結果に本文の一部":
            path, _ = _reference({"raw": row.get("path")})
            obs.unverified.update(e["id"] for e in paths.get(path, []))
    claims = (answer.get("data") or {}).get("claims") or []
    citations = answer.get("citations") or {}
    for doc in citations.get("docs") or []:
        if doc.get("content_kind") == "snippet":
            path, _ = _reference(doc)
            obs.unverified.update(e["id"] for e in paths.get(path, []))
    marks = citations.get("marks")
    if marks is None:
        index = defaultdict(list)
        for path in paths:
            index[PurePosixPath(path).name].append(path)
        marks = citation_marks.claim_marks(claims) + citation_marks.inline_marks(body, index)
    grouped = defaultdict(list)
    for mark in marks:
        if mark.get("source") == "claim":
            grouped[mark.get("claim_index")].append(mark)
    structured = set()
    for index, claim in enumerate(claims):
        text = sentences(claim.get("text") or "")
        structured.add(text)
        located = _record(obs, q, paths, grouped[index], text)
        if claim.get("status") == "confirmed":
            obs.supports[text].append(located)
        elif claim.get("status") == "unknown" and claim.get("reason_code") == "not_found_in_scope":
            obs.unknown.add(text)
    for text, refs in _body_units(body, marks):
        obs.text.append(text)
        located = _record(obs, q, paths, refs, (text,))
        if (text,) not in structured and located:
            obs.supports[(text,)].append(located)
    sources = [*(answer.get("sources") or []), *(answer.get("referenced_docs") or [])]
    for source in sources:
        name = (source.get("path") or source.get("doc_id")) if isinstance(source, dict) else source
        if isinstance(name, str):
            _record(obs, q, paths, [{"raw": name}])
    _record(obs, q, paths, [m for m in marks if m.get("source") == "block"])
    return obs
