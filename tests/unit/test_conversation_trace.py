"""`scripts/reports/conversation_trace.py`（make trace）: 段と道具の時刻順・ヒット件数・トークンの増分、伏せ字の自己検査、
セッション記録が無いときの欠落の明示。値はすべて架空。"""
import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "conversation_trace", Path(__file__).resolve().parents[2] / "scripts" / "reports/conversation_trace.py")
CT = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = CT
_SPEC.loader.exec_module(CT)

_Q_AT = datetime(2026, 10, 1, 0, 0, 0, tzinfo=timezone.utc)
_A_AT = datetime(2026, 10, 1, 0, 5, 0, tzinfo=timezone.utc)
_QUERY = "架空の項目名"
_DOC = "src/sample/架空資料.cbl"


def _ts(sec: int) -> str:
    return f"2026-10-01T00:{sec // 60:02d}:{sec % 60:02d}.000Z"


def _ev(sec, type_, payload):
    return {"timestamp": _ts(sec), "type": type_, "payload": payload}


def _mcp(sec, cid, tool, args, result, secs=1):
    return [
        _ev(sec, "response_item", {"type": "function_call", "name": tool, "namespace": "mcp__sherpa",
                                   "arguments": json.dumps(args, ensure_ascii=False), "call_id": cid}),
        _ev(sec + secs, "event_msg", {"type": "mcp_tool_call_end", "call_id": cid,
                                      "invocation": {"server": "sherpa", "tool": tool, "arguments": args},
                                      "duration": {"secs": secs, "nanos": 0},
                                      "result": {"Ok": {"content": [{"type": "text", "text": json.dumps(
                                          result, ensure_ascii=False)}], "isError": False}}}),
    ]


def _tokens(sec, row):
    keys = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
    return _ev(sec, "event_msg", {"type": "token_count", "info": {"last_token_usage": dict(zip(keys, row))}})


def _exec(sec, cid, cmd, exit_code, output):
    inner = json.dumps({"cmd": cmd}, ensure_ascii=False)
    return [
        _ev(sec, "response_item", {"type": "custom_tool_call", "name": "exec", "call_id": cid,
                                   "input": f"const r = await tools.exec_command({inner});\ntext(r);\n"}),
        _ev(sec + 1, "response_item", {"type": "custom_tool_call_output", "call_id": cid, "output": [
            {"type": "input_text", "text": json.dumps({"chunk_id": "k", "exit_code": exit_code, "output": output})}]}),
    ]


def _write(path: Path, meta: dict, events: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"timestamp": _ts(1), "type": "session_meta", "payload": meta}] + events
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")


def _sessions(users_dir: Path) -> None:
    base = users_dir / "u1" / "workspace" / ".codex-sessions" / "7" / "sessions" / "2026" / "10" / "01"
    parent = [
        _ev(5, "event_msg", {"type": "task_started"}),
        _ev(5, "event_msg", {"type": "user_message", "message": "最初の依頼の全文（架空）"}),
        *_mcp(10, "c1", "ripgrep_search", {"query": _QUERY, "item": "I-alpha", "zz_secret_key": "社外秘の値"},
              {"hits": [{"doc_id": _DOC}, {"doc_id": _DOC}, {"doc_id": _DOC}], "truncated": True, "next_offset": 3}),
        _tokens(12, [100, 50, 10, 5]),
        _tokens(13, ["x", 0, 0, 0]),
        _ev(14, "event_msg", {"type": "token_count", "info": {"last_token_usage": "oops"}}),
        *_exec(15, "c2", f"rg -n 架空語 {_DOC}", 0, "a\nb\n"),
        *_mcp(17, "c3", "ledger_item_put", {"id": "I-alpha", "kind": "flow", "subject": "架空の対象",
                                            "required_checks": ["source"], "evidence": [],
                                            "status": "not_found_in_scope", "reason": "見つからない", "owner": "main"},
              {"ok": True, "id": "I-alpha"}),
        {"timestamp": _ts(18), "type": "compacted", "payload": {}},
        _tokens(20, [200, 150, 20, 10]),
        *_mcp(30, "c5", "es_search", {"query": _QUERY}, {"hits": [{"doc_id": _DOC, "text_truncated": True}]}),
        _tokens(31, [80, 0, 8, 2]),
        *_exec(40, "c6", "rg -n token secret.key:", 1, ""),
        *_mcp(50, "c7", "glob_search", {"pattern": 4711234}, {"count": 0, "paths": [], "truncated": False}),
        _ev(60, "event_msg", {"type": "task_started"}),
        _ev(60, "event_msg", {"type": "user_message", "message": "調査台帳に未完了の項目があります。未完了: I-alpha。"}),
        *_mcp(65, "c4", "read_around", {"doc_id": _DOC, "line": 10, "window": 5},
              {"doc_id": _DOC, "start_line": 5, "end_line": 15, "total_lines": 99, "text": "架空の本文",
               "file_truncated": True}),
        _tokens(66, [300, 250, 30, 15]),
        _ev(120, "event_msg", {"type": "task_started"}),
        _ev(120, "event_msg", {"type": "user_message", "message": "回答を確定する前の点検です（架空）"}),
        _tokens(125, [50, 40, 5, 0]),
    ]
    _write(base / "rollout-parent.jsonl", {"id": "p1", "thread_source": "user", "model_provider": "openai"}, parent)
    with open(base / "rollout-parent.jsonl", "a", encoding="utf-8") as f:
        f.write("{壊れた行\n")
    with open(base / "rollout-parent.jsonl", "ab") as f:
        f.write(b'{"timestamp": "2026-10-01T00:00:14.000Z", "type": "event_msg", '
                b'"payload": {"type": "agent_message", "message": "\xff\xfe"}}\n')
    (base / "rollout-broken.jsonl").write_text("読めないファイル\n", encoding="utf-8")
    # 古い記録に残る子（下調べ役）のスレッド: 段・道具の並び・トークンには出さない。
    child = [*_mcp(32, "c9", "list_docs", {"prefix": "zz_child_only"}, {"docs": []}), _tokens(33, [9, 0, 9, 9])]
    _write(base / "rollout-child.jsonl", {"id": "c-1", "parent_thread_id": "p1", "thread_source": "subagent",
                                          "agent_role": "worker"}, child)


