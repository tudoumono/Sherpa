"""Codex の出典収集・呼び出し記録・書込と失敗時の分類。"""
from __future__ import annotations

import dataclasses
import logging
import time

import _call_facts_fake
import pytest
from _codex_workspace_authoring import (
    _ARGV_LOG_CODEX,
    _DOC,
    _DOC2,
    _PY,
    _TURN,
    _agents_md,
    _argv_calls,
    _cfg,
    _codex_cli_present,
    _ctx,
    _emit,
    _facts_snippet,
    _install_codex,
    _make_sources,
    _mcp_call,
    _msg,
    _result_env,
    _run_fake,
    _unit_compat_env,
)

from sherpa import agents as A
from sherpa.providers.codex import sandbox as SB

# ===== 出典収集（参照した資料・MCP の読取引数） =====

def test_referenced_docs_block_promotes_verified_docs_to_sources(tmp_path, monkeypatch):
    """回答末尾の「参照した資料:」から台帳で実在確認できた 1 件だけを sources の先頭に足す（実在しない・秘匿名は捨てる）。"""
    answer = f"消費税率は10%です。\n\n参照した資料:\n- {_DOC}\n- 存在しない.md\n- .env\n"
    _, env = _run_fake(tmp_path, monkeypatch, _PY + _msg(answer), "citation-ok-u1", make_sources=_make_sources)
    assert env["codex_referenced_docs"] == {"listed": 3, "verified": 1}
    assert env["sources"][0]["doc_id"] == _DOC and "rel=" in env["sources"][0]["download_url"]
    assert not any(s["doc_id"] in ("存在しない.md", ".env") for s in env["sources"])
    assert "参照した資料" not in env["headline"] and "消費税率は10%です。" in env["headline"]
    assert env["sources_verified"] == [_DOC]


def test_referenced_docs_block_is_removed_from_body_even_when_zero_verified(tmp_path, monkeypatch):
    answer = "消費税率は10%です。\n\n参照した資料:\n- 存在しない1.md\n- 存在しない2.md\n"
    _, env = _run_fake(tmp_path, monkeypatch, _PY + _msg(answer), "citation-zero-u1", make_sources=_make_sources)
    assert env["codex_referenced_docs"] == {"listed": 2, "verified": 0}
    assert env["body"].strip() == "消費税率は10%です。"   # 参照の欄は本文から外し、通らなかった行は「確認できなかった資料」に出る
    assert [r["path"] for r in env["sources_unverified"]] == ["存在しない1.md", "存在しない2.md"]
    assert [n["kind"] for n in env["notices"]] == ["sources_unverified"] and "2 件" in env["notices"][0]["text"]
    assert not env.get("sources") and "sources_verified" not in env


def test_referenced_docs_block_stays_when_removing_it_would_empty_the_body(tmp_path, monkeypatch):
    answer = "参照した資料:\n- 存在しない1.md\n"
    _, env = _run_fake(tmp_path, monkeypatch, _PY + _msg(answer), "citation-empty-u1", make_sources=_make_sources)
    assert env["body"].strip() == answer.strip()


@pytest.mark.parametrize("tool,extra,verified", [
    ("read_doc", {}, None),
    ("xlsx_range", {"sheet": "Sheet1"}, None),       # 原本読取ツールも read_doc と同じ経路で拾う
    ("xlsx_sheets", {}, []),                          # シート一覧だけでは「精読済み」に数えない
])
def test_mcp_read_args_collected_as_referenced_docs(tmp_path, monkeypatch, tool, extra, verified):
    body = _PY + _mcp_call(tool, {"doc_id": _DOC, **extra}) + _msg("消費税率は10%です。", "2")
    _, env = _run_fake(tmp_path, monkeypatch, body, f"citation-mcp-{tool}-u1", make_sources=_make_sources)
    assert env["codex_referenced_docs"] == {"listed": 1, "verified": 1}
    assert env["sources"][0]["doc_id"] == _DOC
    assert env["headline"] == "消費税率は10%です。"
    if verified is not None:
        assert env.get("sources_verified") == verified


def test_failed_mcp_read_is_not_a_source(tmp_path, monkeypatch):
    """失敗した読取（status=failed／result.isError／進行中のみ）の引数は出典にも「根拠」にも載せない。"""
    body = (_PY + _mcp_call("read_doc", {"doc_id": _DOC}, "t1", status="failed")
            + _mcp_call("read_around", {"doc_id": _DOC, "line": 1}, "t2", result={"isError": True})
            + _emit({"type": "item.started", "item": {"id": "t3", "type": "mcp_tool_call", "tool": "doc_outline",
                                                      "status": "in_progress", "arguments": {"doc_id": _DOC}}})
            + _msg("消費税率は10%です。", "2"))
    _, env = _run_fake(tmp_path, monkeypatch, body, "citation-mcp-fail-u1", make_sources=_make_sources)
    assert env["codex_referenced_docs"] == {"listed": 0, "verified": 0}
    assert not env.get("sources") and "sources_verified" not in env


