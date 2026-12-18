"""`sherpa/folder_tree.py::build` の出力の固定のケース（一覧の台帳を偽物にし、戻り値の全体と一覧・除外の問い合わせを記録する）。"""
from __future__ import annotations


def _folder_tree():
    from sherpa import folder_tree
    return folder_tree


def targets():
    return [_folder_tree()]


def _row(name, branch="docs", state="ready", doctype="設計書"):
    return {"name": name, "branch": branch, "doctype": doctype, "state": state}


class _Rules:
    """管理者の除外の偽物（前方一致で除外し、問い合わせの順を記録する）。"""

    def __init__(self, prefixes, calls):
        self.prefixes, self.calls = prefixes, calls

    def excluded(self, rel):
        self.calls.append(rel)
        return any(rel == p or rel.startswith(p + "/") for p in self.prefixes)


def _run(rows, args=None, *, ledger_at=None, excluded=None, **kw):
    def case(tmp):
        ft = _folder_tree()
        calls: list = []
        rule_calls: list = []
        from sherpa import scope_sel
        kw.setdefault("scope_paths", scope_sel.ALL)  # 指定なしは全体（明示）として流す

        def listing(world, *, deadline=None, prefixes=None):
            calls.append({"world": world, "deadline": deadline, "prefixes": prefixes})
            return ft.doc_ledger.Listing(rows=list(rows), ledger_at=ledger_at)

        original = ft.doc_ledger.listing_documents
        ft.doc_ledger.listing_documents = listing
        try:
            rules = _Rules(excluded, rule_calls) if excluded is not None else None
            result = ft.build("w1", args, rules=rules, **kw)
        finally:
            ft.doc_ledger.listing_documents = original
        return {"result": result, "listing_calls": calls, "excluded_calls": rule_calls}
    return case


_SAMPLE = [_row(n) for n in ("top/a/f1.md", "top/a/f2.md", "top/a/deep/f3.md", "top/a/deep/deeper/f4.md",
                             "top/b/f5.md", "other/f6.md", "loose.md", "日本語/資料/f7.md")]
_MIXED = [
    _row("sys/src/a.cbl", branch="source"), _row("sys/src/b.cbl", branch="source", state="partial"),
    _row("sys/doc/x.md"), _row("sys/doc/y.md", state="partial"),
    _row("sys/doc/z.md", branch=None, doctype=None, state="unknown"),
    _row("sys/src/u.cbl", branch=None, doctype=None, state="unknown"),
    _row("sys/hidden/h.md"), _row("sys/hidden/sub/h2.md"), _row("other/o.md", doctype=None, state="unknown"),
    {"name": ""}, {"branch": "docs"},
]
_MANY = [_row(f"r/d{i:03d}/f.md") for i in range(520)]
_WIDE = [_row(f"長いフォルダの名前_{i:02d}/中/f.md") for i in range(12)]

CASES = {
    "defaults": _run(_SAMPLE, {}),
    "args_none": _run(_SAMPLE, None),
    "depth_one": _run(_SAMPLE, {"depth": 1}),
    "depth_bad_and_clamped": _run(_SAMPLE, {"depth": "x"}),
    "depth_over_max": _run(_SAMPLE, {"depth": 99}),
    "depth_two_marks_truncated": _run(_SAMPLE, {"depth": "2"}),
    "prefix_rebases": _run(_SAMPLE, {"path_prefix": " /top/ ", "depth": 1}, deadline=12.5),
    "prefix_no_match": _run(_SAMPLE, {"path_prefix": "nothing"}),
    "prefix_and_scope": _run(_SAMPLE, {"path_prefix": "top"}, scope_paths=["top/a", "other", " top/a "]),
    "scope_only": _run(_SAMPLE, {}, scope_paths=["top/a/deep", "日本語"]),
    "scope_empty_list": _run(_SAMPLE, {}, scope_paths=["", " "]),
    "ledger_at_and_notices": _run(_MIXED, {}, ledger_at="2001-02-03T04:05:06+00:00"),
    "rules_exclude": _run(_MIXED, {}, excluded=["sys/hidden", "other"]),
    "rules_with_scope_and_prefix": _run(_MIXED, {"path_prefix": "sys"}, scope_paths=["sys/doc", "sys/hidden"],
                                        excluded=["sys/hidden/sub"]),
    "rules_with_prefix_only": _run(_MIXED, {"path_prefix": "sys"}, excluded=["sys/hidden"]),
    "partial_directly_under_prefix": _run([_row("sys/p.md", state="partial"), _row("sys/d/q.md", state="partial"),
                                           _row("r.md", state="partial")], {"path_prefix": "sys"}),
    "layer_code": _run(_MIXED, {}, layer="code"),
    "layer_docs_with_prefix": _run(_MIXED, {"path_prefix": "sys/src"}, layer="docs"),
    "offset_middle": _run(_SAMPLE, {"offset": 2}),
    "offset_bad": _run(_SAMPLE, {"offset": "x"}),
    "offset_negative": _run(_SAMPLE, {"offset": -3}),
    "offset_past_end": _run(_SAMPLE, {"offset": 50}),
    "safety_valve": _run(_MANY, {"depth": 2}),
    "safety_valve_second_page": _run(_MANY, {"depth": 2, "offset": 500}),
    "byte_budget_cuts": _run(_WIDE, {"depth": 1}, tool_result_max_bytes=900),
    "byte_budget_exact_edge": _run(_WIDE, {"depth": 1}, tool_result_max_bytes=1022),
    "byte_budget_edge_minus_one": _run(_WIDE, {"depth": 1}, tool_result_max_bytes=1021),
    "byte_budget_second_page": _run(_WIDE, {"depth": 1, "offset": 4}, tool_result_max_bytes=900),
    "byte_budget_tiny_still_advances": _run(_WIDE, {}, tool_result_max_bytes=1),
    "byte_budget_zero_default_not_used": _run(_WIDE, {}, tool_result_max_bytes=0),
}
