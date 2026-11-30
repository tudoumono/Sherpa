"""段を回す回答の進め方（Codex(Ollama) 構成の ① 計画 → ② 下調べ → ③ 見直し → ④ まとめ・①〜③ の失敗で今の形へ戻す）を、偽 codex で 1 ターン動かして確かめる。

偽 codex は起動ごとに見た状態（引数・標準入力・AGENTS.md）を記録し、何回目の起動かで段と回答の振る舞いを分ける。
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import test_codex_turn_run as R  # noqa: E402
import test_codex_workspace_authoring as H  # noqa: E402
from sherpa import agents as A  # noqa: E402
from sherpa import codex_agents_md, store  # noqa: E402
from sherpa.providers.codex import staged  # noqa: E402

_OLLAMA = "http://127.0.0.1:11434"
_PLAN_MARK = "【今回の段: 計画"
_RESEARCH_MARK = "【今回の段: 下調べ"
_COMPOSE_MARK = "【下調べの結果（"
_REVIEW_MARK = "【今回の段: 見直し"
_WORKER = codex_agents_md._WORKER_USAGE_CONDITION


def _usage(n: int) -> dict:
    return {"type": "turn.completed", "usage": {"input_tokens": n, "cached_input_tokens": 0,
                                                "output_tokens": n // 10, "reasoning_output_tokens": 0}}


def _indent(code: str) -> str:
    return "".join(f"    {ln}\n" for ln in code.splitlines()) or "    pass\n"


def _script(stage_bodies: list, answer_body: str, rec_path) -> str:
    """n 回目の起動は `stage_bodies[n-1]`（① 計画・② 下調べ…）、それより後の起動（回答）は `answer_body` で振る舞う偽 codex。"""
    body = "_n = len(open(r'__REC__', encoding='utf-8').read().splitlines())\n"
    for n, b in enumerate(stage_bodies, 1):
        body += ("if" if n == 1 else "elif") + f" _n == {n}:\n" + _indent(b)
    body += "else:\n" + _indent(answer_body)
    return (R._PRELUDE + body).replace("__REC__", str(rec_path))


def _run(tmp_path, monkeypatch, stage_bodies, answer_body: str, uid: str, *, prov=None, ctx=None, schema=None,
         **ctx_kw):
    rec_path = tmp_path / "launch.jsonl"
    bodies = [stage_bodies] if isinstance(stage_bodies, str) else list(stage_bodies)
    H._install_codex(tmp_path, monkeypatch, _script(bodies, answer_body, rec_path))
    if schema is not None:
        monkeypatch.setenv("SHERPA_CODEX_OUTPUT_SCHEMA", schema)
    events = list((prov or A.CodexProvider(ollama_base_url=_OLLAMA, model="gpt-oss:20b")).run(
        ctx or H._ctx(uid, **ctx_kw)))
    recs = ([json.loads(ln) for ln in rec_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if rec_path.exists() else [])
    results = [e for e in events if isinstance(e, dict) and e.get("type") == "_result"]
    return events, (results[0]["env"] if results else None), recs


def _plan_msg(perspectives: list) -> str:
    text = "観点を決めました。\n```json\n" + json.dumps({"perspectives": perspectives}, ensure_ascii=False) + "\n```"
    return H._msg(text, "p1")


def _research_msg(findings: list, not_found: str = "") -> str:
    return H._msg(json.dumps({"findings": findings, "not_found": not_found}, ensure_ascii=False), "r1")


def _review_msg(verdicts: list) -> str:
    return H._msg(json.dumps({"verdicts": verdicts}, ensure_ascii=False), "v1")


def _world(tmp_path, monkeypatch, files: dict):
    """資料フォルダ `v1` を tmp の架空のファイルで作る（fixtures・登録の DB を使わない）。戻り値は資料フォルダの根。"""
    from sherpa import store as S
    wd = tmp_path / "kb" / "v1"
    for rel, content in files.items():
        p = wd / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    monkeypatch.setenv("SHERPA_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.delenv("SHERPA_USE_FIXTURES", raising=False)
    for name in ("SHERPA_MCP_WORLD", "SHERPA_MCP_WORLD_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(S, "get_world", lambda world_id: None)
    monkeypatch.setattr(S, "get_world_root", lambda world_id: None)
    return wd.resolve()


def _lines(n: int) -> str:
    return "".join(f"行{i}\n" for i in range(1, n + 1))


def _reasoning(argv: list) -> str:
    return next(a for a in argv if a.startswith("model_reasoning_effort=")).split("=", 1)[1]


_ANSWER = (H._emit({"type": "thread.started", "thread_id": "TH-ANSWER"})
           + H._emit({"type": "item.completed", "item": {"id": "c1", "type": "command_execution",
                                                         "command": "ls", "status": "completed", "exit_code": 0}})
           + H._msg("税率は 10% です。") + H._emit(_usage(1000)))
_FIVE = [{"title": f"観点{i}", "check": f"資料{i}で確かめる"} for i in range(1, 6)]
_FIVE[0]["title"] = "税率の\x07定義\nと改定"


def _multi_agent_flag(argv: list) -> str:
    return next(a for a in argv if a.startswith("features.multi_agent="))


def _nodes(events, nid: str) -> list:
    return [e for e in events if isinstance(e, dict) and e.get("id") == nid]


_STAGED_OPENAI = "SHERPA_STAGED_ANSWER_OPENAI"
# Codex(OpenAI) 構成の回答（出力スキーマ v1 の確定の形）。
_ANSWER_V1 = (H._emit({"type": "thread.started", "thread_id": "TH-ANSWER"})
              + H._msg(json.dumps({"status": "final", "answer": "税率は 10% です。", "next_step": None},
                                  ensure_ascii=False))
              + H._emit(_usage(1000)))
# Codex(OpenAI) 構成の回答（既定の出力スキーマ v2 の確定の形）。
_ANSWER_V2 = (H._emit({"type": "thread.started", "thread_id": "TH-ANSWER"})
              + H._msg(json.dumps({"status": "final", "answer": "税率は 10% です。", "next_step": None,
                                   "claims": [], "reconciliation": []}, ensure_ascii=False))
              + H._emit(_usage(1000)))
_INV_PLAN = ".tmp/investigation/plan.md"


@pytest.mark.parametrize("value", [None, "0", "true", " 1"])
def test_openai_construct_keeps_single_flow(tmp_path, monkeypatch, value):
    """Codex(OpenAI) 構成（既定の出力スキーマ v2）は、検証用の切り替えが "1" でなければ段を回さず、今どおり 1 回で答える（worker／evaluator も有効のまま）。"""
    monkeypatch.delenv("SHERPA_LEDGER_STYLE", raising=False)
    if value is None:
        monkeypatch.delenv(_STAGED_OPENAI, raising=False)
    else:
        monkeypatch.setenv(_STAGED_OPENAI, value)

    def _boom(*a, **k):
        raise AssertionError("OpenAI 構成で段を動かした")
    monkeypatch.setattr(staged, "_run_stage_exec", _boom)
    _, env, recs = _run(tmp_path, monkeypatch, _ANSWER_V2, _ANSWER_V2, "staged-openai-u1", prov=A.CodexProvider(),
                        schema="2")
    assert env["headline"].startswith("税率は 10% です。")
    assert len(recs) == 1
    argv = recs[0]["argv"]
    assert _multi_agent_flag(argv) == "features.multi_agent=true"
    assert "--output-schema" in argv
    assert _PLAN_MARK not in recs[0]["prompt"] and _INV_PLAN in recs[0]["agents_md"]
    s_ = env["activity"]["settings"]
    assert "answer_flow" not in s_ and "stages" not in s_


def _guard_spy(monkeypatch, *, block_stages: bool = False) -> tuple[list, list]:
    """`llm.assert_openai_io_allowed` の段からの呼び出しを数え（`block_stages` なら段からの呼び出しだけ例外にする）、
    `codex exec` の起動ごとにその時点の回数を控える。戻り値は (段からの呼び出しの記録, 起動ごとの回数)。"""
    import sys

    from sherpa import llm
    real_guard, real_popen = llm.assert_openai_io_allowed, subprocess.Popen
    calls: list = []
    launches: list = []

    def _guard():
        if sys._getframe(1).f_globals.get("__name__") == staged.__name__:
            calls.append(1)
            if block_stages:
                raise llm.PreflightRejected("blocked")
        return real_guard()

    def _popen(argv, *a, **kw):
        if list(argv[:2]) == ["codex", "exec"]:
            launches.append(len(calls))
        return real_popen(argv, *a, **kw)

    monkeypatch.setattr(llm, "assert_openai_io_allowed", _guard)
    monkeypatch.setattr(subprocess, "Popen", _popen)
    return calls, launches


def test_openai_construct_stages_when_switch_is_on(tmp_path, monkeypatch):
    """検証用の切り替えが "1" なら Codex(OpenAI) 構成も ① → ② → ③ → ④ の順に起動する。段の起動の直前には OpenAI の通信の可否を確かめ、
    段の起動引数には出力スキーマを付けず、④ には付ける。段の記録の最後は ④ まとめ。"""
    monkeypatch.setenv(_STAGED_OPENAI, "1")
    _world(tmp_path, monkeypatch, {"規程/第1章.md": _lines(20)})
    calls, launches = _guard_spy(monkeypatch)
    stages = [_plan_msg(_FIVE[1:2]) + H._emit(_usage(200)),
              _research_msg([{"claim": "観点2の答えは20%", "evidence": ["規程/第1章.md:12"]}]) + H._emit(_usage(100)),
              _review_msg([{"id": 1, "verdict": "supported", "note": "合う"}]) + H._emit(_usage(300))]
    _, env, recs = _run(tmp_path, monkeypatch, stages, _ANSWER_V1, "staged-openai-on-u1", prov=A.CodexProvider(),
                        schema="1")
    assert len(recs) == 4
    assert [_PLAN_MARK in recs[0]["prompt"], _RESEARCH_MARK in recs[1]["prompt"],
            _REVIEW_MARK in recs[2]["prompt"], recs[3]["prompt"].count(_COMPOSE_MARK)] == [True, True, True, 1]
    for r in recs[:3]:
        assert "--output-schema" not in r["argv"] and "--ephemeral" in r["argv"] and "resume" not in r["argv"]
        assert _multi_agent_flag(r["argv"]) == "features.multi_agent=false"
    assert _reasoning(recs[1]["argv"]) == "low"
    aa = recs[3]["argv"]
    assert "--output-schema" in aa
    assert _multi_agent_flag(aa) == "features.multi_agent=false"
    assert launches == [1, 2, 3, 3] and len(calls) == 3
    assert env["headline"].startswith("税率は 10% です。")
    assert env["usage"]["codex_usage_stages"]["plan"]["input_tokens"] == 200
    s_ = env["activity"]["settings"]
    assert s_["answer_flow"] == "staged" and "stage_fallback" not in s_
    assert [(r["stage"], r["outcome"]) for r in s_["stages"]] == [
        ("plan", "ok"), ("research", "ok"), ("review", "ok"), ("compose", "ok")]


def test_openai_stage_blocked_by_guard_launches_no_stage(tmp_path, monkeypatch):
    """検証用の切り替えが "1" でも、段の起動の直前の確かめが止めたら段の `codex exec` は起動せず、今の形へ戻す。"""
    monkeypatch.setenv(_STAGED_OPENAI, "1")
    calls, launches = _guard_spy(monkeypatch, block_stages=True)
    _, env, recs = _run(tmp_path, monkeypatch, _ANSWER_V1, _ANSWER_V1, "staged-openai-block-u1",
                        prov=A.CodexProvider(), schema="1")
    assert len(calls) == 1 and launches == [1] and len(recs) == 1
    assert _PLAN_MARK not in recs[0]["prompt"] and "--output-schema" in recs[0]["argv"]
    assert _multi_agent_flag(recs[0]["argv"]) == "features.multi_agent=true"
    s_ = env["activity"]["settings"]
    assert s_["stage_fallback"] == staged.FALLBACK_SPAWN_FAILED
    assert [(r["stage"], r["outcome"]) for r in s_["stages"]] == [("plan", staged.FALLBACK_SPAWN_FAILED),
                                                                  ("single", "ok")]


_STAGE_PLAN_MD = """# 調査計画: x
## 母集団
- [x] r1 · 規程 · 税率 · 要: source
      - source: 規程/無い.md:3
