"""調査の方式（計画書の方式 plan_main と、計画書を使わない json）のターンの契約。

計画書の方式は Codex が書いた `run_dir/.tmp/investigation/plan.md` を回答と記録に使う。どちらの方式でも
Sherpa は JSON 台帳を作らず・判定せず・退避も復元もしない。偽 codex は計画書や台帳のファイルを書ける
（`step["plan_md"]`・`step["ledger"]`）。`_ctx`/`_usage`/`_run`/`_result_env`/`_read_argv_log` は
test_codex_auto_continue.py を `helper` として再利用する。
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import _mcp_window_fake  # noqa: E402
import test_codex_auto_continue as helper  # noqa: E402

from sherpa import agents as A  # noqa: E402

_FAKE_CODEX_LEDGER_PY = r'''#!/usr/bin/env python3
import json
import os
import pathlib
import sys

__READ_CONTEXT__
argv_log = pathlib.Path(r"__ARGV_LOG__")
plan_path = pathlib.Path(r"__PLAN_PATH__")
args = sys.argv[1:]
if args and args[-1] == "-":   # プロンプトは argv でなく標準入力から渡される（fake codex 側も同じ規約に合わせる）
    args = args[:-1] + [sys.stdin.read()]
with argv_log.open("a", encoding="utf-8") as f:
    f.write(repr(args) + "\n")
    f.flush()

call_index = len(argv_log.read_text(encoding="utf-8").splitlines())
steps = json.loads(plan_path.read_text(encoding="utf-8"))["steps"]
step = steps[call_index - 1] if call_index - 1 < len(steps) else steps[-1]

run_dir = pathlib.Path(args[args.index("-C") + 1])
if "plan_md" in step:
    (run_dir / ".tmp/investigation/plan.md").write_text(step["plan_md"], encoding="utf-8")
if "capture_plan_config" in step:
    server_env = _mcp_key_context()
    pathlib.Path(step["capture_plan_config"]).write_text(json.dumps({
        "agents": (run_dir / "AGENTS.md").read_text(),
        "toolset": server_env.get("SHERPA_MCP_TOOLSET"),
        "ledger_dir": "SHERPA_MCP_LEDGER_DIR" in server_env,
        "items_dir": (run_dir / ".tmp/investigation/items").exists(),
    }), encoding="utf-8")
ledger = step.get("ledger")
if ledger:
    inv_dir = run_dir / ".tmp" / "investigation"
    items_dir = inv_dir / "items"
    items_dir.mkdir(parents=True, exist_ok=True)
    manifest = ledger.get("manifest")
    if manifest is not None:
        (inv_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    for item_id, item in (ledger.get("items") or {}).items():
        (items_dir / f"{item_id}.json").write_text(
            json.dumps(item, ensure_ascii=False), encoding="utf-8")
    reviews = ledger.get("reviews")
    if reviews:
        with (inv_dir / "reviews.jsonl").open("a", encoding="utf-8") as f:
            for entry in reviews:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

tid = step.get("thread_id")
if tid:
    print(json.dumps({"type": "thread.started", "thread_id": tid}))
    sys.stdout.flush()

for i, text in enumerate(step.get("agent_messages", [])):
    print(json.dumps({"type": "item.completed",
                       "item": {"id": f"m{i}", "type": "agent_message", "text": text}}))
    sys.stdout.flush()

# 道具ゼロの促しを出さないよう、1 回目の実行は既定で道具を 1 回使う。
if call_index == 1 and not step.get("no_tools"):
    print(json.dumps({"type": "item.completed",
                       "item": {"id": "t0-default", "type": "command_execution",
                                "command": "ls", "status": "completed", "exit_code": 0}}), flush=True)

for event in step.get("extra_events", []):
    print(json.dumps(event), flush=True)

usage = step.get("usage")
if usage:
    print(json.dumps({"type": "turn.completed", "usage": usage}))
    sys.stdout.flush()

sys.exit(step.get("exit_code", 0))
'''
def _write_fake_codex(bin_dir: Path, argv_log: Path, plan_path: Path) -> None:
    script = bin_dir / "codex"
    script.write_text(
        _FAKE_CODEX_LEDGER_PY.replace("__READ_CONTEXT__", _mcp_window_fake.READ_CONTEXT)
                             .replace("__REPO__", str(Path(__file__).resolve().parents[2]))
                             .replace("__ARGV_LOG__", str(argv_log))
                             .replace("__PLAN_PATH__", str(plan_path)))
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _setup(tmp_path: Path, monkeypatch, steps: list, users_dirname: str,
          argv_log_name: str = "argv.log") -> Path:
    """出力スキーマは既定 ON（v2）のまま。`argv_log_name` は同一 tmp_path で複数ターンを呼ぶ用。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    argv_log = tmp_path / argv_log_name
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps({"steps": steps}), encoding="utf-8")
    _write_fake_codex(bin_dir, argv_log, plan_path)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("SHERPA_USERS_DIR", str(tmp_path / users_dirname))
    return argv_log