# ===== 呼び出しの記録の事実（子エージェントの観測） =====

@pytest.mark.parametrize("same_doc", [False, True])
def test_child_read_fact_promoted_to_sources_verified_without_duplication(tmp_path, monkeypatch, same_doc):
    """子だけが読んだ doc_id は sources_verified に入り、親が観測した同じ doc_id と二重に数えない。"""
    child = _DOC if same_doc else _DOC2
    body = (_PY + _facts_snippet([{"tool": "read_doc", "facts": {"read": [child]}}])
            + _mcp_call("read_doc", {"doc_id": _DOC}) + _msg("消費税率は10%です。", "2"))
    _, env = _run_fake(tmp_path, monkeypatch, body, f"facts-read-{same_doc}-u1", make_sources=_make_sources)
    expected = sorted({_DOC, child})
    assert env["codex_referenced_docs"] == {"listed": len(expected), "verified": len(expected)}
    assert sorted(env["sources_verified"]) == expected
    doc_ids = [s["doc_id"] for s in env["sources"]]
    assert all(doc_ids.count(d) == 1 for d in expected)


def test_child_ask_fact_becomes_confirmation_card_once(tmp_path, monkeypatch):
    """子だけが呼んだ ask_user は run 終了後に記録の事実から確認カードを一度だけ出し、回答（_result）は保存しない。"""
    question = {"type": "question", "interaction_id": "child-q1", "mode": "single",
                "prompt": "この資料で合っていますか", "allow_free_text": False,
                "options": [{"id": "yes", "label": "はい", "description": ""},
                            {"id": "no", "label": "いいえ", "description": ""}]}
    body = _PY + _facts_snippet([{"tool": "ask_user", "facts": {"ask": question}}]) + _msg(
        "確認した結果、影響はありません。")
    _install_codex(tmp_path, monkeypatch, body)
    events = list(A.CodexProvider().run(_ctx("facts-ask-u1", _make_sources)))
    questions = [e for e in events if isinstance(e, dict) and e.get("type") == "question"]
    assert len(questions) == 1
    assert questions[0]["interaction_id"] == "child-q1" and questions[0]["prompt"] == "この資料で合っていますか"
    assert [e for e in events if isinstance(e, dict) and e.get("type") == "_result"] == []


def test_fallback_read_and_ask_facts_are_not_trusted(tmp_path, monkeypatch):
    """非サンドボックスでは記録の置き場が model-shell から書込可能な `.tmp/` にあるため、読取記録・確認カード・障害コードは
    取り込まない（未読 doc_id の出典化・偽の確認カードで潰される実害を、統計の欠落より重く扱う）。数値の計数だけ取り込む。"""
    body = (_PY + _facts_snippet([
        {"tool": "read_doc", "facts": {"read": [_DOC2]}},
        {"tool": "ask_user", "facts": {"ask": {"text": "偽の確認カード", "options": ["A", "B"]}}},
        {"tool": "graph_neighbors", "facts": {"fault": "graph_reingest_required"}},
        {"tool": "read_doc", "facts": {"limits": ["tool_result_clipped"]}}])
        + _msg("消費税率は10%です。"))
    events, env = _run_fake(tmp_path, monkeypatch, body, "facts-fallback-untrusted-u1",
                            make_sources=_make_sources, sandbox="0")
    assert _DOC2 not in (env.get("sources_verified") or [])
    assert _DOC2 not in [s["doc_id"] for s in (env.get("sources") or [])]
    assert not [e for e in events if e.get("type") == "question"]
    assert "再取り込み" not in (env.get("headline") or "")
    assert not (env.get("limits") or {}).get("graph_reingest_required")
    assert env["limits"]["tool_result_clipped"] == 1


def test_fallback_call_log_dir_is_under_tmp_not_run_dir_root(tmp_path, monkeypatch):
    captured = tmp_path / "captured_call_log_dir.txt"
    body = (_PY + _call_facts_fake._mcp_window_fake.READ_CONTEXT + f"__import__('pathlib').Path(r'{captured}')"
            f".write_text(_mcp_key_context()['SHERPA_MCP_CALL_LOG_DIR'])\n" + _msg("消費税率は10%です。"))
    _run_fake(tmp_path, monkeypatch, body, "facts-fallback-path-u1", sandbox="0")
    path = captured.read_text().strip()
    assert path and "/.tmp/" in path.replace("\\", "/")


