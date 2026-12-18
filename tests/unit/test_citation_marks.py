"""出典の記録（`citation_marks`）: 回答の本文の印を拾って資料に解き、道具の取得の記録と照らし合わせた状態を `citations` に残す。
出典（`sources`）と根拠（`sources_verified`）の決め方は変えない。`citations` は会話の持ち主だけの内部の欄で、外へ出る経路には載らない。
"""
from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import _call_facts_fake  # noqa: E402
import test_codex_workspace_authoring as H  # noqa: E402
from sherpa import citation_marks as CM  # noqa: E402
from sherpa import documents  # noqa: E402
from sherpa import retrieval_ledger as R  # noqa: E402
from sherpa import scope_sel  # noqa: E402
from sherpa.providers.codex import citations as C  # noqa: E402

_SRC = "4期/03_開発/01_ソース/TAXCALC.cbl"
_SPEC = H._DOC   # 4期/02_設計/01_基本設計/税計算仕様書.md
_LAW = H._DOC2   # 4期/01_標準/消費税法.md


def _read_row(doc: str, r: str) -> dict:
    return {"tool": "read_doc", "facts": {"read": [doc], "got": [{"doc": doc, "r": r}]}, "docs": [{"doc": doc, "range": r}]}


def _turn(tmp_path, monkeypatch, body: str, uid: str) -> dict:
    H._install_codex(tmp_path, monkeypatch, H._PY + body)
    events = list(H.A.CodexProvider().run(H._ctx(uid, H._make_sources, "qa")))
    return H._result_env(events)


def _states(env) -> dict:
    return {(m["source"], m.get("doc")): m["state"] for m in env["citations"]["marks"]}


def _st(**kw):
    base = dict(sp=scope_sel.ALL, call_log=None, codex_home="/x", _tool_use=SimpleNamespace(parent_shell_events=0),
                _personal=SimpleNamespace(read_rels=[], world="v1"), _mcp_read_docs=[])
    return SimpleNamespace(**{**base, **kw})


# ===== 1 ターンの記録（出典と根拠は変えない） =====

def test_listed_but_never_opened_doc_is_recorded_as_no_record_and_the_grounding_is_unchanged(tmp_path, monkeypatch):
    answer = f"税率は 10% と定める。\n\n参照した資料:\n- {_SPEC}\n- {_LAW}"
    env = _turn(tmp_path, monkeypatch, _call_facts_fake.snippet([_read_row(_SPEC, "1-20")]) + H._msg(answer), "u-cr1")
    assert _states(env) == {("block", _SPEC): CM.DOC_READ, ("block", _LAW): CM.NO_RECORD}   # 位置の無い印は当たりにしない
    assert env["citations"]["record_complete"] is True
    assert env["sources_verified"] == sorted([_SPEC, _LAW])   # 根拠の決め方は今のまま


def test_inline_marks_record_their_lines_state_and_claim(tmp_path, monkeypatch):
    answer = (f"税額は COMPUTE 文で求める `{_SRC}:7`。\n別の行の記述もある `{_SRC}:1`。\n\n"
              f"参照した資料:\n- {_SRC}")
    env = _turn(tmp_path, monkeypatch, _call_facts_fake.snippet([_read_row(_SRC, "6-8")]) + H._msg(answer), "u-cr2")
    inline = [m for m in env["citations"]["marks"] if m["source"] == "inline"]
    assert [(m["loc"], m["state"]) for m in inline] == [("7", CM.DOC_READ), ("1", CM.DOC_READ)]   # 位置は解かずに残すだけ
    assert env["headline"][inline[0]["claim"][0]:inline[0]["claim"][1]].startswith("税額は COMPUTE 文で求める")
    (doc,) = [d for d in env["citations"]["docs"] if d["doc"] == _SRC]
    assert (doc["tier"], doc["read"], doc["via"]) == ("adopted", [[6, 8]], ["tool"])


