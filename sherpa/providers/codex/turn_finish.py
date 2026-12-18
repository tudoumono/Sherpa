"""ターンの終わりの段（作成ファイルの登録・回答の組み立て）。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from ... import agentic_search, answer_kinds, citation_marks, investigation_ledger, tool_call_log, workspace_limits
from ...investigation_record_render import describe_dropped
from ...store.investigation_records import trim_calls
from ... import layer as layer_mod
from ...answer_shape import NO_TOOL_USE_NOTICE, STOPPED_EARLY_NOTICE, add_notice, seal, set_body, stop_notice
from ..base import _evidence_gate_note, _log, _node, _verified_sources
from .citations import (MENTION_MAX, MENTION_SCAN_MAX, extract_doc_tokens, normalize_doc_ref,
                        plausible_doc_tokens, resolve_referenced_docs,
                        resolve_referenced_docs_detail, same_name_ambiguous, scope_name_indexes, screen_by_layer,
                        index_paths, REASON_AMBIGUOUS)
from .call_log import (REFERENCED_DOCS_MAX, call_record_sections, call_stats, found_docs_for_answer,
                       referenced_docs_for_answer)
from .codex_cli import apply_codex_usage, log_turn_end
from .mcp import _apply_codex_neighbors
from .continuation import _pick_codex_headline
from .impact_list import REASON_NO_RECORD, build_impact_list
from .process import _CONTEXT_WINDOW_EXCEEDED_CODE, _masked_run_dir_path, _read_last_message_fallback
from .sandbox import _detect_chrome_path, _marp_bin
from . import answer_body, personal_tools, plan_ledger, write_stage
from .structured import _DEMOTED_CLAIMS_NOTE, _INVALID_CLAIMS_NOTE, split_review_preamble, _apply_codex_evidence_gate, _claims_vs_ledger, verify_reconciliation
from .turn_candidates import _continuation_pending, own_status, _pick_structured_claims, _pick_structured_claims_invalid, _pick_structured_body, _pick_structured_reconciliation
from .turn_consts import (_CREATED_FILES_FAILURE_NOTE, _MARP_FAILURE_NOTE, _SKILLS_BASE,
                          _WALL_CLOCK_LIMIT_NOTE, _WALL_CLOCK_LIST_ONLY_NOTE, _WRITE_STAGE_NOTE)


# 「確認できなかった資料」に載せる件数の上限（超えた分は件数だけ）。
_SOURCES_UNVERIFIED_MAX = 20


# 「使った検索」に数える道具（原本の読み取りと一覧は数えない）。
_SEARCH_TOOL_NAMES = frozenset({"ripgrep_search", "es_search", "glob_search", "graph_neighbors",
                                "graph_resolve", "graph_impact"})


def _count_searches(activity) -> int:
    """利用統計の活動記録（親と子の全エージェント）から、検索の道具の呼出し回数を数える。取れなければ 0。"""
    total = 0
    for agent in (activity or {}).get("agents") or [] if isinstance(activity, dict) else []:
        tools = agent.get("tools") if isinstance(agent, dict) else None
        for name, stats in (tools.items() if isinstance(tools, dict) else []):
            calls = stats.get("calls") if isinstance(stats, dict) else None
            if (isinstance(name, str) and name.split("__")[-1] in _SEARCH_TOOL_NAMES
                    and isinstance(calls, int) and not isinstance(calls, bool)):
                total += calls
    return total


def _new_run_files(run_dir, before) -> list:
    """作業領域（Codex の cwd）に、実行前の一覧 `before` に無い新規ファイルがあれば昇順で返す。`.tmp`・`.agents`・AGENTS.md は対象外（`before` を作る側と対）。"""
    if not run_dir.is_dir():
        return []
    after = {
        p for p in run_dir.rglob("*")
        if p.is_file() and not p.is_symlink()
        and p.relative_to(run_dir) != Path("AGENTS.md")
        and not ({".tmp", ".agents"} & set(p.relative_to(run_dir).parts))
    }
    return sorted(after - before)


# 全件・一覧・影響範囲を求める依頼の言い回し（検索の取りこぼしが答えに効く依頼）。
_EXHAUSTIVE_RE = re.compile(r"全件|全て|すべて|一覧|洗い出|網羅|漏れなく|影響範囲|影響先|どこで使")


def _is_exhaustive_request(message, lens) -> bool:
    """全件・一覧・影響範囲を求める依頼か（影響のレンズ、または依頼文の言い回しで判定する）。"""
    return lens == "impact" or bool(_EXHAUSTIVE_RE.search(message or ""))


# 調査の記録に入れる調査計画書の上限（文字数）。超えた分は切って印を付ける。
_RECORD_PLAN_MAX_CHARS = 400_000


def _count_search_calls(st) -> int | None:
    """Sherpa が取った道具の呼び出しの記録（`st.call_log`）から検索の道具の回数を数える。記録が無ければ None。"""
    merged = st.call_log
    if merged is None or not merged.rows:
        return None
    return sum(1 for r in merged.rows if str(r.get("tool") or "").split("__")[-1] in _SEARCH_TOOL_NAMES)


def _finish_record(st, env) -> None:
    """調査の記録に、計画書の方式なら調査計画書の全文を、どの方式でも道具の打ち切りと調べた量を足す（回答には出さない分）。"""
    plan = st._plan_final if st._ledger_style != "json" else None
    payload = st._investigation_record_payload
    if payload is None and plan is None:
        return
    if payload is None:
        payload = {"complete": False, "manifest": None, "items": {}, "coverage": {}, "reviews": [],
                   "coverage_detail": {}, "extras": {"ledger": "none"}}
        st._investigation_record_payload = payload
    extras = payload.setdefault("extras", {})
    if plan is not None:
        extras["ledger"] = "plan"
        extras["plan"] = plan.text[:_RECORD_PLAN_MAX_CHARS]
        if len(plan.text) > _RECORD_PLAN_MAX_CHARS:
            extras["plan_truncated"] = True
    limits = {k: v for k, v in (env.get("limits") or {}).items() if v}
    if limits:
        extras["limits"] = limits
    effort = (env.get("investigation") or {}).get("effort")
    if effort:
        extras["effort"] = effort
    from ... import investigation_summary
    lines = investigation_summary.record_lines(limits, effort)
    if lines:
        extras["record_lines"] = lines
    if not isinstance(env.get("investigation"), dict):
        env["investigation"] = {"ledger": extras.get("ledger", "none")}


def _question_to_close(ctx, st, env, run_dir, _before_ws_files, _last_message_path):
    """確認で終えるターンの後始末（`-o` の一時ファイルの削除・利用統計・捨てたファイルの件数・計画書の報告）をして、出す確認を返す。"""
    codex_question = st.codex_question
    # `-o` 一時ファイル（last-message-*.txt）の削除を通常経路と同じ best-effort で先に消す（早期 return で .tmp/ に蓄積しないように）。
    try:
        _last_message_path.unlink(missing_ok=True)
    except Exception:
        pass
    # 利用統計 activity: この経路は env/_result を出さないため、finally で確定済みの `env["activity"]` は question イベント経由で運ぶ（運ばないと chat_service の確認カード保存側が source:"none" で作り直す）。
    if env.get("activity") is not None:
        codex_question["activity"] = env["activity"]
    # 確認で終えるターンに作られたファイルは保存しない（作らせない方針）。捨てた件数は確認カードに添える。
    try:
        _discarded_for_question = len(_new_run_files(run_dir, _before_ws_files))
    except OSError:
        _discarded_for_question = 0
    if _discarded_for_question:
        codex_question["discarded_files"] = _discarded_for_question
    plan_ledger.finish_report(st, ctx, env)
    return codex_question


def _record_calls_only(st, env):
    """台帳が無いターンでも、道具の記録があれば調べた経路・見つかった資料だけを調査の記録に残す。"""
    # 台帳が無いターンも、道具の記録があれば調べた経路・見つかった資料だけを調査の記録に残す（台帳の判定・注記・統計には載せない）。
    _calls_only = call_record_sections(st)
    if _calls_only is not None:
        _rec_calls, _rec_dropped = trim_calls(None, {}, {}, [], {}, _calls_only)
        _extras = {"ledger": "none", "calls": _rec_calls}
        if st.call_log is not None and st.call_log.missing:
            _extras["call_log_missing"] = st.call_log.missing
        if _rec_dropped:
            _extras["dropped"] = _rec_dropped
            st._record_notes.append(describe_dropped(_rec_dropped))
        env["investigation"] = {"ledger": "none"}  # 調査の記録のダウンロード導線の印（`recorded`）の置き場
        st._investigation_record_payload = {
            "complete": False, "manifest": None, "items": {}, "coverage": {}, "reviews": [],
            "coverage_detail": {}, "extras": _extras,
        }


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


def _collect_new_files(st, decision, run_dir, _before_ws_files, codex_created_files):
    """run_dir の新規ファイルを作成ファイルに足し（作成の依頼でなければ捨てる）、Marp の原稿をスライドに書き出す。"""
    # `.tmp`（TMPDIR）配下・`.agents`（配備したスキル）配下・ルート直下の AGENTS.md は台帳登録しない（before 側と対）。
    new_authoring = _new_run_files(run_dir, _before_ws_files)
    if not answer_kinds.kind(decision["lens"]).keeps_files and new_authoring:
        # 作成の依頼（画面の「資料を作成」／依頼文が作成と判定）以外では成果物にしない。登録せず、run_dir の削除で一緒に消す。
        _log.info("codex created %d file(s) in a non-authoring turn; discarded",
                  len(new_authoring))
        st._discarded_files = len(new_authoring)
        new_authoring = []
    for fp in new_authoring:
        codex_created_files.append(str(fp))
    # Marp レンダは sandbox の外＝Sherpa 本体が network 隔離（unshare）下で実行する（Codex は .md を書くだけ）。ベストエフォート（fail-open）: 失敗しても .md 自体は台帳登録対象に入っている。
    try:
        from ... import marp_render
        _mds = [p for p in new_authoring if p.suffix == ".md"]
        _marp_failed_formats: list = []
        _rendered = marp_render.render_outputs(
            [p for p in _mds if marp_render.is_marp_markdown(p)],
            marp_bin=_marp_bin(), chrome_path=_detect_chrome_path(),
            theme_dirs=[run_dir / ".agents" / "skills" / "marp" / "themes",
                        _SKILLS_BASE / "marp" / "themes"],
            containment_root=run_dir, failures=_marp_failed_formats)  # 入出力を run_dir 内実体に強制
        codex_created_files.extend(str(p) for p in _rendered)
        st._marp_failed_formats = sorted(set(_marp_failed_formats))
        # marp の原稿があるのに 1 つも書き出せなかった（marp 未導入・全形式の失敗）ときは注記する。
        if any(marp_render.is_marp_markdown(p) for p in _mds) and not _rendered:
            st._marp_failed = True
    except Exception as e:
        st._marp_failed = True
        _log.warning("marp_render: レンダ処理が例外で終了（fail-open）: %s", e)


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


def _plan_report(st, env) -> None:
    """計画書方式のターンで、計画書の要約を `env["investigation"]` に載せる。"""
    if st._ledger_style != "json" and st._investigation_dir is not None:
        env["investigation"] = {**(env.get("investigation") or {}), **plan_ledger.turn_report(st)}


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
    if run_dir.is_dir():
        _guard(st, _collect_new_files, st, decision, run_dir, _before_ws_files, codex_created_files)
    return False


def register_created_files(st):
    """作成されたファイルを `files/` へ移して台帳に登録する（失敗は `st._created_files_failed` に印を残して続行）。"""
    uid, run_dir, ws_files = st.uid, st.run_dir, st.ws_files
    codex_created_files = st.codex_created_files
    _created_file_rows = st._created_file_rows
    try:
        from ... import store as _store
        import datetime as _dt
        import shutil as _shutil
        _ttl_days = workspace_limits.ttl_days()
        _expires = (
            _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=_ttl_days)
            if _ttl_days > 0 else None
        )
        # ws_files が有効（非 symlink）なら files/ に移動して登録する。symlink の場合は登録スキップ（fail-closed）。files/ 移動時に同名ファイルが存在する場合は別名化する（上書き禁止）。
        _dest_dir = ws_files if (ws_files is not None and ws_files.is_dir()) else None
        if _dest_dir is None:
            # symlink or files/ が使えない → fail-closed（登録なし・grep/delete 対象外）。成果物は run_dir に残ったままなので、保存失敗として run_dir を消さず残し、回答へ注記する。
            st._created_files_failed = True
            _log.warning("codex created files could not be registered: files/ unavailable "
                        "(run_dir=%s)", run_dir.name)
        else:
            for _fp in codex_created_files:
                try:
                    _p = Path(_fp)
                    if not _p.is_file():
                        continue
                    _stem, _suf = _p.stem, _p.suffix
                    # 同名回避の名前確定も lock 内で行う（並行 HTTP upload と衝突して live ファイルを move で上書きするのを防ぐ）。候補名ごとに lock を取り、「物理未存在かつ生きた台帳なし」を確認できた名前にだけ move+登録する。
                    _i = 0
                    while _i <= 10000:  # 無限ループ防止
                        _rel = _p.name if _i == 0 else f"{_stem}_{_i}{_suf}"
                        _dst = _dest_dir / _rel
                        with _store.workspace_file_lock(uid, _rel):
                            if _dst.exists() or not _store.no_live_upload_for_path(uid, _rel):
                                _i += 1
                                continue  # この名前は埋まっている → 次 suffix へ
                            _shutil.move(str(_p), str(_dst))
                            try:
                                _data = _dst.read_bytes()
                                _sha = hashlib.sha256(_data).hexdigest()
                                _row = _store.record_workspace_file(
                                    uid, _rel, str(_dst), len(_data), _sha, expires_at=_expires)
                                _created_file_rows.append(_row)  # created_files カード用
                            except Exception:
                                # move は成功したが台帳登録に失敗した場合は、files/ に台帳の無い孤児を残さないよう同じ lock 内で run_dir 側へ戻す（回収は run_dir 保持側の責務に一本化する）。
                                try:
                                    _shutil.move(str(_dst), str(_p))
                                except Exception as _move_back_err:
                                    # 差し戻し（2回目の move）にも失敗した場合は、黙って握り潰さず明示的に記録する。`OSError`/`shutil.Error` は絶対パスを本文に含むため、相対パスと型・errno だけ残す。
                                    st._created_files_failed = True
                                    _log.warning(
                                        "codex created file could not be moved back to "
                                        "run_dir after registration failure (orphaned in "
                                        "files/): %s: type=%s errno=%s",
                                        _masked_run_dir_path(_fp, run_dir),
                                        type(_move_back_err).__name__,
                                        getattr(_move_back_err, "errno", None))
                                raise
                        break
                    else:
                        # 同名回避の候補（`_i` が 10001 通り）をすべて使い切った＝この成果物は保存できていない。
                        st._created_files_failed = True
                        _log.warning("codex created file: no free file name after %d candidates: %s",
                                    _i, _masked_run_dir_path(_fp, run_dir))
                except Exception as e:
                    # 通常の move 失敗も、差し戻し失敗と同じく型と errno だけ記録する（フルパスは出さない）。
                    st._created_files_failed = True
                    _log.warning("codex created file move/registration failed for %s: type=%s errno=%s",
                                _masked_run_dir_path(_fp, run_dir),
                                type(e).__name__, getattr(e, "errno", None))
    except Exception as e:
        # 個別ファイルのループへ入る前の設定段階（store import・_expires 計算等）の失敗。この時点で全件が run_dir に残ったまま。
        st._created_files_failed = True
        _log.warning("codex created files registration setup failed (run_dir=%s): %s",
                    run_dir.name, e)


def _flat_strings(v) -> list[str]:
    """入れ子のリストの中の文字列を順に並べる（「参照した資料:」の行の候補群）。"""
    if isinstance(v, str):
        return [v]
    return [x for item in (v if isinstance(v, (list, tuple)) else []) for x in _flat_strings(item)]


def _is_sensitive_ref(ref: str, world: str) -> bool:
    """資料名の候補が秘匿名の資料を指すか（指す資料が分からなければ候補の名前で判定する）。"""
    from ...ingest import text_kind
    try:
        return text_kind.is_sensitive_doc_id(normalize_doc_ref(ref, world) or ref)
    except ValueError:
        return False


def _verify_listed_docs(listed, seen: set, candidates: list, verified: list, world, sp, layer) -> list:
    """一覧に出た資料のうち参照・精読で扱っていないものだけを確かめ、確かめ済み `verified` に足した一覧を返す（`seen`・`candidates` にも足す）。"""
    new: list[str] = []
    for r in listed:
        if r and r not in seen:
            seen.add(r)
            candidates.append(r)
            new.append(r)
    out = list(verified)
    if new:
        for d in resolve_referenced_docs(new, world, sp, layer)[0]:
            if d not in verified and d not in out:
                out.append(d)
    return out


def _maybe_names(text: str) -> bool:
    """資料の名前やパスが書かれていそうな文か（引用符・かぎ括弧・パスの区切りを含む）。"""
    return bool(text) and any(c in text for c in "`「『/")


def _merge_limits(st, env, _mcp_error_codes):
    """自動継続の回数・グラフと全文検索の縮退・道具の打ち切りの件数を env へ合流させる（通常の仕上げと回収の経路で 1 回だけ）。"""
    if st._limits_merged:
        return
    st._limits_merged = True
    # limits（利用統計「打ち切りの内訳」）: 自動継続はこの `run()` 自身が判定しているためここで数える（`search_truncated`／`tool_result_clipped` は `mcp_server.py` が呼び出しの記録の事実で報告した値、`repeated_tool_call` はまとめた呼び出しの記録から数えた値を下で合流させる）。
    if st._auto_continue_count and isinstance(env, dict):
        env["limits"] = {**(env.get("limits") or {}), "auto_continues": st._auto_continue_count}
    # Codex の結果の印。止めたときの保存・終了理由の分け方が見る。
    if isinstance(env, dict):
        env["codex_result"] = True
    # グラフ・全文検索の縮退（親が検知した世代不一致＋子が呼び出しの記録の事実で報告した障害コード）を1つの印にまとめる。世代不一致が1件でもあれば「再取り込み待ち」を優先する。通知文言・グラフ側の計数は `chat_finalize._finalize`（`_apply_graph_degraded`）が env のこの印から組む。
    if isinstance(env, dict):
        # `env` に既に世代不一致が立っていれば、子の接続断で上書きしない（「再取り込み待ち」を優先する）。
        _era = (st._graph_schema_era_error is not None
                or agentic_search.GRAPH_REINGEST_ERROR_CODE in _mcp_error_codes
                or env.get("graph_degraded") == agentic_search.GRAPH_REINGEST_ERROR_CODE)
        if _era:
            env["graph_degraded"] = agentic_search.GRAPH_REINGEST_ERROR_CODE
        elif "graph_unavailable" in _mcp_error_codes:
            env["graph_degraded"] = "graph_unavailable"
        if any(c in _mcp_error_codes for c in ("es_unavailable", "es_query_failed")):
            env["limits"] = {**(env.get("limits") or {}), "backend_unavailable_fulltext": True}
        # MCP ツール結果のバイト予算（per-call クリップ）を利用統計「打切りの内訳」へ合流させる。
        if st._mcp_tool_result_clipped:
            env["limits"] = {**(env.get("limits") or {}),
                             "tool_result_clipped": (env.get("limits") or {}).get(
                                 "tool_result_clipped", 0) + st._mcp_tool_result_clipped}
        # 同じ道具を同じ引数でもう一度呼んだ回数（まとめた呼び出しの記録の `repeat` から数える）。
        repeated = tool_call_log.repeated_calls(st.call_log) if st.call_log is not None else 0
        if repeated:
            env["limits"] = {**(env.get("limits") or {}), "repeated_tool_call": repeated}
        # `run_tool()` 自身の内部切り詰め（grep ヒット上限・件数上限等）も同じ経路で合流させる（API 経路の `_record_run_tool_limits` と同じ語彙 `search_truncated`）。
        if st._mcp_search_truncated:
            env["limits"] = {**(env.get("limits") or {}),
                             "search_truncated": (env.get("limits") or {}).get(
                                 "search_truncated", 0) + st._mcp_search_truncated}
        # MCP ツール呼び出し回数の上限到達も同じ経路で合流させる（`total_budget_hit` と同じ bool 方式）。
        if st._mcp_tool_calls_exhausted:
            env["limits"] = {**(env.get("limits") or {}), "tool_calls_exhausted": True}


def _apply_turn_meta(ctx, st, decision, env, mcp_neighbors, codex_created_files, _created_file_rows):
    """近傍のカード・利用量・調べた量・セッション id・作成したファイルを env へ載せる。"""
    # troubleshoot は Codex が実際に引いた近傍を UI カードにする（`_gather` 由来を Codex の実調査由来で上書きする）。
    _apply_codex_neighbors(env, mcp_neighbors, decision.get("lens") if decision else None)
    apply_codex_usage(ctx, st, env)
    # 使った検索と読んだ資料の数（取れる範囲）と、調査記録を縮めた旨を調査台帳の欄に添える（「調べた範囲」の素材）。
    if isinstance(env.get("investigation"), dict) and env["investigation"].get("ledger") != "none":
        _searches = _count_search_calls(st)
        env["investigation"]["effort"] = {"searches": _searches if _searches is not None
                                          else _count_searches(env.get("activity")),
                                          "docs_read": len(set(st._mcp_read_docs))}
        if st._record_notes:
            env["investigation"]["record_notes"] = list(st._record_notes)
        if _is_exhaustive_request(ctx.message, (decision or {}).get("lens")):
            env["investigation"]["exhaustive"] = True
    # 捕捉した session/thread id を env に載せる（chat_service が `store.set_session_id` で永続化し次ターンの resume 判定に使う）。ゲートは `_session_persistence_enabled`（conversation_id あり かつ サンドボックス有効）を使う（`SHERPA_CODEX_SANDBOX=0` は使い捨て thread_id のため DB に保存すると次回の resume が必ず失敗する）。
    if st._session_persistence_enabled and st.thread_id:
        env["codex_session_id"] = st.thread_id
    # Codex がファイルを作成した場合は env に記録する（chat_service が contains_personal を立てる）。files/ 外への書き込みも含めて codex_wrote_files フラグを立てる。
    if codex_created_files:
        env["codex_wrote_files"] = [Path(f).name for f in codex_created_files] or True
    # 台帳登録に成功したファイルを UI の「作成したファイル」カード用に env へ載せる（既存の /workspace/files DL API を再利用・rel_path は同名衝突回避後の最終名）。
    if _created_file_rows:
        env["created_files"] = [
            {"name": r["rel_path"], "download_url": f"/workspace/files/{r['id']}/download"}
            for r in _created_file_rows
        ]


@dataclass
class _AnswerRefs:
    """回答の参照の解決の結果（本文・候補・確かめた資料・確かめられなかった資料・本文に名前が出た資料）。"""
    body: str
    ref_candidates: list
    ref_detail: dict
    verified_refs: list
    unverified_refs: list
    sensitive_refs: int
    listed_only_ids: set
    mention_new: list
    mention_unverified: list
    mention_hidden: int
    mention_skipped: int
    layer_out: list
    listed_lines: list  # 回答の「参照した資料:」の欄の行（候補群）だけ。計画書の結論・道具の読みは含めない
    indexes: tuple | None  # （範囲の名前の索引, 層に絞った名前の索引）。作っていなければ None


def _resolve_answer_refs(ctx, st, decision, env, sp, _mcp_read_docs, _mcp_listed_docs) -> _AnswerRefs:
    """回答の「参照した資料:」・計画書の結論・本文に名前が出る資料を集め、確かめた結果を返す。"""
    # 直読した資料は MCP の結果に載らず env["sources"] に反映されない。回答末尾の「参照した資料:」ブロックを解析し、read 系 MCP ツール引数から拾った doc_id（記載漏れの補完・出現順で後ろに合流）と合わせて機械検証（実在・文書種別・scope・秘匿名除外）を通ったものだけを sources の先頭へ足す（`_gather` 由来の既存 sources は後ろに残す・doc_id 重複は除外）。参照ブロックは本文から外す（本文が空になるときだけ外さない）。
    _body, _listed_lines = personal_tools.take_answer_refs(st, env, st.answer)  # 個人ファイルの行は外し、個人の枠へ
    _ref_candidates: list = list(_listed_lines)
    _ref_layer = layer_mod.effective_layer(ctx.scope_meta, decision["lens"])
    # ① 計画書の結論に書かれた資料を参照の候補に足す。② 本文（参照の欄を除く）に名前が出る資料を拾う（資料参照オンの作成以外のターンだけ）。
    # 拾うのは、バッククォート・「」・『』で囲まれた名前と、範囲にある資料のパスとそのまま一致するものだけ。
    _name_idx = None
    _scope_idx: dict = {}
    _layer_out: list = []
    _kind = answer_kinds.kind(decision["lens"])
    _want_mentions = bool(ctx.make_sources) and _kind.cites_sources
    _mention_tokens: list = []
    _conclusion_paths: list = []
    _conc_text = plan_ledger.conclusion_text(st) if _kind.checks_conclusion else ""
    _listed_strs = _flat_strings(_listed_lines)
    _listed_text = "\n".join(_listed_strs)
    _listed_docs = set(_listed_strs) | {d for d in (normalize_doc_ref(x, ctx.world) for x in _listed_strs) if d}
    if _maybe_names(_conc_text) or (_want_mentions and _maybe_names(_body)):
        # パスの照らし合わせは範囲だけで行い（層の外のものは後の層の確かめで分ける）、名前の索引は今回の層に絞る
        _scope_idx, _name_idx = scope_name_indexes(ctx.world, sp, _ref_layer)
        _paths = index_paths(_scope_idx)
        if _want_mentions:
            _mention_tokens = personal_tools.drop_refs(extract_doc_tokens(_body, limit=MENTION_SCAN_MAX, paths=_paths), st)
        # 結論の資料のうち、回答の「参照した資料:」に書かれているものは除く
        _conclusion_paths = [t for t in personal_tools.drop_refs(extract_doc_tokens(_conc_text, limit=MENTION_SCAN_MAX, paths=_paths), st)
                             if t not in _listed_docs and normalize_doc_ref(t, ctx.world) not in _listed_docs]
        _conclusion_paths, _layer_out = screen_by_layer(
            plausible_doc_tokens(_conclusion_paths, _name_idx), ctx.world, _ref_layer)
        _mention_tokens, _mention_layer_out = screen_by_layer(
            plausible_doc_tokens(_mention_tokens, _name_idx), ctx.world, _ref_layer)
        _layer_out += _mention_layer_out
        _ref_candidates += [[[p]] for p in _conclusion_paths]
    _ref_seen: set[str] = set()
    for _r in _mcp_read_docs:
        if _r and _r not in _ref_seen:
            _ref_seen.add(_r)
            _ref_candidates.append(_r)
    # `xlsx_sheets`（シート一覧のみ）の doc_id も参照候補（sources）には合流させる。ただし「参照した資料:」にも書かれておらず本文精読ツール（`_mcp_read_docs`）でも読まれていない doc_id は、根拠ゲート（sources_verified）に数えない。参照ブロック＋本文精読ツールだけで確定する「精読済み」集合を先に確定させ、`xlsx_sheets` を足した後の verified との差分（`_listed_only_ids`）として区別する。
    _ref_detail = personal_tools.drop_shadowed(st, resolve_referenced_docs_detail(
        _ref_candidates, ctx.world, sp, _ref_layer, index=_name_idx))
    _verified_listed, _unverified_refs, _sensitive_refs = (_ref_detail[k] for k in ("verified", "unverified", "hidden"))
    _verified_before_listed = set(_verified_listed)
    _verified_refs = _verify_listed_docs(_mcp_listed_docs, _ref_seen, _ref_candidates, _verified_listed,
                                         ctx.world, sp, _ref_layer)
    _listed_only_ids = set(_verified_refs) - _verified_before_listed
    # 本文に名前が出る資料: 参照に載った資料と同じ名前のものは除き、残りを同じ確かめにかける。通ったもので参照に無いものは「本文で名前が出た資料」として足す（根拠の区分には数えない）。
    _mention_new: list[str] = []
    _mention_unverified: list = []
    _mention_hidden = 0
    _verified_set = set(_verified_refs)
    _layer_out = [r for r in _layer_out if r["path"] not in _verified_set]
    _ref_names = {d.rsplit("/", 1)[-1] for d in _verified_refs}
    # 「参照した資料:」に挙げて確かめられなかった資料も、本文の候補から先に除く（同じ資料を二度数えない）
    _listed_failed = {r.get("path") for r in _unverified_refs if isinstance(r, dict)}
    _mention_tokens = [t for t in _mention_tokens
                       if t not in _verified_set and ("/" in t or t not in _ref_names)
                       and t not in _listed_failed and normalize_doc_ref(t, ctx.world) not in _listed_failed
                       and not (t in _listed_text and _is_sensitive_ref(t, ctx.world))]
    # 確かめるのは先頭の MENTION_MAX 件まで。残りは「確認できなかった資料」の件数に入れる
    _mention_skipped = max(0, len(_mention_tokens) - MENTION_MAX)
    _mention_tokens = _mention_tokens[:MENTION_MAX]
    # ファイル名だけの候補は、範囲で同じ名前が 2 つ以上あれば（資料フォルダ直下の同名を含む）どれにも当てない
    _same_name = [t for t in _mention_tokens if same_name_ambiguous(t, _scope_idx)]
    _mention_tokens = [t for t in _mention_tokens if t not in _same_name]
    if _mention_tokens:
        _m_detail = personal_tools.drop_shadowed(st, resolve_referenced_docs_detail(
            [[[t]] for t in _mention_tokens], ctx.world, sp, _ref_layer, index=_name_idx))
        _mention_new = [d for d in _m_detail["verified"] if d not in _verified_set]
        _mention_unverified, _mention_hidden = _m_detail["unverified"], _m_detail["hidden"]
    _mention_unverified = list(_mention_unverified) + [{"path": t, "reason": REASON_AMBIGUOUS} for t in _same_name]
    return _AnswerRefs(_body, _ref_candidates, _ref_detail, _verified_refs, _unverified_refs, _sensitive_refs,
                       _listed_only_ids, _mention_new, _mention_unverified, _mention_hidden, _mention_skipped,
                       _layer_out, list(_listed_lines), (_scope_idx, _name_idx) if _name_idx is not None else None)


def _put_refs_to_env(ctx, st, decision, env, sp, refs: _AnswerRefs):
    """確かめた参照から出典・参照した資料・見つかった資料・確認できなかった資料の欄を env へ置き、本文から参照の欄を外す。"""
    _body, _ref_candidates, _ref_detail = refs.body, refs.ref_candidates, refs.ref_detail
    _verified_refs, _unverified_refs, _sensitive_refs = refs.verified_refs, refs.unverified_refs, refs.sensitive_refs
    _listed_only_ids, _mention_new, _mention_unverified = refs.listed_only_ids, refs.mention_new, refs.mention_unverified
    _mention_hidden, _mention_skipped, _layer_out = refs.mention_hidden, refs.mention_skipped, refs.layer_out
    _ref_ids: set = set()
    _ref_sources: list = []
    if _verified_refs and ctx.make_sources:
        _ref_sources, _ = _verified_sources(ctx.make_sources, set(_verified_refs), ctx.world, sp)
        # 参照ブロックの記載順（→ MCP 引数の順）に並べ直し、既存（`_gather` 由来）と重複する資料は先頭側（参照した資料）を残す。
        _order = {d: i for i, d in enumerate(_verified_refs)}
        _ref_sources = sorted(_ref_sources, key=lambda s: _order.get(s.get("doc_id"), len(_order)))
        _ref_ids = {s.get("doc_id") for s in _ref_sources}
    _mention_sources: list = []
    if _mention_new and ctx.make_sources:
        _mention_sources, _ = _verified_sources(ctx.make_sources, set(_mention_new), ctx.world, sp)
        _order = {d: i for i, d in enumerate(_mention_new)}
        _mention_sources = sorted((s for s in _mention_sources if s.get("doc_id") not in _ref_ids),
                                  key=lambda s: _order.get(s.get("doc_id"), len(_order)))
    if _ref_sources or _mention_sources:
        _all_ids = _ref_ids | {s.get("doc_id") for s in _mention_sources}
        env["sources"] = _ref_sources + _mention_sources + [s for s in (env.get("sources") or [])
                                                           if s.get("doc_id") not in _all_ids]
    if _verified_refs and ctx.make_sources:
        # 実際に開いて根拠にした資料＝API 経路の「精読済み」と同じ意味＝出典の 2 区分（根拠／参考）に載せる。`xlsx_sheets` だけで到達した doc_id（`_listed_only_ids`）と、本文で触れただけの資料は除く。
        env["sources_verified"] = sorted(_ref_ids - _listed_only_ids)
    # 出典の記録（本文の印と取得の記録の照らし合わせ）。資料参照がオンの作成以外のターンだけ。出典・根拠は変えない。
    if ctx.make_sources and answer_kinds.kind(decision["lens"]).cites_sources:
        _cit = citation_marks.for_turn(ctx, st, layer_mod.effective_layer(ctx.scope_meta, decision["lens"]), _body,
                                       refs.listed_lines, _pick_structured_claims(st), known=_ref_detail["mappings"],
                                       indexes=refs.indexes)
        if _cit is not None:
            env["citations"] = _cit
    env["codex_referenced_docs"] = {"listed": len(_ref_candidates), "verified": len(_verified_refs)}
    if _ref_detail["mappings"]:  # 参照行の対応付け（入力・資料 ID・分類）。評価で分類ごとに数える
        env["codex_reference_resolution"] = _ref_detail["mappings"][:_SOURCES_UNVERIFIED_MAX * 5]
    # 新しい形の「参照した資料」（資料ごとの開いた行の範囲）。資料参照がオンの作成以外のターンだけ・0 件でも欄を入れる。本文で触れただけの資料は `mentioned_only` を付けて後ろに足す。
    if ctx.make_sources and answer_kinds.kind(decision["lens"]).cites_sources:
        _ref_rows, _ref_more = referenced_docs_for_answer(st, _verified_refs)
        if _mention_new:
            _m_rows, _m_more = referenced_docs_for_answer(st, _mention_new)
            _all_rows = _ref_rows + [{**r, "mentioned_only": True} for r in _m_rows]
            _ref_more += _m_more + max(0, len(_all_rows) - REFERENCED_DOCS_MAX)
            _ref_rows = _all_rows[:REFERENCED_DOCS_MAX]
        env["referenced_docs"] = _ref_rows
        if _ref_more:
            env["referenced_docs_more"] = _ref_more
    # 検索で見つかったが Sherpa の読み取り道具で開かれず「参照した資料」にも無い資料（秘匿の資料名は件数）。
    _found, _found_hidden, _found_more = found_docs_for_answer(st, [_verified_refs, _ref_candidates, _mention_new])
    if _found:
        env["found_docs"] = _found
    if _found_hidden:
        env["found_docs_hidden"] = _found_hidden
    if _found_more:
        env["found_docs_more"] = _found_more
    # 「参照した資料」の行・本文に名前が出た資料のうち検証を通らなかったもの（理由つき・自由な文や解釈できない行だけ件数）。注記は「参照した資料」の行の分だけ数える。
    _unverified_total = len(_unverified_refs) + _sensitive_refs
    _unverified_rows = list(_unverified_refs)
    for _r in personal_tools.drop_unverified(st, _layer_out + _mention_unverified):
        if _r not in _unverified_rows:
            _unverified_rows.append(_r)
    _hidden_total = _sensitive_refs + _mention_hidden
    if _unverified_rows or _hidden_total or _mention_skipped:
        env["sources_unverified"] = _unverified_rows[:_SOURCES_UNVERIFIED_MAX]
        if _hidden_total:
            env["sources_unverified_hidden"] = _hidden_total
        _more = max(0, len(_unverified_rows) - _SOURCES_UNVERIFIED_MAX) + _mention_skipped
        if _more:
            env["sources_unverified_more"] = _more
    if _unverified_total:
        add_notice(env, "sources_unverified",
                   f"回答が出典として挙げた資料のうち {_unverified_total} 件は、確認できなかったため出典に載せていません"
                   "（出典の欄の下の「確認できなかった資料」を参照）"
                   + ("。名前を表示できない資料があります。" if _sensitive_refs else "。"))
    env["headline"] = _body if _body.strip() else st.answer  # 参照の欄は本文から外す（空本文には差し替えない）


def _put_claims(ctx, st, decision, env, sp):
    """出力スキーマの主張に根拠種別のゲートと台帳の突き合わせをかけ、env へ置いて注記を足す。"""
    # v2 のときだけ主張配列を持つ（v1 は常に空リスト）。区分と理由コードを envelope にも載せる（共有・監査で消えないよう `sherpa/store/shares.py::_safe_claim` が既知フィールドのみで再構築する）。
    _claims = _pick_structured_claims(st)
    _claims_invalid = _pick_structured_claims_invalid(st)
    # 正当な 0 件（挨拶など）は何も付けない。不正で除かれた主張があったターンは、残りの主張を通常どおり検証し、件数を残して注記する。
    if _claims or _claims_invalid:
        # API 経路と同じ最終ゲートを Codex にも掛ける。確定主張のうち必須の根拠種別を欠くものを推定へ格下げし、ターン単位の不足を headline 冒頭に前置する（本文は書き換えない・作成系は成果物の中身に混ざるため注記を出さない）。
        _claims, _gate_meta, _gate_missing, _gate_unavailable = _apply_codex_evidence_gate(
            _claims, lens=decision["lens"], world=ctx.world, scope_paths=sp,
            layer=layer_mod.effective_layer(ctx.scope_meta, decision["lens"]),
            personal_read=bool(st._personal.read_rels))
        # 台帳突合（claims は台帳からの投影）は根拠種別ゲートの後に適用する（両方の格下げが独立に効く）。
        _claims_ledger_check = {}
        if st._ledger_style == "json":
            _claims, _claims_ledger_check = _claims_vs_ledger(
                _claims,
                investigation_ledger.load_ledger(investigation_ledger.trusted_dir(st)),
                manifest_file_exists=investigation_ledger.manifest_file_exists(st))
        env.setdefault("data", {})["claims"] = _claims
        env["data"]["evidence_gate"] = _gate_meta
        if _claims_invalid:
            env["data"]["claims_invalid"] = _claims_invalid
        if st._investigation_verdict is not None:
            env["investigation"]["claims_check"] = _claims_ledger_check
        _omitted = _claims_ledger_check.get("omitted_items") or []
        _omitted_hidden = _claims_ledger_check.get("omitted_hidden", 0)
        # 形式不正で除いた主張が項目を指していた可能性があるターンは数えない。
        if (_omitted or _omitted_hidden) and not _claims_invalid and st._investigation_verdict is not None:
            env["investigation"]["omitted_items"] = _omitted
            if _omitted_hidden:
                env["investigation"]["omitted_hidden"] = _omitted_hidden
            add_notice(env, "claims_omitted",
                       f"調べたが回答に入っていない項目が {len(_omitted) + _omitted_hidden} 件あります。")
        env["limits"] = {**(env.get("limits") or {}),
                         "claims_unmatched": _claims_ledger_check.get("downgraded", 0) > 0}
        if answer_kinds.kind(decision["lens"]).checks_conclusion:
            _gate_note = _evidence_gate_note(_gate_missing, ())  # ソースが範囲に無い旨は `scope_no_source` の注記で出す
            # 種別ゲート・台帳突合のどちらかで confirmed が1件でも格下げされたら同じ注記を出す（二重には付けない・`_gate_missing` があるターンは既に注記が格下げを示唆しているため重ねない）。
            _any_claims_demoted = (
                _gate_meta["demoted"] > 0
                or _claims_ledger_check.get("downgraded", 0) > 0)
            if not _gate_missing and _any_claims_demoted:
                _gate_note = _DEMOTED_CLAIMS_NOTE + _gate_note
            if _claims_invalid:
                _gate_note = _INVALID_CLAIMS_NOTE + _gate_note
            if _gate_note:
                add_notice(env, "evidence_gate", _gate_note)


def _put_reconciliation(ctx, st, env, sp):
    """出力スキーマの照らし合わせの表を env へ置き、注記を足す。"""
    # 設計書とソースの照らし合わせ: 根拠の参照を検証した行だけを表に出す（落とした・未確認に下げた件数は注記で伝える）。
    _recon_rows, _recon_invalid = _pick_structured_reconciliation(st)
    if _recon_rows:
        _recon_rows, _recon_meta = verify_reconciliation(_recon_rows, ctx.world, sp)
        env.setdefault("data", {})["reconciliation"] = _recon_rows
        if _recon_meta["unverified"]:
            add_notice(env, "reconciliation_unverified",
                       f"設計書とソースの照らし合わせのうち {_recon_meta['unverified']} 件は、根拠の資料か、その中の位置を確かめられなかったため「未確認」にしています。")
        if _recon_meta["more"]:
            add_notice(env, "reconciliation_more",
                       f"設計書とソースの照らし合わせは件数が多いため、{_recon_meta['more']} 件を表に出していません。")
    if _recon_invalid:
        add_notice(env, "reconciliation_invalid",
                   f"設計書とソースの照らし合わせのうち {_recon_invalid} 件は形式が不正で、表に出せませんでした。")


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
    _put_common_notices(st, env)


def _put_common_notices(st, env):
    """どの分岐で本文を決めたターンにも付ける注記（ソースの無い範囲・文脈あふれ・捨てたファイル・スライド・記録・保存・時間の上限）を足す。"""
    # 範囲にソースが無い（または探す対象が資料だけ）ときは、止めず・格下げせず、必ずこの注記を出す。
    _no_source_text = _scope_no_source_notice(st._scope_source_state, st._layer)
    if _no_source_text:
        add_notice(env, "scope_no_source", _no_source_text)
    _put_overflow(st, env, st._ending["listed"])
    if st._discarded_files:
        add_notice(env, "files_discarded",
                   f"資料の作成を求められていない依頼のため、AI が作ったファイル {st._discarded_files} 件は保存していません。"
                   "ファイルが必要なときは「資料を作成」から依頼してください。")
    if st._marp_failed or st._marp_failed_formats:
        _fmts = "・".join(f.upper() for f in st._marp_failed_formats)
        add_notice(env, "marp_failed", _MARP_FAILURE_NOTE
                   if st._marp_failed and not _fmts else
                   f"スライドの書き出しのうち {_fmts} への変換に失敗しました。できた形式と Markdown の原稿は保存しています。")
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
    result = _turn_result(ctx, st, decision, env, refs_done)
    yield {"type": "answer_delta", "text": env["headline"]}  # Codex は一括→フロントで段階表示
    yield result


def _put_answer_refs(ctx, st, decision, env, end) -> bool:
    """一覧に差し替えない本文から出典・主張・照らし合わせを作って env へ置く。作ったら True。
    守ること: 一覧へ差し替える本文からは作らない。"""
    if not st.answer or end["listed"]:
        return False
    sp = st.sp
    _refs = _guard(st, _resolve_answer_refs, ctx, st, decision, env, sp, st._mcp_read_docs, st._mcp_listed_docs)
    if _refs is not None:
        _guard(st, _put_refs_to_env, ctx, st, decision, env, sp, _refs)
    if st._schema_on:
        _guard(st, _put_claims, ctx, st, decision, env, sp)
        _guard(st, _put_reconciliation, ctx, st, env, sp)
    return True


def _turn_result(ctx, st, decision, env, refs_done: bool = False) -> dict:
    """仕上げの出口: 打ち切りの内訳の合流・終わり方と共通の注記（`_decide_ending`）・調査の記録・completion を決めて `_result` を作る。
    出典をまだ作っていない本文は、出口で決めた終わり方で一覧にならなければここで作る。
    守ること: 終わり方は出口で決める。"""
    _merge_limits(st, env, st._mcp_error_codes)
    _decide_ending(ctx, st, env)
    if not refs_done:
        _put_answer_refs(ctx, st, decision, env, st._ending)
    _guard(st, _finish_record, st, env)
    _finish_partial_status(ctx, st, env)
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
          or (env.get("limits") or {}).get("ledger_incomplete")):
        env["completion"] = "partial" if st.answer else "failed"
    else:
        env["completion"] = "failed" if st._codex_silent_failure else "complete"
    seal(env)