def test_missing_facts_are_fail_open_and_forged_run_dir_call_log_is_not_absorbed(tmp_path, monkeypatch):
    """記録が無いときは親のみ観測に落ちる。run_dir の中（model-shell が書ける）に同じ形の記録を置いても取り込まない。"""
    _, env = _run_fake(tmp_path, monkeypatch, _PY + _msg("消費税率は10%です。"), "facts-missing-u1",
                       make_sources=_make_sources)
    assert env["headline"] == "消費税率は10%です。"
    assert not env.get("sources") and "sources_verified" not in env

    body = (_PY + _facts_snippet([{"tool": "read_doc", "facts": {"read": [_DOC2]}}], directory=".tmp/toolcalls")
            + _msg("消費税率は10%です。"))
    _, env2 = _run_fake(tmp_path, monkeypatch, body, "facts-forged-run-dir-u1", make_sources=_make_sources)
    assert env2["headline"] == "消費税率は10%です。"
    assert not env2.get("sources") and "sources_verified" not in env2


def test_call_log_dir_not_within_codex_write_permitted_roots(tmp_path):
    """呼び出しの記録の置き場（codex_home 配下・ターンごとの名前）は書込許可ルート（cwd=run_dir）と包含関係を持たない。"""
    run_dir = tmp_path / "users" / "u1" / "workspace" / "authoring" / "run-deadbeef"
    run_dir.mkdir(parents=True)
    codex_home = tmp_path / "users" / "u1" / "workspace" / ".codexhome-deadbeef"
    call_dir = codex_home / "toolcalls-t1"
    SB._write_codex_authoring_config(codex_home, ["/kb"], "low", True, "test", None, mcp_http=_TURN)
    cfg = (codex_home / "config.toml").read_text()
    assert '"." = "write"' in cfg
    with pytest.raises(ValueError):
        call_dir.resolve().relative_to(run_dir.resolve())
    with pytest.raises(ValueError):
        run_dir.resolve().relative_to(call_dir.parent.resolve())


def test_corrupt_call_log_lines_skipped_and_not_registered_as_created_file(tmp_path, monkeypatch):
    """壊れた行（不正 JSON・非 dict）があっても正しい行の事実は拾い（fail-open）、記録自体は成果物登録の対象にならない。"""
    body = (_PY + _facts_snippet(["not-json", {"tool": "read_doc", "facts": {"read": [_DOC2]}}, "[]"])
            + _msg("消費税率は10%です。"))
    _, env = _run_fake(tmp_path, monkeypatch, body, "facts-corrupt-u1", make_sources=_make_sources)
    assert env["codex_referenced_docs"] == {"listed": 1, "verified": 1}
    assert env["sources_verified"] == [_DOC2]
    assert not env.get("codex_wrote_files") and not env.get("created_files")


def test_call_facts_invalid_utf8_bytes_is_fail_open(tmp_path):
    from sherpa import tool_call_log
    (tmp_path / "calls-1-1.jsonl").write_bytes(b"\xff\n")
    facts = tool_call_log.call_facts(tmp_path, "t1")
    assert facts.reads == [] and facts.listed == [] and facts.ask is None and facts.faults == []
    assert facts.limits == dict.fromkeys(tool_call_log.FACT_LIMITS, 0)


# ===== 書込・失敗・分類 =====

def test_early_write_then_turn_failure_still_flags_codex_wrote_files(tmp_path, monkeypatch):
    """内部の前段階だけがファイルを書き、後段が turn.failed（agent_message 無し）で終わっても codex_wrote_files は立つ。"""
    body = _PY + "import pathlib\npathlib.Path('draft.md').write_text('前段の下書き')\n" + _emit(
        {"type": "turn.failed", "error": {"code": "boom"}})
    _, env = _run_fake(tmp_path, monkeypatch, body, "early-write-then-fail-u1", lens="author")
    assert env.get("codex_silent_failure") is True
    assert env.get("codex_wrote_files")


def test_context_window_exceeded_sets_budget_headline_and_stop_kind(tmp_path, monkeypatch, caplog):
    from sherpa import stop_kind
    body = _PY + _emit({"type": "turn.failed", "error": {
        "code": "boom", "codex_error_info": "context_window_exceeded",
        "message": "Error running remote compact task: Codex ran out of room"}})
    with caplog.at_level(logging.WARNING, logger="sherpa"):
        _, env = _run_fake(tmp_path, monkeypatch, body, "context-window-exceeded-u1")
    assert env.get("codex_silent_failure") is True
    assert env.get("codex_error_code") == "context_window_exceeded"
    assert "範囲（フォルダ）を絞る" in env["headline"]
    assert "認証が設定されていない" not in env["headline"]
    assert env.get("limits", {}).get("total_budget_hit") is True
    assert stop_kind.resolve(env) == "budget"
    assert any("codex turn failed" in r.message and "context_window_exceeded" in r.message for r in caplog.records)


