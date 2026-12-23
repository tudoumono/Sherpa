"""Codex CLI 固有の処理（起動前のファイルの書き込み・codex.log の終了行・usage の反映・CODEX_HOME の後始末）。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import hashlib
import os
import shutil
import time

from .mcp_http_turn import http_config_args, open_turn
from ...mcp_http import endpoint
from ... import mcp_guidance
from ... import answer_kinds, codex_agents_md, codex_skills, image_input, investigation_ledger, mcp_view_record, tool_call_log, tool_names
from ... import depth_profile as depth_profile_mod
from ..base import _log, _log_chat_usage, _log_codex, _node, _usage_meta
from . import direct_fallback, fixed_input, late_schema, personal_tools, sandbox, tool_env
from .activity import exec_failure_counts as _codex_exec_failure_counts
from .activity import summarize_turn as _summarize_codex_activity
from .process import _CONTEXT_WINDOW_EXCEEDED_CODE
from .sandbox import (
    _codex_clean_env,
    _codex_sandbox_enabled,
    _openai_endpoint_kind,
    _web_search_c_args,
    _web_search_endpoint_note,
)
from .structured import _claims_vs_ledger
from .turn_candidates import _pick_structured_claims
from .turn_consts import _OUTPUT_SCHEMA_PATH, _OUTPUT_SCHEMA_PATH_V2, _int_or_none
from ...env_int import env_int
from .usage import CACHE_WRITE_KEY, _resolve_mcp_budget


def log_turn_end(ctx, st, env):
    """サブプロセスの後始末の後に、MCP 呼び出しの計測行と `codex.log` の終了行を 1 ターンにつき 1 回出す（本文・資料名は書かない）。"""
    uid = st.uid
    _mcp_calls = st._mcp_calls
    _event_type_counts = st._event_type_counts
    _schema_v2 = st._schema_v2
    _schema_on = st._schema_on
    _codex_run_started_at = st._codex_run_started_at
    # サブプロセス後始末の直後、以降のどの分岐（schema-era エラーの re-raise・ask_user の早期 return・通常終了）を通っても必ず1回だけ出す（MCP ツールの並走計測・「1実行あたり1行」を保つため早期 return より前に置く）。UI・env には載せない。
    _log.info("codex mcp calls: total=%d max_in_flight=%d conv=%s uid=%s",
              _mcp_calls["total"], _mcp_calls["max_in_flight"], ctx.conversation_id, uid)
    # codex.log 終了行（1実行1回・本文/資料名は書かない）。usage 合計は turn.completed の最新 snapshot（セッション累計であり足し算ではない）。
    _codex_usage_total_tokens = (
        (st.codex_usage.get("input_tokens", 0) + st.codex_usage.get("output_tokens", 0))
        if st.codex_usage else 0)
    # 本文・資料名・秘密は載せない（固定語彙のコードと件数・所要時間だけ）。トークン内訳は `codex_usage`（このターンで確定済みの集計値）をそのまま出す（cached は input に、reasoning_output は output に包含される内訳・二重計上しない）。
    # 調査の方式（計画書の方式は plan・それ以外は off）。台帳の欄（continuations・ledger_unconfirmed・ledger_review_*）は台帳を作らないため 0 のまま残す。
    _ledger_log_state = "plan" if _schema_v2 and st._ledger_style != "json" else "off"
    # claims_downgraded（末尾ログ用）: この行は `if answer:` 分岐（claims 確定）より前に出るため、ここでも `_claims_vs_ledger` を呼んで求める。根拠種別ゲートを経ていない生の confirmed 主張が対象のため、実際に envelope へ適用される件数の上限値になる。
    _claims_for_log = _pick_structured_claims(st) if _schema_on else []
    _, _log_ledger_check = _claims_vs_ledger(
        _claims_for_log,
        investigation_ledger.load_ledger(investigation_ledger.trusted_dir(st)),
        # 「ファイル存在」の基準（`load_ledger` の `manifest=None` だけでは「ファイル無し」と「内容不正」を区別できない）。
        manifest_file_exists=investigation_ledger.manifest_file_exists(st))
    _claims_downgraded_for_log = _log_ledger_check.get("downgraded", 0)
    # exec_failed/sandbox_failed（サンドボックスの実行中検知）。`env["activity"]` は直前の finally ブロックで確定済み（未確定＝要約自体が失敗したターンは `exec_failure_counts(None)` が (0, 0) を返す）。
    _exec_failed_for_log, _sandbox_failed_for_log = (
        _codex_exec_failure_counts(env.get("activity")))
    _log_codex.info(
        "end conv=%s uid=%s returncode=%s thread_id=%s events=%s mcp_calls=%d "
        "usage_tokens=%d input=%d cached_input=%d output=%d "
        "reasoning_output=%d "
        "error_code=%s clipped=%d budget_hit=%s elapsed=%.1fs ledger=%s continuations=0 "
        "ledger_unconfirmed=0 claims_downgraded=%d exec_failed=%d sandbox_failed=%d "
        "ledger_review_attempted=False ledger_review_rounds=0 ledger_review_items_added=0",
        ctx.conversation_id, uid, st.attempt_returncode, st.thread_id, _event_type_counts,
        _mcp_calls["total"], _codex_usage_total_tokens,
        (st.codex_usage.get("input_tokens", 0) if st.codex_usage else 0),
        (st.codex_usage.get("cached_input_tokens", 0) if st.codex_usage else 0),
        (st.codex_usage.get("output_tokens", 0) if st.codex_usage else 0),
        (st.codex_usage.get("reasoning_output_tokens", 0) if st.codex_usage else 0),
        st._turn_failed_code, st._mcp_tool_result_clipped,
        st._turn_failed_code == _CONTEXT_WINDOW_EXCEEDED_CODE,
        time.monotonic() - _codex_run_started_at, _ledger_log_state, _claims_downgraded_for_log,
        _exec_failed_for_log, _sandbox_failed_for_log)
    if _sandbox_failed_for_log:
        # api.log（`_log`＝"sherpa" ロガー）へ一目で気付ける形で残す。本文・資料名は含めない（件数と会話IDのみ）。
        _log.warning(
            "Codex のサンドボックスでコマンドが失敗しています"
            "（make doctor の「Codex のサンドボックス」を確認）conv=%s 回数=%d",
            ctx.conversation_id, _sandbox_failed_for_log)


def apply_codex_usage(ctx, st, env):
    """`turn.completed` の usage（セッション累計）を env へ反映する。resume ターンは前ターンの累計との差分を `env["usage"]` にする。"""
    # turn.completed の usage は Codex CLI の契約でセッション累計（`codex exec resume` は前回までの累計を復元してから加算する）。累計値そのものは env["codex_usage_total"] に必ず残す（次ターンの差分計算の元・usage が取れなければ両方載せない）。resume が効いた（フォールバックしていない）ターンは、前ターンの累計（ctx.codex_usage_prev_total）との差分を answer.usage にする（session_id が今回の resume 先と一致する時だけ。新規セッション・フォールバック・prev 無し・session_id 不一致は累計をそのまま使う）。
    _usage_depth_extra = st._usage_depth_extra
    _turn_t0 = st._turn_t0
    codex_usage = st.codex_usage
    if codex_usage:
        env["codex_usage_total"] = {
            "session_id": st.thread_id,
            "input_tokens": codex_usage.get("input_tokens"),
            "cached_input_tokens": codex_usage.get("cached_input_tokens"),
            "output_tokens": codex_usage.get("output_tokens"),
            "reasoning_output_tokens": codex_usage.get("reasoning_output_tokens"),
        }
        if codex_usage.get(CACHE_WRITE_KEY) is not None:
            env["codex_usage_total"][CACHE_WRITE_KEY] = codex_usage[CACHE_WRITE_KEY]
        _prev_total = ctx.codex_usage_prev_total
        if (st.resume_sid and not st._resume_fallback_happened and _prev_total
                and _prev_total.get("session_id") == st.resume_sid):
            env["usage"] = _usage_meta(
                "codex", codex_usage.get("model"),
                input_tokens=max(0, (codex_usage.get("input_tokens") or 0)
                                 - (_prev_total.get("input_tokens") or 0)),
                cached_input_tokens=max(0, (codex_usage.get("cached_input_tokens") or 0)
                                        - (_prev_total.get("cached_input_tokens") or 0)),
                output_tokens=max(0, (codex_usage.get("output_tokens") or 0)
                                  - (_prev_total.get("output_tokens") or 0)),
                reasoning_output_tokens=max(0, (codex_usage.get("reasoning_output_tokens") or 0)
                                           - (_prev_total.get("reasoning_output_tokens") or 0)),
                # 今回・前ターンのどちらかの累計が不明（None・欠落）なら差分も不明のまま（0 にしない）。
                cache_write_tokens=(
                    None if codex_usage.get(CACHE_WRITE_KEY) is None or _prev_total.get(CACHE_WRITE_KEY) is None
                    else max(0, codex_usage[CACHE_WRITE_KEY] - _prev_total[CACHE_WRITE_KEY])),
                is_local=codex_usage.get("is_local"))
        else:
            env["usage"] = codex_usage
        # 差分計算／累計そのものの両方に同じ深さメタを載せる（`_usage_depth_extra` は `_reason`/`_base_reason` 確定時に計算済み）。
        env["usage"].update(_usage_depth_extra)
        # Codex 経路も `sherpa.usage` ログ 1 行（kind=chat・深さ・推論レベル付き）を出す。
        _log_chat_usage(env["usage"], time.monotonic() - _turn_t0, ctx.world)


RUN_FILES_FAILED_MESSAGE = "調査に必要な手順ファイルを準備できませんでした。今回は実行していません。"
SKILLS_PARTIAL_NOTICE = "資料作成用の手順ファイルを準備できませんでした。ファイルの作成はできない場合があります。"


class RunFilesError(RuntimeError):
    """調査に必要な手順ファイル（AGENTS.md・調査用のスキル）を作業領域に置けなかった（Codex を起動しない）。"""


def write_run_files(self, ctx, st, decision):
    """AGENTS.md・skills・`config.toml` を書く。AGENTS.md と調べる実行のスキルを置けなければ `RunFilesError`（手順なしで Codex を動かさない）。
    素の Codex の資料作成用スキルだけは、置けなくても注記して続ける。設定の書き込みも失敗は例外。Web 検索の制限の注記ノードを出す。
    資料作成用のスキルと AGENTS.md のスライドの箇条は、作ったファイルを残す種類（作成の依頼）のときだけ置く。"""
    _plain = st._plain
    _authoring = answer_kinds.kind(decision["lens"]).keeps_files
    run_dir = st.run_dir
    uid = st.uid
    users_dir = st.users_dir
    codex_home = st.codex_home
    _schema_on = st._schema_on
    _schema_v2 = st._schema_v2
    _direct_read_ok = st._direct_read_ok
    sp = st.sp
    _layer = st._layer
    _reason = st._reason
    _ask_disabled = st._ask_disabled
    _direct_roots = st._direct_roots
    _deny_roots = st._deny_roots
    _sensitive_deny = st._sensitive_deny
    _ollama = self._ollama_base_url is not None
    # plain と個人ファイルだけのターンは investigate-* スキルを置かない。資料作成用（xlsx/docx/pptx/marp）は作成の依頼のときだけ置く。
    try:
        skill_index = codex_skills.deploy_skills(
            run_dir, uid, users_dir, skip_prefix="investigate-" if _plain else None,
            ollama=_ollama, authoring_skills=_authoring)
    except Exception as e:
        _log.warning("skills deploy failed: %s", type(e).__name__)
        if not _plain:
            raise RunFilesError(RUN_FILES_FAILED_MESSAGE) from e
        st._answer_notices.append(("skills_unavailable", SKILLS_PARTIAL_NOTICE))
    try:
        disabled = tuple(sorted(tool_env.disabled_names(self._system_settings)))
        if _plain:
            codex_agents_md.write_agents_md(run_dir, disabled_tools=disabled, plain=True, personal_only=st._personal.only, authoring_request=_authoring,
                                            ollama=_ollama)
        else:
            codex_agents_md.write_agents_md(run_dir, disabled_tools=disabled, output_schema=_schema_on,
                                            direct_read=_direct_read_ok,
                                            output_schema_v2=_schema_v2,
                                            layer=_layer,
                                            ledger_style=st._ledger_style,
                                            personal_tools=st._personal.offered,
                                            image_input=image_input.codex_image_input(
                                                self._system_settings, ollama=_ollama, ollama_url=self._ollama_base_url),
                                            ollama=_ollama, skill_index=skill_index if _ollama else (),
                                            late_schema=st._late_schema, authoring_request=_authoring)
    except Exception as e:
        _log.warning("AGENTS.md write failed: %s", type(e).__name__)
        raise RunFilesError(RUN_FILES_FAILED_MESSAGE) from e
    # 会話ごとの CODEX_HOME は毎ターン再利用するため、前ターンの config.toml（creds を含む）の残骸が無いことを確認してから書く。
    if codex_home is not None:
        try:
            (codex_home / "config.toml").unlink(missing_ok=True)
        except Exception:
            pass
        _http_turn = st._mcp_http if st._direct_fallback else open_turn(ctx, st)
        sandbox._write_codex_authoring_config(
            codex_home, sandbox._kb_roots_for_deny(ctx.world), _reason,
            not st._direct_fallback, ctx.world, sp, self._web_search, _ask_disabled,
            ollama_base_url=self._ollama_base_url, system_settings=self._system_settings,
            direct_read_roots=_direct_roots, sensitive_deny=_sensitive_deny, rules=st._rules,
            deny_roots=_deny_roots,
            mcp_http=_http_turn, tool_tmp=st._tmp)
        # 接続先が Azure 等へリダイレクトされて web_search が強制 OFF になっている時だけ、理由を1回（このターンにつき1回）伝える。Codex(Ollama) 構成は対象外。
        if self._ollama_base_url is None:
            _ws_note = _web_search_endpoint_note(
                self._web_search, _openai_endpoint_kind(self._system_settings),
                self._system_settings)
            if _ws_note:
                yield _node("web_search_endpoint", "think", "Web検索の制限", _ws_note, "done")
    else:
        open_turn(ctx, st)


def release_codex_home(ctx, st, env):
    """利用統計 activity を要約してから、CODEX_HOME を後始末する（永続セッションは `sessions/` を残し、使い捨ては削除）。"""
    codex_home = st.codex_home
    _all_parent_thread_ids = st._all_parent_thread_ids
    _turn_started_wall = st._turn_started_wall
    _activity_settings = st._activity_settings
    # 利用統計 activity の対象親（このターンで使った全ての親・resume 失敗のフォールバックで切り替わった分も含む）。現在の `thread_id` が記録漏れで欠けていない保険としてここでも足す。
    _activity_parent_ids = list(_all_parent_thread_ids)
    if st.thread_id and st.thread_id not in _activity_parent_ids:
        _activity_parent_ids.append(st.thread_id)
    if st.thread_id or _activity_parent_ids:
        # 利用統計 activity: session JSONL（`sessions/**`）は非永続セッションだと直後の rmtree で消えるため、codex_home 削除より前に、同じ fail-open 方針で要約する（読めなくても本体ターンは落とさず、型名/errno だけ warning ログに出す）。settings は開始行の直後で確定済みの値を渡す。prepare/agent はここで初めて確定する。prepare は `ctx.turn_started_mono`／`_agent_start_mono` のどちらかが無ければキー自体を置かない（0埋めしない）。
        try:
            _activity_agent_ms = (
                max(0, round((st._agent_end_mono - st._agent_start_mono) * 1000))
                if (st._agent_start_mono is not None and st._agent_end_mono is not None)
                else 0)
            _activity_phases_ms = {"agent": _activity_agent_ms}
            if ctx.turn_started_mono is not None and st._agent_start_mono is not None:
                _activity_phases_ms["prepare"] = max(
                    0, round((st._agent_start_mono - ctx.turn_started_mono) * 1000))
            env["activity"] = _summarize_codex_activity(
                codex_home, parent_thread_ids=_activity_parent_ids,
                turn_started_wall=_turn_started_wall, settings=_activity_settings,
                phases_ms=_activity_phases_ms)
        except Exception as _act_exc:
            _log.warning("codex activity summarize failed: %s errno=%s",
                        type(_act_exc).__name__, getattr(_act_exc, "errno", None))
    personal_tools.cleanup(st)
    if st._persist_session:
        # セッション実体（`sessions/` の JSONL）は次ターンの resume のために保持する。creds を含む config.toml・`auth.json`（実 `~/.codex/auth.json` への symlink）は毎ターン削除する（次ターンは再作成する）。
        try:
            (codex_home / "config.toml").unlink(missing_ok=True)
        except Exception:
            pass
        try:
            (codex_home / "auth.json").unlink(missing_ok=True)
        except Exception:
            pass
    else:
        # per-request CODEX_HOME（profile＋auth symlink）を後始末する（symlink の指す先は消えない）。
        try:
            shutil.rmtree(codex_home, ignore_errors=True)
        except Exception:
            pass


def resolve_reasoning(self, ctx, st, decision):
    """推論の強さ（minimal は low へ）を決めて `st` へ置く。"""
    _plain = st._plain
    # reasoning=minimal は image_gen/web_search と非互換で API 400 になるため low へ引き上げる。決まった強さを持つ種類（作成）はその強さを使う。
    _fixed = answer_kinds.kind(decision["lens"]).fixed_reasoning
    # 調べる深さ: 決まった強さを持たない種類だけ管理画面の基準値編集（system_settings）を反映する。クイックだけ `codex_reasoning_for` が1段下げ、標準以上と決まった強さは基準値のまま `codex exec` へ渡す。
    _base_reason = (_fixed if _fixed is not None
                   else depth_profile_mod.effective_base(
                       self._system_settings, "codex_reasoning", self._reason))
    # 決まった強さはクイックの1段下げも通さない。素の Codex（plain）は「調べる深さ」を効かせない（基準値のまま）。
    _reason_raw = _base_reason if (_fixed is not None or _plain) else depth_profile_mod.codex_reasoning_for(
        _base_reason, (ctx.scope_meta or {}).get("depth_profile"))
    requested = (ctx.scope_meta or {}).get("reasoning")
    if _fixed is None and requested in depth_profile_mod.CODEX_REASONING_LEVELS:
        _reason_raw = requested
    _reason = "low" if str(_reason_raw).lower() == "minimal" else _reason_raw
    # usage メタへ足す「実際に codex exec へ渡した model_reasoning_effort」（`_reason`）と基準値（minimal→low の丸め前）（`_base_reason`）。一致なら `reasoning_base` は省略する（`usage_reasoning_extras` の契約）。
    _usage_depth_extra = depth_profile_mod.usage_reasoning_extras(
        (ctx.scope_meta or {}).get("depth_profile"), _base_reason, _reason)
    st._reason, st._usage_depth_extra = _reason, _usage_depth_extra


def sandboxed_exec_argv(*, last_message_path, run_dir, model: str, reasoning: str, ephemeral: bool) -> list:
    """サンドボックス有効の `codex exec` の共通の引数（本物のターンと「つながりの確認」の Codex が同じ並びで使う）。
    下調べ役（multi_agent）はモデルの指定に依らず `agents.enabled=false`・`features.multi_agent=false` で常に止める。
    """
    argv = ["codex", "exec", "--json", "--strict-config", "--skip-git-repo-check",
            "-o", str(last_message_path),
            "-C", str(run_dir), "-m", model,
            "-c", f"model_reasoning_effort={reasoning}"]
    argv += ["-c", "agents.enabled=false", "-c", "features.multi_agent=false", "-c", "analytics.enabled=false"]
    if ephemeral:
        argv.append("--ephemeral")
    return argv


def _launch_mcp_env(self, ctx, st) -> dict:
    """MCP サーバーへ渡す env（予算・道具の絞り込み・作業フォルダの置き場・会話とターンの ID）を組む。"""
    _plain = st._plain
    _tmp = st._tmp
    # MCP ツール結果の予算・grep ヒット上限・読み取り窓を親側で1回だけ解決し、子プロセスの env として渡す（`mcp_server.py::_env_budget_bytes` が最優先で読む）。
    _mcp_budget_env: dict[str, str]
    _mcp_budget_env = {**_resolve_mcp_budget(
        self._system_settings, None if _plain else (ctx.scope_meta or {}).get("depth_profile"),
        ollama=self._ollama_base_url is not None),
        **image_input.mcp_env(self._system_settings, ollama=self._ollama_base_url is not None, ollama_url=self._ollama_base_url),
        **tool_names.mcp_env(self._ollama_base_url is not None),
        **mcp_view_record.mcp_env(self._system_settings)}
    # 評価用の計画書方式。標準モードの構造化出力（v2）のときだけ有効（それ以外は常に json＝従来の動作）。
    _style = st._ledger_style
    if _plain:
        # 素の Codex モード・個人ファイルだけのターン: MCP サーバへツールの絞り込みを渡す。台帳のディレクトリ・required_extra は渡さない（台帳ツール自体を出さない）。
        _mcp_budget_env["SHERPA_MCP_TOOLSET"] = personal_tools.toolset(st)
    else:
        # 計画書方式では台帳のツールを公開しない。台帳の置き場はどの方式でも渡さない。
        if getattr(self, "_prompt_profile", None) == "gpt6":
            _mcp_budget_env[mcp_guidance.PROFILE_ENV] = "gpt6"
        if _style != "json":
            _mcp_budget_env["SHERPA_MCP_TOOLSET"] = "plan"
        # 道具が全件の結果を書き出す作業フォルダの `.tmp/`（`graph_impact` の `result_file`）。
        _mcp_budget_env["SHERPA_MCP_TMP_DIR"] = os.path.realpath(_tmp)
    # Sherpa 側の ID（会話・ターン）を MCP サーバーへ渡す。何回目の実行かは `_build_argv` が実行ごとに足す。
    if ctx.conversation_id is not None:
        _mcp_budget_env["SHERPA_MCP_CONVERSATION_ID"] = str(ctx.conversation_id)
    _mcp_budget_env["SHERPA_MCP_TURN_ID"] = st.turn_uid
    return _mcp_budget_env


def _sandboxed_launch(self, ctx, st, last_message_path, mcp_budget_env) -> tuple:
    """サンドボックス有効の起動: CODEX_HOME・呼び出しの記録の置き場・引数・洗った環境変数を決める。戻り値は (codex_home, 引数, 環境変数)。"""
    _tmp = st._tmp
    # permission profile で読取を KB(RO)＋authoring(RW) に封じ込め＋env 洗浄する。CODEX_HOME は authoring の外（workspace 直下・`:root=deny` で shell から不可視）。
    # conversation_id があるターンは会話ごとの固定ディレクトリ（`workspace/.codex-sessions/{cid}`）を CODEX_HOME にして毎ターン再利用する（`sessions/` 配下の JSONL が resume の実体＝finally では削除しない）。無い場合は per-request 使い捨て（実行後 rmtree・`--ephemeral`）。
    # `_safe_persistent_codex_home` は外側で検証済み（ここで再計算しない）。ここに来た時点で `_session_persistence_enabled` かつ `_codex_home_ok` は保証済み。
    if st._session_persistence_enabled:
        codex_home = st._safe_persistent_codex_home
    else:
        _rand = hashlib.sha1(os.urandom(8)).hexdigest()[:12]
        codex_home = st.users_dir / st.uid / "workspace" / f".codexhome-{_rand}"
    mcp_budget_env.update(personal_tools.mcp_env(ctx, st, codex_home))  # 個人ファイルの一覧も呼び出しの記録と同じ codex_home の中
    # 道具の呼び出しの記録の置き場。サンドボックスのシェルから書けない codex_home の中（`:root deny`・ターンごとの名前・終わりに消す）。
    # 守ること: run_dir の中に置かない（シェルが偽の事実の行を書ける）。
    st._call_log_dir = codex_home / f"toolcalls-{st.turn_uid}"
    mcp_budget_env[tool_call_log.ENV_DIR] = str(st._call_log_dir)
    argv_base = sandboxed_exec_argv(
        last_message_path=last_message_path, run_dir=st.run_dir, model=self.model, reasoning=st._reason,
        ephemeral=not st._session_persistence_enabled)
    # `self._openai_api_key` は Codex(OpenAI) 構成で接続先が Azure 等の時だけ `_select_provider` が渡す（それ以外は常に None＝env に渡さない）。
    popen_env = _codex_clean_env(codex_home, _tmp, openai_api_key=self._openai_api_key)
    return codex_home, argv_base, popen_env


def _unsandboxed_launch(self, ctx, st, last_message_path, mcp_budget_env) -> tuple:
    """フォールバック（SHERPA_CODEX_SANDBOX=0）の起動: `-s workspace-write` の引数と、MCP の env を載せた環境変数を決める。戻り値は (引数, 環境変数)。"""
    _tmp = st._tmp
    # フォールバック（SHERPA_CODEX_SANDBOX=0）＝`-s workspace-write`（読取全開・多層防御は OS ユーザ分離に依存）。resume 非対応（常に使い捨て）で、ここで捕捉する thread_id は env に載らない。
    st.resume_sid = None
    argv_base = ["codex", "exec", "--json", "--skip-git-repo-check",
                "--ephemeral", "-o", str(last_message_path),
                "-s", "workspace-write", "-C", str(st.run_dir),
                "-m", self.model, "-c", f"model_reasoning_effort={st._reason}"]
    # このフォールバック経路は常にサンドボックス無効。config.toml を書かないため、ここでも明示的に無効化する。
    argv_base += ["-c", "agents.enabled=false", "-c", "features.multi_agent=false", "-c", "analytics.enabled=false"]
    # `--strict-config` が無い経路（config.toml でなく -c）なので同等をここで足す。
    argv_base += _web_search_c_args(self._web_search, self._system_settings)
    argv_base += sandbox.external_features_c_args()
    argv_base += fixed_input.c_args()
    _personal_env = personal_tools.mcp_env(ctx, st, _tmp)
    # 封じ込めの無い経路（SHERPA_CODEX_SANDBOX=0）はシェルからも書ける＝ターンの作業フォルダの中に置く（親は事実のうち件数だけを取り込む）。
    st._call_log_dir = _tmp / "toolcalls"
    mcp_budget_env[tool_call_log.ENV_DIR] = os.path.realpath(st._call_log_dir)
    # 窓口へは鍵の文脈で渡す（`open_turn` が `mcp_budget_env` から作る）。鍵は `open_turn` が環境変数へ置く。
    mcp_budget_env.update(_personal_env)
    argv_base += http_config_args(endpoint.port_from_env())
    from ... import proxy_bypass
    proxy_bypass.apply()  # 守ること: Codex が窓口（ループバック）へプロキシを通さずにつなぐ
    popen_env = dict(os.environ)
    return argv_base, popen_env


def _apply_output_schema(self, st, argv_base) -> tuple:
    """出力スキーマ（`--output-schema`）を引数へ足す。戻り値は (_schema_on, _schema_v2, _schema_level_effective)。"""
    _plain = st._plain
    # 出力スキーマ: Codex(OpenAI)・Codex(Ollama) とも。`SHERPA_CODEX_OUTPUT_SCHEMA=0` で無効化・`=1` で v1。既定は v2（`claims` 付き）。
    # plain は env の値に関わらず常に 0（平文の回答・`_pick_codex_headline` を使う）。claims の格下げ判定は `_schema_v2` が偽になることで無効になる。
    _schema_level = 0 if _plain else env_int("SHERPA_CODEX_OUTPUT_SCHEMA", 2, 0, 2)
    _schema_on = _schema_level >= 1
    _schema_v2 = _schema_on and _schema_level == 2
    # ログ・利用統計には実際に効いている値を出す。
    _schema_level_effective = 2 if _schema_v2 else (1 if _schema_on else 0)
    if _schema_on:
        argv_base += late_schema.split_schema_args(self, st, [
            "--output-schema", str(_OUTPUT_SCHEMA_PATH_V2 if _schema_v2 else _OUTPUT_SCHEMA_PATH)])
    return _schema_on, _schema_v2, _schema_level_effective


def build_launch(self, ctx, st):
    """`codex exec` の起動引数・環境変数・`-o` の出力先・呼び出しの記録の置き場・出力スキーマを決めて `st` へ置く。"""
    # ① `-o` の出力先 ② MCP へ渡す env ③ 引数と環境変数（サンドボックスの有無で分ける）④ 出力スキーマ
    _tmp = st._tmp
    _last_message_path = _tmp / f"last-message-{hashlib.sha1(os.urandom(8)).hexdigest()[:12]}.txt"
    _mcp_budget_env = _launch_mcp_env(self, ctx, st)
    codex_home = None
    if _codex_sandbox_enabled():
        codex_home, argv_base, popen_env = _sandboxed_launch(self, ctx, st, _last_message_path, _mcp_budget_env)
    else:
        argv_base, popen_env = _unsandboxed_launch(self, ctx, st, _last_message_path, _mcp_budget_env)
    _schema_on, _schema_v2, _schema_level_effective = _apply_output_schema(self, st, argv_base)
    st._last_message_path, st._mcp_budget_env = _last_message_path, _mcp_budget_env
    st.codex_home, st.argv_base, st.popen_env = codex_home, argv_base, popen_env
    st._schema_on, st._schema_v2, st._schema_level_effective = _schema_on, _schema_v2, _schema_level_effective


def log_turn_start(self, ctx, st):
    """開始ログ（`codex.log`）と、利用統計 activity.settings の値を決めて `st` へ置く。"""
    _plain = st._plain
    uid = st.uid
    _schema_level_effective = st._schema_level_effective
    _reason = st._reason
    _mcp_budget_env = st._mcp_budget_env
    _codex_run_started_at = time.monotonic()
    # activity の行の時刻の下限（壁時計）。これより前の行は前のターンの分として数えない。
    _turn_started_wall = time.time()
    _codex_config_kind = "ollama" if self._ollama_base_url is not None \
        else _openai_endpoint_kind(self._system_settings)
    _depth_label = (ctx.scope_meta or {}).get("depth_profile") or "standard"
    # 予算/上限の各値は `_mcp_budget_env`（`_resolve_mcp_budget` が1回だけ解決した実効値）からそのまま読む（ログ用に別計算しない）。`budget_total`／`max_calls`／`window_source`／`window_cli` は行の形（キー名）だけ残し、値は常に "none"（統計側がキー名を読むため）。
    _codex_mode_label = "plain" if _plain and (not st._direct_fallback or sandbox.codex_mode(self._system_settings) == "plain") else "standard"
    _log_codex.info(
        "start conv=%s uid=%s mode=%s config=%s depth=%s "
        "schema_level=%s model=%s reasoning=%s budget_per_result=%s budget_total=%s "
        "max_hits=%s window_cap=%s max_calls=%s window_source=%s window_cli=%s%s",
        ctx.conversation_id, uid, _codex_mode_label, _codex_config_kind,
        _depth_label, _schema_level_effective, self.model, _reason,
        _mcp_budget_env.get("SHERPA_MCP_TOOL_BUDGET_BYTES", "-"),
        "none",
        _mcp_budget_env.get("SHERPA_MCP_TOOL_MAX_HITS", "-"),
        _mcp_budget_env.get("SHERPA_MCP_TOOL_WINDOW_CAP", "-"),
        "none",
        "none",
        "none", " mcp_fallback=direct_read" if st._direct_fallback else "")
    # 利用統計 activity.settings: 開始行と同じ実行時解決済み値をそのまま使う（"-" は取れない値として None）。
    _activity_settings = {
        "provider": "codex", "mode": _codex_mode_label, "config": _codex_config_kind,
        "model": self.model,
        "reasoning": _reason, "depth": _depth_label,
        "schema_level": _schema_level_effective, **({"late_schema": True} if st._late_schema else {}),
        **(direct_fallback.SETTINGS_MARK if st._direct_fallback else {}),
        "budget_per_result": _int_or_none(_mcp_budget_env.get("SHERPA_MCP_TOOL_BUDGET_BYTES")),
        "max_hits": _int_or_none(_mcp_budget_env.get("SHERPA_MCP_TOOL_MAX_HITS")),
        "window_cap": _int_or_none(_mcp_budget_env.get("SHERPA_MCP_TOOL_WINDOW_CAP")),
    }
    st._codex_run_started_at, st._turn_started_wall, st._activity_settings = (
        _codex_run_started_at, _turn_started_wall, _activity_settings)
