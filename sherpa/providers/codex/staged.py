"""段を回す回答の進め方（`agent_constructs.answer_flow_for` が "staged" の構成）: ① 計画 → ② 下調べ → ③ 見直し → ④ まとめ。
①〜③ が失敗したら、今の 1 回で答える形（`turn_loop.run_session`）にそのまま戻す。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata

from ... import depth_profile, tool_call_log
from ..base import _log, _node
from . import process, stage_evidence
from .codex_cli import release_codex_home, write_run_files
from .turn_loop import run_session
from .usage import CACHE_WRITE_KEY, _CHILD_USAGE_KEYS, _usage_from_turn_completed

# ① が返す観点の上限（多ければ先頭から切る）・観点の文字数の上限。
PLAN_MAX_PERSPECTIVES = 4
_TITLE_MAX_CHARS = 80
_CHECK_MAX_CHARS = 300
# 段の最後のメッセージから JSON を探す範囲（末尾の文字数）と、試す `{` の数。
_PLAN_TEXT_TAIL_CHARS = 64 * 1024
_PLAN_JSON_MAX_TRIES = 64
# ② の結果の上限（1 観点の主張の数・1 主張の根拠の数・各文字数・形が崩れた文の文字数）。
RESEARCH_MAX_FINDINGS = 20
RESEARCH_MAX_EVIDENCE = 8
_CLAIM_MAX_CHARS = 300
_EVIDENCE_MAX_CHARS = 200
_NOT_FOUND_MAX_CHARS = 300
_RESEARCH_TEXT_MAX_CHARS = 4000
# ③ の evaluator へ渡す主張の一覧の上限（文字数）・判定の短い理由の文字数。
REVIEW_CLAIMS_MAX_CHARS = 16000
_VERDICT_NOTE_MAX_CHARS = 120
# ④ の初回のプロンプトへ足す下調べの結果の上限（全観点の合計の文字数）・画面に出す観点の名前の文字数。
COMPOSE_RESEARCH_MAX_CHARS = 16000
_NODE_TITLE_MAX_CHARS = 40
# 道具の呼び出しとして数える item の種類（`_attempt` が道具を動かしたとみなす種類と同じ）。
_TOOL_ITEM_TYPES = frozenset({"command_execution", "mcp_tool_call", "web_search", "file_change"})

# ② の観点ごとの結果の状態（固定語彙）: 決まった形の JSON／形が崩れた文／結果なし。
RESEARCH_OK = "ok"
RESEARCH_TEXT = "text"
RESEARCH_EMPTY = "empty"

# ③ の evaluator の判定（固定語彙）と、④ へ渡す主張に付ける印（根拠が足りない／見直しの判定なし）。
VERDICT_SUPPORTED = "supported"
VERDICT_UNSUPPORTED = "unsupported"
VERDICT_INSUFFICIENT = "insufficient"
_VERDICTS = frozenset({VERDICT_SUPPORTED, VERDICT_UNSUPPORTED, VERDICT_INSUFFICIENT})
REVIEW_MARK_INSUFFICIENT = "insufficient"
REVIEW_MARK_NONE = "none"
# ③ の段の記録の成否（固定語彙）: 判定を読めた／判定が決まった形でない／渡す主張なし（evaluator を起動しない）。
REVIEW_OK = "ok"
REVIEW_INVALID_JSON = "invalid_json"
REVIEW_NO_CLAIMS = "no_claims"
# ④ まとめ（または戻した今の形）の段の記録の成否（固定語彙）: 終えた／停止／時間切れ／失敗。
ANSWER_OK = "ok"
ANSWER_STOPPED = "stopped"
ANSWER_TIMEOUT = "timeout"
ANSWER_FAILED = "failed"

# ① から今の形へ戻した理由（固定語彙）。
FALLBACK_SPAWN_FAILED = "plan_spawn_failed"
FALLBACK_STREAM_ERROR = "plan_stream_error"
FALLBACK_EXIT_NONZERO = "plan_exit_nonzero"
FALLBACK_TIMEOUT = "plan_timeout"
FALLBACK_INVALID_JSON = "plan_invalid_json"
FALLBACK_NO_PERSPECTIVES = "plan_no_perspectives"
FALLBACK_ERROR = "plan_error"
# ② から今の形へ戻した理由（固定語彙）。
FALLBACK_RESEARCH_SPAWN_FAILED = "research_spawn_failed"
FALLBACK_RESEARCH_STREAM_ERROR = "research_stream_error"
FALLBACK_RESEARCH_EXIT_NONZERO = "research_exit_nonzero"
FALLBACK_RESEARCH_TIMEOUT = "research_timeout"
FALLBACK_RESEARCH_EMPTY = "research_empty"
FALLBACK_RESEARCH_ERROR = "research_error"
# ③ から今の形へ戻した理由（固定語彙）。
FALLBACK_REVIEW_SPAWN_FAILED = "review_spawn_failed"
FALLBACK_REVIEW_STREAM_ERROR = "review_stream_error"
FALLBACK_REVIEW_EXIT_NONZERO = "review_exit_nonzero"
FALLBACK_REVIEW_TIMEOUT = "review_timeout"
FALLBACK_REVIEW_ERROR = "review_error"
# 段の実行の失敗（起動失敗・時間切れ・出力の収集失敗・非ゼロ終了の順）の理由。
_PLAN_FAILURES = (FALLBACK_SPAWN_FAILED, FALLBACK_TIMEOUT, FALLBACK_STREAM_ERROR, FALLBACK_EXIT_NONZERO)
_RESEARCH_FAILURES = (FALLBACK_RESEARCH_SPAWN_FAILED, FALLBACK_RESEARCH_TIMEOUT, FALLBACK_RESEARCH_STREAM_ERROR,
                      FALLBACK_RESEARCH_EXIT_NONZERO)
_REVIEW_FAILURES = (FALLBACK_REVIEW_SPAWN_FAILED, FALLBACK_REVIEW_TIMEOUT, FALLBACK_REVIEW_STREAM_ERROR,
                    FALLBACK_REVIEW_EXIT_NONZERO)

_PLAN_INSTRUCTION = (
    "\n\n【今回の段: 計画（この段では上の指示よりこちらを優先する）】\n"
    "今は回答を書かない。この依頼に答えるために調べる観点を決める。\n"
    f"- 観点は最大 {PLAN_MAX_PERSPECTIVES} 個。依頼に答えるのに必要な観点だけを挙げる。\n"
    "- 道具で範囲の資料の一覧や検索結果を軽く見てよい。本文の精読は次の段で行うので、ここではしない。\n"
    "- ファイルを作らない・書き換えない。ユーザに確認しない。\n"
    "- 最後のメッセージは次の形の JSON だけを書く（前後に文を付けない）:\n"
    '{"perspectives": [{"title": "観点の短い名前", "check": "何をどこで確かめるか"}]}'
)
_RESEARCH_INSTRUCTION = (
    "\n\n【今回の段: 下調べ（この段では上の指示よりこちらを優先する）】\n"
    "今は回答を書かない。依頼のうち、次の観点 1 つだけを調べる。\n"
    "- 観点: {title}\n"
    "- 何をどこで確かめるか: {check}\n"
    "- 資料とソースを道具で検索し、該当する本文を必ず開いて読む（検索結果の一覧だけで済ませない）。\n"
    "- ファイルを作らない・書き換えない。ユーザに確認しない。\n"
    "- 根拠には、実際に開いて読んだ箇所の「パス:行」だけを書く。\n"
    "- 最後のメッセージは次の形の JSON だけを書く（前後に文を付けない）:\n"
    '{{"findings": [{{"claim": "分かったこと", "evidence": ["パス:行"]}}], "not_found": "探したが見つからなかったこと"}}'
)
_REVIEW_INSTRUCTION = (
    "\n\n【今回の段: 見直し（この段では上の指示よりこちらを優先する）】\n"
    "今は回答を書かない。前の段で調べた次の主張の一覧について、主張が根拠と合うかを判定する。\n"
    "- 各主張の根拠の箇所を道具で開いて読み、主張が根拠と合うかを確かめる。\n"
    "- 判定は supported（根拠と合う）・unsupported（根拠と合わない）・insufficient（根拠が足りない）のどれか。\n"
    "- 主張を書き直さない。新しい主張を足さない。ファイルを作らない・書き換えない。ユーザに確認しない。\n"
    "- 最後のメッセージは次の形の JSON だけを書く（前後に文を付けない）:\n"
    '{"verdicts": [{"id": 1, "verdict": "supported|unsupported|insufficient", "note": "短い理由"}]}\n'
    "\n【主張の一覧】\n"
)
_COMPOSE_HEAD = "\n\n【下調べの結果（前の段で観点ごとに調べたもの）】\n"
_COMPOSE_TAIL = (
    "\n\n【下調べの結果の使い方】\n"
    "- この結果を使って答える。下調べの結果を落とさない。\n"
    "- 結論に効く根拠は、資料とソースの本文を道具で開いて確かめ直す（一覧や検索結果だけで答えない）。\n"
    "- 下調べの結果で確かめられなかった主張（根拠の無い主張・決まった形でないメモ）は事実と断定しない。\n"
    "- 「根拠が足りない」「見直しの判定なし」の印が付いた主張は事実と断定しない。\n"
    "- 結果なしの観点と、根拠を確かめられた主張なしの観点は、確かめられなかったと書く。"
)


class _StageRun:
    """段の `codex exec` 1 回分の結果（本体の状態 `st` とは別に持つ）。"""
    __slots__ = ("spawned", "returncode", "timed_out", "stream_error", "got_event", "messages", "last_message",
                 "usage", "tool_calls", "read_calls", "elapsed_s")

    def __init__(self):
        self.spawned = False
        self.returncode = None
        self.timed_out = False
        self.stream_error = False
        # 有効な `--json` イベントを 1 件でも受けたか（立ったら stderr を読まない）。
        self.got_event = False
        self.messages: list[str] = []
        self.last_message: str | None = None
        self.usage: dict | None = None
        # 道具の呼び出しの回数と、そのうち資料を開く道具（`tool_call_log.OPEN_TOOLS`）の回数。
        self.tool_calls = 0
        self.read_calls = 0
        self.elapsed_s = 0.0


def _stopped(ctx) -> bool:
    return ctx.stop_event is not None and ctx.stop_event.is_set()


def _set_multi_agent(st, enabled: bool) -> None:
    """worker／evaluator の有無を `st` と起動引数（`features.multi_agent`）と activity の設定へ揃える。"""
    st._multi_agent_enabled = enabled
    flag = f"features.multi_agent={'true' if enabled else 'false'}"
    av = st.argv_base
    for i in range(1, len(av)):
        if av[i - 1] == "-c" and av[i].startswith("features.multi_agent="):
            av[i] = flag
            break
    else:
        av += ["-c", flag]
    if st._activity_settings is not None:
        st._activity_settings["multi_agent"] = enabled


def _stage_argv(st, last_message_path, reasoning: str | None = None) -> list:
    """段の起動引数: 本体と同じ設定・使い捨てのセッション・resume なし・確認の道具なし・道具の記録なし・`-o` は段の専用ファイル・出力スキーマなし。
    `reasoning` を渡すと `model_reasoning_effort` をその値に差し替える。"""
    av = list(st.argv_base)
    if "--output-schema" in av:
        k = av.index("--output-schema")
        del av[k:k + 2]
    i = av.index("-o")
    av[i + 1] = str(last_message_path)
    if reasoning is not None:
        for j in range(1, len(av)):
            if av[j - 1] == "-c" and av[j].startswith("model_reasoning_effort="):
                av[j] = f"model_reasoning_effort={reasoning}"
    if "--ephemeral" not in av:
        av.append("--ephemeral")
    av += ["-c", 'mcp_servers.sherpa.env.SHERPA_MCP_ASK_DISABLED="1"',
           "-c", 'mcp_servers.sherpa.env.SHERPA_MCP_CALL_LOG_DIR=""']
    av.append("-")
    return av


def _run_stage_exec(self, ctx, st, argv, stdin_text: str, deadline_mono: float | None) -> _StageRun:
    """段の `codex exec` を 1 回動かす。停止・時間切れ・後始末は `_attempt` と同じ部品で行い、本体の状態に触れない。
    破ると事故: プロセスはグループとセッションごと殺してから回収する。stderr は起動失敗のときだけ伏せ字でログに出す。"""
    run = _StageRun()
    reap_lock = threading.Lock()
    reaped = {"done": False}
    hit = {"hit": False}
    stderr_f = None
    proc = None
    try:
        # 破ると事故: Codex(OpenAI) 構成は起動の直前に OpenAI の通信の可否を確かめる（Codex(Ollama) は対象外）。
        if self._ollama_base_url is None:
            from ... import llm
            llm.assert_openai_io_allowed()
        stderr_f = tempfile.TemporaryFile()
        try:
            proc = subprocess.Popen(
                argv, env=st.popen_env, cwd=str(st.run_dir), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=stderr_f, text=True, start_new_session=True)
        except OSError:
            return run
        run.spawned = True

        def _write_stdin(_p=proc, _text=stdin_text):
            try:
                _p.stdin.write(_text)
            except Exception:
                pass
            finally:
                try:
                    _p.stdin.close()
                except Exception:
                    pass
        threading.Thread(target=_write_stdin, daemon=True).start()
        process._spawn_stop_watcher(proc, ctx.stop_event, reap_lock, reaped)
        if deadline_mono is not None:
            process._spawn_wall_clock_watcher(proc, deadline_mono, reap_lock, reaped, hit)
        provider_id = "ollama" if self._ollama_base_url is not None else "openai"
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            run.got_event = True
            et = e.get("type")
            if et == "turn.completed":
                u = _usage_from_turn_completed(e, self.model, codex_model_provider=provider_id,
                                               system_settings=self._system_settings)
                if u is not None:
                    run.usage = u
                continue
            item = e.get("item")
            if (et == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message"
                    and isinstance(item.get("text"), str) and item["text"].strip()):
                run.messages.append(item["text"].strip())
            elif et == "item.completed" and isinstance(item, dict) and item.get("type") in _TOOL_ITEM_TYPES:
                run.tool_calls += 1
                if item.get("type") == "mcp_tool_call" and item.get("tool") in tool_call_log.OPEN_TOOLS:
                    run.read_calls += 1
    except Exception as exc:
        run.stream_error = True
        _log.warning("codex stage output collection failed: type=%s errno=%s",
                     type(exc).__name__, getattr(exc, "errno", None))
    finally:
        if proc is not None:
            try:
                process._killpg(proc)
            except Exception:
                pass
            with reap_lock:
                process._kill_session(proc.pid)
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
                reaped["done"] = True
            run.returncode = proc.returncode
        run.timed_out = hit["hit"]
        if stderr_f is not None:
            process._log_startup_stderr(stderr_f, run.returncode, run.got_event,
                                        ctx.conversation_id, st.uid)
    return run


def _clean_text(value, limit: int) -> str:
    """観点の文字列から制御文字を落とし、空白を 1 つにまとめて `limit` 文字で切る。"""
    if not isinstance(value, str):
        return ""
    out = "".join(" " if ch.isspace() else "" if unicodedata.category(ch) in ("Cc", "Cf") else ch
                  for ch in value)
    return " ".join(out.split())[:limit]


def _clean_block(value, limit: int) -> str:
    """複数行の文から制御文字を落とし（改行は残す）、空行を除いて `limit` 文字で切る。"""
    if not isinstance(value, str):
        return ""
    lines = (_clean_text(ln, limit) for ln in value.splitlines())
    return "\n".join(ln for ln in lines if ln)[:limit]


def _last_json_object(text: str, key: str) -> dict | None:
    """本文の中で最後に現れる、`key` を持つ JSON オブジェクト（前後の文・コードフェンスは無視する）。"""
    tail = text[-_PLAN_TEXT_TAIL_CHARS:]
    decoder = json.JSONDecoder()
    pos = len(tail)
    for _ in range(_PLAN_JSON_MAX_TRIES):
        pos = tail.rfind("{", 0, pos)
        if pos < 0:
            return None
        try:
            obj, _end = decoder.raw_decode(tail, pos)
        except ValueError:
            continue
        if isinstance(obj, dict) and key in obj:
            return obj
    return None


def parse_plan(text: str | None) -> tuple[list[dict] | None, str | None]:
    """① の最後のメッセージから観点の一覧を取り出す。戻り値は (観点, 失敗の理由)。観点は先頭の上限個まで。"""
    obj = _last_json_object(text or "", "perspectives")
    if obj is None or not isinstance(obj.get("perspectives"), list):
        return None, FALLBACK_INVALID_JSON
    out = []
    for p in obj["perspectives"]:
        if not isinstance(p, dict):
            continue
        title = _clean_text(p.get("title"), _TITLE_MAX_CHARS)
        if not title:
            continue
        out.append({"title": title, "check": _clean_text(p.get("check"), _CHECK_MAX_CHARS)})
        if len(out) >= PLAN_MAX_PERSPECTIVES:
            break
    if not out:
        return None, FALLBACK_NO_PERSPECTIVES
    return out, None


def parse_research(text: str | None) -> tuple[str, list[dict], str, str]:
    """② の最後のメッセージを読む。戻り値は (状態, 主張と根拠の一覧, 見つからなかったこと, 形が崩れた文)。
    決まった形の JSON なら主張と根拠を、そうでなければ文そのものを（長さを切って）結果にする。"""
    obj = _last_json_object(text or "", "findings")
    if obj is not None and isinstance(obj.get("findings"), list):
        findings = []
        for f in obj["findings"]:
            if not isinstance(f, dict):
                continue
            claim = _clean_text(f.get("claim"), _CLAIM_MAX_CHARS)
            if not claim:
                continue
            raw = f.get("evidence")
            evidence = [e for e in (_clean_text(x, _EVIDENCE_MAX_CHARS)
                                    for x in (raw if isinstance(raw, list) else [raw])) if e]
            findings.append({"claim": claim, "evidence": evidence[:RESEARCH_MAX_EVIDENCE]})
            if len(findings) >= RESEARCH_MAX_FINDINGS:
                break
        not_found = _clean_text(obj.get("not_found"), _NOT_FOUND_MAX_CHARS)
        if findings or not_found:
            return RESEARCH_OK, findings, not_found, ""
        return RESEARCH_EMPTY, [], "", ""
    note = _clean_block(text, _RESEARCH_TEXT_MAX_CHARS)
    return (RESEARCH_TEXT, [], "", note) if note else (RESEARCH_EMPTY, [], "", "")


def _research_reasoning(reason):
    """② の推論の強さ: 本体の値から `CODEX_REASONING_LEVELS` の並びで 1 段下げる（`low` より下には下げない）。"""
    levels = depth_profile.CODEX_REASONING_LEVELS
    if reason not in levels:
        return reason
    return levels[max(levels.index(reason) - 1, levels.index("low"))]


def _research_block(i: int, r: dict) -> str:
    lines = [f"観点 {i}: {r['title']}"]
    if r["check"]:
        lines.append(f"  確かめること: {r['check']}")
    for f in r["findings"]:
        line = f"  - {f['claim']}" + (f"（根拠: {', '.join(f['evidence'])}）" if f["evidence"] else "（根拠なし）")
        mark = f.get("review")
        if mark == REVIEW_MARK_INSUFFICIENT:
            line += f"［根拠が足りない: {f['note']}］" if f.get("note") else "［根拠が足りない］"
        elif mark == REVIEW_MARK_NONE:
            line += "［見直しの判定なし］"
        lines.append(line)
    if r.get("no_checked_claims"):
        lines.append("  根拠を確かめられた主張なし")
    if r["not_found"]:
        lines.append(f"  見つからなかったこと: {r['not_found']}")
    if r["status"] == RESEARCH_TEXT:
        lines.append("  下調べのメモ（決まった形ではない）:")
        lines.extend(f"  {ln}" for ln in r["text"].splitlines())
    elif r["status"] == RESEARCH_EMPTY:
        lines.append("  結果なし")
    return "\n".join(lines)


def _fit_blocks(blocks: list[str], cap: int) -> list[str]:
    """合計が `cap` 文字を超えたら、短い観点は丸ごと残し、残りを長い観点で均等に分けて切る。"""
    if sum(len(b) for b in blocks) <= cap:
        return blocks
    out = list(blocks)
    left = cap
    order = sorted(range(len(blocks)), key=lambda k: len(blocks[k]))
    for n, k in enumerate(order):
        share = left // (len(blocks) - n)
        if len(blocks[k]) > share:
            out[k] = blocks[k][:max(share - 1, 0)] + "…"
        left -= len(out[k])
    return out


def _compose_note(research: list[dict]) -> str:
    """④ の初回のプロンプトへ足す、観点ごとの下調べの結果と使い方の指示。"""
    blocks = _fit_blocks([_research_block(i, r) for i, r in enumerate(research, 1)], COMPOSE_RESEARCH_MAX_CHARS)
    return _COMPOSE_HEAD + "\n\n".join(blocks) + _COMPOSE_TAIL


def _note_stage_usage(st, name: str, usage: dict | None) -> None:
    """段の usage（使い捨てのセッション 1 回分）を `st._stage_usage` に控える（`apply_codex_usage` がこのターンへ足す）。"""
    if not usage:
        return
    rec = {k: int(usage.get(k) or 0) for k in _CHILD_USAGE_KEYS}
    rec[CACHE_WRITE_KEY] = usage.get(CACHE_WRITE_KEY)
    rec["model"] = usage.get("model")
    rec["is_local"] = usage.get("is_local")
    st._stage_usage[name] = rec


def _record_stage(st, stage: str, run: _StageRun | None, outcome: str, perspective: int | None = None,
                  counts: dict | None = None) -> None:
    """段ごとの記録（段の名前・観点の番号・道具の回数・読む道具の回数・秒・成否・段ごとの数）を activity の設定 `stages` に足す。
    破ると事故: 本文・パス・資料名は載せない（数と固定語彙だけ）。"""
    if st._activity_settings is None:
        return
    rec: dict = {"stage": stage}
    if perspective is not None:
        rec["perspective"] = perspective
    rec["tool_calls"] = run.tool_calls if run is not None else 0
    rec["read_calls"] = run.read_calls if run is not None else 0
    rec["elapsed_s"] = round(run.elapsed_s, 1) if run is not None else 0.0
    rec["outcome"] = outcome
    if counts:
        rec.update({k: int(v) for k, v in counts.items()})
    st._activity_settings.setdefault("stages", []).append(rec)


def _record_answer_stage(st, stage: str, elapsed_s: float, ctx) -> None:
    """④ まとめ（`compose`）か戻した今の形（`single`）の記録（段の名前・秒・成否）を activity の設定 `stages` に足す。
    成否は stopped／timeout／failed／ok の固定語彙。破ると事故: 本文・パス・資料名は載せない。"""
    if st._activity_settings is None:
        return
    if _stopped(ctx):
        outcome = ANSWER_STOPPED
    elif st._wall_clock_state["hit"]:
        outcome = ANSWER_TIMEOUT
    elif st._stream_error or st._turn_failed or st.attempt_returncode != 0:
        outcome = ANSWER_FAILED
    else:
        outcome = ANSWER_OK
    st._activity_settings.setdefault("stages", []).append(
        {"stage": stage, "elapsed_s": round(elapsed_s, 1), "outcome": outcome})


def _run_failure(run: _StageRun, reasons: tuple) -> str | None:
    """段の実行の失敗の理由（`reasons` は起動失敗・時間切れ・収集失敗・非ゼロ終了の順の固定語彙）。失敗でなければ None。"""
    spawn_failed, timeout, stream_error, exit_nonzero = reasons
    if not run.spawned:
        return spawn_failed
    if run.timed_out:
        return timeout
    if run.stream_error:
        return stream_error
    if run.returncode != 0:
        return exit_nonzero
    return None


def _run_stage(self, ctx, st, name: str, stdin_text: str, deadline_mono: float | None,
               reasoning: str | None = None) -> _StageRun:
    """段の `codex exec` を 1 回動かし、最後のメッセージ・利用量・秒まで取る（①〜③ で共通の起動の作り）。"""
    t0 = time.monotonic()
    out_path = st._tmp / f"stage-{name}-{hashlib.sha1(os.urandom(8)).hexdigest()[:12]}.txt"
    try:
        run = _run_stage_exec(self, ctx, st, _stage_argv(st, out_path, reasoning), stdin_text, deadline_mono)
        run.last_message = process._read_last_message_fallback(out_path)
    finally:
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
    run.elapsed_s = time.monotonic() - t0
    _note_stage_usage(st, name, run.usage)
    return run


def _final_text(run: _StageRun) -> str | None:
    return run.last_message or (run.messages[-1] if run.messages else None)


def _plan_stage(self, ctx, st, deadline_mono: float | None) -> tuple[list[dict] | None, str | None]:
    """① 計画: 観点を決める `codex exec` を 1 回動かして読む。戻り値は (観点, 失敗の理由)。"""
    run = _run_stage(self, ctx, st, "plan", st.prompt_with_history + _PLAN_INSTRUCTION, deadline_mono)
    if _stopped(ctx):
        _record_stage(st, "plan", run, "stopped")
        return None, None
    reason = _run_failure(run, _PLAN_FAILURES)
    perspectives = None
    if reason is None:
        perspectives, reason = parse_plan(_final_text(run))
    _record_stage(st, "plan", run, reason or "ok")
    return perspectives, reason


def _research_stage(self, ctx, st, i: int, p: dict, deadline_mono: float | None) -> tuple[dict | None, str | None]:
    """② 下調べの 1 観点: `codex exec` を 1 回（推論は 1 段低く）動かして読む。戻り値は (観点の結果, 失敗の理由)。"""
    run = _run_stage(self, ctx, st, f"research_{i}",
                     st.prompt_with_history + _RESEARCH_INSTRUCTION.format(title=p["title"], check=p["check"] or "-"),
                     deadline_mono, reasoning=_research_reasoning(st._reason))
    if _stopped(ctx):
        _record_stage(st, "research", run, "stopped", perspective=i)
        return None, None
    reason = _run_failure(run, _RESEARCH_FAILURES)
    if reason is not None:
        _record_stage(st, "research", run, reason, perspective=i)
        return None, reason
    status, findings, not_found, text = parse_research(_final_text(run))
    _record_stage(st, "research", run, status, perspective=i)
    return {"title": p["title"], "check": p["check"], "status": status, "findings": findings,
            "not_found": not_found, "text": text}, None


def _research_stages(self, ctx, st, perspectives: list[dict], deadline_mono: float | None):
    """② 下調べ: 観点ごとに `codex exec` を順に 1 回ずつ動かす（同時に 1 本）。戻り値は (観点ごとの結果, 失敗の理由)。
    停止したら (None, None)・どれかが失敗したらその時点で残りを動かさない・全部が結果なしなら `research_empty`。"""
    results = []
    n = len(perspectives)
    for i, p in enumerate(perspectives, 1):
        if _stopped(ctx):
            return None, None
        nid, label = f"codex_stage_research_{i}", f"下調べ（{i}/{n}）"
        title = p["title"][:_NODE_TITLE_MAX_CHARS]
        yield _node(nid, "think", label, title, "active")
        res, reason = _research_stage(self, ctx, st, i, p, deadline_mono)
        if _stopped(ctx):
            yield _node(nid, "think", label, "停止しました", "done")
            return None, None
        if reason is not None:
            yield _node(nid, "think", label, "下調べを終えられませんでした", "done")
            return None, reason
        yield _node(nid, "think", label, title, "done")
        results.append(res)
    if all(r["status"] == RESEARCH_EMPTY for r in results):
        return None, FALLBACK_RESEARCH_EMPTY
    return results, None


def check_research_evidence(checker, research: list[dict]) -> dict:
    """③ の機械の確かめ: 主張ごとに実在しない根拠を外し、実在する根拠が 1 つも無い主張を外す（`research` をその場で直す）。
    ファイルは実在するが行を確かめられない根拠は実在する根拠として数え、印を付ける。形が崩れた文の中の実在しない「パス:行」は置き換える。
    戻り値は数（確かめた主張・外した主張・置き換えた根拠・行は未確認の根拠）。"""
    checked = removed = text_removed = unchecked = 0
    for r in research:
        kept = []
        for f in r["findings"]:
            checked += 1
            states = [(e, checker.check(e)) for e in f["evidence"]]
            if all(s == stage_evidence.REF_MISSING for _e, s in states):
                removed += 1
                continue
            unchecked += sum(s == stage_evidence.REF_UNVERIFIABLE for _e, s in states)
            kept.append({**f, "evidence": [e + stage_evidence.LINE_UNCHECKED_MARK if s == stage_evidence.REF_UNVERIFIABLE
                                           else e for e, s in states if s != stage_evidence.REF_MISSING]})
        if r["findings"] and not kept:
            r["no_checked_claims"] = True
        r["findings"] = kept
        if r["status"] == RESEARCH_TEXT and r["text"]:
            r["text"], n = checker.scrub_text(r["text"])
            text_removed += n
    return {"claims_checked": checked, "claims_removed": removed, "text_refs_removed": text_removed,
            "evidence_line_unchecked": unchecked}


def _review_claims(research: list[dict]) -> tuple[list[tuple[dict, str]], str]:
    """evaluator へ渡す主張（番号順の (主張, 1 件分の文)）と一覧の文。合計が上限を超える主張から先は渡さない。"""
    picked, parts, used = [], [], 0
    for r in research:
        for f in r["findings"]:
            n = len(picked) + 1
            entry = (f"{n}. 観点: {r['title']}\n   主張: {f['claim']}\n"
                     f"   根拠: {', '.join(f['evidence'])}\n")
            if used + len(entry) > REVIEW_CLAIMS_MAX_CHARS:
                return picked, "".join(parts)
            picked.append((f, entry))
            parts.append(entry)
            used += len(entry)
    return picked, "".join(parts)


def parse_review(text: str | None, n: int) -> dict[int, tuple[str, str]] | None:
    """③ の最後のメッセージから判定を取り出す（番号 → (判定, 短い理由)）。決まった形の JSON でなければ None。
    番号が 1〜`n` でない・判定が語彙に無いものは無視し、同じ番号は最初の 1 件だけを使う。"""
    obj = _last_json_object(text or "", "verdicts")
    if obj is None or not isinstance(obj.get("verdicts"), list):
        return None
    out: dict[int, tuple[str, str]] = {}
    for v in obj["verdicts"]:
        if not isinstance(v, dict):
            continue
        i, verdict = v.get("id"), v.get("verdict")
        if isinstance(i, bool) or not isinstance(i, int) or not 1 <= i <= n or i in out or verdict not in _VERDICTS:
            continue
        out[i] = (verdict, _clean_text(v.get("note"), _VERDICT_NOTE_MAX_CHARS))
    return out


def apply_review(research: list[dict], picked: list[tuple[dict, str]], verdicts: dict | None) -> dict:
    """判定を主張へ当てる: unsupported は外し、insufficient と判定なし（渡していない主張も含む）は印を付ける（`research` をその場で直す）。
    戻り値は判定ごとの数。"""
    by_id = {id(f): k for k, (f, _entry) in enumerate(picked, 1)}
    counts = {VERDICT_SUPPORTED: 0, VERDICT_UNSUPPORTED: 0, VERDICT_INSUFFICIENT: 0, "no_verdict": 0}
    for r in research:
        kept = []
        for f in r["findings"]:
            k = by_id.get(id(f))
            verdict, note = (verdicts or {}).get(k, (None, "")) if k is not None else (None, "")
            if verdict == VERDICT_UNSUPPORTED:
                counts[VERDICT_UNSUPPORTED] += 1
                continue
            if verdict == VERDICT_INSUFFICIENT:
                counts[VERDICT_INSUFFICIENT] += 1
                kept.append({**f, "review": REVIEW_MARK_INSUFFICIENT, "note": note})
            elif verdict == VERDICT_SUPPORTED:
                counts[VERDICT_SUPPORTED] += 1
                kept.append(f)
            else:
                counts["no_verdict"] += 1
                kept.append({**f, "review": REVIEW_MARK_NONE})
        if r["findings"] and not kept:
            r["no_checked_claims"] = True
        r["findings"] = kept
    return counts


def _review_stage(self, ctx, st, research: list[dict], deadline_mono: float | None):
    """③ 見直し: (a) 根拠の実在を機械で確かめ、(b) 残った主張を evaluator の `codex exec` 1 回で照合する。
    戻り値は (見直した観点ごとの結果, 失敗の理由)。停止したら (None, None)。evaluator に渡す主張が無ければ evaluator を起動しない。"""
    nid = "codex_stage_review"
    yield _node(nid, "think", "見直し", "主張の根拠を確かめています", "active")
    t0 = time.monotonic()
    counts = check_research_evidence(stage_evidence.checker_for(ctx, st), research)
    picked, listing = _review_claims(research)
    counts["claims_sent"] = len(picked)
    run, outcome, verdicts = None, REVIEW_NO_CLAIMS, None
    if picked:
        run = _run_stage(self, ctx, st, "review", st.prompt_with_history + _REVIEW_INSTRUCTION + listing,
                         deadline_mono)
        if _stopped(ctx):
            _record_stage(st, "review", run, "stopped", counts=counts)
            yield _node(nid, "think", "見直し", "停止しました", "done")
            return None, None
        reason = _run_failure(run, _REVIEW_FAILURES)
        if reason is not None:
            _record_stage(st, "review", run, reason, counts=counts)
            return None, reason
        verdicts = parse_review(_final_text(run), len(picked))
        outcome = REVIEW_OK if verdicts is not None else REVIEW_INVALID_JSON
    counts.update(apply_review(research, picked, verdicts))
    if run is None:
        run = _StageRun()
    run.elapsed_s = time.monotonic() - t0
    _record_stage(st, "review", run, outcome, counts=counts)
    yield _node(nid, "think", "見直し", "主張の根拠を確かめました", "done")
    return research, None


def _write_stage_run_files(self, ctx, st):
    """①〜③ 用の AGENTS.md・config.toml を書く（出力スキーマ・調査計画書・台帳の段落なし）。④ と戻しは `run_session` が書き直す。"""
    saved = (st._schema_on, st._schema_v2, st._ledger_style)
    st._schema_on, st._schema_v2, st._ledger_style = False, False, "json"
    try:
        yield from write_run_files(self, ctx, st)
    finally:
        st._schema_on, st._schema_v2, st._ledger_style = saved


def _snapshot_investigation(st):
    """段の前の調査台帳の置き場（`st._investigation_dir`）を `st.codex_home` の下へ写し、写しの場所を返す。
    破ると事故: 写しはシェルから書けない codex_home の中に置く（codex_home が無いターンは写さず None）。"""
    inv, home = st._investigation_dir, st.codex_home
    if inv is None or home is None or inv.is_symlink() or not inv.is_dir():
        return None
    snap = home / f"investigation-before-stages-{hashlib.sha1(os.urandom(8)).hexdigest()[:12]}"
    try:
        shutil.copytree(inv, snap, symlinks=True)
    except BaseException:
        shutil.rmtree(snap, ignore_errors=True)
        raise
    return snap


def _remove_entry(p) -> None:
    """symlink・ファイルはたどらずに消し、実ディレクトリは中身ごと消す。無ければ何もしない。"""
    if p.is_symlink() or (p.exists() and not p.is_dir()):
        p.unlink()
    elif p.is_dir():
        shutil.rmtree(p)


def _restore_investigation(ctx, st, snap) -> None:
    """調査台帳の置き場を段の前の写しへ戻す（段が書いた調査計画書・台帳を ④・戻し・停止の回答へ持ち込まない）。
    戻せなければ空の台帳（`items/` だけ）にする。写しは最後に必ず消す。
    破ると事故: 段のシェルが差し替えた symlink はたどらない（置き場の親が symlink なら何もしない）。例外を外へ出さない。"""
    inv = st._investigation_dir
    try:
        if inv.parent.is_symlink() or not inv.parent.is_dir():
            _log.warning("codex staged: investigation restore skipped (parent replaced) conv=%s uid=%s",
                         ctx.conversation_id, st.uid)
            return
        try:
            _remove_entry(inv)
            shutil.copytree(snap, inv, symlinks=True)
        except OSError as exc:
            _log.warning("codex staged: investigation restore failed type=%s errno=%s conv=%s uid=%s",
                         type(exc).__name__, getattr(exc, "errno", None), ctx.conversation_id, st.uid)
            try:
                if not inv.is_symlink():
                    shutil.rmtree(inv, ignore_errors=True)
                    (inv / "items").mkdir(parents=True, exist_ok=True)
            except OSError as exc2:
                _log.warning("codex staged: investigation reset failed type=%s errno=%s conv=%s uid=%s",
                             type(exc2).__name__, getattr(exc2, "errno", None), ctx.conversation_id, st.uid)
    finally:
        shutil.rmtree(snap, ignore_errors=True)


def run_staged(self, ctx, st, decision, env):
    """段を回して 1 ターン分答える: ① 計画 → ② 下調べ（観点ごと）→ ③ 見直し → ④ まとめ（`run_session`）。
    ①〜③ が失敗したら今の形で `run_session` を動かす。
    時間: ①〜③ は段の開始から上限の 2 倍まで。④（または戻した今の形）は ④ の最初の起動から今の上限で数える。
    破ると事故: ①〜③ の実行中に停止したら残りの段も ④ も戻しも起動せず、CODEX_HOME をここで後始末する。"""
    orig_multi_agent = st._multi_agent_enabled
    limit = st._wall_clock_limit_s
    deadline = (time.monotonic() + 2 * limit) if limit > 0 else None
    t0 = time.monotonic()
    perspectives, research, reason = None, None, None
    phase = "plan"
    handed_off = False
    snap = None
    try:
        # ① 計画（worker／evaluator・出力スキーマ・計画書・台帳の段落なしの AGENTS.md・config.toml・起動引数）
        _set_multi_agent(st, False)
        yield from _write_stage_run_files(self, ctx, st)
        if self._ollama_base_url is None:
            snap = _snapshot_investigation(st)
        yield _node("codex_stage_plan", "think", "計画", "調べる観点を決めています", "active")
        if not _stopped(ctx):
            perspectives, reason = _plan_stage(self, ctx, st, deadline)
        if _stopped(ctx):
            yield _node("codex_stage_plan", "think", "計画", "停止しました", "done")
            _log.info("codex staged: stopped during plan elapsed=%.1fs conv=%s uid=%s",
                      time.monotonic() - t0, ctx.conversation_id, st.uid)
            return
        if perspectives:
            # ② 下調べ（観点ごとに順に 1 回ずつ・結果は ③ でも使えるよう構造のまま `st` に持つ）
            yield _node("codex_stage_plan", "think", "計画", f"調べる観点を {len(perspectives)} つ決めました", "done")
            phase = "research"
            research, reason = yield from _research_stages(self, ctx, st, perspectives, deadline)
            if _stopped(ctx):
                _log.info("codex staged: stopped during research elapsed=%.1fs conv=%s uid=%s",
                          time.monotonic() - t0, ctx.conversation_id, st.uid)
                return
        if research:
            # ③ 見直し（根拠の実在を機械で確かめ、残った主張を evaluator の使い捨ての実行 1 回で照合する）
            phase = "review"
            research, reason = yield from _review_stage(self, ctx, st, research, deadline)
            if _stopped(ctx):
                _log.info("codex staged: stopped during review elapsed=%.1fs conv=%s uid=%s",
                          time.monotonic() - t0, ctx.conversation_id, st.uid)
                return
        handed_off = True
    except Exception as exc:
        _log.warning("codex staged: %s failed type=%s errno=%s conv=%s uid=%s", phase,
                     type(exc).__name__, getattr(exc, "errno", None), ctx.conversation_id, st.uid)
        research, reason = None, {"plan": FALLBACK_ERROR, "research": FALLBACK_RESEARCH_ERROR,
                                  "review": FALLBACK_REVIEW_ERROR}[phase]
        handed_off = True
    finally:
        if snap is not None:
            _restore_investigation(ctx, st, snap)
        if not handed_off and st.codex_home is not None:
            release_codex_home(ctx, st, env)
    if st._activity_settings is not None:
        st._activity_settings["answer_flow"] = "staged"
    if research:
        # ④ まとめ（worker／evaluator なしのまま・見直した下調べの結果を初回のプロンプトへ足す）
        st._stage_research = research
        note = _compose_note(research)
        st.prompt += note
        st.prompt_with_history += note
        if st._activity_settings is not None:
            st._activity_settings["stage_perspectives"] = len(research)
        _log.info("codex staged: research ok perspectives=%d elapsed=%.1fs conv=%s uid=%s",
                  len(research), time.monotonic() - t0, ctx.conversation_id, st.uid)
        yield _node("codex_stage_compose", "think", "まとめ", "下調べの結果を確かめて答えています", "active")
        t_answer = time.monotonic()
        yield from run_session(self, ctx, st, decision, env)
        _record_answer_stage(st, "compose", time.monotonic() - t_answer, ctx)
        yield _node("codex_stage_compose", "think", "まとめ", "答えをまとめました", "done")
        return
    # 戻し: 今の 1 回で答える形（worker／evaluator・AGENTS.md・起動引数も今と同じ）
    st._stage_fallback = reason
    _set_multi_agent(st, orig_multi_agent)
    if st._activity_settings is not None:
        st._activity_settings["stage_fallback"] = reason
    _log.warning("codex staged: fallback to single reason=%s elapsed=%.1fs conv=%s uid=%s",
                 reason, time.monotonic() - t0, ctx.conversation_id, st.uid)
    if phase == "plan":
        yield _node("codex_stage_plan", "think", "計画", "観点を決められなかったため、通常の調べ方で答えます", "done")
    elif phase == "research":
        yield _node("codex_stage_research", "think", "下調べ", "下調べを終えられなかったため、通常の調べ方で答えます", "done")
    else:
        yield _node("codex_stage_review", "think", "見直し", "見直しを終えられなかったため、通常の調べ方で答えます", "done")
    t_answer = time.monotonic()
    yield from run_session(self, ctx, st, decision, env)
    _record_answer_stage(st, "single", time.monotonic() - t_answer, ctx)