def test_turn_that_ran_shell_commands_is_an_incomplete_record(tmp_path, monkeypatch):
    lines = documents.resolve(_SRC, "v1").read_text(encoding="utf-8").splitlines()[4:8]
    shell = H._emit({"type": "item.completed", "item": {"id": "cmd1", "type": "command_execution", "command": f"sed -n 5,8p {_SRC}",
                                                        "aggregated_output": "\n".join(lines) + "\n", "exit_code": 0, "status": "completed"}})
    env = _turn(tmp_path, monkeypatch, shell + H._msg(f"計算式は税額 = 課税対象額 × 税率 `{_SRC}:6-7`。"), "u-cr3")
    assert env["citations"]["record_complete"] is False and R.INCOMPLETE_SHELL in env["citations"]["incomplete"]
    assert _states(env) == {("inline", _SRC): CM.UNKNOWN}   # シェルの分は記録しないので「開いていない」と断定しない


def test_conclusion_paths_not_written_in_the_answer_are_not_marks(tmp_path, monkeypatch):
    from sherpa.providers.codex import plan_ledger
    monkeypatch.setattr(plan_ledger, "conclusion_text", lambda st: f"結論の根拠は `{_LAW}` にある。")
    env = _turn(tmp_path, monkeypatch, _call_facts_fake.snippet([_read_row(_SPEC, "1-20")]) + H._msg("結論をまとめました。"),
                "u-cr4")
    assert env["citations"]["marks"] == []


# ===== 印の拾い方・解き方（今の出典と同じ判定） =====

def test_path_next_to_japanese_text_is_still_a_mark():
    index = {"a.cbl": ["src/a.cbl"], "b.cbl": ["src/b.cbl"]}
    assert [m["raw"] for m in CM.inline_marks("`src/a.cbl` と src/b.cblを比較した。", index)] == ["src/a.cbl", "src/b.cbl"]


def test_marks_resolve_only_inside_the_selected_scope():
    def states(sp):
        marks = CM.resolve([{"source": "inline", "raw": f"{_SRC}:7"}, {"source": "inline", "raw": "TAXCALC.cbl"}], "v1", sp, "both")
        return [(m.get("doc"), m.get("state")) for m in marks]
    assert states(scope_sel.ALL) == [(_SRC, None), (_SRC, None)]
    assert states(["4期/03_開発"]) == [(_SRC, None), (_SRC, None)]
    for sp in ([], ["4期/01_標準"]):   # 未選択・範囲の外は資料に解かない
        assert all(doc is None and state in (CM.OUT_OF_SCOPE, CM.UNRESOLVED) for doc, state in states(sp))


def test_bare_file_name_mark_with_same_named_docs_is_ambiguous(monkeypatch, tmp_path):
    from sherpa import tool_call_log as T
    from sherpa import worlds
    root = tmp_path / "kb"
    (root / "sub").mkdir(parents=True)
    for rel in ("a.md", "sub/a.md"):
        (root / rel).write_text("# 見出し\n本文の行です\n", encoding="utf-8")
    monkeypatch.setattr(worlds, "_fixtures", lambda: False)
    monkeypatch.setattr(worlds, "world_dir", lambda w: root)
    merged = T.MergedCallLog()
    merged.rows = [{"v": 1, "turn": "t", "proc": 1, "seq": 1, "call_id": "1:1", "ts": 1.0, "tool": "read_doc", "status": "ok",
                    "role": "parent", "facts": {"read": ["sub/a.md"], "got": [{"doc": "sub/a.md", "r": "1-2"}]}}]
    st = _st(call_log=merged, _personal=SimpleNamespace(read_rels=[], world="w"))
    cit = CM.for_turn(SimpleNamespace(world="w"), st, "both", "結論は `a.md` にある。", [], [])
    assert [(m["doc"], m["state"]) for m in cit["marks"]] == [(None, CM.AMBIGUOUS)]