def _conv(**answer_over) -> dict:
    answer = {
        "duration_ms": 300000, "stop_kind": "completed",
        "usage": {"provider": "codex", "model": "gpt-x", "input_tokens": 730, "cached_input_tokens": 490,
                  "output_tokens": 73, "reasoning_output_tokens": 32},
        "activity": {"v": 1, "source": "codex_rollout", "phases_ms": {"prepare": 1000, "agent": 290000, "post": 9000},
                     "settings": {"mode": "standard", "config": "openai", "depth": "standard", "reasoning": "medium",
                                  "review_rounds": 2, "multi_agent": True},
                     "app_version": "0.14.40+abc1234",
                     "agents": [{"role": "parent", "model": "gpt-x", "tokens": {"input_tokens": 650},
                                 "rounds": [[650, 490, 65, 30]], "compactions": [1], "unparsed": {"zz": 1},
                                 "tools": {"ripgrep_search": {"calls": 2, "bytes": 2048, "max_bytes": 1536,
                                                              "clipped": 0, "truncated": 1, "errors": 0, "ms": 1000},
                                           "zz_custom_tool": {"calls": 1, "bytes": 10, "max_bytes": 10}}},
                                {"role": "child", "model": "llama3:8b-q4_companysecret", "tokens": {"input_tokens": 80},
                                 "rounds": [[80, 0, 8, 2]], "compactions": [], "tools": {}}]},
        "scope": {"world": "wld-sample", "scope_paths": ["src/sample"]},
        "investigation": {"complete": True, "continuations": 1, "counts": {"unverified": 1}},
    }
    answer.update(answer_over)
    return {
        "id": 7, "errors": [],
        "conversation": {"id": 7, "user_id": "u1", "version": "wld-sample", "title": "架空の題名"},
        "messages": [
            {"id": 10, "role": "user", "content": "架空の質問です。処理の流れを教えて", "personal": False,
             "answer": None, "trace": None, "created_at": _Q_AT},
            {"id": 11, "role": "assistant", "content": "架空の回答の先頭行", "personal": False, "answer": answer,
             "trace": [{"id": "cx-1", "kind": "tool", "label": "資料を検索（grep）", "detail": _QUERY, "status": "done"},
                       {"id": "ledger-continue-1", "kind": "think", "label": "調査台帳を確認", "detail": "",
                        "status": "done"},
                       {"id": "ledger-review-1", "kind": "think", "label": "回答前の点検", "detail": "",
                        "status": "done"}],
             "created_at": _A_AT},
        ],
        "audits": [{"id": 1, "detail": {"message_id_user": 10, "message_id_assistant": 11, "provider": "codex"},
                    "outcome": "success", "created_at": _A_AT}],
        "turn_metrics": {},
        "investigations": {11: {"complete": True, "truncated": False, "items": {"I-alpha": {
            "status": "unverified", "subject": "架空の対象", "reason": "範囲内で確認できない", "evidence": [],
            "owner": "main"}}, "coverage": {"I-alpha": ["truncated", "no_hits"]}, "reviews": []}},
        "usage_events": [],
        "user": {"uid": "u1", "email": "someone@example.invalid", "display_name": "架空 太郎"},
        "world": {"world_id": "wld-sample", "root_path": "/mnt/x/wld-sample", "label": "架空フォルダ"},
    }


