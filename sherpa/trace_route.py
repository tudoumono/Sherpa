"""会話トレースの経路と、運用調査の資料別の証跡。"""
from __future__ import annotations

import json
import re

from . import answer_shape, answer_sources, path_rules, tool_call_log, tool_names
from .ingest.text_kind import is_sensitive_doc_id


def _is_count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


_LINE_RANGE = re.compile(r"^\d{1,9}(-\d{1,9})?$")


def _jterm(masker, value):
    """検索語など。伏せ字では記号・素では全文。"""
    if not isinstance(value, str) or not value.strip():
        return None
    return masker.term(value) if masker.mask else value


def _jpath(masker, value):
    """資料のパス。伏せ字では記号・素ではそのまま（秘匿ファイルの名前も出す）。"""
    if not isinstance(value, str) or not value.strip():
        return None
    return masker.path(value) if masker.mask else value


def _jrange(masker, value):
    """行の範囲は数字のままで出し、シート名などを含みうる範囲は検索語と同じ扱い。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and _LINE_RANGE.match(value.strip()):
        return value.strip()
    return _jterm(masker, value)


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def calls_view(calls, masker) -> dict | None:
    """detail.calls を、伏せ字と秘匿の規則を通した出力用の形にする。順位・点数・当たり方・行の検索の形は欄があるときだけ。"""
    if not isinstance(calls, dict):
        return None
    route = []
    for r in calls.get("route") or []:
        if not isinstance(r, dict):
            continue
        out = {"role": masker.word(r.get("role"), "route_role"), "tool": masker.word(r.get("tool"), "tool"),
               "status": masker.word(r.get("status"), "call_status"), "count": _num(r.get("count")),
               "ms": _num(r.get("ms"))}
        if r.get("error"):
            out["error"] = masker.word(r.get("error"), "error")
        if r.get("query") not in (None, ""):
            out["query"] = _jterm(masker, r["query"] if isinstance(r["query"], str) else str(r["query"]))
        if r.get("range") not in (None, ""):
            out["range"] = _jrange(masker, r["range"])
        if r.get("item") not in (None, ""):
            out["item"] = masker.item(r["item"] if isinstance(r["item"], str) else str(r["item"]))
        if r.get("mode") not in (None, ""):
            out["mode"] = masker.word(r["mode"], "search_mode")
        docs = []
        for d in r.get("docs") or []:
            if not (isinstance(d, dict) and isinstance(d.get("doc"), str)):
                continue
            row = {"doc": _jpath(masker, d["doc"])}
            if d.get("range") not in (None, ""):
                row["range"] = _jrange(masker, d["range"])
            if _num(d.get("rank")) is not None:
                row["rank"] = d["rank"]
            if _num(d.get("score")) is not None:
                row["score"] = d["score"]
            if d.get("via") not in (None, ""):
                row["via"] = masker.word(d["via"], "via")
            docs.append(row)
        if docs:
            out["docs"] = docs
        for k in ("docs_omitted", "docs_hidden"):
            if _is_count(r.get(k)) and r[k] > 0:
                out[k] = r[k]
        route.append({k: v for k, v in out.items() if v is not None})
    found = []
    for r in calls.get("found") or []:
        if not (isinstance(r, dict) and isinstance(r.get("doc"), str)):
            continue
        found.append({"doc": _jpath(masker, r["doc"]), "hits": _num(r.get("hits")),
                      "lines": [x for x in r.get("lines") or [] if _is_count(x)],
                      "queries": [t for t in (_jterm(masker, q) for q in r.get("queries") or []) if t],
                      "opened": r.get("opened") is True})
    view = {"calls": _num(calls.get("calls")), "missing": _num(calls.get("missing")) or 0,
            "route": route, "found": found}
    for k in ("route_omitted", "found_more", "found_hidden", "found_hits_omitted"):
        if _is_count(calls.get(k)) and calls[k] > 0:
            view[k] = calls[k]
    if calls.get("opened_unknown"):
        view["opened_unknown"] = True
    return view


class _Projection:
    """AI 向けには検索語と台帳の自由記述を渡さない。"""

    mask = True

    @staticmethod
    def word(value, kind):
        return value if isinstance(value, str) else None

    @staticmethod
    def path(value):
        return value

    @staticmethod
    def term(value):
        return None

    item = term


def _visible(path):
    try:
        if path_rules.normalize_path(path) != path:
            return False
    except path_rules.PathRulesError:
        return False
    if not path.isprintable() or any(c in path for c in ":%?#"):
        return False
    return not any(part.casefold() in {"workspace", "users", "personal", "uploads"} or is_sensitive_doc_id(part)
                   for part in path.split("/"))


def _count(n):
    return n if type(n) is int and 0 <= n <= 999999999 else None


def _lines(value):
    if _count(value):
        value = str(value)
    if isinstance(value, str) and value.isascii() and _LINE_RANGE.fullmatch(value):
        parts = [int(x) for x in value.split("-")]
        if 0 < parts[0] <= parts[-1]:
            return [parts[0], parts[-1]]
    return None


def _append(items, value):
    if value and value not in items:
        items.append(value)


class _Evidence:
    def __init__(self):
        self.docs = {}
        self.route = []
        self.partial = False
        self.unknown = False

    def doc(self, path):
        if not _visible(path):
            self.partial = True
            return None
        if path not in self.docs:
            if len(self.docs) >= 20:
                self.partial = True
                return None
            self.docs[path] = {"doc": f"D{len(self.docs)+1}", "found": False, "ranks": [],
                               "opened": False, "ranges": [], "referenced": False, "mentioned_only": False}
        return self.docs[path]

    def references(self, answer):
        groups = [r for r in answer_sources.source_rows(answer or {}) if not r.get("anonymous")]
        for row in sorted(groups, key=lambda r: r["group"] != "回答の根拠"):
            doc = self.doc(row["path"])
            if doc:
                doc["group"] = row["group"]
                doc["referenced"] = row["group"] == "回答の根拠"
        for row in answer_shape.referenced_docs_of(answer):
            doc = self.doc(row["path"])
            if doc:
                doc["mentioned_only"] = row.get("mentioned_only", False)
                for pair in row["ranges"]:
                    if all(_count(line) for line in pair):
                        _append(doc["ranges"], pair)
                        doc["opened"] = True
                self.partial |= bool(row.get("ranges_more"))

    def step(self, row):
        tool = row.get("tool")
        if tool not in tool_names.PUBLISHED_TOOLS or tool in tool_call_log.PERSONAL_TOOLS:
            self.partial = self.unknown = True
            return
        status = row.get("status")
        if status not in ("ok", "error", "truncated"):
            status = "unknown"
            self.partial = self.unknown = True
        entry = {"tool": tool, "status": status, "docs": []}
        if row.get("mode") in ("keyword", "vector", "hybrid"):
            entry["mode"] = row["mode"]
        if _count(row.get("count")) is not None:
            entry["count"] = row["count"]
        if row.get("docs_hidden") or row.get("docs_omitted") or status == "truncated":
            self.partial = True
        for mark in ("deadline", "outer_clipped"):
            if mark in row:
                entry[mark] = row[mark]
                self.partial = True
        for item in row.get("docs", []):
            doc = self.doc(item["doc"])
            if not doc:
                continue
            target = {"doc": doc["doc"]}
            if _count(item.get("rank")):
                target["rank"] = item["rank"]
            if item.get("via") in ("keyword", "vector", "keyword_only_search"):
                target["via"] = item["via"]
            lines = _lines(item.get("range", row.get("range")))
            if lines:
                target["range"] = lines
            entry["docs"].append(target)
            if status in ("ok", "truncated"):
                if tool in tool_call_log.OPEN_TOOLS:
                    doc["opened"] = True
                    _append(doc["ranges"], lines)
                if tool in tool_call_log.FOUND_TOOLS:
                    doc["found"] = True
                    _append(doc["ranks"], target.get("rank"))
        self.route.append(entry)

    def result(self, available, missing):
        for doc in self.docs.values():
            if not doc["opened"] and self.unknown:
                doc["opened"] = None
            for key in ("ranges", "ranks"):
                if len(doc[key]) > 4:
                    self.partial = True
                    doc[key] = doc[key][:4]
        result = {"available": available, "missing": missing, "opened_unknown": self.unknown,
                  "partial": self.partial, "documents": list(self.docs.values()), "route": []}
        size = len(json.dumps(result))
        for row in self.route:
            size += len(json.dumps(row)) + 2
            if size > 7900:
                result["partial"] = True
                break
            result["route"].append(row)
        return result


def project(calls, answer):
    data = _Evidence()
    data.references(answer)
    if isinstance(answer, dict):
        data.partial |= any(answer.get(k) for k in ("referenced_docs_more", "referenced_docs_hidden",
                                                    "found_docs_more", "found_docs_hidden"))
    calls = calls if isinstance(calls, dict) else {}
    available = isinstance(calls.get("route"), list)
    missing = _count(calls.get("missing"))
    data.unknown = not available or missing != 0 or bool(calls.get("opened_unknown") or calls.get("route_omitted"))
    data.partial |= data.unknown or any(calls.get(k) for k in ("found_hidden", "found_more", "found_hits_omitted"))
    try:
        view = calls_view(calls, _Projection())
    except (TypeError, ValueError):
        data.partial = data.unknown = True
        view = {"route": [], "found": []}
    raw = calls.get("route") if available else []
    if len(raw) != len(view["route"]) or (_count(calls.get("calls")) or 0) > len(raw):
        data.partial = data.unknown = True
    for row, original in zip(view["route"], (r for r in raw if isinstance(r, dict))):
        if original.get("deadline") in ("partial", "stopped"):
            row["deadline"] = original["deadline"]
        if original.get("outer_clipped") is True:
            row["outer_clipped"] = True
        if original.get("detail_dropped"):
            data.partial = data.unknown = True
        data.step(row)
    for row in view["found"]:
        doc = data.doc(row["doc"])
        if doc:
            doc["found"] = True
            doc["opened"] |= row["opened"]
    for row in answer_shape.found_docs_of(answer):
        doc = data.doc(row["path"])
        if doc:
            doc["found"] = True
    return data.result(available, missing), {doc["doc"]: path for path, doc in data.docs.items()}


def evidence(calls, answer) -> dict:
    """回答内だけで有効な資料番号で調査経路を返す。"""
    return project(calls, answer)[0]


def mapping(calls, answer) -> dict[str, str]:
    """管理者表示専用。返却前に対象の閲覧範囲を照合する。"""
    return project(calls, answer)[1]