def test_mark_named_like_a_personal_file_does_not_resolve_to_the_shared_doc():
    st = SimpleNamespace(_personal=SimpleNamespace(read_rels=["税計算仕様書.md"], world="v1"), _mcp_read_docs=[])
    marks = CM.resolve([{"source": "inline", "raw": "税計算仕様書.md"}], "v1", scope_sel.ALL, "both", st=st)
    assert [m.get("doc") for m in marks] == [None]


def test_each_doc_on_one_reference_line_keeps_its_own_piece_unread():
    _body, groups = C.parse_referenced_doc_lines(f"答え。\n\n参照した資料:\n- {_SRC}:7、{_SPEC}:3\n")
    known = C.resolve_referenced_docs_detail(groups, "v1", scope_sel.ALL, "both")["mappings"]
    for kn in (None, known):
        marks = CM.resolve(CM.block_marks(groups), "v1", scope_sel.ALL, "both", known=kn)
        assert sorted((m["doc"], m["loc"]) for m in marks) == [(_SPEC, "3"), (_SRC, "7")]   # 片ごとの位置の文字を残す


def test_line_number_of_a_missing_doc_on_the_same_line_is_not_borrowed():
    _body, groups = C.parse_referenced_doc_lines(f"答え。\n\n参照した資料:\n- {_SRC}、4期/無い資料.cbl:9\n")
    known = C.resolve_referenced_docs_detail(groups, "v1", scope_sel.ALL, "both")["mappings"]
    for kn in (None, known):
        marks = [m for m in CM.resolve(CM.block_marks(groups), "v1", scope_sel.ALL, "both", known=kn) if m.get("doc")]
        assert [(m["doc"], m["loc"]) for m in marks] == [(_SRC, None)]


def test_missing_bare_names_walk_the_tree_once_and_marks_over_the_cap_are_not_resolved(monkeypatch):
    calls: list = []
    real_walk, real_resolve = documents.scope_rel_set, C.resolve_referenced_docs_detail
    monkeypatch.setattr(documents, "scope_rel_set", lambda *a, **kw: calls.append("walk") or real_walk(*a, **kw))
    monkeypatch.setattr(C, "resolve_referenced_docs_detail", lambda *a, **kw: calls.append("resolve") or real_resolve(*a, **kw))
    monkeypatch.setattr(CM, "MARKS_MAX", 3)
    body = "".join(f"記述 {i} `どこにも無い名前{i}.md`。\n" for i in range(5))
    cit = CM.for_turn(SimpleNamespace(world="v1"), _st(), "both", body, [], [])
    assert calls.count("walk") == 1 and calls.count("resolve") == 3
    assert cit["marks_more"] == 2 and len(cit["marks"]) == 3


def test_empty_name_index_is_built_once_per_turn(monkeypatch):
    built: list = []
    monkeypatch.setattr(C, "_name_index", lambda *a, **kw: built.append(1) or {})
    body = "".join(f"記述 {i} `どこにも無い名前{i}.md`。\n" for i in range(4))
    CM.for_turn(SimpleNamespace(world="v1"), _st(), "both", body, [[["無い欄の名前.md"]]], [])
    assert len(built) == 1