def test_stages_tools_hits_and_token_deltas_in_time_order(tmp_path):
    _sessions(tmp_path)
    conv = _conv(data={"citations": [{"doc_id": "conf/server.pem", "quote": "架空の引用"}]})
    conv["messages"][0]["content"] += "（conf/app.key:12 と conf/app.key#L3 も見て）"
    out = CT.build_output([conv], CT.Masker(mask=False, salt=b"s" * 16), tmp_path)

    assert "段1 本体" in out and "段2 台帳の続き1" in out and "段3 見直し1" in out
    assert "下調べ役1" not in out and "list_docs" not in out   # 古い記録の子のスレッド・活動記録は段にも集計にも出さない
    assert "圧縮 1 回" in next(ln for ln in out.splitlines() if "段1 本体" in ln)
    # 活動記録の数字（設定・台帳の終端の件数・本体のトークン・往復・圧縮・道具ごとの集計）
    assert "設定: -  版 0.14.40+abc1234" in out and "終端: unverified=1" in out
    assert "[道具ごとの集計]（活動記録から）" in out
    assert "本体  モデル gpt-x  入力 650" in out and "往復 1  最大入力 650  圧縮 1 回 @1" in out
    assert "ripgrep_search 2 回 2KiB 最大 2KiB 計 1.0s 打切1" in out and "読めなかった記録 1 件" in out
    assert "目印と合わない" not in out
    tool_lines = [ln for ln in out.splitlines() if ln.startswith("  ") and "件数 " in ln]
    order = [next(t for t in ("ripgrep_search", "exec", "ledger_item_put", "es_search", "glob_search", "read_around")
                  if f"  {t}  " in ln) for ln in tool_lines]
    assert order == ["ripgrep_search", "exec", "ledger_item_put", "es_search", "exec", "glob_search", "read_around"]
    rg = tool_lines[0]
    assert "件数 3" in rg and "打ち切り: 件数の上限・続きあり" in rg and "[本体]" in rg
    assert "zz_secret_key" not in out and "社外秘の値" not in out and "他 1 項目" in rg
    assert "件数 2（出力行）" in tool_lines[1] and "exit 0" in tool_lines[1]
    assert "[本体]" in tool_lines[3] and "本文の切詰め（ヒット内）" in tool_lines[3]   # 本体の es_search
    assert "[台帳の続き1]" in tool_lines[6] and "件数 11 行" in tool_lines[6] and "ファイルの切詰め" in tool_lines[6]

    assert "+入力 100（キャッシュ 50）" in out and "→ 累計入力 730" in out
    assert "食い違う" not in out
    assert "not_found_in_scope → unverified へ自動で下げた" in out
    assert "/conversations/7/messages/11/investigation" in out
    assert "secret.key" in out and "（秘匿ファイル）" not in out          # 秘匿名は出す（守るのは中身）
    assert "app.key" in out
    assert "架空の回答の先頭行" not in out
    assert "秘匿資料を含むため本文は出さない" in out
    assert "壊れた行（文字コードが壊れている・JSON として読めない・時刻が無い）を 2 行" in out
    assert "読めないセッションファイルを 1 本" in out
    assert "壊れたトークンの記録（数値でない値）を 2 件読み飛ばした" in out


def test_old_record_with_parent_and_child_usage_compares_the_parent_part(tmp_path):
    """古い記録の usage は親子合算。内訳の本体（codex_usage_breakdown.parent）があれば本体どうしを比べて誤報しない。
    内訳が無ければ今までどおり usage と比べる。"""
    _sessions(tmp_path)
    usage = {"provider": "codex", "model": "gpt-x", "input_tokens": 739, "cached_input_tokens": 490,
             "output_tokens": 82, "reasoning_output_tokens": 41}
    parent = {"input_tokens": 730, "cached_input_tokens": 490, "output_tokens": 73, "reasoning_output_tokens": 32}
    out = CT.build_output([_conv(usage={**usage, "codex_usage_breakdown": {"parent": parent}})],
                          CT.Masker(mask=False, salt=b"s" * 16), tmp_path)
    assert "食い違う" not in out
    out = CT.build_output([_conv(usage=usage)], CT.Masker(mask=False, salt=b"s" * 16), tmp_path)
    assert "トークンの合計がセッション記録と DB（usage）で食い違う" in out