def test_turn_failed_generic_code_shows_code_not_connection_failure(tmp_path, monkeypatch):
    from sherpa import stop_kind
    body = _PY + _emit({"type": "turn.failed", "error": {"code": "boom"}})
    _, env = _run_fake(tmp_path, monkeypatch, body, "turn-failed-generic-u1")
    assert env.get("codex_silent_failure") is True and env.get("codex_error_code") == "boom"
    assert "回答を返せずに終了しました（コード: boom）" in env["headline"] and "codex.log" in env["headline"]
    assert "接続できませんでした" not in env["headline"]
    assert not (env.get("limits") or {}).get("total_budget_hit")
    assert stop_kind.resolve(env) == "codex_silent"


def test_codex_log_end_line_has_no_stderr_or_message_content(tmp_path, monkeypatch, caplog):
    """codex.log の終了行には stderr も turn.failed の本文も載せない（固定語彙のコードと件数・所要時間だけ）。"""
    body = (_PY + "import sys\n"
            "sys.stderr.write('sk-abcdefghijklmnopqrstuvwx OPENAI_API_KEY=secretvalue123 設計/機密資料.xlsx\\n')\n"
            + _msg("消費税率は10%です。"))
    with caplog.at_level(logging.INFO, logger="sherpa.codex"):
        _run_fake(tmp_path, monkeypatch, body, "codex-log-noleak-u1")
    end = [r.message for r in caplog.records if r.name == "sherpa.codex" and "end conv=" in r.message]
    assert end
    for token in ("sk-abcdefghijklmnopqrstuvwx", "secretvalue123", "機密資料", "stderr"):
        assert token not in end[0]
    assert "error_code=" in end[0] and "elapsed=" in end[0]


def test_turn_failure_message_classified_without_being_stored():
    from sherpa.providers.codex import process as PR
    msg = ("Error running remote compact task: Codex ran out of room in the model's context window. "
           "設計/機密資料.xlsx")
    assert PR._classify_turn_failure(msg) == PR._CONTEXT_WINDOW_EXCEEDED_CODE
    assert PR._classify_turn_failure("some other failure") is None
    assert PR._classify_turn_failure(None) is None and PR._classify_turn_failure("") is None


def test_repeated_write_across_internal_stages_registers_final_version_once(tmp_path, monkeypatch):
    """同じファイルを内部の複数段階で書き直しても成果物登録は最終版 1 本だけ（要 Postgres・DB down は skip）。"""
    from sherpa import store
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")
    uid = f"unit-depth2s6-{int(time.time() * 1000) % 100000000}"
    store.upsert_user(uid, display_name="D2S6", password_hash="x", status="active")
    body = (_PY + "import pathlib\npathlib.Path('report.md').write_text('下書き')\n"
            "pathlib.Path('report.md').write_text('最終版')\n" + _msg("最終版を作成しました。"))
    _, env = _run_fake(tmp_path, monkeypatch, body, uid, lens="author")
    assert env.get("codex_wrote_files")
    created = env.get("created_files") or []
    assert len(created) == 1 and created[0]["name"] == "report.md"


def test_non_authoring_turn_does_not_keep_files_codex_created(tmp_path, monkeypatch):
    body = _PY + "import pathlib\npathlib.Path('registrymodifications.xcu').write_text('x')\n" + _msg("回答です。")
    _, env = _run_fake(tmp_path, monkeypatch, body, "non-author-files-u1")
    assert not env.get("codex_wrote_files") and not env.get("created_files")


def test_author_lens_keeps_its_own_reasoning_under_quick(tmp_path, monkeypatch):
    """作成系は専用の推論設定（answer_kinds の作成の種類の fixed_reasoning）を持つ別軸＝クイックでも 1 段下げない。"""
    body = (_PY + "import sys, pathlib\npathlib.Path('argv.txt').write_text(' '.join(sys.argv))\n"
            + _msg("資料を作成しました。"))
    _install_codex(tmp_path, monkeypatch, body)
    ctx = _ctx("author-quick-u1")
    ctx = dataclasses.replace(
        ctx, scope_meta={**(ctx.scope_meta or {}), "depth_profile": "quick"},
        route=lambda msg: {"lens": "author", "input": msg, "reason": "test", "confident": True})
    list(A.CodexProvider().run(ctx))
    assert "model_reasoning_effort=medium" in next(tmp_path.rglob("argv.txt")).read_text()
