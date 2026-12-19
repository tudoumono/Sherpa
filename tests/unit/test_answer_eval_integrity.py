"""質問から回答までの測定の確かめ（scripts/bench/answer_eval_integrity.py・answer_eval_compare.py）を固定する:
資料の木が許可リストと完全に一致しなければ取り込みも測定も始まらない・環境変数の値を記録しない・欠けた条件は照合不能・
増減率は設定どおりの回数を両方で実測できた組だけ・集計と記録の不一致を明示する（DB・docker・モデルなし）。"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from _internal_data import PUBLIC

ROOT = Path(__file__).resolve().parents[2]
T0 = 1_700_000_000.0


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"bench_{name}", ROOT / "scripts" / "bench" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


ae = _load("answer_eval")
aem, integ = ae.aem, ae.integ
cmp = _load("answer_eval_compare")

QUESTION = {"id": "Q-01", "kind": "impact", "question": "架空の部品 ZZCAL を変えると、どのプログラムに影響しますか。",
            "gold": [{"path": "sysA/src/ZZDAY.cbl"}]}


def _corpus(base: Path) -> Path:
    root = base / "corpus"
    (root / "sysA" / "src").mkdir(parents=True)
    (root / "sysA" / "src" / "ZZDAY.cbl").write_text("       COPY ZZCAL.\n", encoding="utf-8")
    (root / "sysA" / "設計書.md").write_text("# 架空の設計書\n営業日を数える。\n", encoding="utf-8")
    return root


def _allow(root: Path, path: Path) -> Path:
    rows, problems = integ.corpus_listing(root)
    assert problems == []
    integ.write_allowlist(rows, path)
    return path


def _workdir(tmp_path: Path) -> Path:
    """取り込み済みと同じ形の作業場所（登録した資料フォルダ・許可リスト・状態）。"""
    workdir = tmp_path / "work"
    root = _corpus(workdir)
    (workdir / "src").mkdir()
    _allow(root, workdir / "src" / "corpus.manifest")
    digest = integ.corpus_summary(integ.corpus_listing(root)[0])["digest"]
    state = {"world": "answer-eval-x", "db": "sherpa_answer_eval_t", "workdir": str(workdir), "embed": "none",
             "ocr": False, "commit": "0" * 40, "files": 2, "corpus_digest": digest, "ingest_rc": 0}
    (workdir / ae.STATE_NAME).write_text(json.dumps(state), encoding="utf-8")
    (tmp_path / "questions.jsonl").write_text(json.dumps(QUESTION, ensure_ascii=False) + "\n", encoding="utf-8")
    return workdir


def _run(tmp_path, monkeypatch, workdir):
    monkeypatch.setenv("ANSWER_EVAL_TEST_KEY", "not-a-real-key")
    monkeypatch.setattr(ae, "_budget_limits", lambda args: (None, None))   # 費用の線は試験 test_answer_eval_relay が見る
    return ae.main(["run", "--state", str(workdir), "--questions", str(tmp_path / "questions.jsonl"),
                    "--construct", "codex_openai", "--model", "m", "--openai-key-env", "ANSWER_EVAL_TEST_KEY",
                    "--codex-bin", "path", "--out", str(tmp_path / "out")])


def _problems(workdir: Path) -> list[str]:
    state = json.loads((workdir / ae.STATE_NAME).read_text())
    return integ.check_corpus(workdir / "corpus", workdir / "src" / "corpus.manifest", state["corpus_digest"])["problems"]


def test_run_starts_only_when_registered_corpus_matches_the_allowlist(tmp_path, monkeypatch, capsys):
    workdir = _workdir(tmp_path)
    assert _problems(workdir) == []
    (workdir / "corpus" / "questions.jsonl").write_text(json.dumps(QUESTION, ensure_ascii=False) + "\n", encoding="utf-8")
    assert _run(tmp_path, monkeypatch, workdir) == 2
    printed = capsys.readouterr().out
    assert "許可リストに無いファイル: questions.jsonl" in printed and "取り込んだときの資料と今の資料が違います" in printed
    assert not (workdir / "answer-run").exists() and not (tmp_path / "out").exists()


def test_every_kind_of_drift_in_the_tree_is_a_reason_to_stop(tmp_path):
    cases = {}
    for name in ("missing", "changed", "dir_link", "file_link", "fifo", "unreadable", "bom_json"):
        workdir = _workdir(tmp_path / name)
        root = workdir / "corpus"
        if name == "missing":
            (root / "sysA" / "設計書.md").unlink()
        elif name == "changed":
            (root / "sysA" / "設計書.md").write_text("# 書き換えた\n", encoding="utf-8")
        elif name == "dir_link":
            outside = tmp_path / name / "outside"
            outside.mkdir()
            (outside / "events.json").write_text("{}", encoding="utf-8")
            (root / "sub").symlink_to(outside, target_is_directory=True)
        elif name == "file_link":
            (root / "link.md").symlink_to(root / "sysA" / "設計書.md")
        elif name == "fifo":
            os.mkfifo(root / "pipe")
        elif name == "unreadable":
            (root / "sysB").mkdir()
            (root / "sysB" / "memo.txt").write_text("x", encoding="utf-8")
            (root / "sysB").chmod(0)
        else:
            (root / "sysA" / "memo.txt").write_bytes(b"\xef\xbb\xbf" + json.dumps([[[[[[[[[{"gold": ["a"]}]]]]]]]]]).encode())
        try:
            cases[name] = " ".join(_problems(workdir))
        finally:
            if name == "unreadable":
                (root / "sysB").chmod(0o755)
    assert "許可リストにあって無いファイル" in cases["missing"]
    assert "許可リストと中身が違うファイル" in cases["changed"]
    assert "シンボリックリンク: sub" in cases["dir_link"] and "シンボリックリンク: link.md" in cases["file_link"]
    assert "普通のファイルでないもの: pipe" in cases["fifo"]
    assert "読めない所: sysB" in cases["unreadable"]
    assert "許可リストに無いファイル: sysA/memo.txt" in cases["bom_json"]


def test_ingest_checks_each_source_tree_before_merging_and_needs_an_allowlist(tmp_path, capsys):
    plain = _corpus(tmp_path / "plain")
    work = tmp_path / "w0"
    assert ae.main(["ingest", "--workdir", str(work), "--corpus", str(plain)]) == 2
    assert "許可リスト（資料の一覧）の無い資料の元は取り込みません" in capsys.readouterr().out

    src = _corpus(tmp_path / "set")
    _allow(src, src.parent / "corpus.manifest")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "questions.jsonl").write_text("{}\n", encoding="utf-8")
    (src / "sub").symlink_to(outside, target_is_directory=True)
    (src / "gen_corpus.py").write_text("print(1)\n", encoding="utf-8")
    work = tmp_path / "w1"
    assert ae.main(["ingest", "--workdir", str(work), "--corpus", str(src.parent)]) == 2
    out = capsys.readouterr().out
    assert "シンボリックリンク: sub" in out and "許可リストに無いファイル: gen_corpus.py" in out
    assert list(work.iterdir()) == []


@pytest.mark.skipif(PUBLIC, reason="公開版には内部評価用の資料を含めません")
def test_eval_sets_keep_the_same_corpus_count_and_hash_and_match_their_allowlists(tmp_path):
    """search-v1 は build_corpus.py で組み、biz-v1 は corpus/ だけ（根を渡しても同じ）。件数と全体のハッシュを固定する。"""
    want = {"search-v1": (70, "6f5f24fd782f1892873f6b15d2e14f7613268c51b7df35bccc3c658352368605"),
            "biz-v1": (70, "40106f8706b99a286d6847502573f7549638fabd4d0fd61f1a264cfcb7ff89d1"),
            "biz-v1/corpus": (70, "40106f8706b99a286d6847502573f7549638fabd4d0fd61f1a264cfcb7ff89d1")}
    for i, (name, (files, digest)) in enumerate(want.items()):
        work = tmp_path / str(i)
        man = ae.merge_corpora(ae._built_parts([str(ROOT / "eval" / name)], work, sys.executable), work / "src")
        assert (man["total"]["files"], man["digest"]) == (files, digest), name
        assert integ.read_allowlist(work / "src" / "corpus.manifest") == integ.corpus_listing(work / "src" / "corpus")[0]


def _iso(ep):
    return datetime.fromtimestamp(ep, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _rollout(conv_dir: Path) -> None:
    """code_mode の exec の中で道具 3 回・直接の read_doc 1 回（3 つの形で記録）・シェル 1 回・往復 3。"""
    def ev(sec, kind, payload):
        return {"timestamp": _iso(T0 + sec), "type": kind, "payload": payload}

    def item(sec, iid, tool):
        return ev(sec, "event_msg", {"type": "item_completed", "item": {
            "type": "McpToolCall", "id": iid, "server": "sherpa", "tool": tool, "arguments": {}, "status": "completed",
            "result": {"content": [{"type": "text", "text": "{}"}], "isError": False}, "duration": {"secs": 1, "nanos": 0}}})

    def tokens(sec, n):
        return ev(sec, "event_msg", {"type": "token_count", "info": {"last_token_usage": {"input_tokens": n}}})
    rows = [ev(0, "session_meta", {"id": "p1", "thread_source": "user"}),
            ev(1, "event_msg", {"type": "task_started"}), tokens(2, 100),
            ev(3, "response_item", {"type": "custom_tool_call", "name": "exec", "call_id": "c1", "input": "js"}),
            item(4, "x1", "mcp__sherpa__list_docs"), item(5, "x2", "read_doc"), item(6, "x3", "read_doc"),
            ev(7, "response_item", {"type": "custom_tool_call_output", "call_id": "c1", "output": "done"}), tokens(8, 200),
            ev(9, "response_item", {"type": "function_call", "name": "read_doc", "namespace": "mcp__sherpa",
                                    "arguments": "{}", "call_id": "k1"}),
            item(10, "k1", "read_doc"),
            ev(10, "event_msg", {"type": "mcp_tool_call_end", "call_id": "k1",
                                 "invocation": {"server": "sherpa", "tool": "read_doc", "arguments": {}},
                                 "duration": {"secs": 1, "nanos": 0},
                                 "result": {"Ok": {"content": [{"type": "text", "text": "{}"}], "isError": False}}}),
            ev(11, "response_item", {"type": "function_call_output", "call_id": "k1", "output": "{}"}),
            ev(12, "response_item", {"type": "function_call", "name": "exec_command", "call_id": "s1",
                                     "arguments": "{\"cmd\": \"rg x\"}"}),
            ev(13, "response_item", {"type": "function_call_output", "call_id": "s1", "output": "Exit code: 0\n"}),
            tokens(14, 300)]
    path = conv_dir / "sessions" / "2026" / "12" / "16" / "rollout-p.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _turn(conv_dir: Path, log_tools: list[str]) -> dict:
    """`answer_eval._collect` と同じ部品で集計したターン（道具の呼び出しの記録は `log_tools` の行）。"""
    threads = aem.ct.read_threads(conv_dir)[0]
    calls = aem.ct.collect_calls(threads, 0, float("inf"))
    tools, shell = aem.call_stats(calls)
    log = "\n".join(f"x tool_call conv=7 turn=t attempt=1 call=c{i} role=parent tool={t} status=ok count=1 ms=5"
                    for i, t in enumerate(log_tools))
    return {"qid": "Q-01", "scope": "wide", "depth": "standard", "repeat": 1, "tools": tools,
            "tool_total": sum(v["calls"] for v in tools.values()), "shell": shell, "code": aem.code_stats(calls),
            "timeline": aem.timeline(threads), "tool_log": aem.parse_tool_log(log, 7),
            "metrics": {"tool_calls_total": 5, "api_rounds_total": 3, "input_tokens": 600}}


def test_aggregate_matches_records_and_every_mismatch_is_named(tmp_path):
    conv_dir = tmp_path / "7"
    _rollout(conv_dir)
    turn = _turn(conv_dir, ["list_docs", "read_doc", "read_doc", "read_doc"])
    got = integ.reconcile(turn, conv_dir)
    assert got["ok"] and got["mismatches"] == []
    assert (got["record"]["tools"], got["record"]["shell"], got["record"]["code"]) == (4, 1, 1)

    short_log = _turn(conv_dir, ["list_docs", "read_doc", "read_doc"])
    old_count = {**turn, "tools": {}, "tool_total": 0, "shell": {"calls": 2}, "code": {"calls": 0}}
    assert [m["item"] for m in integ.reconcile(short_log, conv_dir)["mismatches"]] == ["道具 read_doc"]
    bad = integ.reconcile(old_count, conv_dir)
    assert not bad["ok"]
    assert {(m["item"], m["aggregate"], m["record"]) for m in bad["mismatches"]} >= {
        ("道具（シェル・コードの実行を除く）", 0, 4), ("シェル", 2, 1), ("コードの実行", 0, 1), ("道具 read_doc", 0, 3)}
    result = {"turns": [{**old_count, "reconcile": bad}]}
    md = "\n".join(integ.render_md(result))
    assert "**集計と記録の不一致・照合不能**: 1 / 1 ターン" in md and "道具の呼び出しの記録" in md
    assert integ.mismatch_problems(result["turns"])[0].startswith("Q-01 wide standard #1: 集計と記録の不一致")
    assert not integ.reconcile(turn, tmp_path / "無い")["ok"]


def _result(*, env: dict | None = None, finals: dict | None = None, embed: dict | None = None, repeats: int = 1,
            digest: str = "1" * 64, qids: tuple = ("Q-01",), state: dict | None = None, commit: str = "a" * 40,
            statuses: dict | None = None, codex: str = "codex-cli 1", branch: str = "b") -> dict:
    """`integ.conditions`（測定と同じ関数）で条件を作った結果。`finals` は問いごとの回ごとの確定の秒（None は欠測・無い問いは未実測）。"""
    questions = [{**QUESTION, "id": q} for q in qids]
    cond = integ.conditions(commit=commit, dirty=0, branch=branch, codex=codex, construct="codex_ollama", model="m",
                            depths=["standard"], scopes=["wide"], narrow_top=False, repeats=repeats, turn_limit=1800.0, output_cap="なし",
                            questions_file=Path(__file__), questions=questions, corpus={"files": 70, "digest": digest},
                            state=state if state is not None else {"embed": "system", "ocr": False, "commit": "c" * 40},
                            embed=embed or {"method": "system", "provider": "ollama", "model": "e1", "dim": 1024},
                            env=env or {}, env_added={}, places={})
    finals = finals if finals is not None else {"Q-01": [10.0] * repeats}
    statuses = statuses or {}
    turns = [{"qid": q, "scope": "wide", "depth": "standard", "repeat": i + 1,
              "status": (statuses.get(q) or [None] * len(fs))[i] or ("answer" if f else "timeout"),
              "completion": "complete", "times": {"final": f} if f is not None else None, "timeline": {"rounds": 5},
              "tool_total": 3, "gold": {"n": 7, "cited": 7}, "reconcile": {"ok": True, "mismatches": []}}
             for q, fs in finals.items() for i, f in enumerate(fs)]
    return {"conditions": cond, "corpus": {"allowlist": {"files": 70}}, "turns": turns}


def _main(tmp_path, a: dict, b: dict, *intended: str) -> tuple[int, str]:
    (tmp_path / "a.json").write_text(json.dumps(a, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "b.json").write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "md"
    argv = [str(tmp_path / "a.json"), str(tmp_path / "b.json"), "--out", str(out)]
    for x in intended:
        argv += ["--intended", x]
    rc = cmp.main(argv)
    return rc, out.read_text(encoding="utf-8") if out.exists() else ""


def test_env_values_are_never_recorded_or_shown(tmp_path):
    secret = {"X_URL": "https://example.invalid/?api%5F%6Bey=dummyvalue", "Y_URL": "https://u:dummyvalue@h", "Z": "dummyvalue"}
    a, b = _result(env=secret), _result(env={**secret, "Z": "other"})
    assert "dummyvalue" not in json.dumps(a, ensure_ascii=False)
    assert "dummyvalue" not in json.dumps(integ.meta(a["conditions"], {"summary": {}}, {"embed": "system"}), ensure_ascii=False)
    md, ok = cmp.render(a, b, ("前", "後"))
    assert not ok and "| env.Z |" in md and "dummyvalue" not in md and "other" not in md


def test_old_format_results_are_not_compared(tmp_path):
    """conditions の無い結果も、値をそのまま持つ conditions（形式の印なし）も比べない。値は出さない。"""
    new = _result()
    raw = json.loads(json.dumps(new))
    raw["conditions"].pop("format")
    raw["conditions"]["env"] = {"X_URL": "https://u:dummyvalue@h"}
    for old in ({"meta": {"子へ足した環境変数": "X_URL=https://u:dummyvalue@h"}, "turns": []}, raw):
        rc, md = _main(tmp_path, old, new)
        assert rc == 1 and "旧形式なので比べられない" in md and "dummyvalue" not in md
    bad = json.loads(json.dumps(new))
    bad["conditions"]["env"] = {"X_URL": "https://u:dummyvalue@h"}
    rc, md = _main(tmp_path, bad, new)
    assert rc == 1 and "dummyvalue" not in md


@pytest.mark.parametrize("drop", ["narrow_top", "ocr", "corpus.digest", "repeats", "questions.ids", "embed.method"])
def test_missing_condition_is_a_mismatch(drop):
    a, b = _result(), _result()
    key, _, sub = drop.partition(".")
    if sub:
        del b["conditions"][key][sub]
    else:
        del b["conditions"][key]
    md, ok = cmp.render(a, b, ("前", "後"))
    row = next(ln for ln in md.splitlines() if ln.startswith(f"| {drop} |"))
    assert not ok and row.endswith("| **片方にだけある** |"), (drop, row)


def test_missing_ocr_record_in_state_is_unknown_not_off():
    md, ok = cmp.render(_result(), _result(state={"embed": "system", "commit": "c" * 40}), ("前", "後"))
    assert not ok and "| ocr | false | null | **照合不能** |" in md


@pytest.mark.parametrize("key", ["repeats", "embed", "corpus", "questions", "scopes", "depths", "ocr", "narrow_top"])
def test_only_purpose_conditions_can_be_intended(tmp_path, key):
    rc, _md = _main(tmp_path, _result(), _result(), key)
    assert rc == 2
    assert not cmp.render(_result(repeats=1), _result(repeats=3, finals={"Q-01": [5.0]}), ("前", "後"), (key,))[1]


def test_purpose_conditions_differ_only_when_intended(tmp_path):
    a, b = _result(commit="a" * 40), _result(commit="b" * 40, env={"SHERPA_X": "1"})
    rc, md = _main(tmp_path, a, b)
    assert rc == 1 and "| commit |" in md
    rc, md = _main(tmp_path, a, b, "commit", "env.SHERPA_X")
    assert rc == 0 and "意図した差" in md


def test_rates_only_for_planned_groups_measured_the_planned_times():
    md, ok = cmp.render(_result(repeats=3, finals={"Q-01": [10.0, 100.0, 110.0]}),
                        _result(repeats=3, finals={"Q-01": [10.0, None, None]}), ("前", "後"))
    assert ok and "-90%" not in md and "不足 1 組: Q-01 前 3/3・後 1/3・率に入れない" in md and "| 不足 |" in md
    md, ok = cmp.render(_result(repeats=3, finals={"Q-01": [10.0, 100.0, 110.0]}),
                        _result(repeats=3, finals={"Q-01": [10.0, 20.0, 50.0]}), ("前", "後"))
    assert ok and "実測できた組: 1 / 1" in md and "-80（-80%）" in md
    two = ("Q-01", "Q-02")
    md, ok = cmp.render(_result(qids=two, finals={"Q-01": [10.0]}), _result(qids=two, finals={"Q-01": [8.0]}), ("前", "後"))
    assert ok and "実測できた組: 1 / 2" in md and "Q-02 前 0/1・後 0/1" in md


def test_different_embedding_is_a_mismatch():
    a = _result()
    for other in ({"method": "system", "provider": "ollama", "model": "e2", "dim": 1024},
                  {"method": "system", "provider": "ollama", "model": "e1", "dim": 768},
                  {"method": "magic", "provider": "ollama", "model": "e1", "dim": 1024}):
        assert not cmp.render(a, _result(embed=other), ("前", "後"))[1]


def test_manifest_never_removes_an_existing_neighbour_and_symlinked_roots_are_refused(tmp_path, capsys):
    tree = _corpus(tmp_path / "set")
    keep = tmp_path / "set" / ".corpus.manifest.build"
    keep.mkdir()
    (keep / "大事.txt").write_text("x", encoding="utf-8")
    assert ae.main(["manifest", "--corpus", str(tree), "--out", str(tmp_path / "set" / "corpus.manifest")]) == 0
    assert (keep / "大事.txt").exists()
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "set", target_is_directory=True)
    work = tmp_path / "w"
    assert ae.main(["ingest", "--workdir", str(work), "--corpus", str(link)]) == 2
    assert "シンボリックリンク" in capsys.readouterr().out


def test_env_record_keeps_only_names_and_hashes():
    rec = integ.env_record({"OPENAI_API_KEY": "sk-x", "CODEX_HOME": "/tmp/a", "PATH": "/co/tools/codex/bin:/bin",
                            "PWD": "/co"}, {"/co": "<checkout>"})
    assert rec["CODEX_HOME"] == "(この回の置き場)" and rec["PWD"] == "(実行ごとに変わる)"
    assert rec["OPENAI_API_KEY"].startswith("sha256:") and len(rec["OPENAI_API_KEY"]) == 7 + integ.ENV_HASH_CHARS
    assert rec["PATH"] == integ.env_record({"PATH": "/other/tools/codex/bin:/bin"}, {"/other": "<checkout>"})["PATH"]


def test_missing_turn_metrics_is_unverifiable_not_a_match(tmp_path):
    conv_dir = tmp_path / "7"
    _rollout(conv_dir)
    turn = {**_turn(conv_dir, ["list_docs", "read_doc", "read_doc", "read_doc"]), "metrics": None}
    got = integ.reconcile(turn, conv_dir)
    assert not got["ok"] and [m["item"] for m in got["mismatches"]] == ["turn_metrics"]
    assert got["mismatches"][0]["kind"] == "照合不能"


# ---- 区切り 2 の 2 巡目の指摘の再現 ----

def test_error_or_stopped_turns_are_not_measured():
    for status in ("error", "stopped"):
        md, ok = cmp.render(_result(finals={"Q-01": [10.0]}), _result(finals={"Q-01": [1.0]}, statuses={"Q-01": [status]}),
                            ("前", "後"))
        assert ok and "-90%" not in md and "実測できた組: 0 / 1" in md, status


@pytest.mark.parametrize("path", ["questions.digest", "questions.file", "dirty", "ingest_commit", "corpus.checked"])
def test_every_recorded_condition_is_compared(path):
    a, b = _result(), _result()
    top, _, sub = path.partition(".")
    if sub:
        del b["conditions"][top][sub]
    else:
        del b["conditions"][top]
    md, ok = cmp.render(a, b, ("前", "後"))
    row = next(ln for ln in md.splitlines() if ln.startswith(f"| {path} |"))
    assert not ok and row.endswith("| **片方にだけある** |"), (path, row)


def test_unrecorded_or_malformed_values_are_unknown():
    for codex in ("(codex が見つかりません)", ""):
        assert _result(codex=codex)["conditions"]["codex"] is None
        assert not cmp.render(_result(codex=codex), _result(codex=codex), ("前", "後"))[1]
    bad = {"method": "system", "provider": "", "model": "", "dim": 0}
    cond = _result(embed=bad)["conditions"]["embed"]
    assert (cond["provider"], cond["model"], cond["dim"]) == (None, None, None)
    assert not cmp.render(_result(embed=bad), _result(embed=bad), ("前", "後"))[1]


def test_measured_groups_and_condition_match_are_judged_apart(tmp_path):
    md, ok = cmp.render(_result(commit="a" * 40), _result(commit="b" * 40), ("前", "後"))
    assert not ok and "実測できた組: 1 / 1" in md and "不足" not in md and "差（増減率）" not in md
    md, ok = cmp.render(_result(branch="x"), _result(branch="y"), ("前", "後"))
    assert not ok
    assert cmp.render(_result(branch="x"), _result(branch="y"), ("前", "後"), ("commit",))[1]


# ---- 区切り 2 の 3 巡目の指摘と総点検の再現 ----

@pytest.mark.parametrize("change", [{"completion": "failed"}, {"agentic_failure": "error"}, {"completion": None}])
def test_failed_answers_are_not_measured(change):
    b = _result(finals={"Q-01": [1.0]})
    b["turns"][0].update(change)
    md, ok = cmp.render(_result(finals={"Q-01": [10.0]}), b, ("前", "後"))
    assert ok and "-90%" not in md and "実測できた組: 0 / 1" in md, change


def test_env_added_must_be_hashes_too(tmp_path):
    b = _result()
    b["conditions"]["env_added"] = {"EXAMPLE": "dummy-plaintext"}
    rc, md = _main(tmp_path, _result(), b)
    assert rc == 1 and "旧形式なので比べられない" in md and "dummy-plaintext" not in md


def test_embedding_is_none_only_when_explicitly_none():
    assert ae._embed_condition({"embed": "none"}) == {"method": "none"}
    for state in ({"embed": ""}, {}, {"embed": "magic"}):
        e = ae._embed_condition(state)
        assert e["method"] is None and not integ.embed_text(e)[1], state


def test_git_state_is_unknown_when_git_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(ae, "ROOT", tmp_path)
    assert ae._commit() == (None, None, None)


@pytest.mark.parametrize("field,value", [("commit", "abc"), ("dirty", -1), ("dirty", True), ("branch", ""),
                                         ("codex", "(codex が見つかりません)"), ("depths", ["standard", ""]),
                                         ("repeats", 0), ("turn_limit", -1), ("output_cap", 0), ("ingest_commit", "c")])
def test_recorded_values_that_are_not_explicitly_known_become_none(field, value):
    kw = {"commit": "a" * 40, "dirty": 0, "branch": "b", "codex": "codex-cli 1", "depths": ["standard"], "repeats": 1,
          "turn_limit": 1800.0, "output_cap": "なし"}
    state = {"embed": "system", "ocr": False, "commit": "c" * 40}
    if field == "ingest_commit":
        state["commit"] = value
    else:
        kw[field] = value
    cond = integ.conditions(construct="codex_ollama", model="m", scopes=["wide"], narrow_top=False,
                            questions_file=Path(__file__), questions=[QUESTION], corpus={"files": 70, "digest": "1" * 64},
                            state=state, embed={"method": "none"}, env={}, env_added={}, places={}, **kw)
    assert cond[field] is None, (field, cond[field])


@pytest.mark.parametrize("path", ["dirty", "codex", "corpus.checked", "embed.dim"])
def test_none_anywhere_stops_the_comparison(path):
    a, b = _result(), _result()
    for side in (a, b):
        top, _, sub = path.partition(".")
        (side["conditions"][top] if sub else side["conditions"]).__setitem__(sub or top, None)
    md, ok = cmp.render(a, b, ("前", "後"))
    row = next(ln for ln in md.splitlines() if ln.startswith(f"| {path} |"))
    assert not ok and row.endswith("| **照合不能** |"), (path, row)


def test_unreadable_tool_call_log_is_unknown(tmp_path):
    conv_dir = tmp_path / "7"
    _rollout(conv_dir)
    turn = _turn(conv_dir, [])
    turn["tool_log"] = {**turn["tool_log"], "missing": True}
    got = integ.reconcile(turn, conv_dir)
    assert not got["ok"] and any(m["item"] == "道具の呼び出しの記録" and m["kind"] == "照合不能" for m in got["mismatches"])


# ---- 区切り 3 の 1 巡目の指摘の再現 ----

def test_build_script_runs_only_for_known_eval_sets(tmp_path, capsys):
    src = tmp_path / "set"
    tree = _corpus(src)
    marker = tmp_path / "ran"
    (src / "build_corpus.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n", encoding="utf-8")
    assert ae.main(["manifest", "--corpus", str(src), "--out", str(tmp_path / "m.manifest")]) == 0
    assert not marker.exists()
    assert integ.read_allowlist(tmp_path / "m.manifest") == integ.corpus_listing(tree)[0]
    _allow(tree, src / "corpus.manifest")
    parts = ae._built_parts([str(src)], tmp_path / "w", sys.executable)
    assert not marker.exists() and parts[0]["tree"] == tree.resolve()


@pytest.mark.parametrize("extra", [("embed", "extra", 1), (None, "__extra", 1), (None, "extra", {}), ("questions", "x", None)])
def test_any_extra_key_in_conditions_is_a_mismatch(extra):
    b = _result()
    top, key, value = extra
    (b["conditions"][top] if top else b["conditions"])[key] = value
    md, ok = cmp.render(_result(finals={"Q-01": [10.0]}), b, ("前", "後"))
    assert not ok and "-90%" not in md, extra


def test_duplicate_questions_scopes_or_depths_are_refused(tmp_path, monkeypatch, capsys):
    workdir = _workdir(tmp_path)
    monkeypatch.setenv("ANSWER_EVAL_TEST_KEY", "not-a-real-key")
    monkeypatch.setattr(ae, "_budget_limits", lambda args: (None, None))
    base = ["run", "--state", str(workdir), "--questions", str(tmp_path / "questions.jsonl"), "--construct", "codex_openai",
            "--model", "m", "--openai-key-env", "ANSWER_EVAL_TEST_KEY", "--codex-bin", "path", "--out", str(tmp_path / "out")]
    for extra in (["--ids", "Q-01,Q-01"], ["--depths", "standard,standard"], ["--scopes", "wide,wide"]):
        monkeypatch.setenv("ANSWER_EVAL_TEST_KEY", "not-a-real-key")   # 読んだ鍵は環境から消える
        assert ae.main(base + extra) == 2, extra
        assert "重複" in capsys.readouterr().out
    assert not (workdir / "answer-run").exists()
    assert _result(qids=("Q-01", "Q-01"))["conditions"]["questions"]["ids"] is None
    a, b = _result(finals={"Q-01": [100.0, None]}), _result(finals={"Q-01": [10.0, None]})
    for side in (a, b):
        side["conditions"]["questions"]["ids"] = ["Q-01", "Q-01"]
    md, ok = cmp.render(a, b, ("前", "後"))
    assert not ok and "重複" in md and "-90%" not in md


def test_embedding_condition_is_taken_after_the_run_settings_are_written(monkeypatch):
    order = []
    monkeypatch.setattr(ae, "_prepare_db", lambda args, uid: order.append("prepare"))
    monkeypatch.setattr(ae, "_start", lambda ctx, env, run_dir: order.append("start") or "起こさない")
    result = {"problems": [], "turns": []}
    ctx = {"uid": "u", "run_dir": None, "window": None, "api": None, "worker": None}
    ae._run_all(ctx, {}, None, "", [], Path("."), result, describe=lambda: order.append("describe") or {"conditions": {}})
    assert order == ["prepare", "describe", "start"] and result["conditions"] == {}


# ---- 区切り 3 の 2 巡目の指摘の再現 ----

def test_types_inside_lists_are_compared():
    a, b = _result(finals={"Q-01": [10.0]}), _result(finals={"Q-01": [5.0]})
    a["conditions"]["extra"], b["conditions"]["extra"] = [True], [1]
    md, ok = cmp.render(a, b, ("前", "後"))
    assert not ok and "-50%" not in md


def test_dotted_key_is_not_an_env_variable(tmp_path):
    a, b = _result(finals={"Q-01": [10.0]}), _result(finals={"Q-01": [5.0]})
    b["conditions"]["env.X"] = "sha256:" + "0" * 12
    rc, md = _main(tmp_path, a, b, "env.X")
    assert rc == 1 and "-50%" not in md


def test_unknown_values_are_never_shown():
    a, b = _result(), _result()
    a["conditions"]["embed"]["extra"], b["conditions"]["embed"]["extra"] = "secret-a", "secret-b"
    md, ok = cmp.render(a, b, ("前", "後"))
    assert not ok and "secret-a" not in md and "secret-b" not in md
    c = _result()
    del c["conditions"]["embed"]
    md, ok = cmp.render(_result(), c, ("前", "後"))
    assert not ok and "e1" not in md and "ollama" not in md


def test_explicit_env_values_are_hashed_even_for_place_names():
    def cond(v):
        return integ.conditions(commit="a" * 40, dirty=0, branch="b", codex="codex-cli 1", construct="codex_ollama", model="m",
                                depths=["standard"], scopes=["wide"], narrow_top=False, repeats=1, turn_limit=1800.0, output_cap="なし",
                                questions_file=Path(__file__), questions=[QUESTION], corpus={"files": 70, "digest": "1" * 64},
                                state={"embed": "none", "ocr": False, "commit": "c" * 40}, embed={"method": "none"},
                                env={"TMPDIR": v, "PWD": v}, env_added={"TMPDIR": v, "PWD": v}, places={})
    a, b = cond("/a"), cond("/b")
    assert a["env"]["TMPDIR"].startswith("sha256:") and a["env"]["TMPDIR"] != b["env"]["TMPDIR"]
    assert a["env_added"]["PWD"] == a["env"]["PWD"] != b["env"]["PWD"]
    assert not cmp.render({"conditions": a, "turns": []}, {"conditions": b, "turns": []}, ("前", "後"))[1]


# ---- 区切り 3 の 3 巡目の指摘の再現 ----

def test_explicit_env_values_are_hashed_without_place_replacement():
    a = integ.env_record({"TMPDIR": "/a/cache"}, {"/a": "<checkout>"}, explicit={"TMPDIR"})
    b = integ.env_record({"TMPDIR": "/b/cache"}, {"/b": "<checkout>"}, explicit={"TMPDIR"})
    assert a["TMPDIR"] != b["TMPDIR"]


def test_lists_and_dicts_are_never_shown_even_for_known_fields():
    a, b = _result(), _result()
    b["conditions"]["embed"]["model"] = [{"extra": "secret-b"}]
    md, ok = cmp.render(a, b, ("前", "後"))
    assert not ok and "secret-b" not in md and "(値は出さない)" in md


# ---- 合流の敵対レビューの指摘の再現 ----

def test_relay_run_dir_and_output_cap_in_conditions(tmp_path):
    """中継の証明書の置き場（この回の置き場の下）は条件を変えず、出力の上限の違いは条件の違いになる。"""
    args = SimpleNamespace(construct="codex_openai", model="gpt-6-luna", depths=["standard"], scopes=["wide"], narrow_top=False,
                           repeats=1, turn_limit=1800.0, env=[], max_output_tokens=8000)
    state = {"workdir": str(tmp_path), "embed": "none", "ocr": False, "commit": "c" * 40}
    corpus = {"summary": {"files": 70, "digest": "1" * 64}}

    def cond(rid, cap):
        run_dir = tmp_path / "answer-run" / rid
        args.max_output_tokens = cap
        return ae._conditions(args, state, Path(__file__), [QUESTION], "codex-cli 1", corpus,
                              {"SSL_CERT_FILE": str(run_dir / "relay-ca-bundle.pem")}, run_dir)
    assert cond("r1", 8000) == cond("r2", 8000)
    assert cond("r1", 8000)["output_cap"] != cond("r1", 4000)["output_cap"]


def test_relay_refuses_explicit_cert_file_and_construct_change_allows_output_cap():
    args = SimpleNamespace(construct="codex_openai", budget_usd=1.0, question_max_usd=1.0, env=["SSL_CERT_FILE=/x.pem"])
    assert "SSL_CERT_FILE" in ae._budget_limits(args)[1]
    a, b = _result(), _result()
    b["conditions"]["construct"], b["conditions"]["output_cap"] = "codex_openai", 8000
    assert cmp.render(a, b, ("前", "後"), ("construct",))[1]
    b["conditions"]["construct"] = a["conditions"]["construct"]
    assert not cmp.render(a, b, ("前", "後"), ("construct",))[1]