def test_failed_matching_saves_nothing(monkeypatch):
    monkeypatch.setattr(CM, "_resolve_marks", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    assert CM.for_turn(SimpleNamespace(world="v1"), _st(), "both", f"`{_SPEC}`", [], []) is None


# ===== 外へ出る経路 =====

def test_citations_stay_in_the_db_and_leave_no_reader_path(monkeypatch):
    """出ない経路の表: 持ち主の画面（回答のイベント・履歴の応答）・受領共有・共有の写し・改善の書き出し・利用の記録。DB にだけ残る。"""
    import test_chat_service as CSV
    from sherpa import answer_shape, improvement_log, usage_export
    from sherpa.store import shares
    cit = {"v": 1, "docs": [{"doc": "conf/.env", "tier": "found"}], "marks": []}
    answer = {"lens": "qa", "headline": "答え", "body": "答え", "sources": [{"doc_id": _SRC}], "sources_verified": [_SRC],
              "citations": cit}
    saved = CSV._mock_store_no_db(monkeypatch)
    result = CSV._fixed_result("答え")
    result["env"]["citations"] = cit
    CSV._use(monkeypatch, [result])
    event_msg = CSV._answer_message(CSV._turn("質問"))
    assert saved[-1]["answer"]["citations"] == cit   # DB には残る
    monkeypatch.undo()
    outs = {
        "回答のイベント": event_msg,
        "履歴の応答": answer_shape.drop_internal_answer({"id": 1, "role": "assistant", "answer": answer}),
        "受領共有": shares._strip_shared_message({"role": "assistant", "answer": answer})["answer"],
        "共有の写し": shares._safe_share_answer(answer),
        "改善の書き出し": improvement_log.build_export_row({"answer": answer, "trace": None}, feedback=None),
        "利用の記録": usage_export._turns_row({}, answer),
    }
    for name, out in outs.items():
        assert "citations" not in str(out) and "conf/.env" not in str(out), name


def test_owner_history_read_drops_citations_but_keeps_them_in_the_db():
    import time

    import pytest
    from sherpa import store
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")
    owner = f"unit-citations-owner-{int(time.time() * 1000) % 10 ** 8}"
    cid = store.create_conversation(user_id=owner, world="v1", title="t")["id"]
    store.add_message(cid, "assistant", content="a", answer={"headline": "a", "citations": {"v": 1, "marks": []}})
    (msg,) = store.get_conversation_for_read(owner, cid)["messages"]
    assert "citations" not in msg["answer"] and msg["answer"]["headline"] == "a"


# ===== feat/citation-record の 1 巡目の是正 =====

def test_same_doc_twice_on_one_line_keeps_each_piece_unread():
    _body, groups = C.parse_referenced_doc_lines(f"答え。\n\n参照した資料:\n- {_SRC}:7、{_SRC}:30\n")
    known = C.resolve_referenced_docs_detail(groups, "v1", scope_sel.ALL, "both")["mappings"]
    for kn in (None, known):
        marks = CM.resolve(CM.block_marks(groups), "v1", scope_sel.ALL, "both", known=kn)
        assert [(m["doc"], m["loc"]) for m in marks] == [(_SRC, "7"), (_SRC, "30")]


def test_mark_cap_counts_marks_after_splitting_the_reference_line(monkeypatch):
    monkeypatch.setattr(CM, "MARKS_MAX", 2)
    body = f"記述 `{_SRC}:1`。"
    cit = CM.for_turn(SimpleNamespace(world="v1"), _st(), "both", body, [[[f"{_SRC}、{_SPEC}"], [_SRC], [_SPEC]]], [])
    assert len(cit["marks"]) == 2 and cit["marks_more"] == 1


# ===== feat/citation-record の 2 巡目の是正 =====

def test_reference_line_after_the_cap_counts_each_doc_and_is_not_resolved(monkeypatch):
    _body, groups = C.parse_referenced_doc_lines(f"答え。\n\n参照した資料:\n- {_SRC}:7、{_SPEC}:3\n")
    known = C.resolve_referenced_docs_detail(groups, "v1", scope_sel.ALL, "both")["mappings"]
    calls: list = []
    real = C.resolve_referenced_docs_detail
    monkeypatch.setattr(C, "resolve_referenced_docs_detail", lambda *a, **kw: calls.append(1) or real(*a, **kw))
    monkeypatch.setattr(CM, "MARKS_MAX", 1)
    cit = CM.for_turn(SimpleNamespace(world="v1"), _st(), "both", f"記述 `{_SRC}:1`。", groups, [], known=known)
    assert len(cit["marks"]) == 1 and cit["marks_more"] == 2 and len(calls) == 1   # 欄の行は解かずに 2 件と数える


def test_unresolved_piece_on_a_line_with_a_real_doc_is_kept_as_a_mark():
    _body, groups = C.parse_referenced_doc_lines(f"答え。\n\n参照した資料:\n- {_SRC}、4期/無い資料.cbl:9\n")
    known = C.resolve_referenced_docs_detail(groups, "v1", scope_sel.ALL, "both")["mappings"]
    for kn in (None, known):
        marks = CM.resolve(CM.block_marks(groups), "v1", scope_sel.ALL, "both", known=kn)
        assert [(m["doc"], m.get("lines"), m.get("state")) for m in marks] == [
            (_SRC, None, None), (None, None, CM.UNRESOLVED)]


# ===== 取得の記録つきの照らし合わせ（試験の部品） =====

def _read_turn(read: str, body: str, block: str | None):
    from sherpa import tool_call_log as T
    groups, known = [], None
    if block is not None:
        _b, groups = C.parse_referenced_doc_lines(f"答え。\n\n参照した資料:\n- {block}\n")
        known = C.resolve_referenced_docs_detail(groups, "v1", scope_sel.ALL, "both")["mappings"]
    merged = T.MergedCallLog()
    merged.rows = [{"v": 1, "turn": "t", "proc": 1, "seq": 1, "call_id": "1:1", "ts": 1.0, "tool": "read_doc", "status": "ok",
                    "role": "parent", "facts": {"read": [_SRC], "got": [{"doc": _SRC, "r": read}]}}]
    return CM.for_turn(SimpleNamespace(world="v1"), _st(call_log=merged), "both", body, groups, [], known=known)


# ===== 区切り 2 の 1 巡目の是正（範囲の縮小: 行単位の一致を主張しない） =====

def test_five_inputs_never_claim_a_line_match(tmp_path, monkeypatch):
    for body, block in ((f"結論は {_SRC}:3 - 8 にある。", None),
                        (f"結論は `{_SRC}:3-4`, 7-8 にある。", None),
                        ("答え。", f"`{_SRC}`:3-4, 7-8")):
        marks = [m for m in _read_turn("1-4", body, block)["marks"] if m.get("doc") == _SRC]
        assert marks and all(m["state"] == "doc_read" and "lines" not in m for m in marks), (body, block, marks)
    from test_retrieval_ledger import _calls
    merged = _calls(tmp_path, monkeypatch, [
        ("es_search", {"query": "x"}, {"hits": [{"doc_id": "a.md", "line": 1, "match_line": 2, "text": "断片"}]}),
        ("read_around", {"doc_id": "b.md", "line": 3},
         {"doc_id": "b.md", "text": "1: 一行目\n2: 二行目\n3: 三行目\n4: ", "text_truncated": True, "next_line": 4})])
    assert merged.rows[0]["facts"]["got"] == [{"doc": "a.md"}]            # 全文検索の当たりは行を記録しない
    assert merged.rows[1]["facts"]["got"] == [{"doc": "b.md", "part": True}]   # 切れた読み取りは行を記録しない


# ===== 区切り 2 の 2 巡目の是正 =====

def test_reference_line_doc_outside_the_layer_is_out_of_scope():
    _body, groups = C.parse_referenced_doc_lines(f"答え。\n\n参照した資料:\n- {_SRC}\n")
    known = C.resolve_referenced_docs_detail(groups, "v1", scope_sel.ALL, "both")["mappings"]
    for kn in (None, known):
        marks = CM.resolve(CM.block_marks(groups), "v1", scope_sel.ALL, "docs", known=kn)
        assert [(m["doc"], m["state"]) for m in marks] == [(None, CM.OUT_OF_SCOPE)]


# ===== 区切り 2 の 3 巡目の是正（資料の識別は doc_key だけ・切り詰めた名前を使わない） =====

def test_long_names_on_the_reference_line_keep_their_own_records(monkeypatch, tmp_path):
    from sherpa import tool_call_log as T
    from sherpa import worlds
    root = tmp_path / "kb"
    long_dir = root / ("d" * 194)
    long_dir.mkdir(parents=True)
    p = "d" * 194 + "/仕様.md"   # ちょうど 200 文字（対応表の入力の切り詰めの長さ）
    for rel in (p, p + ".bak.md"):
        (root / rel).write_text("# 見出し\n本文の行です\n", encoding="utf-8")
    monkeypatch.setattr(worlds, "_fixtures", lambda: False)
    monkeypatch.setattr(worlds, "world_dir", lambda w: root)
    _b, groups = C.parse_referenced_doc_lines(f"答え。\n\n参照した資料:\n- {p}\n- {p}.bak.md\n")
    known = C.resolve_referenced_docs_detail(groups, "w", scope_sel.ALL, "both")["mappings"]
    merged = T.MergedCallLog()
    merged.rows = [{"v": 1, "turn": "t", "proc": 1, "seq": 1, "call_id": "1:1", "ts": 1.0, "tool": "read_doc", "status": "ok",
                    "role": "parent", "facts": {"read": [p + ".bak.md"], "got": [{"doc": p + ".bak.md", "r": "1-2"}]}}]
    st = _st(call_log=merged, _personal=SimpleNamespace(read_rels=[], world="w"))
    cit = CM.for_turn(SimpleNamespace(world="w"), st, "both", "答え。", groups, [], known=known)
    assert {m["doc"]: m["state"] for m in cit["marks"]} == {p: CM.NO_RECORD, p + ".bak.md": CM.DOC_READ}


# ===== 区切り 3 の 1 巡目の是正 =====

def test_line_with_a_personal_piece_keeps_the_shared_doc_and_the_turn_citations(tmp_path, monkeypatch):
    answer = f"答え。\n\n参照した資料:\n- {_SPEC}、personal:メモ.txt"
    env = _turn(tmp_path, monkeypatch, _call_facts_fake.snippet([_read_row(_SPEC, "1-20")]) + H._msg(answer), "u-cr9")
    assert _states(env) == {("block", _SPEC): CM.DOC_READ}


def test_line_with_a_long_piece_is_resolved_whole_without_splitting(monkeypatch, tmp_path):
    from sherpa import tool_call_log as T
    from sherpa import worlds
    root = tmp_path / "kb"
    long_rel = "d" * 200 + "/a.md,b.md"
    (root / ("d" * 200)).mkdir(parents=True)
    for rel in (long_rel, "b.md", "c.md"):
        (root / rel).write_text("本文の行です\n", encoding="utf-8")
    monkeypatch.setattr(worlds, "_fixtures", lambda: False)
    monkeypatch.setattr(worlds, "world_dir", lambda w: root)
    _b, groups = C.parse_referenced_doc_lines(f"答え。\n\n参照した資料:\n- c.md\n- {long_rel}\n")
    known = C.resolve_referenced_docs_detail(groups, "w", scope_sel.ALL, "both")["mappings"]
    merged = T.MergedCallLog()
    merged.rows = [{"v": 1, "turn": "t", "proc": 1, "seq": 1, "call_id": "1:1", "ts": 1.0, "tool": "read_doc", "status": "ok",
                    "role": "parent", "facts": {"read": ["b.md"], "got": [{"doc": "b.md", "r": "1-1"}]}}]
    st = _st(call_log=merged, _personal=SimpleNamespace(read_rels=[], world="w"))
    cit = CM.for_turn(SimpleNamespace(world="w"), st, "both", "答え。", groups, [], known=known)
    assert {m["doc"]: m["state"] for m in cit["marks"]} == {"c.md": CM.NO_RECORD, long_rel: CM.NO_RECORD}


def test_inline_marks_scan_the_name_index_once_for_many_marks(monkeypatch):
    calls = []
    real = C.plausible_doc_tokens
    monkeypatch.setattr(C, "plausible_doc_tokens", lambda tokens, index: calls.append(1) or real(tokens, index))
    index = {"a.cbl": ["src/a.cbl"]}
    body = " ".join(f"`src/m{i}.cbl`" for i in range(50)) + " `e.g` `src/a.cbl`"
    marks = CM.inline_marks(body, index)
    assert len(calls) == 1
    assert len(marks) == 51 and "e.g" not in [m["raw"] for m in marks]
