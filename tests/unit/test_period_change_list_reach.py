"""変更一覧の扱い（利用者の判断 (a)）: 「ソースだけ」の会話では期の親子・明示の削除の判定にだけ使い、本文は読み取り・検索の根拠に出さない。
資料も含む会話では、ほかの業務資料と同じく検索・読み取りできる。"""
from __future__ import annotations

import json
import uuid

import pytest

from sherpa import compare_docs, doc_ledger, period_compare, rg_search, scope_sel, store, tool_dispatch, worlds

pytestmark = pytest.mark.skipif(rg_search.find_rg() is None, reason="rg が無い")

B = "sys/バッチ/"
MEMO = "取引先の都合で止めた"
ROWS = {".csv": "削除,src/Makefile,{m}", ".md": "| 削除 | src/Makefile | {m} |", ".txt": "削除\tsrc/Makefile\t{m}"}


@pytest.fixture
def world(monkeypatch, tmp_path):
    """原本の木と派生の置き場を tmp_path に置いた資料フォルダ（DB の登録は使わない）。"""
    name = "plist" + uuid.uuid4().hex[:8]
    kb = tmp_path / "kb"
    (kb / name).mkdir(parents=True)
    monkeypatch.setenv("SHERPA_KB_DIR", str(kb))
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setenv("SHERPA_OBSERVATION_DIR", str(tmp_path / "obs"))
    monkeypatch.setenv("SHERPA_MCP_PATH_RULES", "")
    monkeypatch.delenv("SHERPA_USE_FIXTURES", raising=False)
    for env in ("SHERPA_MCP_WORLD", "SHERPA_MCP_WORLD_ROOT"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(store, "get_world", lambda world_id: None)
    monkeypatch.setattr(store, "get_world_root", lambda world_id: None)
    monkeypatch.setattr(period_compare, "_CACHE", {})
    monkeypatch.setattr(store, "get_world_status_row", lambda world: None)
    return name


def _put(monkeypatch, world: str, suffix: str) -> str:
    lst = B + f"2025年度/変更一覧{suffix}"
    body = "2025年度 の変更一覧（基準: 2024年度）\n" + ROWS[suffix].format(m=MEMO) + "\n"
    files = {B + "2024年度/src/Makefile": "DAILY: daily.o\n", B + "2024年度/src/job.sh": "DAILY\n",
             B + "2025年度/src/job.sh": "node sum.js\nDAILY\n", lst: body}
    root, rag = worlds.world_dir(world), worlds.derived_rag_dir(world)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    (rag / f"{lst}.rag.md").parent.mkdir(parents=True, exist_ok=True)
    (rag / f"{lst}.rag.md").write_text(body, encoding="utf-8")
    rels = sorted(files)
    monkeypatch.setattr(store, "ledger_stamp", lambda w: (len(rels), "t"))
    monkeypatch.setattr(doc_ledger, "ledger_rels", lambda w: list(rels))
    return lst


def _tool(name, args, world, layer):
    return tool_dispatch.run_tool(name, args, world, scope_sel.ALL, layer=layer)[0]


@pytest.mark.parametrize("suffix", sorted(ROWS))
def test_source_only_turn_uses_the_list_for_deletion_but_never_as_evidence(world, monkeypatch, suffix):
    lst = _put(monkeypatch, world, suffix)
    for path in (B + "2025年度/src/Makefile", B + "2024年度/src/Makefile"):
        r = compare_docs.compare(world, {"path": path}, scope_paths=scope_sel.ALL, layer="code")
        assert (r.get("latest_compare") or r)["state"] == "deleted"
        assert MEMO not in json.dumps(r, ensure_ascii=False) and lst not in json.dumps(r, ensure_ascii=False)
    assert "error" in _tool("read_doc", {"doc_id": lst}, world, "code")
    found = _tool("ripgrep_search", {"query": MEMO}, world, "code")
    assert not found["hits"] and MEMO not in json.dumps(found, ensure_ascii=False)


@pytest.mark.parametrize("suffix", sorted(ROWS))
def test_turn_with_documents_reads_and_searches_the_list_like_any_document(world, monkeypatch, suffix):
    lst = _put(monkeypatch, world, suffix)
    assert MEMO in _tool("read_doc", {"doc_id": lst}, world, "both")["text"]
    found = _tool("ripgrep_search", {"query": MEMO}, world, "both")
    assert lst in json.dumps(found, ensure_ascii=False)