def test_mask_hides_values_with_stable_symbols_and_fails_closed_on_leak(tmp_path, monkeypatch):
    _sessions(tmp_path)
    masker = CT.Masker(mask=True, salt=b"s" * 16)
    conv = _conv(codex_error_code="zz_internal_failure_code")
    conv["messages"][1]["answer"]["usage"]["model"] = "gpt-4o-company-prod"
    conv["messages"][1]["answer"]["activity"]["settings"]["config"] = "azure"
    conv["investigations"][11]["items"]["I-alpha"]["evidence"] = [
        {"kind": "source", "path": _DOC, "line": "id_rsa"}, {"kind": "source", "path": _DOC, "line": 12}]
    out = CT.build_output([conv], masker, tmp_path)
    assert ".cbl:12" in out and "形が壊れたもの（行番号が整数でない等）1 件" in out and "id_rsa" not in out

    for raw in ("架空の質問", "架空の回答", "架空資料", "架空語", _QUERY, "I-alpha", "src/sample", "wld-sample",
                "someone@example.invalid", "架空 太郎", "架空の題名", "架空の対象", "範囲内で確認できない", "secret.key",
                "zz_secret_key", "社外秘の値", "4711234", "zz_internal_failure_code", "zz_custom_tool",
                "plan.companysecret"):
        assert raw not in out, raw
    sym = masker.term(_QUERY)
    assert out.count(sym) >= 2             # 本体と下調べ役が同じ語で検索した＝同じ記号
    assert ".cbl" in out and "ripgrep_search" in out and "件数 3" in out and "+入力 100" in out
    assert CT.find_leaks(out, masker) == 0
    assert CT.find_leaks(out + "\n架空資料.cbl\n", masker) > 0

    assert "エラー: エラー#" in out and "pattern=数#" in out and "道具#" in out
    # モデル名は伏せ字でも出す（コスト計算用）。Azure は実際のモデルが記録に無いことを示す。
    assert "モデル: gpt-4o-company-prod（実際のモデル: 記録なし）" in out
    assert "伏せ字: あり（モデル名は出す）" in out
    for raw in ("zz_internal_failure_code", "4711234"):
        assert CT.find_leaks(out + f"\n{raw}\n", masker) > 0, raw
    # MASK_MODELS=1 のときだけ、公開のモデル名以外を伏せて自己検査に入れる。
    masker_m = CT.Masker(mask=True, salt=b"s" * 16, mask_models=True)
    out_m = CT.build_output([conv], masker_m, tmp_path)
    assert "gpt-4o-company-prod" not in out_m and "companysecret" not in out_m and "モデル: モデル#" in out_m
    assert CT.find_leaks(out_m + "\ngpt-4o-company-prod\n", masker_m) > 0
    for model, public in (("gpt-4o-2099-12-31", False), ("llama3:8b-q4_companysecret", False),
                          ("gpt-4o-2024-08-06", True), ("llama3.1:8b", True)):
        assert (masker_m.model(model) == model) is public, model
    assert masker.word("UnicodeDecodeError", "error").startswith("エラー#")
    assert masker.word("TimeoutError", "error") == "TimeoutError"
    hidden_ext = masker.path("docs/plan.companysecret")
    assert ".companysecret" not in hidden_ext and "拡張子#" in hidden_ext
    assert CT.find_leaks(out + "\nplan.companysecret\n", masker) > 0
    public = _conv()
    public["messages"][1]["answer"]["usage"]["model"] = "gpt-5.5"
    public["messages"][1]["trace"][0:0] = [{"id": "x", "kind": "tool", "label": "社外秘ラベル", "status": "done"},
                                           {"id": "y", "kind": "tool", "label": "OPENAI_API_KEY", "status": "done"}]
    no_session = CT.build_output([public], CT.Masker(mask=True, salt=b"s" * 16), tmp_path / "x")
    assert "モデル: gpt-5.5" in no_session
    assert "社外秘ラベル" not in no_session and "OPENAI_API_KEY" not in no_session
    assert "資料を検索（grep）" in no_session

    orig = CT.render_conversation
    monkeypatch.setattr(CT, "render_conversation",
                        lambda *a, **k: orig(*a, **k) + [f"  {_DOC}"])
    with pytest.raises(CT.LeakError):
        CT.build_output([_conv()], CT.Masker(mask=True, salt=b"s" * 16), tmp_path)


def test_without_session_records_prints_db_only_and_names_the_gaps(tmp_path):
    conv = _conv(data={"evidence_packet": {"evidence": [{"evidence_id": "e1", "source_path": "keys/id_rsa"}]}})
    out = CT.build_output([conv], CT.Masker(mask=False, salt=b"s" * 16), tmp_path / "nothing")
    assert "秘匿資料を含むため本文は出さない" in out and "架空の回答の先頭行" not in out and "id_rsa" not in out
    nested = _conv(data={"candidates": [{"name": "架空部品", "evidence": {"doc": "conf/app.key", "line": 3}}]})
    nested_out = CT.build_output([nested], CT.Masker(mask=False, salt=b"s" * 16), tmp_path / "nothing")
    assert "秘匿資料を含むため本文は出さない" in nested_out and "app.key" not in nested_out
    broken = _conv()
    broken["messages"][1]["answer"]["activity"]["agents"][0]["rounds"].append(["x", 0, 0, 0])
    broken["messages"][1]["answer"]["activity"]["agents"][0]["tokens"] = "oops"
    broken["usage_events"] = [{"ts": _A_AT, "kind": "chat-plan", "input_tokens": "12", "output_tokens": 3}]
    broken_out = CT.build_output([broken], CT.Masker(mask=False, salt=b"s" * 16), tmp_path / "nothing")
    assert "数値でないトークンの値（DB・活動記録）を 3 件読み飛ばした" in broken_out
    assert "chat-plan  所要 -  トークン 記録なし" in broken_out

    assert "セッション記録: なし" in out
    assert "Codex のセッション記録が無い" in out
    assert "思考の流れの並びだけ" in out and "資料を検索" in out
    assert "台帳の続き 1 回" in out
    assert "往復 1: +入力 650" in out and "DB（回答の usage） 入力 730" in out
    assert "最終形（investigation_records）" in out
    assert "ripgrep_search  query=" not in out and "[道具ごとの集計]（活動記録から）" in out


def test_make_trace_passes_conv_and_out_without_shell_injection(tmp_path):
    root = Path(__file__).resolve().parents[2]
    planted = tmp_path / "planted"
    dry = subprocess.run(["make", "-n", "trace", "CONV=1", "MASK_MODELS=1", f'OUT=x"; touch {planted}; echo "'],
                         cwd=root, capture_output=True, text=True, timeout=60)
    assert dry.returncode == 0 and str(planted) not in dry.stdout and '"${OUT}"' in dry.stdout
    assert '"${MASK_MODELS:-}" = 1 ]; then set -- "$@" --mask-models' in dry.stdout
    bad = subprocess.run(["make", "-s", "trace", f"CONV=1;touch {planted}"],
                         cwd=root, capture_output=True, text=True, timeout=60)
    assert bad.returncode != 0 and "数字とカンマだけ" in bad.stdout and not planted.exists()


