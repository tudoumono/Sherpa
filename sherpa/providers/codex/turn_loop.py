"""ターンの本体の段: 初回実行・resume 失敗時の作り直し・道具ゼロの促しと自動継続の継続ループ。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

from ... import answer_kinds
from .call_log import finalize_call_log
from ..base import _log, _node
from .late_schema import run_attempt
from .mcp_http_turn import McpHttpUnreachable, McpPreparationError, finish_turn
from .codex_cli import RunFilesError, release_codex_home, write_run_files
from . import direct_fallback, write_stage
from .continuation import _CONTINUE_PROMPT, _CONTINUE_PROMPT_SCHEMA, _TOOL_ZERO_PROMPT, _TOOL_ZERO_PROMPT_SCHEMA
from .turn_prepare import relaunch_direct
from .turn_state import TOOL_USE_UNUSED
from .turn_candidates import (
    _absorb_call_facts,
    _candidate_final,
    _continuation_pending,
)
from ...env_int import env_int


def _resume_fallback(self, ctx, st, decision):
    """resume を試みて出力が無かった（セッション消失・出力なしの異常終了）ときだけ、履歴 priming 済みのプロンプトで新規セッションへ作り直す。"""
    uid = st.uid
    _agent_msgs = st._agent_msgs
    mcp_neighbors = st.mcp_neighbors
    _structured_answers = st._structured_answers
    _wall_clock_state = st._wall_clock_state
    _all_parent_thread_ids = st._all_parent_thread_ids
    # resume を試みて1行も --json イベントが出なかった（セッション消失等）場合、履歴 priming 済みのプロンプトで新規セッションへ即座にフォールバックする。ask_user 確認で終了した/途中停止されたターンは再試行しない。
    # 「非ゼロ終了かつ agent_message が1つも無い」場合も resume 失敗とみなす。retry は resume 試行時に1回だけ。
    _stopped = ((ctx.stop_event is not None and ctx.stop_event.is_set()) or _wall_clock_state["hit"]
                or write_stage.stopped(st))
    _no_agent_output = not _agent_msgs and not st._agent_partial
    _resume_attempt_failed = (not st.got_any_line) or (
        st.attempt_returncode not in (0, None) and _no_agent_output)
    if st.resume_sid and _resume_attempt_failed and st.codex_question is None and not _stopped:
        _log.warning(
            "codex resume failed (no output) sid=%s conv=%s uid=%s; falling back to a fresh session",
            st.resume_sid, ctx.conversation_id, uid)
        if answer_kinds.kind(decision.get("lens")).keeps_files or getattr(self, "_extension_output", None) is not None:
            from ...extension_outputs import isolate_failed_attempt
            isolate_failed_attempt(st.run_dir, st._before_ws_files)
            st._invalid_output_events = 0
        _agent_msgs.clear()
        st._agent_partial, st._stream_error = "", False
        mcp_neighbors.clear()
        st.mcp_graph_results.clear()
        st.codex_usage, st.ran, st.codex_question, st.thread_id = None, False, None, None
        # 失敗した resume attempt の構造化状態（`_latest_structured`・`_structured_answers`）は新規セッションへ持ち越さない。
        _structured_answers.clear()
        st._structured_answers_valid_from = 0
        st._latest_structured = None
        st._resume_fallback_happened = True
        st.prompt = st.prompt_with_history  # 新規セッションは履歴を持たないため前置する
        st.resume_sid = None  # 以後の継続は新しい thread_id だけを使い、失敗した旧セッションへは戻らない
        yield from run_attempt(self, ctx, st, decision, False)
        # 利用統計 activity: フォールバック後の新しい thread_id も控える（前段の attempt 分と合わせて2件を1つの parent エントリへ合算する）。
        if st.thread_id and st.thread_id not in _all_parent_thread_ids:
            _all_parent_thread_ids.append(st.thread_id)


def _tool_zero_due(ctx, st, decision) -> bool:
    """道具ゼロの促しを今出すか。資料参照オンの「調べる」で、ターン全部の実行を通して道具が 0 回（記録の欠けは対象外）・1 ターン 1 回・正常終了のとき（会話の続きのターンも対象）。"""
    if st._ledger_style == "plan_main" or not answer_kinds.kind(decision["lens"]).nudges_unused_tools or st._tool_zero_nudged or st._tool_use.verdict() != TOOL_USE_UNUSED:
        return False
    if write_stage.fenced(st):
        return False
    return (st._tool_use.verdict() == TOOL_USE_UNUSED
            and st.attempt_returncode == 0 and st.got_any_line and not st._turn_failed)


def _note_tool_zero(ctx, st):
    """促した後も道具ゼロのまま終わったとき、止めずに注記を付ける印を立てる。"""
    if (st._tool_zero_nudged and st._tool_use.verdict() == TOOL_USE_UNUSED
            and not st._turn_failed and st.codex_question is None
            and not (ctx.stop_event is not None and ctx.stop_event.is_set())):
        st._tool_zero_notice = True


def _loop_should_stop(ctx, st) -> bool:
    """継続ループを抜けるか（確認で終えた・途中停止・壁時計の上限・会話を続けられない）。"""
    _wall_clock_state = st._wall_clock_state
    _stopped_for_continue = (
        (ctx.stop_event is not None and ctx.stop_event.is_set())
        or _wall_clock_state["hit"])
    if st.codex_question is not None or _stopped_for_continue:
        return True
    if not (st._session_persistence_enabled and (st.thread_id or st.resume_sid)):
        return True
    return False



def _continue_until_done(self, ctx, st, decision):
    """書く段の resume・道具ゼロの促し・自動継続（途中経過で止まった）を、1 つのループで扱う。書く段の柵の後は促しも自動継続もしない。"""
    _schema_prompt = st._schema_on and not st._late_schema   # 形の指定が付かない調べる実行には、項目名で頼む依頼文を使わない
    _structured_answers = st._structured_answers
    _continue_limit = env_int("SHERPA_CODEX_AUTO_CONTINUE", 3, 0, 5)
    while True:
        if _loop_should_stop(ctx, st):
            break
        # ---- 書く段（柵で止めた実行を、書く段の文で 1 回だけ続ける）----
        if write_stage.resume_due(st):
            write_stage.begin_write(st)
            yield _node("cx-write-stage", "think", "回答を書く",
                        "調べる時間を使い切ったため、ここまでの結果で回答を書きます", "done")
            yield from run_attempt(self, ctx, st, decision, True,
                                   prompt_text=write_stage.WRITE_PROMPT_SCHEMA if _schema_prompt
                                   else write_stage.WRITE_PROMPT)
            continue
        if write_stage.stopped(st):
            break
        # ---- 道具ゼロの促し（1 ターン 1 回）----
        if (_tool_zero_due(ctx, st, decision) and not _continuation_pending(st)
                and (_candidate_final(st) is not None or st._agent_msgs)):  # 途中経過は通常の続きに任せる
            st._tool_zero_nudged = True
            st._structured_answers_valid_from = len(_structured_answers)
            yield _node("cx-tool-zero", "think", "資料とソースを調べ直す",
                        "資料もソースも調べずに答えたため、調べてから答え直します", "done")
            yield from run_attempt(self, ctx, st, decision, True,
                                prompt_text=_TOOL_ZERO_PROMPT_SCHEMA if _schema_prompt else _TOOL_ZERO_PROMPT)
            continue
        # ---- 自動継続分岐（「途中経過で止まった」を検出）----
        # 正常終了（returncode 0）で agent_message が「作業宣言だけ」（結論文が1つも無い、または構造化出力が in_progress/不正）なら、Codex セッションの続きを自動で呼ぶ。`got_any_line` を要求するのは、継続 attempt 自身が無出力で終わったときに古い作業宣言だけを根拠に空振りを繰り返さないため。判定は `_continuation_msgs()`（直前の attempt の message だけ）で行う。
        if not (st.attempt_returncode == 0 and st.got_any_line and _continuation_pending(st)):
            break
        if st._auto_continue_count >= _continue_limit or write_stage.fenced(st):
            break
        # この if を通過＝実際に continuation attempt を1回発行する（limits 計測）。
        st._auto_continue_count += 1
        yield _node(f"cx-continue-{st._auto_continue_count}", "think", "続きを実行",
                   f"途中経過で止まったため続きを調べます（{st._auto_continue_count}/"
                   f"{_continue_limit}）", "done")
        yield from run_attempt(self, ctx, st, decision,
            True, prompt_text=_CONTINUE_PROMPT_SCHEMA if _schema_prompt else _CONTINUE_PROMPT)
        # ツールを1つも呼ばずに終わった continuation は打ち切る（同じ宣言の空振りを繰り返さない）。ただし、これがまだ `_continuation_pending()` かつ final 候補が無い場合だけ。
        if (not st._attempt_ran_tools and _continuation_pending(st)
                and _candidate_final(st) is None):
            break


def _write_files(self, ctx, st, decision):
    """実行のファイルを書いて窓口を開く。起動の直前に窓口が落ちていたら、1 回だけ直接読む形で組み直す。"""
    try:
        yield from write_run_files(self, ctx, st, decision)
    except McpPreparationError:
        raise
    except McpHttpUnreachable:
        if direct_fallback.refusal(st) is not None:
            raise
        relaunch_direct(self, ctx, st, decision)
        yield from write_run_files(self, ctx, st, decision)


def run_session(self, ctx, st, decision, env):
    """Codex の実行を 1 ターン分行う: ファイルの書き込み → 初回実行 → 作り直し → 継続ループ。
    例外は回収済みの本文を残して注記し、呼び出しの記録の事実の取り込み・記録のまとめと CODEX_HOME の後始末を行う。"""
    _all_parent_thread_ids = st._all_parent_thread_ids
    # prepare/agent（`ctx.turn_started_mono`/`_agent_start_mono`/`_agent_end_mono` から）は最初の Popen・最後の wait が確定してから finally ブロックでまとめて計算する。
    try:
        yield from _write_files(self, ctx, st, decision)
        yield from run_attempt(self, ctx, st, decision, bool(st.resume_sid))
        # この attempt が捕捉した thread_id を控える（直後の resume 失敗判定で `thread_id` が None へリセットされる前に控える）。
        if st.thread_id and st.thread_id not in _all_parent_thread_ids:
            _all_parent_thread_ids.append(st.thread_id)
        yield from _resume_fallback(self, ctx, st, decision)
        yield from _continue_until_done(self, ctx, st, decision)
        _note_tool_zero(ctx, st)
    except RunFilesError as exc:
        st._stream_error = True
        st._answer_notices.append(("run_files_failed", str(exc)))
    except McpHttpUnreachable as exc:
        st._stream_error = True
        st._answer_notices.append(("mcp_http_unreachable", direct_fallback.unreachable_text(st, exc)))
    except Exception as exc:
        st._stream_error = True
        st._answer_notices.append(f"調査の共通処理でエラーが発生しました（{type(exc).__name__}）。")
        _log.warning("codex session failed: type=%s errno=%s", type(exc).__name__, getattr(exc, "errno", None))
    finally:
        # 鍵を閉じて無効にするのは、呼び出しの記録をまとめる・事実を取り込む前。
        finish_turn(st)
        # 事実は codex_home の削除・後始末より前に必ず一度取り込む（`_attempt()` の途中で例外が起きた経路の取りこぼし防止・fail-open）。
        _absorb_call_facts(st)
        # 守ること: 呼び出しの記録は、置き場のある codex_home を消す前にまとめる。
        finalize_call_log(ctx, st)
        if st.codex_home is not None:
            release_codex_home(ctx, st, env)