def _final(answer: str, next_step: str | None = None) -> str:
    return json.dumps({"status": "final", "answer": answer, "next_step": next_step, "claims": []},
                      ensure_ascii=False)


def _inprog(answer: str, next_step: str = "続けます") -> str:
    return json.dumps({"status": "in_progress", "answer": answer, "next_step": next_step, "claims": []},
                      ensure_ascii=False)


def _manifest(items: list, question_kind: str = "list", created_at: str = "2026-09-21T00:00:00Z") -> dict:
    return {"question_kind": question_kind, "created_at": created_at, "items": items}


def _item(item_id: str, status: str, reason: str = "", evidence: list | None = None,
         owner: str = "parent", required_checks: list | None = None) -> dict:
    # required_checks が空配列だと item 自体が無効（語彙閉包契約）なので既定は ["source"]。
    return {"id": item_id, "kind": "row", "subject": "対象",
            "required_checks": required_checks if required_checks is not None else ["source"],
            "evidence": evidence or [], "status": status, "reason": reason, "owner": owner}


_EVIDENCE = [{"kind": "source", "path": "src/a.py", "line": 1}]


def _ok(item_id: str) -> dict:
    return _item(item_id, "source_confirmed", evidence=_EVIDENCE)


def _pend(item_id: str) -> dict:
    return _item(item_id, "pending")


def _review(verdict: str = "mostly_answered", added_items: list | None = None,
           removed_items: list | None = None, extra_perspectives: list | None = None,
           ts: float = 1.0, terminal_count: int = 1) -> dict:
    """正規形を満たす最小の中間の見直し（reviews.jsonl へ直接書く用）。"""
    return {"purpose": "依頼の目的を確認した", "perspectives": ["観点1"],
            "summary": "ここまでの調査で分かったことの要約", "added_items": added_items or [],
            "removed_items": removed_items or [], "verdict": verdict,
            "extra_perspectives": extra_perspectives or [], "ts": ts,
            "terminal_count": terminal_count}


def _complete(ids=("a",), **review_kw) -> dict:
    """ids が全て終端＋有効な見直し 1 件の台帳。"""
    return {"manifest": _manifest(list(ids)), "items": {i: _ok(i) for i in ids},
            "reviews": [_review(**review_kw)]}


def _open(ids=("a",)) -> dict:
    """ids が全て pending の台帳。"""
    return {"manifest": _manifest(list(ids)), "items": {i: _pend(i) for i in ids}}


def _st(tid: str, *msgs: str, ledger: dict | None = None, **kw) -> dict:
    step = {"thread_id": tid, "agent_messages": list(msgs), "usage": helper._usage(), **kw}
    if ledger is not None:
        step["ledger"] = ledger
    return step


def _users(uid: str) -> str:
    return f"users_{uid}"


def _retired(tmp_path: Path, uid: str, cid) -> Path:
    return tmp_path / _users(uid) / uid / "workspace" / ".codex-sessions" / str(cid) / "investigation"


def _use_style(monkeypatch, style):
    """調査の方式を差し替える（製品には切り替えの環境変数が無い）。"""
    from sherpa.providers.codex import plan_ledger
    monkeypatch.setattr(plan_ledger, "effective_style", lambda **_kw: style)


def _t(tmp_path, monkeypatch, steps, uid, cid, *, message=None, log="argv.log", env=None, prov=None,
       depth_profile=None):
    """1 ターン実行して (events, env, calls) を返す。同一 uid の複数ターンは同じ users dir を共有する。"""
    argv_log = _setup(tmp_path, monkeypatch, steps, users_dirname=_users(uid), argv_log_name=log)
    for k, v in (env or {}).items():
        if k == "style":
            _use_style(monkeypatch, v)
        else:
            monkeypatch.setenv(k, v)
    kw = {} if message is None else {"message": message}
    ctx = helper._ctx(uid=uid, conversation_id=cid, **kw)
    if depth_profile is not None:
        ctx.scope_meta = {**(ctx.scope_meta or {}), "depth_profile": depth_profile}
    events = helper._run(prov or A.CodexProvider(), ctx)
    return events, helper._result_env(events), helper._read_argv_log(argv_log)


