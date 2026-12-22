"""つながりの確認のうち、道具のサーバーへの直接の呼び出し（`sherpa/connectivity_tools.py`）。
外部の境界（窓口への JSON-RPC）だけ、決まった応答を返す偽の窓口に差し替える。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sherpa import connectivity_tools as ct
from sherpa import store
from sherpa.publication import state
from test_mcp_http_server import window  # noqa: F401  (window は fixture)

BASE = list(ct.BASE_TOOLS)
SECRET_BODY = "社外秘の本文ZZ-SECRET-BODY"
SECRET_FILE = "秘密の設計書ZZ-SECRET-NAME"


class _FakeWindow:
    """`_HttpServer` の代わり。`cfg` の道具の一覧・結果で答え、呼ばれた道具を `calls` に残す。"""

    def __init__(self, cfg: dict):
        if cfg.get("mode") == "down":
            raise ct._Down("道具のサーバーが動いていない")
        self.cfg, self.closed = cfg, False

    def rpc(self, method: str, params: dict, timeout_s: float) -> dict:
        if self.cfg.get("mode") == method:
            raise ct._Down("応答待ちで時間切れ")
        if method == "initialize":
            return {"result": {"protocolVersion": "x", "capabilities": {}, "serverInfo": {}}}
        if method == "tools/list":
            return {"result": {"tools": [{"name": n} for n in self.cfg["tools"]]}}
        self.cfg.setdefault("timeouts", {})[params["name"]] = timeout_s
        if self.cfg.get("mode") == "hang" or (
                self.cfg.get("mode") == "hang_vector" and params["arguments"].get("mode") == "vector"):
            raise ct._Down("応答が無い（時間切れ）")
        self.cfg["calls"].append({"tool": params["name"], "args": params["arguments"]})
        spec = self.cfg["results"].get(params["name"], {"body": {"ok": True}})
        if callable(spec):
            spec = spec(self.cfg["env"], params["arguments"])
        return {"result": {"content": [{"type": "text", "text": json.dumps(spec["body"], ensure_ascii=False)}],
                           "isError": bool(spec.get("error"))}}

    def notify(self, method: str) -> None:
        pass

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake(monkeypatch):
    cfg = {"tools": BASE + ["es_search"], "results": {}, "calls": [], "mode": None,
           "embed": {"provider": "ollama", "model": "m", "url": "http://embed-host:11434"}}
    docs = [{"rel_path": f"{SECRET_FILE}.txt", "doctype": "text", "state": "ready"}]
    cfg["results"]["list_docs"] = {"body": {"count": 1, "docs": docs}}
    for tool, key in (("es_search", "hits"), ("graph_neighbors", "neighbors"),
                      ("graph_resolve", "candidates"), ("graph_impact", "impact")):
        cfg["results"][tool] = {"body": {key: []}}
    for tool, key in (("read_doc", "text"), ("doc_outline", "headings"), ("pdf_pages", "pages"),
                      ("docx_paragraphs", "paragraphs"), ("xlsx_sheets", "sheets"), ("pptx_slides", "slides")):
        cfg["results"][tool] = lambda env, args, field=key: {
            "body": {"doc_id": args["doc_id"], field: SECRET_BODY if field == "text" else []}}
    opened: list[_FakeWindow] = []

    def open_window(env, uid):
        cfg["env"] = env
        w = _FakeWindow(cfg)
        opened.append(w)
        return w
    monkeypatch.setattr(ct, "_HttpServer", open_window)
    monkeypatch.setattr(ct, "_server_env", lambda world=None: {})
    monkeypatch.setattr(store, "get_system_settings", lambda **k: {})
    monkeypatch.setattr(ct, "resolve_embed", lambda sys_s, **kw: SimpleNamespace(cfg=cfg["embed"]))

    class F:
        def __init__(self):
            self.cfg, self.opened = cfg, opened

        def run(self, *a, **k):
            cfg["calls"].clear()
            return {r["id"]: r for r in ct.run_server_checks(*a, **k)}

        def calls(self):
            return [c["tool"] for c in cfg["calls"]]
    return F()


def test_all_rows_pass_and_ledger_and_ask_tools_are_never_called(fake):
    """道具のまとまりごとに 1 行。台帳・質問・ページ画像・比較の道具は、一覧にあっても呼ばない。"""
    fake.cfg["tools"] += ["ask_user", "ledger_put", "ledger_status", "pdf_page_image", "compare_documents"]
    rows = fake.run()
    assert list(rows) == [c for c, _l in ct.ROWS]
    assert rows["tools_list"]["status"] == "ok" and rows["tools_list"]["note"] == f"{len(fake.cfg['tools'])}本"
    assert rows["tools_docs"]["status"] == rows["tools_read"]["status"] == rows["tools_es"]["status"] == "ok"
    assert rows["tools_graph"]["status"] == "skipped" and rows["tools_office"]["status"] == "skipped"
    called = set(fake.calls())
    assert called and not called & {"ask_user", "ledger_put", "ledger_status", "pdf_page_image", "compare_documents"}


def test_missing_base_tool_fails_the_list_row_and_names_it(fake):
    fake.cfg["tools"].remove("read_around")
    rows = fake.run()
    assert rows["tools_list"]["status"] == "ng" and "read_around" in rows["tools_list"]["reason"]


def test_a_tool_error_fails_only_its_row(fake):
    fake.cfg["results"]["read_doc"] = {"error": True, "body": {"error": "read_failed", "hint": SECRET_BODY}}
    rows = fake.run()
    assert rows["tools_read"]["status"] == "ng" and "read_doc（read_failed）" in rows["tools_read"]["reason"]
    assert rows["tools_docs"]["status"] == "ok" and rows["tools_es"]["status"] == "ok"


def test_results_never_carry_tool_bodies_or_document_names(fake):
    fake.cfg["results"]["ripgrep_search"] = {"body": {"hits": [{"text": SECRET_BODY}]}}
    fake.cfg["results"]["doc_outline"] = {"error": True, "body": {"error": "Bad Kind!", "text": SECRET_BODY, "path": SECRET_FILE}}
    blob = json.dumps(fake.run(), ensure_ascii=False)
    assert SECRET_BODY not in blob and SECRET_FILE not in blob and "ZZ-SECRET" not in blob


def _match_graph_start(fake):
    fake.cfg["results"]["name_lookup"] = {"body": {
        "name": SECRET_FILE, "matches": [{"rel_path": f"{SECRET_FILE}.txt", "kind": None, "source": "filename"}]}}


def test_graph_rows_use_a_name_from_the_tools_and_skip_without_one(fake):
    fake.cfg["tools"] += ["graph_neighbors", "graph_resolve", "graph_impact"]
    _match_graph_start(fake)
    fake.cfg["results"]["graph_resolve"] = {"body": {"candidates": [{"canonical_id": "c1"}]}}
    rows = fake.run()
    assert rows["tools_graph"]["status"] == "ok" and rows["tools_graph"]["note"] == "graph_neighbors・graph_resolve・graph_impact"
    fake.cfg["results"]["graph_neighbors"] = {"error": True, "body": {"error": "graph_start_not_found"}}
    assert fake.run()["tools_graph"]["status"] == "ok"   # 起点が見つからない応答は、道具が動いて答えた
    fake.cfg["results"]["graph_neighbors"] = {"error": True, "body": {"error": "neo4j_unavailable"}}
    assert fake.run()["tools_graph"]["status"] == "ng"


def test_office_row_calls_only_the_tools_that_match_listed_documents(fake):
    fake.cfg["tools"] += ["pdf_pages", "xlsx_sheets"]
    fake.cfg["results"]["list_docs"] = {"body": {"count": 2, "docs": [
        {"rel_path": "a.pdf", "state": "ready"}, {"rel_path": "b.xlsx", "state": "ready"}]}}
    rows = fake.run()
    assert rows["tools_office"]["status"] == "ok" and set(rows["tools_office"]["note"].split("・")) == {"pdf_pages", "xlsx_sheets"}
    assert "docx_paragraphs" not in fake.calls()
    assert any("旧Excel" in step["label"] and step["status"] == "skipped"
               for step in rows["tools_office"]["stages"])


def test_no_documents_skips_the_read_row(fake):
    fake.cfg["results"]["list_docs"] = {"body": {"count": 0, "docs": []}}
    assert fake.run()["tools_read"]["status"] == "skipped"


def test_read_alone_does_not_scan_folders_or_search(fake):
    fake.cfg["results"]["list_docs"] = {"body": {"docs": [
        {"rel_path": "old.txt", "state": "unreadable"}, {"rel_path": "sample.pdf", "state": "ready"}]}}
    assert fake.run(ids=["tools_read"])["tools_read"]["status"] == "ok"
    assert fake.calls() == ["list_docs", "doc_outline", "read_doc"]
    assert fake.cfg["calls"][-1]["args"]["doc_id"] == "sample.pdf"
    assert fake.cfg["timeouts"]["read_doc"] == 60
    assert fake.cfg["timeouts"]["list_docs"] == 20
    fake.run(ids=["tools_read"], total_timeout_s=5)
    assert 0 < fake.cfg["timeouts"]["doc_outline"] <= 5


def test_timeout_names_only_the_stopped_tool_and_marks_unstarted_checks(fake):
    def hang(env, args):
        raise ct._Down("応答待ちで時間切れ")

    fake.cfg["results"]["doc_outline"] = hang
    rows = fake.run()
    assert rows["tools_docs"]["status"] == "ok"
    assert rows["tools_read"]["status"] == "incomplete"
    assert "doc_outline" in rows["tools_read"]["reason"] and "未実行" not in rows["tools_read"]["reason"]
    assert "未実行" in rows["tools_es"]["reason"]
    steps = rows["tools_read"]["stages"]
    assert [step["status"] for step in steps[-4:]] == ["ok", "incomplete", "skipped", "skipped"]
    assert "doc_outline" in steps[-3]["label"] and "時間切れ" in steps[-3]["detail"]
    assert "read_doc" not in fake.calls() and fake.opened[-1].closed
    assert SECRET_FILE not in json.dumps(rows, ensure_ascii=False)
    fake.cfg["results"]["ripgrep_search"] = hang
    rows = fake.run()
    assert "ripgrep_search" in rows["tools_read"]["reason"] and "未実行" in rows["tools_read"]["reason"]
    assert "doc_outline" not in fake.calls()


def test_es_row_is_skipped_without_the_tool(fake):
    fake.cfg["tools"].remove("es_search")
    assert fake.run()["tools_es"]["status"] == "skipped"


@pytest.mark.parametrize("stage", ["initialize", "tools/list"])
def test_shared_failure_identifies_the_actual_stage_in_admin_results(fake, stage, monkeypatch):
    from sherpa import ops_checks, ops_search_checks as sc

    monkeypatch.setattr(sc.connectivity, "_mcp_world", lambda: "sample")
    monkeypatch.setattr(state, "read", lambda world: None)
    monkeypatch.setattr(sc.search_diagnostics, "inspect_storage", lambda kind, world: {"seed": None, "stages": []})

    fake.cfg["mode"] = stage
    fake.cfg["results"]["graph_resolve"] = {"body": {"candidates": [{"name": SECRET_FILE, "canonical_id": "demo"}]}}
    fake.cfg["results"]["graph_impact"] = {"body": {"start": {"canonical_id": "demo"}, "impact": [{"canonical_id": "other", "distance": 1}]}}
    items = [{"id": "mcp." + cid, "label": label} for cid, label in ct.ROWS]
    rows = list(ops_checks._run_group("mcp", items, False, "admin", {}, {}))
    assert len(rows) == len(items)
    assert all(row["failed_stage"] == stage for row in rows)
    index = 3 if stage == "initialize" else 5
    for row in rows:
        steps = row["stages"]
        assert all(s["status"] == "ok" for s in steps[:index])
        assert steps[index]["status"] == "incomplete"
        assert all(s["status"] == "skipped" for s in steps[index + 1:])
    assert "未実行" in rows[2]["reason"]
    assert not fake.calls() and fake.opened[0].closed


def test_list_docs_failure_does_not_mask_independent_search(fake):
    fake.cfg["results"]["list_docs"] = {"error": True, "body": {"error": "tool_busy", "hint": SECRET_BODY}}
    for ids in (None, ["tools_read", "tools_es"]):
        rows = fake.run(ids=ids)
        assert rows["tools_read"]["status"] == "incomplete"
        assert rows["tools_read"]["failed_stage"] == "list_docs"
        assert "tool_busy" in rows["tools_read"]["reason"]
        assert "doc_outline" not in fake.calls()
        assert rows["tools_es"]["status"] == "ok"
        assert SECRET_BODY not in json.dumps(rows, ensure_ascii=False)


def test_window_that_is_down_leaves_every_row_incomplete(fake):
    fake.cfg["mode"] = "down"
    rows = fake.run()
    assert set(rows) == {c for c, _l in ct.ROWS} and all(r["status"] == "incomplete" for r in rows.values())
    assert all("道具のサーバーが動いていない" in r["reason"] for r in rows.values())


def test_a_call_without_an_answer_leaves_the_remaining_rows_incomplete_and_closes_the_key(fake):
    fake.cfg["mode"] = "hang"
    rows = fake.run()
    assert rows["tools_list"]["status"] == "ok"
    assert all(rows[c]["status"] == "incomplete" for c, _l in ct.ROWS if c != "tools_list")
    assert fake.opened and all(w.closed for w in fake.opened)


def test_slow_embed_row_runs_last_and_keeps_the_earlier_rows(fake):
    fake.cfg["tools"] += ["graph_neighbors", "pdf_pages"]
    _match_graph_start(fake)
    fake.cfg["results"]["list_docs"] = {"body": {"count": 2, "docs": [
        {"rel_path": "src/AAA.txt", "state": "ready"}, {"rel_path": "a.pdf", "state": "ready"}]}}
    fake.cfg["mode"] = "hang_vector"
    rows = fake.run()
    assert [c for c, _l in ct.ROWS][-1] == "tools_embed"
    assert rows["tools_graph"]["status"] == rows["tools_office"]["status"] == rows["tools_es"]["status"] == "ok"
    assert rows["tools_embed"]["status"] == "incomplete"


def test_embed_row_asks_the_window_for_a_meaning_search(fake):
    """埋め込みの行は、窓口のプロセスで質問の埋め込みを作る意味の検索を 1 回呼ぶ。届けば成功、届かなければ失敗。"""
    row = fake.run()["tools_embed"]
    assert row["status"] == "ok" and row["note"] == "ollama / m" and row["host"] == "embed-host" and row["paid"] is False
    assert {"tool": "es_search", "args": {"query": ct._EMBED_QUERY, "mode": "vector"}} in fake.cfg["calls"]
    fake.cfg["results"]["es_search"] = {"body": {"hits": [], "degrade_reason": "query_embed_failed"}}
    row = fake.run()["tools_embed"]
    assert row["status"] == "ng" and "埋め込みの接続先に届かない" in row["reason"]
    assert fake.run()["tools_es"]["status"] == "ok"   # 全文検索の行は語の一致だけで確かめる


@pytest.mark.parametrize("reason,status", [("embedding_not_configured", "skipped"), ("vector_feature_mismatch", "skipped"),
                                           ("embedding_cloud_unavailable", "ng"), ("es_unavailable", "incomplete")])
def test_embed_row_reads_the_degrade_reason(fake, reason, status):
    fake.cfg["results"]["es_search"] = {"body": {"hits": [], "degrade_reason": reason}}
    assert fake.run()["tools_embed"]["status"] == status


def test_embed_row_on_openai_sends_only_when_paid(fake):
    fake.cfg["embed"] = {"provider": "openai", "model": "text-embedding-3-small"}
    vector = {"tool": "es_search", "args": {"query": ct._EMBED_QUERY, "mode": "vector"}}
    row = fake.run()["tools_embed"]
    assert row["status"] == "skipped" and row["paid"] is True and vector not in fake.cfg["calls"]
    row = fake.run(True)["tools_embed"]
    assert row["status"] == "ok" and row["paid"] is True and vector in fake.cfg["calls"]


def test_window_rechecks_consent_if_embedding_changes_to_openai(fake, monkeypatch):
    """Web は Ollama のままでも、道具の側は最新設定で有料の送信を止める。"""
    from sherpa import embeddings, mcp_context, scope_sel
    from sherpa.es import base, indices
    from sherpa.parts.read.kb_tools import dispatch
    from sherpa.store import mcp_keys

    sent = []
    monkeypatch.setattr(store, "get_system_run_settings", lambda: {})
    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(base, "_req", lambda *a, **kw: {})
    meta = {"embed_provider": "openai", "embed_model": "m", "dim": 3,
            "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}
    monkeypatch.setattr(indices, "_index_meta_read", lambda *a: (meta, False))
    monkeypatch.setattr(embeddings, "cfg", lambda *a, **kw: actual)
    monkeypatch.setattr(embeddings, "embed", lambda texts, *a, **kw: sent.append(texts))

    def es_call(env, args):
        with mcp_context.use(mcp_context.McpContext(mcp_keys.context_from_env(env))):
            body, *_ = dispatch.run_tool("es_search", args, "w", scope_sel.ALL)
            return {"body": body}

    actual = {"provider": "openai", "model": "m", "dim": 3}
    fake.cfg["results"]["es_search"] = es_call
    row = fake.run(False, ids=["tools_embed"])["tools_embed"]
    assert row["status"] == "skipped" and row["paid"] is True and not sent
    assert fake.run(True, ids=["tools_embed"])["tools_embed"]["status"] == "incomplete" and not sent
    original = fake.cfg["embed"]
    fake.cfg["embed"] = actual
    fake.run(True, ids=["tools_embed"])
    assert sent == [[ct._EMBED_QUERY]]
    es_call({}, {"query": "通常の検索", "mode": "vector"})
    assert sent[-1] == ["通常の検索"]
    meta["embed_provider"] = "ollama"
    fake.cfg["embed"] = original
    actual.update(provider="ollama", url="http://other:11434")
    assert fake.run(False, ids=["tools_embed"])["tools_embed"]["status"] == "incomplete"
    assert sent[-1] == ["通常の検索"]
    actual["url"] = original["url"]
    fake.run(False, ids=["tools_embed"])
    assert sent[-1] == [ct._EMBED_QUERY]


def test_embed_row_is_skipped_without_the_search_tool(fake):
    fake.cfg["tools"].remove("es_search")
    assert fake.run()["tools_embed"]["status"] == "skipped"


def test_graph_row_fails_when_the_name_lookup_itself_fails_and_says_which_tool_was_not_run(fake):
    fake.cfg["tools"] += ["graph_neighbors", "graph_resolve", "graph_impact"]
    fake.cfg["results"]["name_lookup"] = {"error": True, "body": {"error": "ledger_unavailable"}}
    row = fake.run()["tools_graph"]
    assert row["status"] == "ng" and "name_lookup" in row["reason"]
    _match_graph_start(fake)
    fake.cfg["results"]["graph_resolve"] = {"body": {"candidates": []}}
    row = fake.run()["tools_graph"]
    assert row["status"] == "ok" and "graph_impact は起点の候補が無く流していない" in row["note"]


def test_documents_with_the_same_name_do_not_repeat_the_same_name_lookup(fake):
    fake.cfg["tools"] += ["graph_neighbors"]
    fake.cfg["results"]["list_docs"] = {"body": {"count": 2, "docs": [
        {"rel_path": "a/README.md", "state": "ready"}, {"rel_path": "b/README.md", "state": "ready"},
        {"rel_path": "c/readme.md", "state": "ready"}]}}
    fake.cfg["results"]["name_lookup"] = {"body": {"matches": []}}
    row = fake.run()["tools_graph"]
    assert row["status"] == "skipped" and "名前の台帳に一致がない" in row["reason"]
    assert fake.calls().count("name_lookup") == 1   # 表記だけ違う名前も、名前の検索と同じ見方で 1 回にまとめる


def test_repeated_names_do_not_use_up_the_tries_for_the_start_name(fake):
    fake.cfg["tools"] += ["graph_neighbors"]
    docs = [{"rel_path": f"d{i}/README.md", "state": "ready"} for i in range(12)] + [{"rel_path": "src/AAA.txt", "state": "ready"}]
    fake.cfg["results"]["list_docs"] = {"body": {"count": len(docs), "docs": docs}}
    fake.cfg["results"]["name_lookup"] = {"body": {"matches": []}}
    fake.run()
    assert fake.calls().count("name_lookup") == 2   # README と AAA を 1 回ずつ


@pytest.mark.slow
@pytest.mark.usefixtures("real_mcp_window")  # 本物の窓口へ鍵をつけて確かめる
def test_checks_go_through_the_window_and_close_the_key(window, monkeypatch):
    """常に動く窓口へ鍵をつけて確かめ、終わったら鍵を無効にする。"""
    from sherpa.store import mcp_keys
    port, _app = window
    monkeypatch.setenv("SHERPA_MCP_HTTP_PORT", str(port))
    made = []
    real = mcp_keys.issue_key
    monkeypatch.setattr(mcp_keys, "issue_key", lambda *a, **k: made.append(real(*a, **k)) or made[-1])
    rows = {r["id"]: r for r in ct.run_server_checks(uid="admin")}
    assert rows["tools_list"]["status"] == "ok", rows["tools_list"]
    assert rows["tools_docs"]["status"] != "incomplete", rows["tools_docs"]
    assert len(made) == 1 and mcp_keys.lookup_key(made[0]) is None
    def unavailable(*args, **kwargs):
        raise RuntimeError(SECRET_BODY)

    from sherpa.providers.codex import write_stage
    with monkeypatch.context() as patch:
        patch.setattr(write_stage, "arm", unavailable)
        failed = ct.run_server_checks(ids=["tools_list"])[0]
        assert failed["failed_stage"] == "制限時間の設定" and SECRET_BODY not in str(failed)
        assert [s["status"] for s in failed["stages"][:3]] == ["ok", "incomplete", "skipped"]
    monkeypatch.setattr(mcp_keys, "issue_key", unavailable)
    denied = ct.run_server_checks(ids=["tools_list"])
    assert denied[0]["failed_stage"] == "鍵の発行" and SECRET_BODY not in str(denied)
    monkeypatch.setenv("SHERPA_MCP_HTTP_PORT", "1")
    down = ct.run_server_checks()
    assert {r["status"] for r in down} == {"incomplete"} and "道具のサーバーが動いていない" in down[0]["reason"]


def test_pdf_outside_first_page_is_checked_without_full_scan(fake):
    fake.cfg["tools"].append("pdf_pages")

    def listing(env, args):
        if args.get("name_pattern") == ".pdf" and "state" not in args:
            return {"body": {"docs": [{"rel_path": "sample.PDF", "state": "ready"}]}}
        return {"body": {"docs": [{"rel_path": "sample.txt"}], "truncated": True}}

    fake.cfg["results"]["list_docs"] = listing
    assert fake.run(ids=["tools_office"])["tools_office"]["status"] == "ok"
    assert fake.calls() == ["list_docs", "list_docs", "list_docs", "pdf_pages", "doc_outline", "read_doc"]
    assert fake.cfg["timeouts"]["pdf_pages"] == 60


def test_graph_check_limits_only_the_diagnostic_traversal(fake):
    fake.cfg["tools"] += ["graph_neighbors", "graph_resolve", "graph_impact"]
    _match_graph_start(fake)
    fake.cfg["results"]["graph_resolve"] = {"body": {"candidates": [{"canonical_id": "demo"}]}}
    assert fake.run(ids=["tools_graph"])["tools_graph"]["status"] == "ok"
    assert fake.calls() == ["list_docs", "name_lookup", "graph_neighbors", "graph_resolve", "graph_impact"]
    assert fake.cfg["calls"][-3]["args"]["name"] == SECRET_FILE
    assert fake.cfg["calls"][-2]["args"]["name"] == SECRET_FILE
    assert fake.cfg["calls"][-1]["args"]["depth"] == 1
    assert fake.cfg["timeouts"]["graph_neighbors"] == 60


def test_graph_diagnostic_uses_public_seed_without_sampling_documents(fake, monkeypatch):
    worlds = []
    monkeypatch.setattr(ct, "_server_env", lambda world: worlds.append(world) or {})
    fake.cfg["tools"] += ["graph_neighbors", "graph_resolve", "graph_impact"]
    row = fake.run(ids=["tools_graph"], world="example", graph_seed=SECRET_FILE)["tools_graph"]
    assert worlds == ["example"]
    assert fake.calls() == ["graph_neighbors", "graph_resolve"]
    assert fake.cfg["calls"][0]["args"] == {"name": SECRET_FILE}
    assert row["status"] == "ok" and row["stages"][-1]["status"] == "skipped"
    assert "該当なし" in row["stages"][-2]["detail"]
    assert SECRET_FILE not in json.dumps(row, ensure_ascii=False)


@pytest.mark.parametrize("tool,body", [
    ("graph_neighbors", {"neighbors": [], "error_code": "graph_unavailable"}),
    ("es_search", {"hits": [], "degrade_reason": "es_query_failed"}),
])
def test_search_error_is_not_a_successful_empty_response(fake, tool, body):
    fake.cfg["tools"].append("graph_neighbors")
    fake.cfg["results"][tool] = {"body": {**body, "hint": SECRET_BODY}}
    key = "tools_graph" if tool == "graph_neighbors" else "tools_es"
    row = fake.run(ids=[key], graph_seed=SECRET_FILE)[key]
    assert row["status"] == row["stages"][-1]["status"] == "ng"
    assert row["stages"][0]["status"] == "ok"
    assert SECRET_BODY not in json.dumps(row, ensure_ascii=False)


def test_search_timeout_keeps_completed_stages(fake):
    fake.cfg["mode"] = "hang"
    row = fake.run(ids=["tools_es"])["tools_es"]
    assert row["status"] == "incomplete"
    assert [step["status"] for step in row["stages"]] == ["ok"] * 7 + ["incomplete"]
    assert "時間切れ" in row["stages"][-1]["detail"]


def test_admin_search_checks_keep_storage_and_mcp_results_separate(fake, monkeypatch):
    from sherpa import ops_checks, ops_search_checks as sc

    monkeypatch.setattr(sc.connectivity, "_mcp_world", lambda: "sample")
    monkeypatch.setattr(state, "read", lambda world: None)

    def inspect(kind, world):
        assert world == "sample"
        if kind == "neo4j":
            return {"seed": (SECRET_FILE, "demo"), "stages": [{"label": "グラフ", "status": "ok", "detail": "あり"}]}
        return {"seed": None, "stages": [{"label": "全文索引", "status": "ng", "detail": "索引は空です。"}]}

    monkeypatch.setattr(sc.search_diagnostics, "inspect_storage", inspect)
    fake.cfg["tools"] += ["graph_neighbors", "graph_resolve", "graph_impact"]
    fake.cfg["results"]["graph_resolve"] = {"body": {"candidates": [{"name": SECRET_FILE, "canonical_id": "demo"}]}}
    fake.cfg["results"]["graph_impact"] = {"body": {"start": {"canonical_id": "demo"}, "impact": [{"canonical_id": "other", "distance": 1}]}}
    items = [{"id": "mcp." + cid, "label": cid} for cid in ("tools_graph", "tools_es")]
    rows = {r["id"]: r for r in ops_checks._run_group("mcp", items, False, "admin", {}, {})}
    graph, es = rows["mcp.tools_graph"], rows["mcp.tools_es"]
    assert graph["status"] == "ok" and graph["stages"][0]["label"] == "グラフ"
    assert "graph_impact" in fake.calls() and "list_docs" not in fake.calls()
    assert SECRET_FILE not in json.dumps(rows, ensure_ascii=False)
    assert es["status"] == "ng" and es["reason"] == "索引は空です。"
    assert es["stages"][-1]["status"] == "skipped" and "es_search" not in fake.calls()


@pytest.mark.parametrize("kind,expected", [("timeout", "incomplete"), ("row_cap", "incomplete"), ("result_cap", "ok")])
def test_graph_diagnostic_distinguishes_overload_from_limited_probe(fake, kind, expected):
    fake.cfg["tools"].append("graph_resolve")
    fake.cfg["results"]["graph_resolve"] = {"body": {"candidates": [], "coverage": {"limits": [{"kind": kind}]}}}
    row = fake.run(ids=["tools_graph"], graph_seed=SECRET_FILE)["tools_graph"]
    assert row["status"] == row["stages"][-1]["status"] == expected


def test_mcp_stages_never_echo_unrecognized_error_codes(fake):
    fake.cfg["results"]["read_doc"] = {"error": True, "body": {"error": "my_private_value"}}
    fake.cfg["results"]["es_search"] = {"body": {"hits": [], "degrade_reason": "my_private_value"}}
    rows = fake.run()
    assert all(row["stages"] for row in rows.values())
    assert "my_private_value" not in json.dumps(rows)
    assert [s["status"] for s in rows["tools_read"]["stages"][-3:]] == ["ok", "ng", "ok"]
    assert rows["tools_embed"]["stages"][-1]["status"] == "incomplete"


def test_vector_response_without_hits_is_not_success(fake):
    fake.cfg["results"]["es_search"] = {"body": {}}
    row = fake.run(ids=["tools_embed"])["tools_embed"]
    assert row["stages"][-1]["status"] == row["status"] == "incomplete"


def test_office_checks_use_the_same_full_path_for_original_and_chat(fake):
    fake.cfg["tools"].append("docx_paragraphs")
    path = "資料/設計/" + SECRET_FILE + ".docx"
    fake.cfg["results"]["list_docs"] = lambda env, args: {"body": (
        {"docs": [{"rel_path": path, "state": "ready"}]} if args.get("name_pattern") == ".docx" else
        {"docs": [{"rel_path": "example.doc", "state": "ready"}], "truncated": True})}
    fake.cfg["results"]["read_doc"] = {"body": {"error": SECRET_BODY, "error_code": "derived_unavailable"}}
    row = fake.run(ids=["tools_office"])["tools_office"]
    assert row["status"] == "ng" and "Word" in row["failed_stage"]
    assert fake.calls()[-3:] == ["docx_paragraphs", "doc_outline", "read_doc"]
    assert all(c["args"]["doc_id"] == path for c in fake.cfg["calls"][-3:])
    assert [s["status"] for s in row["stages"][-3:]] == ["ok", "ok", "ng"]
    assert "変換済み本文" in row["stages"][-1]["detail"]
    assert SECRET_FILE not in str(row) and SECRET_BODY not in str(row)


@pytest.mark.parametrize("body", [{}, {"doc_id": "different", "text": "x"},
                                  {"doc_id": SECRET_FILE + ".txt", "text": "1:  \n2:   "}])
def test_read_rejects_missing_or_wrong_document(fake, body):
    fake.cfg["results"]["read_doc"] = {"body": body}
    assert fake.run(ids=["tools_read"])["tools_read"]["status"] == "ng"


def test_repeated_read_requests_fetch_full_response_for_validation(fake):
    fake.cfg["tools"].append("docx_paragraphs")
    fake.cfg["results"]["list_docs"] = {"body": {"docs": [{"rel_path": "例.docx", "state": "ready"}]}}
    replies = iter([{"doc_id": "例.docx", "text": "例"}, {"same_as_call": 1},
                    {"doc_id": "例.docx", "text": "例"}])
    fake.cfg["results"]["read_doc"] = lambda env, args: {"body": next(replies)}
    rows = fake.run(ids=["tools_read", "tools_office"])
    assert rows["tools_office"]["status"] == "ok" and fake.calls().count("read_doc") == 3


def test_office_clipped_without_any_slide_is_incomplete(fake):
    fake.cfg["tools"].append("pptx_slides")
    fake.cfg["results"]["list_docs"] = {"body": {"docs": [{"rel_path": "例.pptx", "state": "ready"}]}}
    fake.cfg["results"]["pptx_slides"] = {"body": {"slides": [], "byte_clipped": True}}
    row = fake.run(ids=["tools_office"])["tools_office"]
    assert row["status"] == "incomplete" and "PowerPoint" in row["failed_stage"]
    assert "容量上限" in row["stages"][-3]["detail"]


@pytest.mark.parametrize("hits,expected", [
    ([], "incomplete"), ([{"doc_id": "other", "text": SECRET_BODY}], "incomplete"),
    ([{"doc_id": SECRET_FILE, "text": ""}], "incomplete"),
    ([{"doc_id": SECRET_FILE, "text": SECRET_BODY}], "ok"),
])
def test_public_es_requires_selected_document_text(fake, hits, expected):
    fake.cfg["results"]["es_search"] = {"body": {"hits": hits}}
    row = fake.run(ids=["tools_es"], es_sample=(SECRET_FILE, SECRET_BODY), verify_public=True)["tools_es"]
    assert row["status"] == expected
    assert fake.cfg["calls"][-1]["args"]["mode"] == "keyword"
    assert SECRET_FILE not in str(row) and SECRET_BODY not in str(row)


@pytest.mark.parametrize("cid,impact", [("wrong", []), ("demo", []), ("demo", [{}])])
def test_public_graph_needs_matching_node_and_non_empty_impact(fake, cid, impact):
    fake.cfg["tools"] += ["graph_resolve", "graph_impact"]
    fake.cfg["results"]["graph_resolve"] = {"body": {"candidates": [{"name": SECRET_FILE, "canonical_id": cid}]}}
    fake.cfg["results"]["graph_impact"] = {"body": {"start": {"canonical_id": "demo"}, "impact": impact}}
    row = fake.run(ids=["tools_graph"], graph_seed=SECRET_FILE, graph_id="demo", verify_public=True)["tools_graph"]
    assert row["status"] == "incomplete"
    assert ("graph_impact" in fake.calls()) == (cid == "demo")
    assert SECRET_FILE not in str(row)


@pytest.mark.parametrize("code", ["es_unavailable", "es_query_failed", "es_query_rejected"])
def test_es_failure_explains_known_causes_only(fake, code):
    fake.cfg["results"]["es_search"] = {"body": {"degrade_reason": code, "hits": [], "hint": SECRET_BODY}}
    row = fake.run(ids=["tools_es"])["tools_es"]
    assert row["status"] == "ng" and SECRET_BODY not in str(row)
    assert "検索に失敗しました" not in row["stages"][-1]["detail"]


@pytest.mark.parametrize("seed,impact,status", [
    (None, [], "incomplete"),
    ((SECRET_FILE, "private-id"), [], "incomplete"),
    ((SECRET_FILE, "private-id"), [{"canonical_id": "next-id", "distance": 1}], "ok"),
])
def test_graph_only_uses_code_layer_and_fixed_publication(fake, monkeypatch, seed, impact, status):
    from sherpa import ops_search_checks as checks
    from sherpa.publication import binding

    def inspect(kind, world):
        assert (kind, world) == ("neo4j", "example")
        return {"seed": seed, "stages": [{"label": "グラフ", "status": "ok" if seed else "ng", "detail": "確認"}]}

    monkeypatch.setattr(checks.search_diagnostics, "inspect_storage", inspect)
    monkeypatch.setattr(ct, "_server_env", lambda *a: pytest.fail("一般診断の環境を構築した"))
    fake.cfg["tools"] = BASE + ["graph_resolve", "graph_impact"]
    fake.cfg["results"]["graph_resolve"] = {"body": {"candidates": [{"name": SECRET_FILE, "canonical_id": "private-id"}]}}
    fake.cfg["results"]["graph_impact"] = {"body": {"start": {"canonical_id": "private-id"}, "impact": impact}}
    with binding.select("example", {"id": "private-slot"}):
        row = checks.verify_graph_only("example", "tester")
    assert row["status"] == status
    assert all(value not in str(row) for value in (SECRET_FILE, "private-id", "next-id", "private-slot"))
    if seed:
        assert fake.cfg["env"]["SHERPA_MCP_LAYER"] == "code"
        assert fake.cfg["env"]["SHERPA_MCP_PUBLICATION"] == "private-slot"
        assert fake.cfg["env"]["SHERPA_MCP_WORLD"] == "example"
        assert fake.calls() == ["graph_resolve", "graph_impact"]
    else:
        assert not fake.opened


@pytest.mark.parametrize("storage_status", ["ok", "ng", "incomplete"])
def test_es_only_checks_fixed_publication_without_embedding(fake, monkeypatch, storage_status):
    from sherpa import ops_search_checks as checks
    from sherpa.publication import binding

    def inspect(kind, world):
        assert (kind, world) == ("elasticsearch", "example")
        seed = (SECRET_FILE, SECRET_BODY) if storage_status == "ok" else None
        return {"seed": seed, "stages": [{"label": "全文索引", "status": storage_status, "detail": "確認"}]}

    monkeypatch.setattr(checks.search_diagnostics, "inspect_storage", inspect)
    monkeypatch.setattr(ct, "_server_env", lambda *a: pytest.fail("一般診断の環境を構築した"))
    monkeypatch.setattr(ct, "resolve_embed", lambda *a, **kw: pytest.fail("埋め込み設定を解決した"))
    fake.cfg["results"]["es_search"] = {"body": {"hits": [{"doc_id": SECRET_FILE, "text": SECRET_BODY}]}}
    with binding.select("example", {"id": "private-slot"}):
        row = checks.verify_es_only("example", "tester")
    assert row["status"] == storage_status
    assert all(value not in str(row) for value in (SECRET_FILE, SECRET_BODY, "private-slot"))
    if storage_status == "ok":
        env = fake.cfg["env"]
        assert env["SHERPA_MCP_PUBLICATION"] == "private-slot"
        assert env["SHERPA_MCP_WORLD"] == "example"
        assert env.get("SHERPA_MCP_LAYER") != "code"
        assert env[ct.mcp_context.CHECK_PAID_ENV] == "0"
        assert fake.cfg["calls"] == [{"tool": "es_search", "args": {"query": SECRET_BODY, "mode": "keyword"}}]
    else:
        assert not fake.opened
        assert row["stages"][-1]["status"] == "skipped"


@pytest.mark.parametrize("body,status", [
    ({"hits": [{"doc_id": SECRET_FILE, "text": SECRET_BODY}]}, "incomplete"),
    ({"hits": [], "degrade_reason": "es_unavailable"}, "ng"),
])
def test_missing_public_records_still_probe_keyword_but_never_confirm_document(fake, monkeypatch, body, status):
    from sherpa import ops_search_checks as checks

    monkeypatch.setattr(checks.connectivity, "_mcp_world", lambda: "sample")
    monkeypatch.setattr(state, "read", lambda world: None)
    monkeypatch.setattr(checks.search_diagnostics, "inspect_storage", lambda *a: {
        "source_unavailable": True, "seed": None,
        "stages": [{"label": "照合する資料", "status": "incomplete", "detail": "未確認"}]})
    fake.cfg["results"]["es_search"] = {"body": body}
    row, = checks.run(["tools_es"], False, "admin")
    assert fake.calls() == ["es_search"]
    assert fake.cfg["calls"][0]["args"] == {"query": "確認", "mode": "keyword"}
    assert row["status"] == status
    assert row["stages"][-2]["status"] == ("ok" if status == "incomplete" else "ng")
    assert row["stages"][-1]["status"] == "incomplete"
    assert SECRET_FILE not in str(row) and SECRET_BODY not in str(row)


def test_office_legacy_excel_failure_is_visible_and_recovers_without_masking_pdf(fake):
    fake.cfg["tools"].append("pdf_pages")
    path = "資料/" + SECRET_FILE + ".XLS"

    def listing(env, args):
        if args == {"name_pattern": ".xls", "doctype": "Excel(旧)", "limit": 50}:
            return {"body": {"docs": [{"rel_path": "other.xlsx"}, {"rel_path": path}]}}
        if args.get("name_pattern") == ".pdf":
            return {"body": {"docs": [{"rel_path": "a.pdf"}]}}
        return {"body": {"docs": [{"rel_path": f"{n}.xlsx"} for n in range(50)], "truncated": True}}

    fake.cfg["results"]["list_docs"] = listing
    normal = fake.cfg["results"]["read_doc"]
    fake.cfg["results"]["read_doc"] = lambda env, args: (
        {"body": {"error": "read_failed"}} if args["doc_id"] == path else normal(env, args))
    row = fake.run(ids=["tools_office"])["tools_office"]
    assert row["status"] == "ng" and "旧Excel" in row["failed_stage"]
    assert [c["args"]["doc_id"] for c in fake.cfg["calls"] if c["tool"] == "read_doc"] == [path, "a.pdf"]
    assert row["stages"][-1]["status"] == "ok"
    assert SECRET_FILE not in str(row) and SECRET_BODY not in str(row)
    fake.cfg["results"]["read_doc"] = normal
    assert fake.run(ids=["tools_office"])["tools_office"]["status"] == "ok"


@pytest.mark.parametrize("docs", [[], [{"rel_path": "sample.txt"}]])
def test_partial_walk_keeps_healthy_reads_but_not_success(fake, docs):
    fake.cfg["results"]["list_docs"] = {"body": {"docs": docs, "walk_incomplete": True}}
    row = fake.run(ids=["tools_read"])["tools_read"]
    assert row["status"] == "incomplete" and "list_docs" in row["failed_stage"]
    assert ("read_doc" in fake.calls()) == bool(docs)


def test_legacy_diagnostics_do_not_initialize_or_read_unverified_derivatives(fake, monkeypatch):
    from sherpa import ops_search_checks as checks
    from sherpa.publication import binding

    monkeypatch.setattr(checks.connectivity, "_mcp_world", lambda: "sample")
    monkeypatch.setattr(state, "read", lambda world: None)
    monkeypatch.setattr(store, "get_world_status_row", lambda w: {"last_sig": "legacy"})
    monkeypatch.setattr(state, "ensure", lambda w: pytest.fail("診断中に公開記録を変更"))
    monkeypatch.setattr(ct, "_server_env", lambda world: binding.child_env())
    read, es = checks.run(["tools_read", "tools_es"], False, "admin")
    assert read["status"] == "ok" and es["status"] == "incomplete"
    assert fake.cfg["env"]["SHERPA_MCP_PUBLICATION"] == "originals-only"
    assert "未作成" in es["reason"] and "es_search" not in fake.calls()