def _route_detail() -> dict:
    return {"ledger": "none", "calls": {
        "v": 1, "calls": 2, "missing": 0,
        "route": [
            {"call": "c1", "role": "parent", "tool": "es_search", "status": "ok", "count": 2, "ms": 40,
             "query": _QUERY, "mode": "mixed",
             "docs": [{"doc": _DOC, "range": "12", "rank": 1, "score": 0.5, "via": "vector"},
                      {"doc": "conf/app.key", "range": "3"}]},
            {"call": "c2", "role": "child", "tool": "read_around", "status": "ok", "count": 1, "ms": 5,
             "docs": [{"doc": _DOC, "range": "10-20"}]}],
        "found": [{"doc": _DOC, "hits": 1, "lines": [12], "queries": [_QUERY], "opened": True}]}}


def test_jsonl_and_text_route_section_keep_masking_and_secrets_rules(tmp_path):
    conv = _conv(how={"mode": "investigate", "doc_focus": True}, completion="complete", investigation={"ledger": "none"},
                 tool_use={"v": 1, "verdict": "used", "nudged": False},
                 referenced_docs=[{"path": _DOC, "ranges": [[10, 20]], "unopened": False},
                                  {"path": "keys/id_rsa", "ranges": [], "unopened": True}],
                 impact_list={"v": 1, "traced": True, "rows": [{"name": "架空部品", "path": _DOC, "role": "origin",
                                                               "state": "used", "reason": ""}], "reasons": [], "more": 0})
    conv["investigations"][11] = {"complete": False, "truncated": False, "items": {}, "coverage": {},
                                  "reviews": [], "detail": _route_detail()}
    conv["feedback"] = {11: {"rating": "down", "tags": ["incomplete"], "comment": "架空の一言"}}
    extra = {"id": 12, "role": "assistant", "content": "個人", "personal": True, "answer": {}, "trace": None,
             "created_at": _A_AT}
    conv["messages"].append(extra)
    conv["audits"].append({"id": 2, "detail": {"message_id_assistant": 12}, "outcome": "success", "created_at": _A_AT})

    masker = CT.Masker(mask=True, salt=b"s" * 16)
    out = CT.build_jsonl([conv], masker, meta={})
    rows = [json.loads(ln) for ln in out.splitlines()]
    assert rows[0]["kind"] == "meta" and len([r for r in rows if r["kind"] == "turn"]) == 1   # 個人の資料を参照したターンは出さない
    t = rows[1]
    assert t["conv"] == 7 and t["answer_id"] == 11 and t["ledger"] == "none" and t["completion"] == "complete"
    assert t["route"][0]["docs"][0]["rank"] == 1 and t["route"][0]["docs"][0]["via"] == "vector"
    assert "rank" not in t["route"][1]["docs"][0] and t["route"][0]["docs"][1]["doc"].startswith("資料#")  # 秘匿の資料も他と同じ伏せ字
    assert t["feedback"] == {"rating": "down", "tags": ["incomplete"], "has_comment": True}
    assert t["impact_list"]["states"] == {"used": 1} and t["tool_use"]["verdict"] == "used"
    for raw in (_QUERY, "架空資料", "app.key", "id_rsa", "架空の一言", "架空の回答の先頭行", "架空の質問", "架空部品"):
        assert raw not in out, raw
    assert CT.find_leaks(out, masker) == 0 and CT.find_leaks(out + "\n架空資料.cbl\n", masker) > 0

    plain = CT.build_jsonl([conv], CT.Masker(mask=False), meta={})
    assert _DOC in plain and _QUERY in plain and "conf/app.key" in plain and "keys/id_rsa" in plain   # 秘匿の資料の名前は出す

    text = CT.build_output([conv], CT.Masker(mask=False), tmp_path / "nothing")
    assert "[調べた経路と見つかった資料]" in text and "順位 1 点数 0.5 vector" in text and "app.key" in text
    assert "調査台帳]" not in text.split("[調べた経路と見つかった資料]")[1].split("[記録の欠け]")[0]


def test_since_selection_is_capped_and_arguments_are_exclusive(monkeypatch, capsys):
    seen = {}

    def fake_query(sql, params):
        seen["params"] = params
        return [{"id": i} for i in range(1, CT.CONV_LIMIT + 2)]

    monkeypatch.setattr(CT, "_query", fake_query)
    monkeypatch.setattr(CT, "load_conversation", lambda cid: {"id": cid, "conversation": None, "errors": []})
    assert CT.main(["--since", "2026-10-01", "--until", "2026-10-02"]) == 0
    first = json.loads(capsys.readouterr().out.splitlines()[0])
    assert first["truncated"] is True and first["conversations"] == CT.CONV_LIMIT and "上限" in first["note"]
    start, end = seen["params"][0], seen["params"][1]
    assert start.utcoffset().total_seconds() == 9 * 3600 and (end - start).days == 2   # UNTIL はその日を含む
    for argv in (["--conv", "1", "--since", "2026-10-01"], [], ["--until", "2026-10-01"], ["--since", "10/01"]):
        assert CT.main(argv) == 2


def test_note_all_does_not_trip_selfcheck_for_sensitive_names_without_mask():
    masker = CT.Masker(mask=False, salt=b"s" * 16)
    masker.note_all({"error": "conf/app.key", "items": ["keys/id_rsa"]})
    assert CT.find_leaks("エラー: conf/app.key と keys/id_rsa", masker) == 0