_PLAN_OPEN = "## 前提\n仮定です\n## 母集団\n- [ ] a · program · 架空対象 · 要: source\n## 結論\n途中の結果です [a]。\n"
_PLAN_DONE = _PLAN_OPEN.replace("- [ ]", "- [x]").replace("## 結論", "    - source: src/demo.cbl:1\n## 結論")


def test_plan_main_accepts_its_final_without_tool_zero_or_ledger_review(tmp_path, monkeypatch):
    capture = tmp_path / "plan-config.json"
    _events, env, calls = _t(tmp_path, monkeypatch, [
        _st("PLAN-C", _final("自分で完了"), plan_md=_PLAN_OPEN, no_tools=True,
            capture_plan_config=str(capture)),
    ], "plan-main", 702, env={"style": "plan_main", "SHERPA_LEDGER_EVAL_DIR": str(tmp_path / "eval")})
    assert len(calls) == 1 and not env["tool_use"]["nudged"]
    report = env["investigation"]
    assert report["stopped_reason"] == "self_final"
    assert len(report["unconfirmed_items"]) == 1 and env["headline"].startswith("自分で完了")
    assert "未確認:" not in env["headline"] and "調べた範囲" not in env["headline"]
    items = [(i["label"], i["text"]) for i in env["investigation_summary"]["items"]]
    assert ("調べた項目", "対象 1 件のうち、確かめた 0 件・確かめられなかった 0 件・未着手 1 件") in items
    assert ("確認できなかった項目", "架空対象（調べ終わっていません）") in items
    assert "ledger_" not in json.loads(capture.read_text())["agents"]
    assert "spawn_agent" not in json.loads(capture.read_text())["agents"]   # 下調べ役は使わない



def test_plan_main_turn_saves_the_plan_in_the_investigation_record(tmp_path, monkeypatch):
    events, env, _calls = _t(tmp_path, monkeypatch, [
        _st("PLAN-REC", _final("値は 10 です。"), plan_md=_PLAN_OPEN),
    ], "plan-rec", 704, env={"style": "plan_main"})
    result = next(e for e in events if isinstance(e, dict) and e.get("type") == "_result")
    record = result["investigation_record"]
    assert record is not None and record["extras"]["ledger"] == "plan"
    assert record["extras"]["plan"] == _PLAN_OPEN
    assert env["investigation"]["ledger"] == "plan"
    labels = [i["label"] for i in env.get("investigation_summary", {}).get("items", [])]
    assert "打ち切り" not in labels and "調べた量" not in labels

_LIST_ANSWER = ("影響するプログラムは次の2本です。\n- src/demo_one.cbl 受付処理\n- src/demo_two.cbl 集計処理\n\n"
                "参照した資料:\n- 4期/02_設計/01_基本設計/税計算仕様書.md\n- 存在しない資料.md\n")
_PLAN_SHORT = ("## 前提\n仮定です\n## 母集団\n- [x] a · program · 架空対象 · 要: source\n"
               "    - source: 4期/02_設計/01_基本設計/税計算仕様書.md:3\n## 結論\n短い結論です [a]。\n")


