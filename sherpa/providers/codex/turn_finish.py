"""ターンの後始末と回答の組み立てを進め、終了状態を確定する。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

from ... import answer_kinds
from ...answer_shape import NO_TOOL_USE_NOTICE, STOPPED_EARLY_NOTICE, add_notice, seal, set_body, stop_notice
from ..base import _log, _node
from .citations import MENTION_MAX
from .call_log import call_stats
from .codex_cli import log_turn_end
from .continuation import _pick_codex_headline
from .impact_list import REASON_NO_RECORD, build_impact_list
from .process import _CONTEXT_WINDOW_EXCEEDED_CODE, _read_last_message_fallback
from .sandbox import _detect_chrome_path, _marp_bin
from . import answer_body, direct_fallback, plan_ledger, write_stage
from .structured import split_review_preamble
from .turn_candidates import _continuation_pending, own_status, _pick_structured_body
from .turn_consts import (_CREATED_FILES_FAILURE_NOTE, _MARP_FAILURE_NOTE, _WALL_CLOCK_LIMIT_NOTE, _WALL_CLOCK_LIST_ONLY_NOTE, _WRITE_STAGE_NOTE)
from .turn_files import _collect_new_files, _question_to_close, register_created_files as register_created_files
from .turn_record import (_apply_turn_meta, _finish_record, _is_exhaustive_request as _is_exhaustive_request,
                          _merge_limits, _plan_report, _record_calls_only)
from .turn_refs import _put_claims, _put_reconciliation, _put_refs_to_env, _resolve_answer_refs


FINISH_STEP_FAILED_NOTE = "回答の仕上げの一部でエラーが発生しました（{name}）。その手順の結果は回答に入っていません。"


def _guard(st, step, *args, default=None):
    """仕上げの手順を 1 つ動かす。例外は握ってログと例外の注記を残し、`default` を返す（残りの手順はいつもどおり進める）。"""
    try:
        return step(*args)
    except Exception as exc:
        _log.warning("codex finishing step failed: step=%s type=%s", getattr(step, "__name__", "step"), type(exc).__name__)
        note = FINISH_STEP_FAILED_NOTE.format(name=type(exc).__name__)
        if note not in st._answer_notices:
            st._answer_notices.append(note)
        return default


def _pick_turn_answer(st, _schema_on, _agent_msgs, _last_message_path):
    """このターンの回答（`st.answer`）を選び（`_choose_body`）、`-o` の一時ファイルを消す。"""
    _choose_body(st, _last_message_path)
    try:
        _last_message_path.unlink(missing_ok=True)
    except Exception:
        pass


def _compose_plan(st) -> None:
    """計画書方式の本文を組む: モデルの本文に計画書の参照を追記する（組の本文だけを書き換える）。モデルの本文が無い
    （決まった文の組を含む）ときは、計画書の結論から本文を作り、その組（出どころは計画書）にする。"""
    model = st._body if st._body is not None and st._body.origin != "none" else None
    st.answer = model.text if model is not None else None
    plan_ledger.compose_turn_answer(st)
    if model is not None:
        st._body = answer_body.retext(model, st.answer)
    elif st.answer:
        st._body = answer_body.Body(st.answer, None if plan_ledger.has_conclusion(st._plan_final) else "in_progress",
                                    False, "plan")
    else:
        st.answer = st._body.text if st._body is not None else None


def _choose_body(st, _last_message_path) -> None:
    """返す本文の組（`st._body`）と本文（`st.answer`）を決める（通常の仕上げと回収の経路で共通・2 回目からは何もしない）。
    ① 構造化の候補から選ぶ（形の指定が無いターンは集めた出力から選ぶ）② 計画書の結論・参照を合わせる ③ 前置きの見直しの文を外す。"""
    if st._body_chosen:
        return
    st._body_chosen = True
    # `_schema_on` は構造化 message から見出しを選ぶ（生 JSON をそのまま出さない・平文ヒューリスティックへは戻さない）。無効時は現行どおりの選び方（下記）。
    if st._schema_on:
        st._body = _pick_structured_body(st)
        st._adopted_answer = st._body.text if st._body is not None else None
        _compose_plan(st)
    else:
        _agent_msgs = st._agent_msgs
        # 集めた agent_message から結論を優先して headline を選ぶ（進行中の作業宣言を見出しにしない・最後の1件を鵜呑みにしない）。
        _picked = _pick_codex_headline(_agent_msgs, st._agent_partial,
                                       prefer_marker="参照した資料", dropped=st._trimmed) or None
        # `-o` は保険。--json の agent_message から拾えなかった時だけ最終メッセージファイルを読む。使い終わったら必ず削除する（.tmp/ に溜め続けないため）。途中例外時は完全版が入り得る `-o` を先に試し、空/無いときだけ pick に委ねる。正常終了時は pick が主・`-o` は従。
        _last = (_read_last_message_fallback(_last_message_path, st._answer_notices, st._attempt_no)
                 if _last_message_path is not None and (st._stream_error or not _picked) else None)
        st.answer = (_last or _picked) if st._stream_error else (_picked or _last)
        st._adopted_answer = st.answer
        st._body = answer_body.Body(st.answer, own_status(None, st.answer), False, "plain") if st.answer else None
    st._composed_answer = st.answer
    if st.answer:
        st.answer, _preamble = split_review_preamble(st.answer)
        if _preamble:
            st._trimmed.append({"kind": "review_preamble", "text": _preamble})
        st._body = answer_body.retext(st._body, st.answer)


def _mark_failure_flags(ctx, st, _wall_clock_state):
    """回収した回答を残した失敗の注記と、無出力の失敗・途中で止まった印を立てる。"""
    # codex exec を実際に起動した（attempt_returncode is not None）のに stdout に JSON を1行も出さず（got_any_line=False）、answer も得られない場合だけ「正直に伝える」文言に切り替える。ユーザーの stop_event・壁時計上限（`_wall_clock_state`）による打ち切りは失敗ではないため対象外。
    _stopped_final = ((ctx.stop_event is not None and ctx.stop_event.is_set()) or _wall_clock_state["hit"]
                      or write_stage.stopped(st))
    if st.answer and (st._turn_failed or st.attempt_returncode not in (None, 0)) and not _stopped_final:
        st._answer_notices.append("後続の調査または回答の処理が失敗しました。回収済みの回答を残しています。")
    # `turn.failed`／`error` で閉じた attempt は、JSON が読めていても（got_any_line=True）agent_message が無いままの失敗のため、`_turn_failed` を OR で加える。
    if (not st.answer and (not st.got_any_line or st._turn_failed) and st.attempt_returncode is not None
            and not _stopped_final):
        st._codex_silent_failure = True
    # 自動継続を尽くしてもなお（上限0・セッション非永続・継続 attempt が無出力/異常終了を含む）作業宣言だけなら、本文（headline）は書き換えず印だけ立てる（「途中までの結果」と伝えて続きを促す）。利用者の明示停止は途中結果として扱わない。
    st._codex_stopped_early = (
        _continuation_pending(st)
        and not _stopped_final and not st._turn_failed)


def close_session(self, ctx, st, decision, env):
    """後始末の後の段: 終了ログ・「確認で終了」・調査台帳の記録・回答の選択・失敗の印・新規ファイルの検出。
    ユーザへの確認で終えるターンは確認を出して True を返す（呼び出し側はそこで終了する）。"""
    run_dir = st.run_dir
    _schema_on = st._schema_on
    _last_message_path = st._last_message_path
    _agent_msgs = st._agent_msgs
    _before_ws_files = st._before_ws_files
    codex_created_files = st.codex_created_files
    _wall_clock_state = st._wall_clock_state
    _guard(st, log_turn_end, ctx, st, env)
    # ask_user が出たターンは question 優先＝env/_result・成果物台帳登録を出さずここで終了する（回答は chat.js の整形再送＝新 codex exec で拾う）。proc は直上の finally で後始末済み。chat_service はこの question を answer.question として保存する。
    codex_question = st.codex_question
    if codex_question is not None and not (ctx.stop_event is not None and ctx.stop_event.is_set()):
        # 親ノード（"Codex が調べる"）も "active" のまま止まっているため、通常経路の完了 yield と同様にここで "done" に確定させる。
        yield _node("codex", "think", "Codex が調べる", "ユーザに確認するため終了しました", "done")
        yield _question_to_close(ctx, st, env, run_dir, _before_ws_files, _last_message_path)
        return True
    # 守ること: 例外を投げうる手順は `_guard` で動かし、例外でも残りの手順（本文の選択・失敗の印）を飛ばさない
    _guard(st, _record_calls_only, st, env)
    _guard(st, _plan_report, st, env)
    _call_stats = _guard(st, call_stats, st)
    if _call_stats is not None:
        env["call_stats"] = _call_stats  # 道具ごとの累計（利用統計の材料・中身は持たない）
    if st._call_log_dir is not None and answer_kinds.kind(decision["lens"]).nudges_unused_tools:
        env["tool_use"] = {"v": 1, "verdict": st._tool_use.verdict(), "nudged": bool(st._tool_zero_nudged)}  # 道具ゼロの促しの有無（利用統計の材料）
    _guard(st, _pick_turn_answer, st, _schema_on, _agent_msgs, _last_message_path)
    _guard(st, _mark_failure_flags, ctx, st, _wall_clock_state)
    # run_dir の新規ファイルを検出して台帳登録する（personal_workspace_files に登録・ES/Neo4j には一切書かない）。Codex の cwd = run_dir のため、個人アップロード（files/）は読み取り・書き込み不可。
    if getattr(self, "_extension_output", None) is None and run_dir.is_dir():
        _guard(st, _collect_new_files, st, decision, run_dir, _before_ws_files, codex_created_files,
               _marp_bin, _detect_chrome_path, ctx)
    return False


def _silent_failure_headline(ctx, st, env, uid):
    """無出力の失敗のターンの本文を、原因の候補を挙げた正直な文に置き換え、ログに残す。"""
    # 利用統計の終了理由分布（`stop_kind_mod.resolve`）がこの分岐を `codex_silent` と判定できるよう印を立てる。
    env["codex_silent_failure"] = True
    # `_gather` が組み立てた決定的回答をそのまま返さず、利用者に「AI が答えていない」ことが伝わるよう `_UnwiredProvider` と同じ文体の正直な文言に上書きする。summary/sources は `_gather` の実結果のまま残すが、sources が空なら data も `{}` へ揃える（`chat_finalize._no_genuine_results` の honest failure 規約と一致させる）。
    # 無出力失敗はプロキシ/CA 証明書の不備・sandbox の起動失敗・CLI のクラッシュでも起きるため、認証だけに断定せず、観測事実（応答を返す前に終了）を述べて考えられる原因を複数挙げる。returncode は利用者向け本文には出さずログにだけ残す。stderr は破棄している。
    # `turn.failed`／`error` で閉じた attempt（agent_message 無し）は「回答を返せずに終了しました」とし、既存の無出力失敗と文言を分ける（スキーマ違反なども原因になり得るため）。
    if st._turn_failed_code:
        # 閉集合ではない生の診断コード（統計・分類には使わない・管理者向け補助情報）。
        env["codex_error_code"] = st._turn_failed_code
    if st._turn_failed_code == _CONTEXT_WINDOW_EXCEEDED_CODE:
        # 1回の調査で集めたツール結果だけで文脈枠を使い切った場合は、認証/ネットワーク不調と混同させず、範囲を絞る具体的な次の一手を示す。
        env["headline"] = (
            "調べる範囲が広すぎて、今回は回答をまとめられませんでした。"
            "範囲（フォルダ）を絞るか、質問を分けてやり直してください。"
        )
        env["limits"] = {**(env.get("limits") or {}), "total_budget_hit": True}
    elif st._turn_failed:
        _code = f"（コード: {st._turn_failed_code}）" if st._turn_failed_code else ""
        env["headline"] = (
            f"Codex が回答を返せずに終了しました{_code}。"
            "利用上限やモデルの指定など、Codex 側の設定を管理者に確認してもらってください。"
            "詳細は管理者向けの Codex ログ（codex.log）を参照してください。"
        )
    else:
        env["headline"] = (
            "Codex に接続できませんでした（Codex CLI が応答を返す前に終了しました）。考えられる原因はいくつかあります: "
            "認証が設定されていない（`codex login`）／プロキシや CA 証明書などのネットワーク設定が"
            "不足している／サンドボックスの起動に失敗した／Codex CLI 自体が異常終了した、のいずれかです。"
            "管理者にログの確認を依頼してください。詳細は管理者向けの Codex ログ（codex.log）を参照してください。"
        )
    if not env.get("sources"):
        env["data"] = {}
    _log.warning(
        "codex silent failure: returncode=%s turn_failed=%s code=%s conv=%s uid=%s",
        st.attempt_returncode, st._turn_failed, st._turn_failed_code,
        ctx.conversation_id, uid)


def _scope_no_source_notice(state: str, layer=None) -> str:
    """範囲にソースが無い、または探す対象が資料だけでソースを調べていないときの回答の注記（無ければ空文字）。"""
    if state == "absent":
        return "選んだ範囲にソースがありませんでした。"
    if layer == "docs":
        return "探す対象を資料だけにしているため、ソースは調べていません。"
    return ""


CONTEXT_WINDOW_NOTICE = ("調べた内容が多すぎて、途中で調べるのを打ち切りました。"
                         "範囲（フォルダ）を絞るか、質問を分けてやり直してください。")


def _put_overflow(st, env, listed: bool = False) -> None:
    """文脈あふれのターンに、打ち切りの内訳（budget）の印と理由の注記を付ける（通常の仕上げと回収の経路の両方から呼ぶ）。"""
    if st._turn_failed_code != _CONTEXT_WINDOW_EXCEEDED_CODE:
        return
    env["limits"] = {**(env.get("limits") or {}), "total_budget_hit": True}
    env["codex_error_code"] = _CONTEXT_WINDOW_EXCEEDED_CODE
    if listed or not env.get("codex_silent_failure"):  # 本文が無く一覧も返さないターンは見出しが同じ案内になっている
        add_notice(env, "context_window", CONTEXT_WINDOW_NOTICE)


def _ending_now(ctx, st) -> dict:
    """今の停止の状態で見たターンの終わり方（`write_stage.ending`）。"""
    return write_stage.ending(st, st._turn_failed_code == _CONTEXT_WINDOW_EXCEEDED_CODE,
                              ctx.stop_event is not None and ctx.stop_event.is_set())


def _decide_ending(ctx, st, env) -> None:
    """ターンの終わり方を決めて回答へ移し、どの分岐で本文を決めたターンにも付ける注記と打ち切りの内訳を足す（2 回目からは何もしない）。
    一覧だけのときは本文を資料の一覧にして見出しと途中の内容を注記に付け、書く段の柵の働き（止めた回数・期限による拒否の回数）を打ち切りの内訳へ書く。
    守ること: 停止の状態はここで 1 回だけ読み、completion の停止の分類（`_finish_partial_status`）も同じ値を使う。"""
    if st._ending is not None:
        return
    end = st._ending = _ending_now(ctx, st)
    if end["listed"]:
        set_body(env, write_stage.listing(st))
        add_notice(env, write_stage.LIST_KIND, write_stage.LIST_HEADING)
        if end["partial"]:
            add_notice(env, "partial_followup", write_stage.PARTIAL_HEADING + end["partial"])
    for key, count in (("write_stage_stops", st._wall_clock_state.get("stops")),
                       ("write_stage_refused", write_stage.refused(st))):
        if count:
            env["limits"] = {**(env.get("limits") or {}), key: count}
    direct_fallback.put_notices(ctx, st, env)
    _put_common_notices(st, env)


def _put_common_notices(st, env):
    """どの分岐で本文を決めたターンにも付ける注記（ソースの無い範囲・文脈あふれ・捨てたファイル・スライド・記録・保存・時間の上限）を足す。"""
    # 範囲にソースが無い（または探す対象が資料だけ）ときは、止めず・格下げせず、必ずこの注記を出す。
    from ...publication import sources
    if sources.in_direct_mode():
        add_notice(env, "originals_only", "検索データの更新中のため、全文索引・グラフ・変換済み資料は使えませんでした。")
    from .source_notice import source_observed
    if st._scope_source_state == "absent" and source_observed(st, st.sp):
        st._scope_source_state = "present"
    _no_source_text = _scope_no_source_notice(st._scope_source_state, st._layer)
    if _no_source_text:
        add_notice(env, "scope_no_source", _no_source_text)
    _put_overflow(st, env, st._ending["listed"])
    if st._discarded_files:
        add_notice(env, "files_discarded",
                   f"資料の作成を求められていない依頼のため、AI が作ったファイル {st._discarded_files} 件は保存していません。"
                   "ファイルが必要なときは「資料を作成」から依頼してください。")
    for note in st._marp_notices:
        add_notice(env, "marp_failed", note)
    if st._marp_failed:
        add_notice(env, "marp_failed", _MARP_FAILURE_NOTE)
    if st._mcp_coverage_write_failed:
        add_notice(env, "coverage_write_failed",
                   f"調査の確認記録を {st._mcp_coverage_write_failed} 回書き込めませんでした。"
                   "「確認できなかった項目」が実際より多く（または少なく）見えている可能性があります。")
    for _note in st._record_notes:
        add_notice(env, "investigation_record_trimmed", _note)
    if st._created_files_failed:
        # headline がどの分岐で組み立てられていても、保存できなかった成果物がある事実は一律に伝える。
        add_notice(env, "created_files_failed", _CREATED_FILES_FAILURE_NOTE)
    if st._wall_clock_state["hit"]:
        # headline がどの分岐で組み立てられていても、時間の上限で打ち切った事実は一律に伝える。「打ち切りの内訳」（利用統計）へも記録する。
        add_notice(env, "wall_clock", _WALL_CLOCK_LIST_ONLY_NOTE if st._ending["listed"] else _WALL_CLOCK_LIMIT_NOTE)
        env["limits"] = {**(env.get("limits") or {}), "wall_clock_hit": True}
    elif st._ending["entered"] and not st._ending["listed"]:
        add_notice(env, "write_stage", _WRITE_STAGE_NOTE)


def assemble_result(self, ctx, st, decision, env):
    """env への合流（limits・縮退・usage・作成ファイル）・回答の組み立て・`answer_delta` と `_result` を出す。"""
    uid = st.uid
    _wall_clock_state = st._wall_clock_state
    _mcp_error_codes = st._mcp_error_codes
    mcp_neighbors = st.mcp_neighbors
    codex_created_files = st.codex_created_files
    _created_file_rows = st._created_file_rows
    # 守ること: 例外を投げうる手順は `_guard` で動かし、例外でも残りの手順（途中終了の印・終わり方・注記）を飛ばさない
    _guard(st, _merge_limits, st, env, _mcp_error_codes)
    _guard(st, _apply_turn_meta, ctx, st, decision, env, mcp_neighbors, codex_created_files, _created_file_rows)
    refs_done = False
    if st.answer:
        env["headline"] = st.answer
        refs_done = _put_answer_refs(ctx, st, decision, env, _ending_now(ctx, st))
        # 実際に回答を生成できたターンは、`_gather` が最小 env に立てた `agentic_failure` を消す。
        env.pop("agentic_failure", None)
        # 自動継続を尽くしてもなお進行中の宣言文が headline に残ったターンは、本文を書き換えず `_codex_stopped_early` を根拠に envelope へ印を付ける。chat_finalize._finalize が予算到達時の途中結果・出典0件時の案内と同形式（headline 直下の独立注記＋案内ボタン）で UI に出す（`stop_reason` の閉じた語彙とは別のマーカー）。
        if st._codex_stopped_early:
            env["codex_stopped_early"] = True
        yield _node("codex", "think", "Codex が調べる",
                    "調べて回答をまとめました" if st.ran else "回答をまとめました", "done")
    elif st._codex_silent_failure:
        _guard(st, _silent_failure_headline, ctx, st, env, uid)
        yield _node("codex", "think", "Codex が調べる",
                    "応答がありませんでした（原因未特定・決定的回答は使いません）", "done")
    else:
        # 本文（answer）は空だが、完全な沈黙（`_codex_silent_failure`）ではないケース（command_execution 等は実行できたが結論の agent_message が無いまま打ち切られた）。silent failure 分岐は headline で既に告知しているため対象外のまま、env["headline"] が `_gather` の headline のままの場合にも注記を出す（presearch を省いたターンは `_NO_PRESEARCH_HEADLINE` のまま）。`_stream_error` は Popen 完走前の例外でも立つため、`attempt_returncode is None` のまま `_codex_silent_failure` が計算されずここに落ちても終了理由の分布から漏らさない（`stop_kind.resolve` の codex_silent 判定に必要な印）。
        if st._stream_error:
            env["codex_silent_failure"] = True
        if st._codex_stopped_early:
            env["codex_stopped_early"] = True
        yield _node("codex", "think", "Codex が調べる", "（未応答のため回答を出せませんでした）", "done")
    # 影響一覧: Codex がグラフの道具でたどった結果の記録から作る（要約ではない）。たどっていなければ「影響をたどっていません」。
    try:
        _impact_list = build_impact_list(st, env, decision)
    except Exception as exc:
        _impact_list = ({"v": 1, "traced": False, "rows": [], "reasons": [REASON_NO_RECORD], "more": 0}
                        if (decision or {}).get("lens") == "impact" else None)
        _log.warning("impact list build failed: %s", type(exc).__name__)
    if _impact_list is not None:
        env["impact_list"] = _impact_list
    _guard(st, plan_ledger.finish_report, st, ctx, env)
    followup = (getattr(self, "_prompt_profile", None) == "gpt6" and not ctx.personal
                and st.codex_home is not None and decision.get("lens") != "author")
    result = _turn_result(ctx, st, decision, env, refs_done, followup=followup)
    rejected = any(isinstance(n, tuple) and n[0] == "created_files_failed" for n in st._answer_notices)
    if not _created_file_rows and (getattr(self, "_extension_output", None) is not None or rejected or st._created_files_failed):
        set_body(env, "指定されたファイルを保存できませんでした。形式・内容と処理状況を確認してください。")
        if env.get("completion") != "stopped":
            env["completion"] = "failed"
    yield {"type": "answer_delta", "text": env["headline"]}  # Codex は一括→フロントで段階表示
    yield result


def _put_answer_refs(ctx, st, decision, env, end) -> bool:
    """一覧に差し替えない本文から出典・主張・照らし合わせを作って env へ置く。作ったら True。
    守ること: 一覧へ差し替える本文からは作らない。"""
    if not st.answer or end["listed"]:
        return False
    sp = st.sp
    _refs = _guard(st, _resolve_answer_refs, ctx, st, decision, env, sp, st._mcp_read_docs, st._mcp_listed_docs, MENTION_MAX)
    if _refs is not None:
        _guard(st, _put_refs_to_env, ctx, st, decision, env, sp, _refs, _guard)
    if st._schema_on:
        _guard(st, _put_claims, ctx, st, decision, env, sp)
        _guard(st, _put_reconciliation, ctx, st, env, sp)
    return True


def _turn_result(ctx, st, decision, env, refs_done: bool = False, *, followup=False) -> dict:
    """仕上げの出口: 打ち切りの内訳の合流・終わり方と共通の注記（`_decide_ending`）・調査の記録・completion を決めて `_result` を作る。
    出典をまだ作っていない本文は、出口で決めた終わり方で一覧にならなければここで作る。
    守ること: 終わり方は出口で決める。"""
    _merge_limits(st, env, st._mcp_error_codes)
    _decide_ending(ctx, st, env)
    if not refs_done:
        _put_answer_refs(ctx, st, decision, env, st._ending)
    _guard(st, _finish_record, st, env)
    _finish_partial_status(ctx, st, env)
    if st._ending["entered"] and not st._ending["user_stopped"] and st._investigation_record_payload:
        from ... import research_resume
        st._investigation_record_payload.setdefault("extras", {})["resume_notes"] = _guard(st, research_resume.notes, st)
    elif followup and st._investigation_record_payload and env.get("completion") == "complete":
        from ... import research_followup
        entries = _guard(st, research_followup.capture, ctx, st)
        if entries is not None:
            st._investigation_record_payload.setdefault("extras", {})["_read_positions"] = entries
    return {"type": "_result", "env": env, "decision": decision,
            "investigation_record": st._investigation_record_payload}


RESUME_RESTARTED_NOTICE = ("前の調査セッションを再開できなかったため、保存済みの会話の履歴から新しく調べ直しました。"
                           "前の調査の途中経過は引き継がれていません。")


def _finish_partial_status(ctx, st, env):
    """回収済みの本文は書き換えず、注記を `answer.notices` へ足し、停止・部分回答の終端を記録して回答の形を確定する（`_turn_result` から呼ぶ）。"""
    if st._invalid_output_events:
        st._answer_notices.append(("invalid_output",
            f"壊れた出力イベント {st._invalid_output_events} 件を解釈できず除外しました（失われた本文の文字数不明）。"))
    for _n in st._answer_notices:
        _kind, _text = _n if isinstance(_n, tuple) else ("answer_recovery", _n)
        add_notice(env, _kind, _text)
    if st._tool_zero_notice:
        add_notice(env, "no_tool_use", NO_TOOL_USE_NOTICE)
    if st._resume_fallback_happened:
        add_notice(env, "resume_restarted", RESUME_RESTARTED_NOTICE)
    if st._codex_stopped_early:
        add_notice(env, "stopped_early", STOPPED_EARLY_NOTICE)
    if st._trimmed:
        env["trimmed"] = [dict(t) for t in st._trimmed]
    if st._ending["user_stopped"]:
        env["_terminal"] = "stopped"
        env["stopped_by_user"] = True
        env["completion"] = "stopped"
        add_notice(env, "stopped", stop_notice(ctx.stop_event))
    elif st._ending["listed"]:
        env["completion"] = "failed"
    elif (st._answer_notices or st._stream_error or st._turn_failed or st._codex_stopped_early
          or st._wall_clock_state["hit"] or st._created_files_failed or st._ending["entered"]
          or st._marp_failed or st._marp_notices
          or (env.get("limits") or {}).get("ledger_incomplete")):
        env["completion"] = "partial" if st.answer else "failed"
    else:
        env["completion"] = "failed" if st._codex_silent_failure else "complete"
    seal(env)