_CALL_STATS = {"v": 1, "calls": 6, "missing": 0, "tools": [
    {"tool": "ripgrep_search", "role": "parent", "calls": 1, "found": 2, "ms": 1000, "errors": 0, "truncated": 1},
    {"tool": "es_search", "role": "child", "calls": 2, "found": 0, "ms": 30, "errors": 1, "truncated": 0},
    {"tool": "exec", "role": "parent", "calls": 3, "errors": 1}]}


def _jsonl(conv, users_dir, *, mask=False):
    masker = CT.Masker(mask=mask, salt=b"s" * 16)
    out = CT.build_jsonl([conv], masker, meta={}, users_dir=users_dir)
    return [json.loads(ln) for ln in out.splitlines()], out, masker


def test_eval_fields_in_jsonl_and_text_from_session_records(tmp_path):
    _sessions(tmp_path)
    conv = _conv(call_stats=_CALL_STATS)
    rows, _, _ = _jsonl(conv, tmp_path)
    t = next(r for r in rows if r["kind"] == "turn")
    assert t["asked_at"] == "2026-10-01T09:00:00+09:00" and t["at"] == "2026-10-01T09:05:00+09:00"
    assert t["tokens"]["input"] == 730 and t["tokens"]["uncached_input"] == 730 - 490
    assert t["time"]["tools_ms"] == 5000 and t["time"]["shell_ms"] == 0 and t["time"]["code_ms"] == 2000 and t["time"]["model_wait_ms"] >= 0
    kinds = t["tool_kinds"]                                                            # アプリの記録（call_stats）を種類ごとに足しただけ
    assert kinds["string"] == {"calls": 1, "ms": 1000, "errors": 0, "truncated": 1}
    assert kinds["fulltext"] == {"calls": 2, "ms": 30, "errors": 1, "truncated": 0}
    assert kinds["other"] == {"calls": 3, "errors": 1}                                 # 記録に無い欄（時間・打切）は足さない
    assert set(t["result_errors"]) == {"checked", "unknown", "kinds"}
    assert t["es_modes"] == {"hybrid": 0, "vector": 0, "keyword": 0, "degraded": {}, "unknown": 1}   # 方式が載っていない
    assert t["scope"] == "wld-sample" and t["scope_paths"] == ["src/sample"] and t["scope_whole"] is False
    total = rows[-1]
    assert total["kind"] == "conversation" and total["conv"] == 7 and total["turns"] == 1
    assert total["duration_ms"] == 300000 and total["tokens"]["uncached_input"] == 240 and total["tokens"]["output"] == 73
    assert total["tool_kinds"]["other"] == {"calls": 3, "errors": 1} and total["tool_turns"] == 1
    assert total["tool_kinds"]["string"] == {"calls": 1, "ms": 1000, "errors": 0, "truncated": 1}
    assert rows[0]["turns"] == 1                                                         # meta の turns は turn の行の数

    text = CT.build_output([conv], CT.Masker(mask=False, salt=b"s" * 16), tmp_path)
    head = next(ln for ln in text.splitlines() if ln.startswith("--- ターン 1"))
    assert "質問時刻" in head and "回答時刻" in head
    assert "時間の内訳: 回答全体 300s／道具 5.0s／シェル 0.0s／コードの実行 2.0s／モデルの応答待ち" in text
    assert "全文検索 2 回（計 " in text and "文字列検索 1 回（計 1.0s・失敗 0・打切 1）" in text
    assert "全文検索の方式: ハイブリッド 0／ベクトルのみ 0／キーワード指定 0／縮退・失敗 0／不明 1" in text
    assert "推論 32 実入力 240" in text
    assert text.rstrip().splitlines()[-1].startswith("[会話の合計]  ターン 1  回答の時間 300s")
    assert "実入力 240" in text.rstrip().splitlines()[-1] and "そのほか 3 回（失敗 1）" in text and "文字列検索 1 回（計 1.0s・失敗 0・打切 1）" in text.rstrip().splitlines()[-1]


def test_eval_fields_omit_what_the_records_do_not_have(tmp_path):
    conv = _conv()
    conv["messages"][1]["answer"]["usage"].update(input_tokens=5, cached_input_tokens=10)
    conv["audits"][0]["detail"].pop("message_id_user")      # 質問と対にできない
    conv["messages"][1]["answer"]["call_stats"] = {"calls": 3, "tools": [
        {"tool": "es_search", "calls": 2, "ms": 30, "errors": 1, "truncated": 0},
        {"tool": "zz_unlisted_tool", "calls": 1, "ms": 5, "errors": 0, "truncated": 1}]}
    rows, _, _ = _jsonl(conv, tmp_path / "nothing")
    t = next(r for r in rows if r["kind"] == "turn")
    assert "asked_at" not in t and "time" not in t and "es_modes" not in t       # 0 を出さない
    assert "uncached_input" not in t["tokens"]                                   # 入力 < キャッシュは負にしない
    assert t["tool_kinds"] == {"fulltext": {"calls": 2, "ms": 30, "errors": 1, "truncated": 0},
                               "other": {"calls": 1, "ms": 5, "errors": 0, "truncated": 1}}
    assert "uncached_input" not in rows[-1]["tokens"]
    text = CT.build_output([conv], CT.Masker(mask=False, salt=b"s" * 16), tmp_path / "nothing")
    head = next(ln for ln in text.splitlines() if ln.startswith("--- ターン 2"))
    assert "質問時刻" not in head and "回答時刻" in head and "時間の内訳" not in text
    assert "実入力" not in text.rstrip().splitlines()[-1]


