"""期の比べ（`compare_documents` の path）: 1 つ前の時点で有効だった原本を相手にし、範囲・秘匿・除外を守ること。"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from sherpa import compare_docs, doc_ledger, mcp_server, path_rules, period_compare, scope_sel, store, tool_call_log, worlds
from sherpa.ingest import text_kind

ROOT = Path(__file__).resolve().parents[2]
OV = ROOT / "fixtures" / "period-overlay"
K = "販売管理/基幹/"
W = "period-compare-test"


def _rels() -> list:
    return sorted(n for n in (p.relative_to(OV).as_posix() for p in OV.rglob("*") if p.is_file())
                  if not text_kind.is_sensitive_doc_id(n))


@pytest.fixture(autouse=True)
def _world(monkeypatch, tmp_path):
    """台帳と資料フォルダの解決だけを fixtures/period-overlay に向ける。"""
    rels = _rels()
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setattr(period_compare, "_CACHE", {})
    monkeypatch.setattr(store, "get_world_status_row", lambda world: None)
    monkeypatch.setattr(store, "ledger_stamp", lambda world: (len(rels), "t0"))
    monkeypatch.setattr(doc_ledger, "ledger_rels", lambda world: list(rels))
    monkeypatch.setattr(worlds, "world_dir", lambda world: OV if world == W else None)
    monkeypatch.setattr(path_rules, "rules_for", lambda world: path_rules.EMPTY)


def _cmp(args: dict, scope=scope_sel.ALL) -> dict:
    return compare_docs.compare(W, args, scope_paths=scope)


def _sides(r: dict) -> tuple:
    pc = r["period_compare"]
    return (pc["before"] or {}).get("doc_id"), (pc["after"] or {}).get("doc_id")


def test_a_2026_is_compared_with_a_2024_not_reported_as_new():
    r = _cmp({"path": K + "2026年度/src/PGMA.cbl"})
    assert r["status"] == "comparable" and r["state"] == "changed"
    assert _sides(r) == (K + "2024年度/src/PGMA.cbl", K + "2026年度/src/PGMA.cbl")
    assert r["period_compare"]["before"]["period"] == "2025年度"
    assert r["period_compare"]["before"]["basis"] == "inherited"
    assert "-           DISPLAY 'A 2024'." in r["diff"].splitlines()
    assert "+           DISPLAY 'A 2026'." in r["diff"].splitlines()
    assert r["compare_conditions"]["left"]["doc_id"] == K + "2024年度/src/PGMA.cbl"
    assert compare_docs._INHERITED_NOTICE in r["notices"]


def test_c_placed_again_with_same_content_is_same_content():
    r = _cmp({"path": K + "2026年度/src/PGMC.cbl"})
    assert r["status"] == "period_state" and r["state"] == "same_content"
    assert _sides(r) == (K + "2024年度/src/PGMC.cbl", K + "2026年度/src/PGMC.cbl")
    assert "diff" not in r


def test_b_2025_is_compared_with_b_2024():
    r = _cmp({"path": K + "2025年度/src/PGMB.cbl"})
    assert r["state"] == "changed"
    assert _sides(r) == (K + "2024年度/src/PGMB.cbl", K + "2025年度/src/PGMB.cbl")
    lines = r["diff"].splitlines()
    assert "-           CALL 'PGME'." in lines
    assert not any(x.startswith("+") and "PGME" in x for x in lines)


def test_d_added_in_2025_is_added():
    r = _cmp({"path": K + "2025年度/src/PGMD.cbl"})
    assert r["status"] == "period_state" and r["state"] == "added"
    assert _sides(r) == (None, K + "2025年度/src/PGMD.cbl")


def test_two_period_names_compare_the_effective_versions_at_each_time():
    r = _cmp({"path": K + "2024年度/src/PGMB.cbl", "against_periods": ["2024年度", "2026年度"]})
    assert r["state"] == "changed"
    assert _sides(r) == (K + "2024年度/src/PGMB.cbl", K + "2025年度/src/PGMB.cbl")
    absent = _cmp({"path": K + "2025年度/src/PGMD.cbl", "against_periods": ["2025年度", "2024年度"]})
    assert absent["state"] == "undeclared_absent" and compare_docs._ABSENT_NOTICE in absent["notices"]


def test_a_time_before_2026_never_uses_the_2026_version():
    for name in ("PGMA", "PGMC"):
        r = _cmp({"path": K + f"2026年度/src/{name}.cbl", "against_periods": ["2024年度", "2025年度"]})
        assert r["state"] == "same_file"
        assert _sides(r) == (K + f"2024年度/src/{name}.cbl",) * 2
    r = _cmp({"path": K + "2025年度/src/PGMB.cbl"})
    latest = r.pop("latest_compare")
    assert "2026年度" not in json.dumps({k: v for k, v in r.items() if k != "notices"}, ensure_ascii=False)
    assert latest["against_periods"] == ["2025年度", "2026年度"] and latest["state"] == "same_file"


def test_oldest_period_and_files_outside_periods_are_not_guessed():
    assert _cmp({"path": K + "2024年度/src/PGMB.cbl"})["reason_code"] == period_compare.NO_EARLIER
    assert _cmp({"path": "会計/src/PGMA.cbl"})["reason_code"] == period_compare.NOT_IN_PERIOD
    assert _cmp({"path": K + "2026年度/src/PGMA.cbl", "against_periods": ["2023年度", "2026年度"]})["reason_code"] \
        == period_compare.UNKNOWN_PERIOD


def test_counterpart_outside_the_scope_is_not_read():
    r = _cmp({"path": K + "2026年度/src/PGMA.cbl"}, scope=[K + "2026年度"])
    assert r["status"] == "period_state" and r["withheld"] == "out_of_scope"
    assert r["out_of_scope"] == {"periods": ["2024年度"], "count": 1}
    text = json.dumps(r, ensure_ascii=False)
    assert "diff" not in r and "2024年度/src/PGMA.cbl" not in text and "A 2024" not in text


def test_path_outside_the_scope_is_refused():
    assert "error" in _cmp({"path": K + "2026年度/src/PGMA.cbl"}, scope=["会計"])


def test_sensitive_names_return_no_content():
    r = _cmp({"path": K + "2026年度/src/credentials.cbl"})
    assert r["status"] == "period_state" and r["withheld"] == "sensitive"
    assert "diff" not in r and "period_compare" not in r


def test_excluded_counterpart_is_not_read_or_named(monkeypatch):
    rules = path_rules.Rules([path_rules.Rule(K + "2024年度/src/PGMA.cbl", path_rules.KIND_EXCLUDE, target_type="file")])
    monkeypatch.setattr(path_rules, "rules_for", lambda world: rules)
    r = _cmp({"path": K + "2026年度/src/PGMA.cbl"})
    assert r["status"] == "period_state" and r["withheld"] == "excluded"
    text = json.dumps(r, ensure_ascii=False)
    assert "2024年度" not in text and "diff" not in r
    assert "error" in _cmp({"path": K + "2024年度/src/PGMA.cbl", "against_periods": ["2024年度", "2026年度"]})


def test_documents_with_rag_md_use_the_md_comparison():
    root = worlds.derived_rag_dir(W)
    for period, word in (("2024年度", "旧"), ("2026年度", "新")):
        p = root / f"{K}{period}/src/PGMA.cbl.rag.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# 説明\n\n{word}の本文\n", encoding="utf-8")
    r = _cmp({"path": K + "2026年度/src/PGMA.cbl"})
    assert r["status"] == "comparable" and r["state"] == "changed"
    assert "-旧の本文" in r["diff"].splitlines() and "+新の本文" in r["diff"].splitlines()


def test_explicit_pair_still_wins_over_path():
    r = _cmp({"left_doc_id": K + "2024年度/src/PGMA.cbl", "right_doc_id": K + "2026年度/src/PGMA.cbl",
              "path": K + "2026年度/src/PGMC.cbl"})
    assert r["status"] == "unsupported" and "period_compare" not in r


def test_bad_against_periods_is_an_argument_error():
    assert "error" in _cmp({"path": K + "2026年度/src/PGMA.cbl", "against_periods": ["2024年度"]})


def test_reads_of_a_period_compare_are_recorded_from_the_result():
    from sherpa.mcp_server import compare_read_doc_ids
    result = {"status": "comparable", "compare_conditions": {"left": {"doc_id": "a/2024/X.cbl"}, "right": {"doc_id": "a/2026/X.cbl"}}}
    assert compare_read_doc_ids({"path": "a/2026/X.cbl"}, result) == ["a/2024/X.cbl", "a/2026/X.cbl"]
    assert compare_read_doc_ids({"left_doc_id": "L", "right_doc_id": "R"}, {"compare_conditions": {"left": {"doc_id": "L"}}}) == ["L", "R"]


def _use_world(monkeypatch, root: Path) -> None:
    rels = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
    monkeypatch.setattr(store, "ledger_stamp", lambda world: (len(rels), "t1"))
    monkeypatch.setattr(doc_ledger, "ledger_rels", lambda world: list(rels))
    monkeypatch.setattr(worlds, "world_dir", lambda world: root if world == W else None)


def test_binary_images_and_office_without_md_are_not_diffed(monkeypatch, tmp_path):
    root = tmp_path / "kb"
    shutil.copytree(OV, root)
    for period, mark in (("2024年度", b"\x01"), ("2025年度", b"\x02")):
        d = root / K / period / "bin"
        d.mkdir(parents=True)
        (d / "DATA.dat").write_bytes(b"\x00\xff\x10" * 4000 + mark)
        (d / "画面.png").write_bytes(b"\x89PNG\r\n\x1a\n" + mark * 100)
        (d / "設計.xlsx").write_bytes(b"PK\x03\x04" + mark * 100)
    _use_world(monkeypatch, root)
    for name in ("DATA.dat", "画面.png", "設計.xlsx"):
        r = _cmp({"path": K + f"2025年度/bin/{name}"})
        assert r["status"] == "unsupported" and r["state"] == "changed", name
        assert "diff" not in r and "\x00" not in json.dumps(r, ensure_ascii=False), name


def test_parent_by_name_order_is_marked_and_noticed(monkeypatch, tmp_path):
    root = tmp_path / "kb"
    for period in ("1次", "2次"):
        d = root / "sys" / "本体" / period
        d.mkdir(parents=True)
        (d / "a.cbl").write_text(f"       DISPLAY '{period}'.\n", encoding="utf-8")
    (root / "sys" / "本体" / "2次" / "b.cbl").write_text("       DISPLAY 'B'.\n", encoding="utf-8")
    _use_world(monkeypatch, root)
    r = _cmp({"path": "sys/本体/2次/a.cbl"})
    assert r["state"] == "changed" and r["period_compare"]["before"]["chain"] == "order"
    assert compare_docs._ORDER_NOTICE in r["notices"]
    added = _cmp({"path": "sys/本体/2次/b.cbl"})
    assert added["state"] == "added" and compare_docs._ORDER_NOTICE in added["notices"]


def test_call_log_records_both_documents_read_by_path():
    args = {"path": K + "2026年度/src/PGMA.cbl"}
    r = _cmp(args)
    detail = mcp_server._coverage_detail("compare_documents", args)
    assert detail["doc"] == K + "2026年度/src/PGMA.cbl"
    out = tool_call_log.summarize_result("compare_documents", args, r, False, detail)
    assert [d["doc"] for d in out["docs"]] == [K + "2024年度/src/PGMA.cbl", K + "2026年度/src/PGMA.cbl"]
    state = _cmp({"path": K + "2026年度/src/PGMC.cbl"})
    assert "docs" not in tool_call_log.summarize_result("compare_documents", args, state, False, detail)


def test_sensitive_counterpart_returns_no_content(monkeypatch):
    real = text_kind.is_sensitive_doc_id
    monkeypatch.setattr(text_kind, "is_sensitive_doc_id",
                        lambda d: d == K + "2024年度/src/PGMA.cbl" or real(d))
    r = _cmp({"path": K + "2026年度/src/PGMA.cbl"})
    assert r["status"] == "period_state" and r["withheld"] == "sensitive"
    text = json.dumps(r, ensure_ascii=False)
    assert "diff" not in r and "A 2024" not in text and "A 2026" not in text


def test_secret_named_files_and_private_keys_are_never_diffed(monkeypatch, tmp_path):
    root = tmp_path / "kb"
    shutil.copytree(OV, root)
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEsecretBODY{m}\n-----END RSA PRIVATE KEY-----\n"
    for period, mark in (("2024年度", "1"), ("2025年度", "2")):
        d = root / K / period / "src"
        d.mkdir(parents=True, exist_ok=True)
        (d / ".env").write_text(f"DB_PASSWORD=secret{mark}\n", encoding="utf-8")
        (d / "key.dat").write_text(pem.format(m=mark), encoding="utf-8")
        (d / "KEYPGM.cbl").write_text("       IDENTIFICATION DIVISION.\n" + pem.format(m=mark), encoding="utf-8")
    _use_world(monkeypatch, root)
    r = _cmp({"path": K + "2025年度/src/.env"})
    assert r["status"] == "period_state" and r["withheld"] == "sensitive"
    assert "secret" not in json.dumps(r, ensure_ascii=False)
    for name in ("key.dat", "KEYPGM.cbl"):
        r = _cmp({"path": K + f"2025年度/src/{name}"})
        assert "MIIEsecretBODY" not in json.dumps(r, ensure_ascii=False), name
    assert _cmp({"path": K + "2025年度/src/key.dat"})["status"] == "unsupported"


def _put_md(names_texts: dict) -> None:
    root = worlds.derived_rag_dir(W)
    for rel, text in names_texts.items():
        p = root / f"{rel}.rag.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def test_docs_only_turn_does_not_diff_sources():
    for args in ({"path": K + "2026年度/src/PGMA.cbl"},
                 {"left_doc_id": K + "2024年度/src/PGMA.cbl", "right_doc_id": K + "2026年度/src/PGMA.cbl"}):
        r = compare_docs.compare(W, args, scope_paths=scope_sel.ALL, layer="docs")
        assert "error" in r and "diff" not in r and "period_compare" not in r
    ok = compare_docs.compare(W, {"path": K + "2026年度/src/PGMA.cbl"}, scope_paths=scope_sel.ALL, layer="code")
    assert ok["status"] == "comparable"


def test_code_only_turn_does_not_compare_documents(monkeypatch, tmp_path):
    root = tmp_path / "kb"
    for gen in ("4期", "5期"):
        (root / gen).mkdir(parents=True)
        (root / gen / "設計.docx").write_bytes(b"PK\x03\x04" + gen.encode())
    monkeypatch.setattr(worlds, "world_dir", lambda world: root if world == W else None)
    _put_md({"4期/設計.docx": "# 設計\n\n旧\n", "5期/設計.docx": "# 設計\n\n新\n"})
    args = {"left_doc_id": "4期/設計.docx", "right_doc_id": "5期/設計.docx"}
    assert compare_docs.compare(W, args, scope_paths=scope_sel.ALL)["status"] == "comparable"
    r = compare_docs.compare(W, args, scope_paths=scope_sel.ALL, layer="code")
    assert "error" in r and "diff" not in r
    found = compare_docs.compare(W, {"source_doc_id": "4期/設計.docx", "target_generation": "5期"},
                                 scope_paths=scope_sel.ALL, layer="code")
    assert "error" in found and "diff" not in found


def test_run_tool_passes_the_turn_layer_to_compare():
    from sherpa import tool_dispatch
    result, _docs, _cites, _cards = tool_dispatch.run_tool(
        "compare_documents", {"path": K + "2026年度/src/PGMA.cbl"}, W, scope_sel.ALL, layer="docs")
    assert "diff" not in result


def test_candidates_in_the_layer_are_not_pushed_out_by_close_names_outside_it(monkeypatch):
    from types import SimpleNamespace

    from sherpa import doc_reach
    names = [f"5期/ORDER_SPEC{i}.cbl" for i in range(10)] + ["5期/販売管理システム_ORDER_SPEC_付録.docx"]
    monkeypatch.setattr(doc_ledger, "listing_documents",
                        lambda world, deadline=None: SimpleNamespace(rows=[{"name": n} for n in names]))
    monkeypatch.setattr(doc_reach, "in_layer_confirmed", lambda doc_id, world, layer: doc_id.endswith(".docx"))
    token = compare_docs._LAYER.set("docs")
    try:
        out, total = compare_docs._basename_candidates(W, "4期/ORDER_SPEC.docx", "5期", scope_sel.ALL, None)
    finally:
        compare_docs._LAYER.reset(token)
    assert out == ["5期/販売管理システム_ORDER_SPEC_付録.docx"] and total == 1


B = "sys/バッチ/"
_MAKE = "DAILY: daily.o\n\tcc -o DAILY daily.o\n"


def _batch(monkeypatch, tmp_path, extra: dict | None = None) -> None:
    """2024年度に Makefile・daily.c・job.sh、2025年度に job.sh だけを置いた資料フォルダ。"""
    root = tmp_path / "kb"
    files = {B + "2024年度/src/Makefile": _MAKE, B + "2024年度/src/daily.c": "int main(void){return 0;}\n",
             B + "2024年度/src/job.sh": "DAILY\n", B + "2025年度/src/job.sh": "node sum.js\nDAILY\n", **(extra or {})}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    _use_world(monkeypatch, root)


def test_file_not_placed_in_the_latest_period_is_inherited_not_deleted(monkeypatch, tmp_path):
    _batch(monkeypatch, tmp_path)
    for name in ("Makefile", "daily.c"):
        r = _cmp({"path": B + f"2025年度/src/{name}"})
        assert r["status"] == "period_state" and r["state"] == "same_file", name
        assert _sides(r) == (B + f"2024年度/src/{name}",) * 2
        assert r["period_compare"]["after"]["basis"] == "inherited"
        assert compare_docs._INHERITED_NOTICE in r["notices"] and "latest_compare" not in r


def test_old_period_path_also_reports_the_latest_time_against_the_one_before(monkeypatch, tmp_path):
    _batch(monkeypatch, tmp_path)
    r = _cmp({"path": B + "2024年度/src/Makefile"})
    assert r["reason_code"] == period_compare.NO_EARLIER
    latest = r["latest_compare"]
    assert latest["state"] == "same_file" and latest["against_periods"] == ["2024年度", "2025年度"]
    assert compare_docs._LATEST_NOTICE.format(prev="2024年度", latest="2025年度") in r["notices"]
    changed = _cmp({"path": B + "2024年度/src/job.sh"})["latest_compare"]
    assert changed["state"] == "changed" and changed["diff_omitted"] and "diff" not in changed
    assert "compare_conditions" not in changed


def test_delete_row_in_the_change_list_is_reported_as_deleted(monkeypatch, tmp_path):
    _batch(monkeypatch, tmp_path, {B + "2025年度/変更一覧.csv": "2025年度 の変更一覧（基準: 2024年度）\n削除,src/Makefile\n変更,src/job.sh\n"})
    r = _cmp({"path": B + "2025年度/src/Makefile"})
    assert r["state"] == "deleted" and _sides(r) == (B + "2024年度/src/Makefile", None)
    assert r["period_compare"]["after"]["basis"] == "deleted" and compare_docs._DELETED_NOTICE in r["notices"]
    assert _cmp({"path": B + "2024年度/src/Makefile"})["latest_compare"]["state"] == "deleted"
    kept = _cmp({"path": B + "2025年度/src/daily.c"})
    assert kept["state"] == "same_file"


def test_file_placed_in_the_period_wins_over_its_delete_row(monkeypatch, tmp_path):
    _batch(monkeypatch, tmp_path, {B + "2025年度/変更一覧.csv": "2025年度 の変更一覧（基準: 2024年度）\n削除,src/Makefile\n",
                                   B + "2025年度/src/Makefile": _MAKE})
    assert _cmp({"path": B + "2025年度/src/Makefile"})["state"] == "same_content"


def test_delete_row_outside_its_own_period_folder_is_ignored(monkeypatch, tmp_path):
    _batch(monkeypatch, tmp_path, {B + "2025年度/変更一覧.csv": "2025年度 の変更一覧（基準: 2024年度）\n削除,../2024年度/src/Makefile\n"})
    assert _cmp({"path": B + "2025年度/src/Makefile"})["state"] == "same_file"


def test_explicit_periods_are_respected_for_a_file_not_placed(monkeypatch, tmp_path):
    _batch(monkeypatch, tmp_path)
    r = _cmp({"path": B + "2025年度/src/Makefile", "against_periods": ["2024年度", "2025年度"]})
    assert r["state"] == "same_file" and "latest_compare" not in r
    assert _cmp({"path": B + "2027年度/src/Makefile"})["reason_code"] == period_compare.UNKNOWN_PERIOD
    assert _cmp({"path": B + "2025年度/src/Nothing.c"})["reason_code"] == period_compare.NOT_FOUND


def test_branched_or_unordered_periods_pick_no_counterpart(monkeypatch, tmp_path):
    root = tmp_path / "kb"
    files = {"sys/帳票/初版/src/a.c": "1\n", "sys/帳票/改良版/src/b.c": "2\n",
             "sys/帳票/改良版/変更一覧.csv": "改良版 の変更一覧（基準: 初版）\n",
             "sys/帳票/別案/src/b.c": "3\n", "sys/帳票/別案/変更一覧.csv": "別案 の変更一覧（基準: 初版）\n"}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    _use_world(monkeypatch, root)
    r = _cmp({"path": "sys/帳票/初版/src/a.c"})
    assert "latest_compare" not in r
    for period in ("改良版", "別案"):
        assert _cmp({"path": f"sys/帳票/{period}/src/a.c"})["state"] == "same_file"


def test_file_not_placed_is_checked_by_the_layer_of_its_counterpart(monkeypatch, tmp_path):
    from sherpa import doc_reach
    _batch(monkeypatch, tmp_path)
    monkeypatch.setattr(doc_reach, "in_layer_confirmed", lambda doc_id, world, layer: doc_id.endswith(".c"))
    path = B + "2025年度/src/"
    r = compare_docs.compare(W, {"path": path + "daily.c"}, scope_paths=scope_sel.ALL, layer="code")
    assert r["state"] == "same_file"
    out = compare_docs.compare(W, {"path": path + "Makefile"}, scope_paths=scope_sel.ALL, layer="code")
    assert out.get("withheld") == "out_of_layer" and "Makefile" not in json.dumps(out.get("period_compare"), ensure_ascii=False)
    placed = compare_docs.compare(W, {"path": path + "job.sh"}, scope_paths=scope_sel.ALL, layer="code")
    assert "error" in placed


def test_delete_rows_need_a_path_inside_the_list_folder_and_a_usable_list(monkeypatch, tmp_path):
    head = "2025年度 の変更一覧（基準: 2024年度）\n"
    _batch(monkeypatch, tmp_path, {B + "2025年度/doc/変更一覧.csv": head + "削除,,../src/job.sh\n削除,../src/daily.c\n",
                                   B + "2025年度/変更一覧.csv": head + "削除,src/Makefile\n"})
    assert _cmp({"path": B + "2025年度/src/daily.c"})["state"] == "same_file"
    assert _cmp({"path": B + "2025年度/src/Makefile"})["state"] == "deleted"
    monkeypatch.setattr(compare_docs, "_in_scope", lambda doc_id, scope: not doc_id.endswith("2025年度/変更一覧.csv"))
    assert _cmp({"path": B + "2025年度/src/Makefile"})["state"] == "same_file"


def test_periods_branching_from_the_same_parent_get_no_latest_compare(monkeypatch, tmp_path):
    _batch(monkeypatch, tmp_path, {B + "2026年度/src/job.sh": "x\n",
                                   B + "2025年度/変更一覧.csv": "2025年度 の変更一覧（基準: 2024年度）\n",
                                   B + "2026年度/変更一覧.csv": "2026年度 の変更一覧（基準: 2024年度）\n"})
    assert "latest_compare" not in _cmp({"path": B + "2024年度/src/Makefile"})


def test_delete_row_counts_if_any_list_that_wrote_it_is_usable(monkeypatch, tmp_path):
    head = "2025年度 の変更一覧（基準: 2024年度）\n削除,src/Makefile\n"
    _batch(monkeypatch, tmp_path, {B + "2025年度/変更一覧A.csv": head, B + "2025年度/変更一覧B.csv": head})
    monkeypatch.setattr(compare_docs, "_in_scope", lambda doc_id, scope: not doc_id.endswith("変更一覧A.csv"))
    assert _cmp({"path": B + "2025年度/src/Makefile"})["state"] == "deleted"


def test_branch_through_a_subsystem_list_gets_no_latest_compare(monkeypatch, tmp_path):
    _batch(monkeypatch, tmp_path, {B + "2026年度/src/job.sh": "x\n",
                                   B + "2025年度/変更一覧.csv": "2025年度 の変更一覧（基準: 2024年度）\n",
                                   B + "2026年度/src/変更一覧.csv": "2026年度 の変更一覧（基準: 2024年度）\n"})
    assert "latest_compare" not in _cmp({"path": B + "2024年度/src/Makefile"})


def test_source_only_turn_still_honours_the_delete_row(monkeypatch, tmp_path):
    from sherpa import doc_reach
    _batch(monkeypatch, tmp_path, {B + "2025年度/変更一覧.csv": "2025年度 の変更一覧（基準: 2024年度）\n削除,src/Makefile\n"})
    monkeypatch.setattr(doc_reach, "in_layer_confirmed", lambda doc_id, world, layer: not doc_id.endswith(".csv"))
    r = compare_docs.compare(W, {"path": B + "2025年度/src/Makefile"}, scope_paths=scope_sel.ALL, layer="code")
    assert r["state"] == "deleted"


def test_change_list_text_and_name_never_reach_the_answer(monkeypatch, tmp_path):
    memo = "取引先との契約で止めた（社外秘）"
    _batch(monkeypatch, tmp_path, {B + "2025年度/変更一覧.csv": f"2025年度 の変更一覧（基準: 2024年度）\n削除,src/Makefile,{memo}\n"})
    for args in ({"path": B + "2025年度/src/Makefile"}, {"path": B + "2024年度/src/Makefile"},
                 {"path": B + "2025年度/src/Makefile", "against_periods": ["2024年度", "2025年度"]}):
        text = json.dumps(_cmp(args), ensure_ascii=False)
        assert memo not in text and "変更一覧.csv" not in text, args


def test_explicit_past_years_still_compare_the_versions_of_those_years(monkeypatch, tmp_path):
    _batch(monkeypatch, tmp_path, {B + "2025年度/変更一覧.csv": "2025年度 の変更一覧（基準: 2024年度）\n削除,src/Makefile\n",
                                   B + "2026年度/src/job.sh": "x\n"})
    r = _cmp({"path": B + "2024年度/src/Makefile", "against_periods": ["2024年度", "2024年度"]})
    assert r["state"] == "same_file" and _sides(r) == (B + "2024年度/src/Makefile",) * 2
    assert _cmp({"path": B + "2026年度/src/Makefile"})["reason_code"] == period_compare.NOT_FOUND


def test_missing_ledger_does_not_mean_no_period(monkeypatch):
    args = {"path": K + "2026年度/src/PGMA.cbl"}
    with monkeypatch.context() as patch:
        patch.setattr(store, "ledger_stamp", lambda world: (0, None))
        result = _cmp(args)
        assert result["error_code"] == "period_unavailable" and "state" not in result
    assert _cmp(args)["status"] == "comparable"