## 結論
段が書いた主張 [r1]
"""


@pytest.mark.parametrize("case", ["compose", "fallback"])
def test_openai_v2_stages_do_not_carry_plan_into_answer(tmp_path, monkeypatch, case):
    """既定の出力スキーマ v2（計画書の方式）で切り替えが "1" のとき、段の AGENTS.md には出力スキーマ・計画書・台帳の段落が無い。
    段が調査計画書や台帳を書いても、④ まとめ（または戻した今の形）の起動の時点では段の前の形に戻っており、回答に段の計画書が出ない。"""
    monkeypatch.setenv(_STAGED_OPENAI, "1")
    monkeypatch.delenv("SHERPA_LEDGER_STYLE", raising=False)
    _world(tmp_path, monkeypatch, {"規程/第1章.md": _lines(20)})
    seen = tmp_path / "inv-seen.json"
    write_plan = ("_inv = _cwd / '.tmp' / 'investigation'\n"
                  "(_inv / 'items').mkdir(parents=True, exist_ok=True)\n"
                  f"(_inv / 'plan.md').write_text({_STAGE_PLAN_MD!r}, encoding='utf-8')\n"
                  "(_inv / 'manifest.json').write_text('{}', encoding='utf-8')\n"
                  "(_inv / 'items' / 'r1.json').write_text('{}', encoding='utf-8')\n")
    research = _research_msg([{"claim": "段が書いた主張", "evidence": ["規程/無い.md:3"]}])
    research += "sys.exit(3)\n" if case == "fallback" else H._emit(_usage(100))
    answer = ("import json as _j\n"
              f"open(r'{seen}', 'w', encoding='utf-8').write(_j.dumps(sorted("
              "str(_q.relative_to(_cwd / '.tmp' / 'investigation')) for _q in (_cwd / '.tmp' / 'investigation').rglob('*'))))\n"
              + _ANSWER_V2)
    _, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_FIVE[1:2]) + H._emit(_usage(200)), write_plan + research],
                        answer, f"staged-openai-v2-{case}-u1", prov=A.CodexProvider(), schema="2")
    assert len(recs) == 3
    for r in recs[:2]:
        assert "--output-schema" not in r["argv"]
        assert _INV_PLAN not in r["agents_md"] and _WORKER not in r["agents_md"]
    assert "--output-schema" in recs[2]["argv"] and _INV_PLAN in recs[2]["agents_md"]
    assert json.loads(seen.read_text(encoding="utf-8")) == ["items"]
    body = env.get("answer") or env["headline"]
    assert "税率は 10% です。" in body
    assert "調査計画書" not in body and "規程/無い.md" not in body
    assert env["investigation"]["plan_present"] is False
    assert not list((tmp_path / "users").rglob("investigation-before-stages-*"))
    stages = [(r["stage"], r["outcome"]) for r in env["activity"]["settings"]["stages"]]
    assert stages[-1] == (("compose", "ok") if case == "compose" else ("single", "ok"))


def _list_inv(seen) -> str:
    """偽 codex の本文: 起動の時点の調査台帳の置き場の中身（symlink はたどらない）を `seen` へ書く。"""
    return ("import json as _j\n"
            "_i = _cwd / '.tmp' / 'investigation'\n"
            f"open(r'{seen}', 'w', encoding='utf-8').write(_j.dumps("
            "'symlink' if _i.is_symlink() else 'file' if _i.is_file() else "
            "sorted(str(_q.relative_to(_i)) for _q in _i.rglob('*'))))\n")


@pytest.mark.parametrize("end", ["compose", "fallback"])
@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_openai_stage_replacing_investigation_dir_is_contained(tmp_path, monkeypatch, kind, end):
    """段のシェルが調査台帳の置き場を symlink（tmp の別の所を指す）やファイルに差し替えても、リンク先に何も作らず、
    例外を外へ出さず、④（または戻した今の形）が段の前の形の置き場で起動し、段の前の写しも残らない。"""
    monkeypatch.setenv(_STAGED_OPENAI, "1")
    outside = tmp_path / "outside"
    outside.mkdir()
    seen = tmp_path / "inv-seen.json"
    swap = ("import shutil as _sh\n"
            "_inv = _cwd / '.tmp' / 'investigation'\n"
            "_sh.rmtree(_inv)\n"
            + (f"_inv.symlink_to(r'{outside}')\n" if kind == "symlink" else "_inv.write_text('x', encoding='utf-8')\n"))
    research = _research_msg([], "見つからなかった")
    research += "sys.exit(3)\n" if end == "fallback" else H._emit(_usage(100))
    _, env, recs = _run(tmp_path, monkeypatch, [swap + _plan_msg(_FIVE[1:2]), research], _list_inv(seen) + _ANSWER_V1,
                        f"staged-swap-{kind}-{end}-u1", prov=A.CodexProvider(), schema="1")
    assert len(recs) == 3 and "--output-schema" in recs[2]["argv"]
    assert json.loads(seen.read_text(encoding="utf-8")) == ["items"]
    assert list(outside.iterdir()) == []
    assert not list(tmp_path.rglob("investigation-before-stages-*"))
    assert env["headline"].startswith("税率は 10% です。")
    stages = [(r["stage"], r["outcome"]) for r in env["activity"]["settings"]["stages"]]
    assert stages[-1] == (("compose", "ok") if end == "compose" else ("single", "ok"))


def test_restore_failure_does_not_follow_symlink_or_raise(tmp_path, monkeypatch, caplog):
    """写しへ戻せないとき、置き場が symlink なら空の台帳を作らずに飛ばし（リンク先に何も作らない）、例外を外へ出さず、写しは消す。"""
    inv = tmp_path / "run" / ".tmp" / "investigation"
    (inv / "items").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    st = NS(_investigation_dir=inv, _tmp=inv.parent, codex_home=home, uid="u")
    ctx = NS(conversation_id=1)
    snap = staged._snapshot_investigation(st)
    assert snap.parent == home and (snap / "items").is_dir()
    real_copytree = staged.shutil.copytree

    def _copytree(src, dst, *a, **kw):
        if Path(src) == snap:
            Path(dst).symlink_to(outside)
            raise OSError(5, "copy failed")
        return real_copytree(src, dst, *a, **kw)

    monkeypatch.setattr(staged.shutil, "copytree", _copytree)
    caplog.set_level("WARNING", logger="sherpa")
    staged._restore_investigation(ctx, st, snap)
    assert list(outside.iterdir()) == [] and inv.is_symlink()
    assert not snap.exists() and list(home.iterdir()) == []
    assert any("investigation restore failed" in r.getMessage() for r in caplog.records)


def test_no_snapshot_without_codex_home(tmp_path):
    """codex_home が無いターン（サンドボックス無効の経路）は写しを取らない。"""
    inv = tmp_path / "investigation"
    (inv / "items").mkdir(parents=True)
    assert staged._snapshot_investigation(NS(_investigation_dir=inv, _tmp=tmp_path, codex_home=None)) is None


def test_ollama_construct_stages_regardless_of_switch(tmp_path, monkeypatch):
    """Codex(Ollama) 構成は検証用の切り替えに関係なく段を回し、段の起動の前に OpenAI の通信の可否を確かめない。"""
    monkeypatch.setenv(_STAGED_OPENAI, "0")
    calls, launches = _guard_spy(monkeypatch)
    _, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_FIVE[:1]), H._msg('{"findings": [], "not_found": ""}')],
                        _ANSWER, "staged-ollama-switch-u1")
    assert len(recs) == 3 and _PLAN_MARK in recs[0]["prompt"]
    assert not calls and launches == [0, 0, 0]


def test_ollama_construct_runs_plan_research_then_compose(tmp_path, monkeypatch):
    """Codex(Ollama) の通常のターンは ① 計画 → ② 下調べ（観点ごとに順に・推論は 1 段低く・使い捨て・resume なし・worker なし・確認の道具なし）
    → ④ まとめ（resume・worker なし・下調べの主張と根拠つき）の順に起動する。観点は先頭の 4 つだけ。"""
    _world(tmp_path, monkeypatch, {f"規程/第{i}章.md": _lines(50) for i in range(1, 5)})
    research = [_research_msg([{"claim": f"観点{i}の答えは{i}0%", "evidence": [f"規程/第{i}章.md:{i}2"]}])
                + H._emit(_usage(100)) for i in range(1, 5)]
    review = _review_msg([{"id": i, "verdict": "supported", "note": "合う"} for i in range(1, 5)]) + H._emit(_usage(300))
    _, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_FIVE) + H._emit(_usage(200))] + research + [review],
                        _ANSWER, "staged-ok-u1", conversation_id=7101, codex_session_id="SID-PREV")
    assert len(recs) == 7
    plan, stages, rv, answer = recs[0], recs[1:5], recs[5], recs[6]
    pa, aa = plan["argv"], answer["argv"]
    assert "--ephemeral" in pa and "resume" not in pa and pa[-1] == "-"
    assert _multi_agent_flag(pa) == "features.multi_agent=false"
    assert 'mcp_servers.sherpa.env.SHERPA_MCP_ASK_DISABLED="1"' in pa
    assert _PLAN_MARK in plan["prompt"] and _WORKER not in plan["agents_md"]
    assert _reasoning(pa) == "medium"
    outs = {a["argv"][a["argv"].index("-o") + 1] for a in recs}
    assert len(outs) == 7
    for i, r in enumerate(stages, 1):
        ra = r["argv"]
        assert "--ephemeral" in ra and "resume" not in ra and ra[-1] == "-"
        assert _multi_agent_flag(ra) == "features.multi_agent=false"
        assert 'mcp_servers.sherpa.env.SHERPA_MCP_ASK_DISABLED="1"' in ra
        assert _reasoning(ra) == "low"
        assert _WORKER not in r["agents_md"]
        assert _RESEARCH_MARK in r["prompt"] and _PLAN_MARK not in r["prompt"]
        assert f"- 観点: {'税率の定義 と改定' if i == 1 else f'観点{i}'}\n" in r["prompt"]
        assert f"- 何をどこで確かめるか: 資料{i}で確かめる" in r["prompt"]
    # ③ は ① と同じ推論の使い捨ての実行で、下調べの主張と根拠の一覧を受ける
    va = rv["argv"]
    assert "--ephemeral" in va and "resume" not in va and va[-1] == "-"
    assert _multi_agent_flag(va) == "features.multi_agent=false" and _reasoning(va) == "medium"
    assert 'mcp_servers.sherpa.env.SHERPA_MCP_ASK_DISABLED="1"' in va
    assert _WORKER not in rv["agents_md"] and _REVIEW_MARK in rv["prompt"] and _RESEARCH_MARK not in rv["prompt"]
    assert "1. 観点: 税率の定義 と改定\n   主張: 観点1の答えは10%\n   根拠: 規程/第1章.md:12\n" in rv["prompt"]
    # ④ は会話の続き（resume）で受け、worker／evaluator は切ったまま・下調べの主張と根拠つき
    assert aa[aa.index("resume") + 1] == "SID-PREV" and "--ephemeral" not in aa
    assert _multi_agent_flag(aa) == "features.multi_agent=false"
    assert _reasoning(aa) == "medium"
    assert _WORKER not in answer["agents_md"]
    assert (_PLAN_MARK not in answer["prompt"] and _RESEARCH_MARK not in answer["prompt"]
            and _REVIEW_MARK not in answer["prompt"])
    assert answer["prompt"].count(_COMPOSE_MARK) == 1
    assert "観点 1: 税率の定義 と改定" in answer["prompt"]
    for i in range(1, 5):
        assert f"- 観点{i}の答えは{i}0%（根拠: 規程/第{i}章.md:{i}2）" in answer["prompt"]
    assert "観点5" not in answer["prompt"]
    assert env["headline"].startswith("税率は 10% です。")
    assert env["codex_multi_agent"] is False
    u = env["usage"]
    assert u["codex_usage_stages"]["plan"]["input_tokens"] == 200
    assert [u["codex_usage_stages"][f"research_{i}"]["input_tokens"] for i in range(1, 5)] == [100] * 4
    assert u["codex_usage_stages"]["review"]["input_tokens"] == 300
    assert u["input_tokens"] == 1900 and u["output_tokens"] == 190
    assert env["codex_usage_total"]["input_tokens"] == 1000      # 次のターンの差分の元は本体だけ
    s_ = env["activity"]["settings"]
    assert s_["answer_flow"] == "staged" and s_["multi_agent"] is False and "stage_fallback" not in s_
    assert [(r["stage"], r.get("perspective"), r["outcome"]) for r in s_["stages"]] == (
        [("plan", None, "ok")] + [("research", i, "ok") for i in range(1, 5)] + [("review", None, "ok")]
        + [("compose", None, "ok")])


def test_stage_usage_kept_once_when_compose_has_no_usage(tmp_path, monkeypatch):
    """④ が `turn.completed` を出さずに終わっても ① の利用量はターンの利用量に 1 回だけ残り、次のターンの差分の元には入らない。"""
    answer = H._emit({"type": "thread.started", "thread_id": "TH-ANSWER"}) + H._msg("税率は 10% です。")
    _, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_FIVE[:1]) + H._emit(_usage(200)), answer], answer,
                        "staged-nousage-u1")
    assert len(recs) == 3
    u = env["usage"]
    assert u["input_tokens"] == 200 and u["output_tokens"] == 20
    assert u["provider"] == "codex" and u["model"] == "gpt-oss:20b"
    assert u["codex_usage_stages"]["plan"]["input_tokens"] == 200
    assert "codex_usage_total" not in env and "codex_usage_breakdown" not in u


@pytest.mark.parametrize("case,plan_body,reason", [
    ("broken_json", H._msg('{"perspectives": [{"title": "途中で'), staged.FALLBACK_INVALID_JSON),
    ("no_perspectives", H._msg('{"perspectives": []}'), staged.FALLBACK_NO_PERSPECTIVES),
    ("nonzero_exit", _plan_msg(_FIVE[:2]) + "sys.exit(3)\n", staged.FALLBACK_EXIT_NONZERO),
    ("timeout", "import time\ntime.sleep(30)\n", staged.FALLBACK_TIMEOUT),
])
def test_plan_failure_falls_back_to_single_flow(tmp_path, monkeypatch, caplog, case, plan_body, reason):
    """① が壊れた JSON・観点 0・非ゼロ終了・時間切れなら、今の形（worker あり・AGENTS.md の worker 段落あり・観点なし）で答え、理由を記録に残す。"""
    if case == "timeout":
        monkeypatch.setenv("SHERPA_CODEX_WALL_CLOCK_LIMIT_S", "2")
    caplog.set_level("WARNING", logger="sherpa")
    events, env, recs = _run(tmp_path, monkeypatch, plan_body, _ANSWER, f"staged-fb-{case}")
    assert len(recs) == 2
    answer = recs[1]
    assert _multi_agent_flag(answer["argv"]) == "features.multi_agent=true"
    assert _WORKER in answer["agents_md"]
    assert _COMPOSE_MARK not in answer["prompt"] and _PLAN_MARK not in answer["prompt"]
    assert env["headline"].startswith("税率は 10% です。")
    assert env["codex_multi_agent"] is True
    assert env["activity"]["settings"]["stage_fallback"] == reason
    assert env["activity"]["settings"]["multi_agent"] is True
    assert [(r["stage"], r["outcome"]) for r in env["activity"]["settings"]["stages"]] == [("plan", reason),
                                                                                            ("single", "ok")]
    assert any(f"reason={reason}" in r.getMessage() for r in caplog.records)
    assert not _nodes(events, "codex_stage_compose")


_TOOL_ONLY = H._emit({"type": "item.completed", "item": {"id": "c0", "type": "command_execution",
                                                         "command": "ls", "status": "completed", "exit_code": 0}})
_STDERR_MARK = "STAGE-STDERR-AFTER-EVENT"


@pytest.mark.parametrize("case", ["nonzero_exit", "timeout", "stop"])
def test_plan_stderr_not_logged_after_event(tmp_path, monkeypatch, caplog, case):
    """① が有効なイベント（道具の結果だけ）を出した後に非ゼロ終了・時間切れ・停止しても、stderr はログに出さない。"""
    tail = "sys.exit(3)\n" if case == "nonzero_exit" else "import time\ntime.sleep(30)\n"
    plan_body = (_TOOL_ONLY + "sys.stdout.flush()\n"
                 + f"sys.stderr.write({_STDERR_MARK!r} + '\\n')\nsys.stderr.flush()\n" + tail)
    if case == "timeout":
        monkeypatch.setenv("SHERPA_CODEX_WALL_CLOCK_LIMIT_S", "2")
    ctx_kw = {}
    timer = None
    if case == "stop":
        stop = threading.Event()
        timer = threading.Timer(1.0, stop.set)
        timer.start()
        ctx_kw["stop_event"] = stop
    caplog.set_level("DEBUG", logger="sherpa")
    try:
        _, env, recs = _run(tmp_path, monkeypatch, plan_body, _ANSWER, f"staged-stderr-{case}", **ctx_kw)
    finally:
        if timer is not None:
            timer.cancel()
    assert len(recs) == (1 if case == "stop" else 2)
    assert not any(_STDERR_MARK in r.getMessage() for r in caplog.records)
    assert not any("codex startup failure" in r.getMessage() for r in caplog.records)


def test_plain_mode_ollama_turn_does_not_stage(tmp_path, monkeypatch):
    """素の Codex モードの Ollama のターンは段を回さない。"""
    _, env, recs = _run(tmp_path, monkeypatch, _ANSWER, _ANSWER, "staged-plain-u1",
                        prov=A.CodexProvider(ollama_base_url=_OLLAMA, model="gpt-oss:20b",
                                             system_settings={"codex_mode": "plain"}))
    assert len(recs) == 1 and _PLAN_MARK not in recs[0]["prompt"]
    assert env["headline"].startswith("税率は 10% です。")


def test_personal_only_ollama_turn_does_not_stage(tmp_path, monkeypatch):
    """社内資料オフで個人ファイルだけのターンは段を回さない。"""
    files = tmp_path / "users" / "staged-po-u1" / "workspace" / "files"
    files.mkdir(parents=True)
    (files / "メモ.txt").write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(store, "live_workspace_rel_paths", lambda uid: {"メモ.txt"})
    ctx = A.Ctx(message="メモに何が書いてある？", world="v1", route=lambda m: None, dispatch=lambda lens_, inp: None,
                knowledge=False, personal=True, uid="staged-po-u1")
    _, env, recs = _run(tmp_path, monkeypatch, _ANSWER, _ANSWER, "staged-po-u1", ctx=ctx)
    assert len(recs) == 1 and _PLAN_MARK not in recs[0]["prompt"]
    assert "税率は 10% です。" in env["headline"]


def test_stop_during_plan_launches_nothing_more(tmp_path, monkeypatch):
    """① の実行中に停止したら ④ も戻しも起動せず、停止として終わる（作業用の CODEX_HOME も残さない）。"""
    launched: list = []
    real_popen = subprocess.Popen

    def _counting_popen(argv, *a, **kw):
        launched.append(argv)
        return real_popen(argv, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", _counting_popen)
    stop = threading.Event()
    timer = threading.Timer(1.0, stop.set)
    timer.start()
    try:
        events, env, recs = _run(tmp_path, monkeypatch, "import time\ntime.sleep(30)\n", _ANSWER,
                                 "staged-stop-u1", stop_event=stop)
    finally:
        timer.cancel()
    assert len(recs) == 1 and len([a for a in launched if a[:2] == ["codex", "exec"]]) == 1
    assert env["_terminal"] == "stopped" and env["stopped_by_user"] is True
    assert _nodes(events, "codex_stage_plan")[-1]["status"] == "done"
    assert not _nodes(events, "codex_stage_compose")
    assert not list((tmp_path / "users").rglob(".codexhome-*"))


_TWO = _FIVE[1:3]


def test_research_free_text_is_passed_and_empty_noted(tmp_path, monkeypatch):
    """② の最後のメッセージが決まった形の JSON でなければ、その文（制御文字を落とす）を ④ へ渡して戻さない。空の観点は「結果なし」として渡す。"""
    stages = [_plan_msg(_TWO), H._msg("税率は\x07 10% と\n\n規程に書いてある"), H._emit(_usage(50))]
    _, env, recs = _run(tmp_path, monkeypatch, stages, _ANSWER, "staged-text-u1")
    assert len(recs) == 4
    answer = recs[3]
    assert _multi_agent_flag(answer["argv"]) == "features.multi_agent=false"
    assert "観点 1: 観点2\n  確かめること: 資料2で確かめる\n  下調べのメモ（決まった形ではない）:\n  税率は 10% と\n  規程に書いてある" \
        in answer["prompt"]
    assert "観点 2: 観点3\n  確かめること: 資料3で確かめる\n  結果なし" in answer["prompt"]
    s_ = env["activity"]["settings"]
    assert "stage_fallback" not in s_
    assert [r["outcome"] for r in s_["stages"]] == ["ok", "text", "empty", "no_claims", "ok"]
    assert env["headline"].startswith("税率は 10% です。")


def test_all_research_empty_falls_back(tmp_path, monkeypatch):
    """② の全部の観点が結果なしなら、今の形（worker あり・観点も下調べの結果も無いプロンプト）で答える。"""
    stages = [_plan_msg(_TWO), H._msg('{"findings": [], "not_found": ""}'), H._emit(_usage(50))]
    events, env, recs = _run(tmp_path, monkeypatch, stages, _ANSWER, "staged-empty-u1")
    assert len(recs) == 4
    answer = recs[3]
    assert _multi_agent_flag(answer["argv"]) == "features.multi_agent=true"
    assert _WORKER in answer["agents_md"]
    assert _COMPOSE_MARK not in answer["prompt"] and _RESEARCH_MARK not in answer["prompt"]
    assert env["activity"]["settings"]["stage_fallback"] == staged.FALLBACK_RESEARCH_EMPTY
    assert env["headline"].startswith("税率は 10% です。")
    assert not _nodes(events, "codex_stage_compose")


@pytest.mark.parametrize("case,body,reason", [
    ("nonzero_exit", _research_msg([{"claim": "途中", "evidence": []}]) + "sys.exit(3)\n",
     staged.FALLBACK_RESEARCH_EXIT_NONZERO),
    ("timeout", "import time\ntime.sleep(30)\n", staged.FALLBACK_RESEARCH_TIMEOUT),
])
def test_research_failure_falls_back_to_single_flow(tmp_path, monkeypatch, caplog, case, body, reason):
    """② のどれかが非ゼロ終了・時間切れなら、残りの ② を動かさず今の形（worker あり・観点も下調べの結果も無い）で答え、理由を記録に残す。"""
    if case == "timeout":
        monkeypatch.setenv("SHERPA_CODEX_WALL_CLOCK_LIMIT_S", "2")
    caplog.set_level("WARNING", logger="sherpa")
    events, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_TWO), body], _ANSWER, f"staged-rfb-{case}")
    assert len(recs) == 3
    answer = recs[2]
    assert _multi_agent_flag(answer["argv"]) == "features.multi_agent=true"
    assert _WORKER in answer["agents_md"]
    assert _COMPOSE_MARK not in answer["prompt"] and _RESEARCH_MARK not in answer["prompt"]
    assert "観点2" not in answer["prompt"]
    assert env["headline"].startswith("税率は 10% です。")
    assert env["codex_multi_agent"] is True
    s_ = env["activity"]["settings"]
    assert s_["stage_fallback"] == reason
    assert [(r["stage"], r["outcome"]) for r in s_["stages"]] == [("plan", "ok"), ("research", reason),
                                                                  ("single", "ok")]
    assert any(f"reason={reason}" in r.getMessage() for r in caplog.records)
    assert not _nodes(events, "codex_stage_compose")


def test_stop_during_research_launches_nothing_more(tmp_path, monkeypatch):
    """② の実行中に停止したら、残りの ② も ④ も戻しも起動せず停止として終わる（作業用の CODEX_HOME も残さない）。"""
    mark = tmp_path / "research-started"
    stop = threading.Event()

    def _stop_when_started():
        for _ in range(400):
            if mark.exists():
                stop.set()
                return
            stop.wait(0.05)

    watcher = threading.Thread(target=_stop_when_started, daemon=True)
    watcher.start()
    body = f"open(r'{mark}', 'w').close()\nimport time\ntime.sleep(30)\n"
    events, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_TWO), body], _ANSWER, "staged-rstop-u1",
                             stop_event=stop)
    watcher.join(timeout=5)
    assert len(recs) == 2
    assert env["_terminal"] == "stopped" and env["stopped_by_user"] is True
    assert _nodes(events, "codex_stage_research_1")[-1]["status"] == "done"
    assert not _nodes(events, "codex_stage_research_2")
    assert not _nodes(events, "codex_stage_compose") and not _nodes(events, "codex_stage_research")
    assert not list((tmp_path / "users").rglob(".codexhome-*"))


def test_stage_records_count_tools_without_paths(tmp_path, monkeypatch):
    """段ごとの記録は道具の回数と資料を開く道具の回数を数え、本文・パス・資料名を載せない。"""
    shell = H._emit({"type": "item.completed", "item": {"id": "c9", "type": "command_execution",
                                                        "command": "rg 架空規程", "status": "completed",
                                                        "exit_code": 0}})
    plan = H._mcp_call("list_docs", {"prefix": "架空規程"}, id="t0") + _plan_msg(_FIVE[1:2])
    research = (H._mcp_call("ripgrep_search", {"pattern": "架空税率"}, id="t1")
                + H._emit({"type": "item.started", "item": {"id": "t2", "type": "mcp_tool_call", "tool": "read_doc",
                                                             "status": "in_progress", "arguments": {}}})
                + H._mcp_call("read_doc", {"doc_id": "架空規程/第2章.md"}, id="t2")
                + H._mcp_call("file_head", {"doc_id": "架空規程/src/calc.cbl"}, id="t3")
                + shell
                + _research_msg([{"claim": "架空税率は 10%", "evidence": ["架空規程/第2章.md:12"]}]))
    _, env, recs = _run(tmp_path, monkeypatch, [plan, research], _ANSWER, "staged-rec-u1")
    assert len(recs) == 3
    stages = env["activity"]["settings"]["stages"]
    assert [{k: v for k, v in r.items() if k != "elapsed_s"} for r in stages] == [
        {"stage": "plan", "tool_calls": 1, "read_calls": 0, "outcome": "ok"},
        {"stage": "research", "perspective": 1, "tool_calls": 4, "read_calls": 2, "outcome": "ok"},
        {"stage": "review", "tool_calls": 0, "read_calls": 0, "outcome": "no_claims", "claims_checked": 1,
         "claims_removed": 1, "text_refs_removed": 0, "evidence_line_unchecked": 0, "claims_sent": 0, "supported": 0, "unsupported": 0,
         "insufficient": 0, "no_verdict": 0},
        {"stage": "compose", "outcome": "ok"},
    ]
    assert all(isinstance(r["elapsed_s"], float) for r in stages)
    assert set(stages[-1]) == {"stage", "elapsed_s", "outcome"}
    dumped = json.dumps(stages, ensure_ascii=False)
    assert "架空" not in dumped and ".md" not in dumped and "観点" not in dumped


def test_compose_note_is_capped_evenly():
    """④ へ足す下調べの結果は 1 主張・1 根拠・件数で切り、全観点の合計が上限を超えたら長い観点を均等に切る（短い観点は残す）。"""
    big = json.dumps({"findings": [{"claim": "主" * 400, "evidence": ["根" * 210] * 9} for _ in range(22)],
                      "not_found": "無" * 400}, ensure_ascii=False)
    status, findings, not_found, _ = staged.parse_research("前置き\n" + big)
    assert status == staged.RESEARCH_OK
    assert len(findings) == staged.RESEARCH_MAX_FINDINGS
    assert all(len(f["claim"]) == 300 and len(f["evidence"]) == staged.RESEARCH_MAX_EVIDENCE
               and all(len(e) == 200 for e in f["evidence"]) for f in findings)
    assert len(not_found) == 300
    long_r = {"title": "長い観点", "check": "", "status": status, "findings": findings, "not_found": not_found,
              "text": ""}
    short_r = {"title": "短い観点", "check": "資料で確かめる", "status": staged.RESEARCH_OK,
               "findings": [{"claim": "短い主張", "evidence": ["a.md:1"]}], "not_found": "", "text": ""}
    note = staged._compose_note([long_r, short_r, long_r, long_r])
    body = note[len(staged._COMPOSE_HEAD):len(note) - len(staged._COMPOSE_TAIL)]
    assert note.startswith(staged._COMPOSE_HEAD) and note.endswith(staged._COMPOSE_TAIL)
    assert len(body) <= staged.COMPOSE_RESEARCH_MAX_CHARS + 3 * len("\n\n")
    assert "観点 2: 短い観点\n  確かめること: 資料で確かめる\n  - 短い主張（根拠: a.md:1）" in body
    blocks = body.split("\n\n")
    assert [b.split(":", 1)[0] for b in blocks] == ["観点 1", "観点 2", "観点 3", "観点 4"]
    assert all(blocks[k].endswith("…") for k in (0, 2, 3))
    assert len({len(blocks[k]) for k in (0, 2, 3)}) == 1


_DOCS = {"規程/税.md": _lines(30), "src/calc.cbl": _lines(10), "規程/表.xlsx": b"PK\x03\x04\x00\x00fake-xlsx"}


def test_review_drops_claims_whose_evidence_does_not_exist(tmp_path, monkeypatch):
    """③ の機械の確かめ: 実在しない根拠（無いファイル・行数を超える行・読み取りの根の外の絶対パス・`..`・外を指す symlink・
    選んだ範囲の外・秘匿）しか持たない主張は
    evaluator にも ④ にも渡らず、実在する根拠を持つ主張は実在しない根拠を外して渡る。段の記録は数だけを載せる。"""
    wd = _world(tmp_path, monkeypatch, {**_DOCS, "別/外.md": _lines(5), "規程/.env": "KEY=x\n"})
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "他.md").write_text(_lines(5), encoding="utf-8")
    (wd / "link.md").symlink_to(outside / "他.md")
    findings = [
        {"claim": "主張あ", "evidence": ["規程/税.md:12", "規程/無い.md:3"]},
        {"claim": "主張い", "evidence": ["規程/税.md:99"]},
        {"claim": "主張う", "evidence": [f"{outside}/他.md:1"]},
        {"claim": "主張え", "evidence": ["規程/../../../outside/他.md:1"]},
        {"claim": "主張お", "evidence": ["link.md:1"]},
        {"claim": "主張か", "evidence": [f"{wd}/src/calc.cbl:5-7"]},
        {"claim": "主張き", "evidence": ["`src/calc.cbl#L3-L4`", "規程/表.xlsx"]},
        {"claim": "主張く", "evidence": ["別/外.md:1"]},
        {"claim": "主張け", "evidence": ["規程/.env:1"]},
    ]
    review = _review_msg([{"id": i, "verdict": "supported", "note": ""} for i in range(1, 4)])
    _, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_TWO[:1]), _research_msg(findings), review], _ANSWER,
                        "staged-rv-exist-u1",
                        scope_meta={"world": "v1", "scope_paths": ["規程", "src"], "source": "explicit"})
    assert len(recs) == 4
    rv, answer = recs[2]["prompt"], recs[3]["prompt"]
    for kept in ("主張あ", "主張か", "主張き"):
        assert kept in rv and kept in answer
    for dropped in ("主張い", "主張う", "主張え", "主張お", "主張く", "主張け"):
        assert dropped not in rv and dropped not in answer
    assert "- 主張あ（根拠: 規程/税.md:12）" in answer and "規程/無い.md" not in answer
    assert f"- 主張か（根拠: {wd}/src/calc.cbl:5-7）" in answer
    assert "- 主張き（根拠: `src/calc.cbl#L3-L4`, 規程/表.xlsx）" in answer
    s_ = env["activity"]["settings"]
    assert "stage_fallback" not in s_
    rec = s_["stages"][-2]
    assert {k: v for k, v in rec.items() if k != "elapsed_s"} == {
        "stage": "review", "tool_calls": 0, "read_calls": 0, "outcome": "ok", "claims_checked": 9,
        "claims_removed": 6, "text_refs_removed": 0, "evidence_line_unchecked": 0, "claims_sent": 3, "supported": 3, "unsupported": 0,
        "insufficient": 0, "no_verdict": 0}
    dumped = json.dumps(rec, ensure_ascii=False)
    assert "規程" not in dumped and ".md" not in dumped and "主張" not in dumped and str(tmp_path) not in dumped


_THREE = [{"claim": f"主張{k}", "evidence": [f"規程/税.md:{k}"]} for k in range(1, 5)]


@pytest.mark.parametrize("case", ["verdicts", "broken"])
def test_review_verdicts_decide_what_compose_gets(tmp_path, monkeypatch, case):
    """evaluator の unsupported は ④ に入らず、insufficient は印付き、判定の無い主張は「判定なし」の印で入る。
    判定が決まった形の JSON でなければ戻さず、全部を「判定なし」で渡す。"""
    _world(tmp_path, monkeypatch, _DOCS)
    if case == "verdicts":
        review = _review_msg([{"id": 1, "verdict": "supported", "note": "合う"},
                              {"id": 2, "verdict": "unsupported", "note": "合わない"},
                              {"id": 3, "verdict": "insufficient", "note": "条件が\x07書かれて\nいない"},
                              {"id": 9, "verdict": "supported"}])
    else:
        review = H._msg('判定: {"verdicts": [{"id": 1, "verdict": "suppor')
    _, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_TWO[:1]), _research_msg(_THREE), review], _ANSWER,
                        f"staged-rv-{case}-u1")
    assert len(recs) == 4
    answer = recs[3]["prompt"]
    s_ = env["activity"]["settings"]
    assert "stage_fallback" not in s_
    rec = s_["stages"][-2]
    if case == "verdicts":
        assert "- 主張1（根拠: 規程/税.md:1）\n" in answer
        assert "主張2" not in answer
        assert "- 主張3（根拠: 規程/税.md:3）［根拠が足りない: 条件が書かれて いない］" in answer
        assert "- 主張4（根拠: 規程/税.md:4）［見直しの判定なし］" in answer
        assert (rec["outcome"], rec["supported"], rec["unsupported"], rec["insufficient"], rec["no_verdict"]) == (
            "ok", 1, 1, 1, 1)
    else:
        for k in range(1, 5):
            assert f"- 主張{k}（根拠: 規程/税.md:{k}）［見直しの判定なし］" in answer
        assert (rec["outcome"], rec["no_verdict"], rec["claims_sent"]) == ("invalid_json", 4, 4)
    assert "「根拠が足りない」「見直しの判定なし」の印が付いた主張は事実と断定しない" in answer
    assert env["headline"].startswith("税率は 10% です。")


@pytest.mark.parametrize("case,body,reason", [
    ("nonzero_exit", _review_msg([{"id": 1, "verdict": "supported"}]) + "sys.exit(3)\n",
     staged.FALLBACK_REVIEW_EXIT_NONZERO),
    ("timeout", "import time\ntime.sleep(30)\n", staged.FALLBACK_REVIEW_TIMEOUT),
])
def test_review_failure_falls_back_to_single_flow(tmp_path, monkeypatch, caplog, case, body, reason):
    """evaluator が非ゼロ終了・時間切れなら、今の形（worker あり・下調べの結果なし）で答え、理由を記録に残す。"""
    _world(tmp_path, monkeypatch, _DOCS)
    if case == "timeout":
        monkeypatch.setenv("SHERPA_CODEX_WALL_CLOCK_LIMIT_S", "2")
    caplog.set_level("WARNING", logger="sherpa")
    events, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_TWO[:1]), _research_msg(_THREE[:1]), body],
                             _ANSWER, f"staged-rvfb-{case}")
    assert len(recs) == 4
    answer = recs[3]
    assert _multi_agent_flag(answer["argv"]) == "features.multi_agent=true"
    assert _WORKER in answer["agents_md"]
    assert _COMPOSE_MARK not in answer["prompt"] and _REVIEW_MARK not in answer["prompt"]
    assert "主張1" not in answer["prompt"]
    assert env["headline"].startswith("税率は 10% です。")
    s_ = env["activity"]["settings"]
    assert s_["stage_fallback"] == reason
    assert [(r["stage"], r["outcome"]) for r in s_["stages"]] == [("plan", "ok"), ("research", "ok"),
                                                                  ("review", reason), ("single", "ok")]
    assert any(f"reason={reason}" in r.getMessage() for r in caplog.records)
    assert _nodes(events, "codex_stage_review")[-1]["status"] == "done"
    assert not _nodes(events, "codex_stage_compose")


def test_review_without_checked_claims_skips_evaluator_and_scrubs_text(tmp_path, monkeypatch):
    """機械の確かめで主張が 1 件も残らなければ evaluator を起動せず、戻さずに ④ へ「根拠を確かめられた主張なし」と見つからなかったことを渡す。
    形が崩れた文の中の実在しない「パス:行」は置き換え、実在するものと時刻のような数は残す。"""
    _world(tmp_path, monkeypatch, _DOCS)
    gone = _research_msg([{"claim": "消える主張", "evidence": ["規程/無い.md:1"]}], "改定の日付")
    text = H._msg("税率は 10% と 規程/税.md:12 にある。規程/無い.md:5 と 規程/税.md:999 も見た。会議は 10:30 から。")
    _, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_TWO), gone, text], _ANSWER, "staged-rv-none-u1")
    assert len(recs) == 4
    assert not any(_REVIEW_MARK in r["prompt"] for r in recs)
    answer = recs[3]["prompt"]
    assert _COMPOSE_MARK in answer and "消える主張" not in answer
    assert "観点 1: 観点2\n  確かめること: 資料2で確かめる\n  根拠を確かめられた主張なし\n  見つからなかったこと: 改定の日付" \
        in answer
    assert ("税率は 10% と 規程/税.md:12 にある。［実在しない根拠］ と ［実在しない根拠］ も見た。会議は 10:30 から。"
            in answer)
    s_ = env["activity"]["settings"]
    assert "stage_fallback" not in s_
    rec = s_["stages"][-2]
    assert (rec["stage"], rec["outcome"], rec["claims_checked"], rec["claims_removed"], rec["claims_sent"],
            rec["text_refs_removed"]) == ("review", "no_claims", 1, 1, 0, 2)


@pytest.mark.parametrize("case", ["unique", "ambiguous"])
def test_review_resolves_bare_file_name_only_when_unique(tmp_path, monkeypatch, case):
    """ファイル名だけの根拠は、範囲の中で同じ名前が 1 件に決まるときだけその資料として確かめ、2 件以上なら決めずに外す。"""
    files = {"規程/税.md": _lines(30), "a/同名.md": _lines(5)}
    if case == "ambiguous":
        files["b/同名.md"] = _lines(5)
    _world(tmp_path, monkeypatch, files)
    findings = [{"claim": "名前の主張", "evidence": ["同名.md:3"]},
                {"claim": "行の超える主張", "evidence": ["税.md:99"]},
                {"claim": "税の主張", "evidence": ["税.md:12"]}]
    review = _review_msg([{"id": i, "verdict": "supported"} for i in range(1, 3)])
    _, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_TWO[:1]), _research_msg(findings), review], _ANSWER,
                        f"staged-rv-name-{case}")
    assert len(recs) == 4
    answer = recs[3]["prompt"]
    assert "- 税の主張（根拠: 税.md:12）" in answer and "行の超える主張" not in answer
    if case == "unique":
        assert "- 名前の主張（根拠: 同名.md:3）" in answer
    else:
        assert "名前の主張" not in answer
    rec = env["activity"]["settings"]["stages"][-2]
    assert (rec["claims_checked"], rec["claims_removed"]) == (3, 1 if case == "unique" else 2)


def test_review_keeps_text_evidence_without_line_with_mark(tmp_path, monkeypatch):
    """行の指定が無いテキストの根拠は、ファイルが実在すれば主張を落とさず「行は未確認」の印で渡す。無いファイルは今どおり外す。"""
    _world(tmp_path, monkeypatch, _DOCS)
    findings = [{"claim": "行なしの主張", "evidence": ["規程/税.md"]},
                {"claim": "無いファイルの主張", "evidence": ["規程/無い.md"]}]
    review = _review_msg([{"id": 1, "verdict": "supported"}])
    _, env, recs = _run(tmp_path, monkeypatch, [_plan_msg(_TWO[:1]), _research_msg(findings), review], _ANSWER,
                        "staged-rv-noline-u1")
    assert len(recs) == 4
    assert "根拠: 規程/税.md［行は未確認］" in recs[2]["prompt"]
    answer = recs[3]["prompt"]
    assert "- 行なしの主張（根拠: 規程/税.md［行は未確認］）" in answer and "無いファイルの主張" not in answer
    rec = env["activity"]["settings"]["stages"][-2]
    assert (rec["claims_removed"], rec["evidence_line_unchecked"], rec["supported"]) == (1, 1, 1)


def _turn_state(**kw):
    base = {"_sensitive_deny": [], "_deny_roots": [], "_direct_roots": [], "sp": None, "_layer": None,
            "_personal": NS(files=None)}
    base.update(kw)
    return NS(**base)


def _checker(**kw):
    from sherpa.providers.codex import stage_evidence
    return stage_evidence.checker_for(NS(world="v1"), _turn_state(**kw))


def test_review_check_when_direct_read_is_off(tmp_path, monkeypatch):
    """直読みの準備が失敗したターン（読み取りの根なし・資料フォルダの根と派生の置き場が丸ごと拒否）でも、資料の根拠を確かめられる。"""
    from sherpa.providers.codex import sandbox, stage_evidence as E
    _world(tmp_path, monkeypatch, _DOCS)
    c = _checker(_deny_roots=sandbox._direct_read_roots("v1"))
    assert c.check("規程/税.md:12") == E.REF_OK
    assert c.check("規程/税.md:99") == E.REF_MISSING


def test_review_counts_lines_like_the_read_tools(tmp_path, monkeypatch):
    """行は道具（read_doc・read_around・ripgrep_search）と同じ論理行（改ページ・単独の CR も区切り）で数える。"""
    from sherpa.providers.codex import stage_evidence as E
    _world(tmp_path, monkeypatch, {"src/ff.cbl": b"L1\nL2\x0cL3\nL4\x0cL5\nL6", "src/cr.txt": b"A\rB\rC\rD\n"})
    c = _checker()
    assert [c.check(r) for r in ("src/ff.cbl:6", "src/ff.cbl:4-5", "src/ff.cbl:7", "src/cr.txt:4", "src/cr.txt:5")] == [
        E.REF_OK, E.REF_OK, E.REF_MISSING, E.REF_OK, E.REF_MISSING]


def test_review_keeps_personal_file_evidence_offered_this_turn(tmp_path, monkeypatch):
    """社内資料と個人ファイルを両方使うターンで、このターンで開いてよい個人ファイルの根拠は行は未確認として残し、
    それ以外の個人ファイルの名前は外す（形が崩れた文の中も同じ）。"""
    from sherpa.providers.codex import stage_evidence as E
    _world(tmp_path, monkeypatch, _DOCS)
    c = _checker(_personal=NS(files=["メモ.txt", "下書き/案.md"]))
    assert c.check("personal:メモ.txt:3") == E.REF_UNVERIFIABLE
    assert c.check("`personal:下書き/案.md`") == E.REF_UNVERIFIABLE
    assert c.check("personal:無い.txt:1") == E.REF_MISSING
    text, n = c.scrub_text("個人の personal:メモ.txt:3 と personal:無い.txt:2 を見た。")
    assert (text, n) == ("個人の personal:メモ.txt:3 と ［実在しない根拠］ を見た。", 1)


def test_review_accepts_office_positions_in_evidence(tmp_path, monkeypatch):
    """Excel・PDF の原本をシート・セル・ページで指した根拠は、原本が実在すれば実在とする（位置は問わない）。"""
    from sherpa.providers.codex import stage_evidence as E
    _world(tmp_path, monkeypatch, {**_DOCS, "規程/仕様.pdf": b"%PDF-1.4\n\x00\x00"})
    c = _checker()
    for ref in ("規程/表.xlsx:Sheet1!B3", "規程/表.xlsx Sheet1!B3:D10", "規程/仕様.pdf p.3", "規程/仕様.pdf#page=3"):
        assert c.check(ref) == E.REF_OK, ref
    assert c.check("規程/無い.xlsx Sheet1!B3") == E.REF_MISSING


def test_review_accepts_absolute_path_through_symlinked_root(tmp_path, monkeypatch):
    """資料フォルダの置き場の経路に symlink があるとき、プロンプトが示す解決前の資料フォルダの根で書いた絶対パスの根拠も確かめられる。
    根の下の symlink は今どおり拒む。"""
    from sherpa import worlds
    from sherpa.providers.codex import stage_evidence as E
    real = _world(tmp_path, monkeypatch, {"src/ok.txt": "a\nb\n"})
    link = tmp_path / "kb_link"
    link.symlink_to(tmp_path / "kb")
    monkeypatch.setenv("SHERPA_KB_DIR", str(link))
    wd = worlds.world_dir("v1")
    assert str(wd).startswith(str(link)) and Path(wd).resolve() == real
    (real / "in.txt").symlink_to(real / "src" / "ok.txt")
    c = _checker()
    assert c.check(f"{wd}/src/ok.txt:2") == E.REF_OK
    assert c.check(f"{wd}/in.txt:1") == E.REF_MISSING


def test_review_position_doc_needs_separator_after_extension(tmp_path, monkeypatch):
    """位置つきの原本の根拠は、パスが原本の拡張子で終わるものだけ。拡張子の直後に名前の続き（英数字・`_`・`.`）があるもの、
    拡張子より後ろに `/`・`\\` があるものは、手前の原本で実在扱いにしない（文の中の置き換えも同じ）。"""
    from sherpa.providers.codex import stage_evidence as E
    _world(tmp_path, monkeypatch, {"lib/src.zip": b"PK\x03\x04\x00\x00z", "規程/仕様.pdf": b"%PDF-1.4\n\x00\x00",
                                   "規程/基本 設計.xlsx": b"PK\x03\x04\x00\x00y", **_DOCS})
    c = _checker()
    for ref in ("規程/表.xlsx/無い.txt:3", "規程/表.xlsx/../.env:1", "規程/表.xlsx.無い.md:4", "lib/src.zip/prog/無い.cbl:5",
                r"規程/表.xlsx\..\x:1", "規程/表.xlsx_old/../.env:1", "規程/表.xlsx-bk/../.env:1", "規程/表.xlsx版/../.env:1",
                "規程/表.xlsx：x/../../.env:1", "規程/表.xlsx_old:3"):
        assert c.check(ref) == E.REF_MISSING, ref
    for ref in ("規程/表.xlsx：Sheet1!B3", "規程/表.xlsx・Sheet1", "規程/仕様.pdf-p3", "規程/表.xlsx;Sheet1", "規程/仕様.pdf。",
                "規程/表.xlsx:Sheet1!B3", "規程/表.xlsx Sheet1!B3:D10", "規程/仕様.pdf p.3", "規程/仕様.pdf#page=3",
                "規程/表.xlsx", "規程/基本 設計.xlsx Sheet1!B3"):
        assert c.check(ref) == E.REF_OK, ref
    assert c.scrub_text("見た: lib/src.zip/prog/無い.cbl:5 と 規程/表.xlsx/無い.txt:3 と 規程/表.xlsx_old/../.env:1 と "
                        "規程/表.xlsx-bk/../.env:1 と 規程/表.xlsx:3") == (
        "見た: ［実在しない根拠］ と ［実在しない根拠］ と ［実在しない根拠］ と ［実在しない根拠］ と 規程/表.xlsx:3", 4)


def test_review_encoding_detection_counts_against_the_read_budget(tmp_path, monkeypatch):
    """原本の符号化の判定で読む量も 1 ターンの読む量の上限に数え、残りが足りなければ読まずに「行は未確認」にする。"""
    from sherpa.providers.codex import stage_evidence as E
    body = _lines(40000).encode("utf-8")
    _world(tmp_path, monkeypatch, {"logs/a.txt": body, "logs/b.txt": body})
    c = _checker()
    assert c.check("logs/a.txt:5") == E.REF_OK
    assert c._budget == E.LINE_SCAN_BUDGET_BYTES - 2 * len(body)
    c._budget = len(body) // 2
    assert c.check("logs/b.txt:5") == E.REF_UNVERIFIABLE
    assert c._budget == len(body) // 2