def _call(name, result, **kw):
    return CT.Call(ts=0.0, thread=None, call_id=None, name=name,
                   result_text=None if result is None else json.dumps(result), **kw)


def test_search_modes_count_hybrid_and_degraded_reasons_and_unknown():
    masker = CT.Masker(mask=False)
    calls = [_call("es_search", {"hits": [], "mode_used": "hybrid"}),
             _call("es_search", {"hits": [], "mode_used": "keyword"}),
             _call("es_search", {"hits": [], "mode_used": "keyword", "degrade_reason": "query_embed_failed"}),
             _call("es_search", {"hits": [], "mode_used": "keyword", "degrade_reason": "query_embed_failed"}),
             _call("es_search", {"hits": [], "mode_used": "hybrid", "degrade_reason": "es_unavailable"}),
             _call("es_search", {"hits": []}), _call("es_search", {"error": "x"}), _call("es_search", None),
             _call("ripgrep_search", {"hits": []})]
    got = CT._ev.search_modes(calls, CT._parsed_result, masker)
    assert got == {"hybrid": 1, "vector": 0, "keyword": 1,
                   "degraded": {"query_embed_failed": 2, "es_unavailable": 1}, "unknown": 3}
    assert CT._ev.search_modes(calls[-1:], CT._parsed_result, masker) is None
    assert CT._ev.kind_of("es_search") == "fulltext" and CT._ev.kind_of("graph_impact") == "graph"
    assert CT._ev.kind_of("my_es_search_wrapper") == "other"                         # 名前の一部では判定しない


def test_mask_hides_new_fields_values(tmp_path):
    base = tmp_path / "u1" / "workspace" / ".codex-sessions" / "7" / "sessions" / "2026" / "10" / "01"
    events = [_ev(5, "event_msg", {"type": "task_started"}),
              *_mcp(10, "k1", "es_search", {"query": _QUERY}, {"hits": [], "mode_used": "keyword", "degrade_reason": "zz_odd_reason"}),
              *_mcp(12, "k2", "es_search", {"query": _QUERY}, {"hits": [], "mode_used": "hybrid"}),
              *_mcp(14, "k3", "es_search", {"query": _QUERY}, {"hits": [], "mode_used": "keyword",
                                                              "degrade_reason": "hybrid_query_failed"}),
              *_mcp(16, "k4", "zz_custom_tool", {"query": _QUERY}, {"count": 0, "paths": []})]
    _write(base / "rollout-p.jsonl", {"id": "p1", "thread_source": "user", "model_provider": "openai"}, events)
    conv = _conv()
    conv["messages"][1]["answer"]["scope"]["scope_paths"] = ["src/sample", "zz_secret_dir/app"]
    rows, out, masker = _jsonl(conv, tmp_path, mask=True)
    t = next(r for r in rows if r["kind"] == "turn")
    assert t["es_modes"]["hybrid"] == 1 and t["es_modes"]["degraded"]["hybrid_query_failed"] == 1
    assert "zz_odd_reason" not in out and any(k.startswith("値#") for k in t["es_modes"]["degraded"])
    assert all(p.startswith("範囲#") for p in t["scope_paths"]) and len(t["scope_paths"]) == 2
    assert "zz_custom_tool" not in out
    text = CT.build_output([conv], masker, tmp_path)
    assert "zz_odd_reason" not in text and "zz_custom_tool" not in text and "zz_secret_dir" not in text
    assert "縮退・失敗 2（" in text and CT.find_leaks(out, masker) == 0 and CT.find_leaks(text, masker) == 0
    assert CT.find_leaks(out + "\nzz_odd_reason\n", masker) > 0