@pytest.mark.parametrize("style", ["plan_main"])
def test_plan_modes_keep_the_model_answer_and_verified_sources(tmp_path, monkeypatch, style):
    argv_log = _setup(tmp_path, monkeypatch, [
        _st("PLAN-KEEP", _final(_LIST_ANSWER), plan_md=_PLAN_SHORT),
        _st("PLAN-KEEP", _final(_LIST_ANSWER), plan_md=_PLAN_SHORT + "\n## 見直し\n- 1: 追加なし\n"),
    ], users_dirname=_users("plan-keep"))
    _use_style(monkeypatch, style)
    monkeypatch.setenv("SHERPA_LEDGER_EVAL_DIR", str(tmp_path / "eval"))
    ctx = helper._ctx(uid="plan-keep", conversation_id=710)
    ctx.make_sources = lambda docs: [{"doc_id": d, "download_url": f"/dl?rel={d}"} for d in docs]
    env = helper._result_env(helper._run(A.CodexProvider(), ctx))
    body = env["body"]
    assert "- src/demo_one.cbl 受付処理" in body and "- src/demo_two.cbl 集計処理" in body
    assert "未確認:" not in body and "短い結論です" not in body
    assert "調べた範囲" not in body and "[a]" not in body and "参照した資料" not in body
    assert "前提" not in body and "仮定です" not in body
    ids = {s["doc_id"] for s in env["sources"]}
    assert ids == {"4期/02_設計/01_基本設計/税計算仕様書.md"}
    assert "存在しない資料.md" not in ids
    saved = json.loads((tmp_path / "eval/conv-710.stats.json").read_text())
    assert saved["compose"]["body_source"] == "model_answer" and saved["compose"]["refs_added_from_plan"] == 1  # 範囲 :3 が足される
    assert saved["candidate"]["reason"] == "refs_block" and saved["candidate"]["picked_index"] == 0
    assert saved["review"]["app_gating"] is False and saved["review"]["instruction_review_cap"] is saved["review_cap"] is None
    assert (tmp_path / "eval/conv-710.adopted.md").read_text() == _LIST_ANSWER.strip()
    assert "- src/demo_one.cbl 受付処理" in (tmp_path / "eval/conv-710.composed.md").read_text()


def test_plan_conclusion_paths_become_reference_candidates(tmp_path, monkeypatch):
    plan = _PLAN_SHORT.replace("短い結論です [a]。", "短い結論です [a]。4期/01_標準/消費税法.md と「4期/無い/存在しない結論先.md」も関係。")
    _setup(tmp_path, monkeypatch, [_st("PLAN-CONC", _final("答えです。"), plan_md=plan)] * 2,
           users_dirname=_users("plan-conc"))
    _use_style(monkeypatch, "plan_main")
    ctx = helper._ctx(uid="plan-conc", conversation_id=712)
    ctx.make_sources = lambda docs: [{"doc_id": d, "download_url": f"/dl?rel={d}"} for d in docs]
    env = helper._result_env(helper._run(A.CodexProvider(), ctx))
    paths = {r["path"] for r in env["referenced_docs"]}
    assert paths == {"4期/02_設計/01_基本設計/税計算仕様書.md", "4期/01_標準/消費税法.md"}
    assert not any(r.get("mentioned_only") for r in env["referenced_docs"])      # 参照の候補＝本文で触れただけの扱いにはしない
    assert env["sources_unverified"] == [{"path": "4期/無い/存在しない結論先.md",
                                          "reason": "見つからないか、読めない形式です"}]


def test_json_style_answer_is_unchanged_by_plan_composition(tmp_path, monkeypatch):
    _events, env, calls = _t(tmp_path, monkeypatch, [
        _st("JSON-SAME", _final("完了です"), ledger=_complete()),
    ], "json-same", 711, env={"SHERPA_LEDGER_EVAL_DIR": str(tmp_path / "eval")})
    assert len(calls) == 1 and env["body"] == "完了です"
    saved = json.loads((tmp_path / "eval/conv-711.stats.json").read_text())
    assert saved["compose"]["applied"] is False and saved["compose"]["body_source"] == "unchanged"
    assert (tmp_path / "eval/conv-711.adopted.md").read_text() == (tmp_path / "eval/conv-711.composed.md").read_text()
    assert saved["review"]["app_gating"] is False and saved["review"]["instruction_review_cap"] is None


def test_plan_main_keeps_work_declaration_continuation_and_counts_review_records(tmp_path, monkeypatch):
    _events, env, calls = _t(tmp_path, monkeypatch, [
        _st("PLAN-CONT", _inprog("調べます"), plan_md=_PLAN_OPEN),
        _st("PLAN-CONT", _final("完了"), plan_md=_PLAN_DONE + "\n## 見直し\n- 1: 追加なし\n"),
    ], "plan-cont", 703, env={"style": "plan_main"})
    assert len(calls) == 2 and env["investigation"]["auto_continue_count"] == 1
    assert env["investigation"]["plan_review_lines"] == 1 and env["investigation"]["resume_count"] == 1