def test_eval_fields_keep_missing_apart_from_zero():
    ev = CT._ev
    from types import SimpleNamespace as NS

    # 道具の集計はアプリの記録だけから作る（記録が無ければ欄ごと出さない）。失敗の印の無い不調は別の欄に数える
    assert ev.kind_stats(None) == {} and ev.kind_stats({"tools": [{"tool": "es_search"}]}) == {}
    calls = [NS(name="graph_neighbors"), NS(name="graph_neighbors"), NS(name="es_search")]
    results = iter([{"error_code": "graph_unavailable"}, None, {"error": "x"}])
    assert ev.result_errors(calls, lambda c: next(results)) == {"checked": 2, "unknown": 1, "kinds": {"graph": 1, "fulltext": 1}}
    two = ev.conversation_total([{"tool_kinds": {"fulltext": {"calls": 2, "ms": 30, "errors": 1, "truncated": 1}}}, {}])
    assert two["tool_kinds"]["fulltext"] == {"calls": 2, "ms": 30, "errors": 1, "truncated": 1} and two["tool_turns"] == 1
    assert "道具（1 ターン分）" in ev.total_lines(two, lambda row: "tok", lambda ms: "t")[0]

    # 終わりの記録が無い呼び出しがあれば、時間の内訳にその件数を添える
    started = [NS(subagent=False, parent_tid=None, events=[(0.5, {"type": "event_msg", "payload": {"type": "task_started"}})])]
    facts = ev.turn_facts(asked_at=None, answer={}, calls=[NS(name="es_search", duration_ms=None)], threads=started,
                          window=(0.0, 2.0), masker=CT.Masker(mask=False), parsed=lambda c: None)
    assert facts["time"]["no_end_calls"] == 1 and facts["result_errors"] == {"checked": 0, "unknown": 1, "kinds": {}}

    # 壊れたセッション記録（時間が文字列）は時間の内訳を出さないだけで、落ちない
    broken = [NS(subagent=False, parent_tid=None, events=[
        (0.5, {"type": "event_msg", "payload": {"type": "task_started"}}),
        (1.0, {"type": "event_msg", "payload": {"type": "mcp_tool_call_end", "call_id": "c1", "duration": "oops"}})])]
    assert ev.timing(broken, 0.0, 2.0) is None

    # 一部のターンにしか記録が無い合計は、入ったターンの数を添える
    total = ev.conversation_total([{"duration_ms": 100, "tokens": {"input": 10, "cached_input": 4, "output": 2, "reasoning": 0}},
                                   {"duration_ms": None, "tokens": None}])
    assert total["turns"] == 2 and total["duration_turns"] == 1 and total["token_turns"] == 1
    assert "（1 ターン分）" in ev.total_lines(total, lambda row: "tok", lambda ms: "t")[0]

    # 範囲の記録が欠けたターンを「全体」と出さない
    facts = ev.turn_facts(asked_at=None, answer={"scope": {"world": "wld-sample"}}, calls=[], threads=[], window=(0, 0),
                          masker=CT.Masker(mask=False), parsed=lambda c: None)
    assert "scope_paths" not in facts and "scope_whole" not in facts

    # キャッシュの欄が無い記録からは実入力を作らず、合計には実入力が入ったターンの数を添える
    assert "uncached_input" not in ev.token_dict([100, 0, 5, 0], {"input_tokens": 100, "output_tokens": 5})
    full = ev.token_dict([100, 40, 5, 0], {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 5})
    part = ev.conversation_total([{"tokens": full}, {"tokens": ev.token_dict([100, 0, 5, 0], {"input_tokens": 100})}])
    assert part["tokens"]["uncached_input"] == 60 and part["uncached_input_turns"] == 1 and part["token_turns"] == 2


def test_text_scope_says_no_record_when_scope_paths_is_missing(tmp_path):
    conv = _conv()
    conv["messages"][1]["answer"]["scope"] = {"world": "wld-sample"}
    text = CT.build_output([conv], CT.Masker(mask=False), tmp_path / "nothing")
    assert "（範囲の指定: 記録なし）" in text and "（全体）" not in text


def test_tool_marks_count_from_detail_calls_and_fall_back_to_session_records():
    ev, masker = CT._ev, CT.Masker(mask=False)
    session = [_call("es_search", {"hits": [], "degrade_reason": "query_embed_failed"}),
               _call("ripgrep_search", {"hits": [], "deadline_exceeded": True}),
               _call("glob_search", {"error": "tool_deadline_exceeded"})]
    old = ev.tool_marks({"route": [{"tool": "es_search"}]}, session, CT._parsed_result, masker)  # 印の無い形の記録
    assert old == {"source": "session", "degraded": {"query_embed_failed": 1}, "deadline_partial": 1, "deadline_stopped": 1}
    calls = {"outcome_marks": True, "route_omitted": 3, "route": [
        {"tool": "es_search", "degrade_reason": "embedding_not_configured"},
        {"tool": "ripgrep_search", "deadline": "partial"}, {"tool": "ripgrep_search", "deadline": "partial"},
        {"tool": "doc_outline", "outer_clipped": True}, {"tool": "read_doc"}]}
    got = ev.tool_marks(calls, session, CT._parsed_result, masker)  # 両方あるときは調査の記録を使う
    assert got == {"source": "calls", "degraded": {"embedding_not_configured": 1}, "deadline_partial": 2,
                   "deadline_stopped": 0, "outer_clipped": 1, "route_omitted": 3}
    assert ev.tool_marks(None, [], CT._parsed_result, masker) is None
    facts = ev.turn_facts(asked_at=None, answer={}, calls=session, threads=[], window=(0, 0), masker=masker,
                          parsed=CT._parsed_result, record={"detail": {"calls": calls}})
    assert facts["tool_marks"] == got
    line = next(x for x in ev.fact_lines({"tool_marks": got}, 0, str) if "道具の結果の印" in x)
    assert "調査の記録から" in line and "外側で切った 1" in line and "期限で途中まで 2" in line


def test_tool_marks_note_missing_call_log_rows_only_when_there_are_some():
    ev, masker = CT._ev, CT.Masker(mask=False)
    route = [{"tool": "ripgrep_search", "deadline": "partial"}]
    got = ev.tool_marks({"outcome_marks": True, "missing": 2, "route": route}, [], CT._parsed_result, masker)
    assert got["missing"] == 2 and got["deadline_partial"] == 1
    line = next(x for x in ev.fact_lines({"tool_marks": got}, 0, str) if "道具の結果の印" in x)
    assert "記録の欠け 2 行は数えていない" in line
    for missing in (0, None):
        calls = {"outcome_marks": True, "route": route, **({} if missing is None else {"missing": missing})}
        none = ev.tool_marks(calls, [], CT._parsed_result, masker)
        assert "missing" not in none
        line = next(x for x in ev.fact_lines({"tool_marks": none}, 0, str) if "道具の結果の印" in x)
        assert "記録の欠け" not in line