@pytest.mark.parametrize("style", ["plan_main", "json"])
def test_no_style_restores_a_previous_json_investigation(tmp_path, monkeypatch, style):
    uid, cid = "plan-old", 704
    retired = _retired(tmp_path, uid, cid)
    (retired / "items").mkdir(parents=True)
    (retired / "manifest.json").write_text(json.dumps(_manifest(["a"])))
    (retired / "reviews.jsonl").write_text(json.dumps(_review(extra_perspectives=["旧観点"])) + "\n")
    _events, env, calls = _t(tmp_path, monkeypatch, [
        _st("PLAN-OLD", _final("新しい依頼の結果"), plan_md=_PLAN_DONE),
        _st("PLAN-OLD", _final("見直し"), plan_md=_PLAN_DONE),
    ], uid, cid, message="続きの依頼", env={"style": style})
    assert "ledger_manifest_set" not in calls[0][-1]
    assert retired.joinpath("manifest.json").is_file()
    assert not (env.get("investigation") or {}).get("restored")


def test_json_style_still_saves_eval_stats(tmp_path, monkeypatch):
    _events, env, calls = _t(tmp_path, monkeypatch, [
        _st("JSON-STATS", _final("完了"), ledger=_complete()),
    ], "json-stats", 705, env={"SHERPA_LEDGER_EVAL_DIR": str(tmp_path / "eval")})
    assert len(calls) == 1 and "complete" not in (env.get("investigation") or {})
    stats = json.loads((tmp_path / "eval/conv-705.stats.json").read_text())
    assert stats["style"] == "json" and stats["plan"] is None and stats["resume_count"] == 0
    assert not {"ledger_continuations", "ledger_review_requests", "json_review_entries"} & set(stats)
    assert stats["review_cap"] is None and stats["gate"] is None and stats["graph"]["impact_calls"] == 0


def test_shape_0_turn_neither_makes_nor_keeps_a_ledger(tmp_path, monkeypatch):
    """出力の形 0 のターン: 台帳の置き場を道具のサーバーへ渡さず、空の台帳を作らず、モデルが書いた台帳も読まず・退避もしない。"""
    capture = tmp_path / "config.json"
    uid, cid = "shape0", 707
    retired = _retired(tmp_path, uid, cid)
    _events, env, calls = _t(tmp_path, monkeypatch, [
        _st("SHAPE0", "締めは月末に動きます。", ledger=_open(), capture_plan_config=str(capture)),
    ], uid, cid, env={"SHERPA_CODEX_OUTPUT_SCHEMA": "0"})
    seen = json.loads(capture.read_text())
    assert seen["ledger_dir"] is False and seen["items_dir"] is False and seen["toolset"] is None
    assert len(calls) == 1 and env["body"] == "締めは月末に動きます。"
    assert not {"complete", "unconfirmed_items", "retained"} & set(env.get("investigation") or {})
    assert not any(n["kind"] == "unconfirmed_items" for n in env["notices"])
    assert not (env.get("limits") or {}).get("ledger_incomplete")
    assert not retired.exists()



def test_previous_turn_plan_is_not_reused_when_the_new_turn_has_no_plan(tmp_path, monkeypatch):
    eval_dir = tmp_path / "eval"
    _t(tmp_path, monkeypatch, [_st("PLAN-OLD-TURN", _final("前回"), plan_md=_PLAN_DONE)],
       "plan-turns", 706, env={"style": "plan_main", "SHERPA_LEDGER_EVAL_DIR": str(eval_dir)})
    assert (eval_dir / "conv-706.plan.md").is_file()
    _events, env, calls = _t(tmp_path, monkeypatch, [_st("PLAN-NEW-TURN", _final("今回だけの回答"))],
                              "plan-turns", 706, log="second.log")
    assert len(calls) == 1 and env["headline"] == "今回だけの回答"
    assert not env["investigation"]["plan_present"] and not (eval_dir / "conv-706.plan.md").exists()


def test_plan_normalizations_reach_the_eval_record(tmp_path, monkeypatch):
    plan = "## 母集団\n- [x] [n1] · program · 対象 · 要: source\n    - source: src/a.cbl:1\n## 結論\nx\n"
    _t(tmp_path, monkeypatch, [_st("TGT5", _final("完了"), plan_md=plan, no_tools=True)], "tgt5", 805,
       env={"style": "plan_main", "SHERPA_LEDGER_EVAL_DIR": str(tmp_path / "eval")})
    saved = json.loads((tmp_path / "eval/conv-805.stats.json").read_text())
    assert saved["plan_normalizations"][0]["kinds"] == ["id_brackets"]
