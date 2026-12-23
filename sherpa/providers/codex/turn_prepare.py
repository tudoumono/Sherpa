"""ターンの準備の段: 会話ロックと永続 CODEX_HOME の確認（`enter_conversation`）・起動準備（`prepare_run`）。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import os
import shutil
import threading
from pathlib import Path

from ... import path_rules, scope_sel
from ... import layer as layer_mod
from ..base import _log, _node, _scope_evidence_kinds
from .codex_cli import build_launch, log_turn_start, resolve_reasoning
from . import direct_fallback, personal_tools, sandbox, plan_ledger
from ...env_int import env_int
from .sandbox import (
    _codex_sandbox_enabled,
    _direct_read_roots,
    _safe_codex_sessions_home,
    _venv_root,
)


# 永続 CODEX_HOME（`.codex-sessions/{conversation_id}`）は同一会話の複数ターンが同じ固定パスを共有するため、同一会話の2実行が重なると config.toml の再作成や session JSONL への書込、終了時の削除が競合する。
# conversation_id をキーにした非ブロッキング lock で、同一会話の永続 CODEX_HOME を使う実行だけを直列化する（別会話・非永続セッションは対象外）。
_CONVERSATION_LOCKS: dict = {}
_CONVERSATION_LOCKS_GUARD = threading.Lock()


def _conversation_lock(conversation_id) -> threading.Lock:
    with _CONVERSATION_LOCKS_GUARD:
        lk = _CONVERSATION_LOCKS.get(conversation_id)
        if lk is None:
            lk = _CONVERSATION_LOCKS[conversation_id] = threading.Lock()
        return lk


def enter_conversation(self, ctx, st, decision):
    """会話単位の lock を取り、永続 CODEX_HOME の安全を確認する。同一会話の別の回答が実行中なら、その旨を返して True（終了）を返す。"""
    uid = st.uid
    users_dir = st.users_dir
    # 会話継続（Codex ネイティブ resume）: conversation_id があるターンだけセッションを永続化する。conversation_id 無しの直接呼出しは per-request 使い捨て CODEX_HOME＋`--ephemeral`。
    st._persist_session = ctx.conversation_id is not None
    st.resume_sid = ctx.codex_session_id if st._persist_session else None
    st.thread_id = None  # 捕捉した Codex session/thread id（`_session_persistence_enabled` のときだけ env に載せる）
    # `SHERPA_CODEX_SANDBOX=0` は常に `--ephemeral` で resume 不能のため、DB へ永続化してよいかはこの専用フラグで判定する。
    st._session_persistence_enabled = st._persist_session and _codex_sandbox_enabled()
    # 永続 CODEX_HOME を使う実行だけ、同一会話単位で非ブロッキング lock を取る。会話の削除は、終わっていないターンがある間は DB の側で断られる（`store.delete_conversation`）。`.codex-sessions/{cid}` の mkdir や会話の生存確認はロック取得後に行う。
    st._conv_lock = _conversation_lock(ctx.conversation_id) if st._session_persistence_enabled else None
    if st._conv_lock is not None:
        st._conv_lock_acquired = st._conv_lock.acquire(blocking=False)
    if st._conv_lock is not None and not st._conv_lock_acquired:
        msg = "この会話の別の回答を実行中です。終わってからもう一度お試しください。"
        yield _node("codex", "think", "Codex が調べる",
                   "（この会話の別の回答を実行中のため今回は実行しません）", "done")
        yield {"type": "answer_delta", "text": msg}
        sm = layer_mod.scope_with_layer(ctx.scope_meta, world=ctx.world, lens=decision["lens"])
        sm["source"] = "busy"
        env = {"lens": decision["lens"], "headline": msg, "summary": {"total": 0},
              "data": {}, "sources": [], "busy": True, "scope": sm}
        yield {"type": "_result", "env": env,
              "decision": {"lens": decision["lens"], "input": ctx.message,
                          "reason": "同一会話の Codex 実行が進行中"}}
        return True
    # 永続 CODEX_HOME（`.codex-sessions/{cid}`）は固定パスのため、symlink を事前に仕込まれると封じ込めが崩れる。`ws_authoring` と同じ fail-closed 契約で、安全確認できなければ Codex を起動しない（決定的回答へ）。
    # ロック取得後に会話の生存（所有 DB 行）も再確認する（削除済みなら mkdir せず実行しない）。DB 到達不可はこの確認の対象外（fail-open）。
    st._safe_persistent_codex_home = None
    st._codex_home_ok = True
    if st._session_persistence_enabled:
        from ... import store as _store
        try:
            _conv_alive = _store.owns_conversation(uid, ctx.conversation_id)
        except Exception:
            _conv_alive = True
        if not _conv_alive:
            st._codex_home_ok = False
        else:
            st._safe_persistent_codex_home = _safe_codex_sessions_home(users_dir, uid, ctx.conversation_id)
            st._codex_home_ok = st._safe_persistent_codex_home is not None
    st._auto_continue_count = 0  # Codex を起動しない経路でも参照するため起動条件の外で初期化
    return False


def _direct_read_plan(ctx, st, sp) -> tuple:
    """原本直読の `(read root, 明示 deny の root, 秘匿・範囲外の deny, 直読の可否)` を決め、管理者の優先・除外を `st._rules` に置く。
    資料フォルダの root が決まらない・秘匿の列挙に失敗（RuntimeError）したら直読不可に揃える。個人ファイルだけのターンは資料フォルダを読ませない（root ごと deny・規則は空）。"""
    try:
        _base_roots, _roots_ok = _direct_read_roots(ctx.world), True
    except RuntimeError as e:
        _log.warning("codex direct read disabled: %s", e)
        _base_roots, _roots_ok = sandbox._kb_roots_for_deny(ctx.world), False
    if st._personal.only:
        st._rules = path_rules.EMPTY
        return [], _base_roots, [], False
    if not _roots_ok:
        st._rules = path_rules.rules_for(ctx.world)
        return [], _base_roots, [], False
    try:
        st._rules = _rules = path_rules.rules_for(ctx.world)  # この依頼の間は、この規則だけを使う（deny・strict の判定・MCP の子へ渡す env）。読めなければ直読みを止める
        return _base_roots, [], sandbox.turn_deny(ctx.world, _base_roots, sp, _venv_root(), _rules), True
    except RuntimeError as e:
        _log.warning("codex direct read disabled: %s", e)
        return [], _base_roots, [], False


def _not_run_result(ctx, decision, msg, node_detail, reason):
    """Codex を起動せずに終えるターンの、ノード・本文・結果の 3 イベントを出す。"""
    yield _node("codex", "think", "Codex が調べる", node_detail, "done")
    yield {"type": "answer_delta", "text": msg}
    env = {"lens": decision["lens"], "headline": msg, "summary": {"total": 0},
          "data": {}, "sources": [],
          "agentic_failure": "error",  # 実行していないターン＝完了として数えない
          "scope": layer_mod.scope_with_layer(ctx.scope_meta, world=ctx.world,
                                              lens=decision["lens"])}
    yield {"type": "_result", "env": env,
          "decision": {"lens": decision["lens"], "input": ctx.message, "reason": reason}}


def _workspace_snapshot(users_dir, uid, run_dir) -> tuple:
    """個人ファイルの置き場 `files/` を用意し（symlink なら None）、実行前の run_dir のファイル一覧と組で返す。"""
    # authoring/ = Codex の書込先（cwd）。files/ = ユーザーアップロード（cwd 外・シェルから隔離・個人ファイルの道具だけが開く）。files/ の symlink は道具の準備（`personal_tools.prepare`）でも拒む。
    ws_files = users_dir / uid / "workspace" / "files"
    if ws_files.is_symlink():
        ws_files = None  # type: ignore[assignment]
    else:
        ws_files.mkdir(parents=True, exist_ok=True)
    # 実行前の run_dir スナップショット（新規ファイル検出用）。
    _before_ws_files: set = set()
    if run_dir.is_dir():
        # `.agents`（配備したスキル）配下・ルート直下の AGENTS.md は台帳登録スキャン対象外にする（AGENTS.md は write_agents_md() が毎回書くため、除外しないと毎回新規ファイルとして登録される）。
        _before_ws_files = {
            p for p in run_dir.rglob("*")
            if p.is_file() and not p.is_symlink()
            and p.relative_to(run_dir) != Path("AGENTS.md")
            and not ({".tmp", ".agents"} & set(p.relative_to(run_dir).parts))
        }
    return ws_files, _before_ws_files


def _reset_tmp(st, run_dir):
    """run_dir の `.tmp` を作り直し、調査計画書の置き場（`investigation/`）を用意する。"""
    # `--ephemeral`（セッションをディスクに残さない）と `-o`（最終メッセージのファイル出力＝JSON 抽出が空だった時の保険）は sandbox/fallback どちらでも共通。`.tmp/` は台帳登録スキャンから除外済み。
    # run_dir は実行ごとの新規作成（`mkdir(exist_ok=False)`）のため前ターンの残存はなく、symlink にすり替わっていた場合は rmtree が例外を送出する（fail-closed のまま残す）。
    _tmp = run_dir / ".tmp"
    if _tmp.exists() or _tmp.is_symlink():
        shutil.rmtree(_tmp)
    _tmp.mkdir(parents=True, exist_ok=True)
    st._tmp = _tmp
    # 調査計画書の置き場。`.tmp` と同じく成果物登録スキャンの対象外。
    st._investigation_dir = _tmp / "investigation"
    st._investigation_dir.mkdir(parents=True, exist_ok=True)
    st._investigation_dir_real = os.path.realpath(st._investigation_dir)
    return _tmp


def _scope_source_state(world: str, scope_paths, layer) -> str:
    """範囲のソースの有無（探す対象＝層には依存しない）。`present`（ある）／`absent`（走査できてソースが無い）／`unknown`（走査の失敗・判定不能）。"""
    scope_kinds = _scope_evidence_kinds(world, scope_paths, layer)
    if scope_kinds is None:
        return "unknown"
    return "present" if "source" in scope_kinds[0] else "absent"


def prepare_run(self, ctx, st, decision):
    """Codex を起動する準備: 層・直読の可否の確認（失敗は正直に伝えて True＝終了）・作業領域・推論の設定・プロンプト・起動引数・開始ログ。"""
    _plain = st._plain
    st._ledger_style = plan_ledger.effective_style(
        plain=_plain, schema_level=env_int("SHERPA_CODEX_OUTPUT_SCHEMA", 2, 0, 2))
    uid = st.uid
    users_dir = st.users_dir
    run_dir = st.run_dir
    st._agent_partial = ""
    # stream 読取が途中例外で終わったか。例外時は完全版が入り得る `-o` 最終メッセージファイルを先に試す。
    st._stream_error = False
    # 出力スキーマ有効時（`_schema_on`）だけ使う状態: `_latest_structured` は最新 attempt の最終出力の検証結果（合格した dict・不合格/欠落は None）。`_structured_answers` は attempt をまたいで合格した dict を積む。
    st._latest_structured = None
    # 受理しないと決めた final は、見出し/主張候補として拾わない。`_structured_answers[:_structured_answers_valid_from]` は拒否済み扱いで、`_pick_structured_body`/`_pick_structured_claims` はこの境界より後だけを走査する。
    st._structured_answers_valid_from = 0
    sp = scope_sel.from_meta(ctx.scope_meta)
    # Codex 自身の追加探索（MCP／直接grep）への層フィルタは qa レンズだけに渡す。author・impact/troubleshoot は対象外。
    _layer = (ctx.scope_meta or {}).get("layer") if decision["lens"] == "qa" else None
    st.sp, st._layer = sp, _layer
    # 範囲のソースの有無はターンの最初に1回だけ決める（回答の注記・AGENTS.md へ同じ値を渡す）。plain は計算しない。
    if not _plain:
        st._scope_source_state = _scope_source_state(ctx.world, sp, _layer)
    _layer_restricted = _layer not in (None, "both")
    # 層のフィルタは MCP ツール側（run_tool）だけが担う。sandbox 無効の構成では層の指定をツールに渡す経路が無いため、黙って無視せず実行前に正直に失敗する。
    _layer_enforcement_ready = _codex_sandbox_enabled()
    if _layer_restricted and not _layer_enforcement_ready:
        # 黙って層を無視した回答を返さず、実行せず正直に失敗を伝える（Codex CLI は起動しない）。利用者向け文言は専門用語ゼロ（MCP/sandbox を出さない）。具体的な理由は decision.reason（監査・管理者ログ専用）にだけ残す。
        msg = "この構成では探す対象の限定はできません。管理者に設定の確認を依頼してください。"
        _reason = "sandbox 無効時は探す対象の限定に対応できません"
        yield from _not_run_result(ctx, decision, msg, "探す対象の限定に対応していません", _reason)
        return True
    ws_files, _before_ws_files = _workspace_snapshot(users_dir, uid, run_dir)
    resolve_reasoning(self, ctx, st, decision)
    # 原本直読の read root と秘匿 deny の列挙は、プロンプトの文言（direct_read フラグ）と permission profile（`_write_codex_authoring_config`）の両方が使うため、プロンプト組立の前に1回だけ計算する。
    _direct_roots, _deny_roots, _sensitive_deny, _direct_read_ok = _direct_read_plan(ctx, st, sp)
    if not _direct_read_ok and _plain and not st._personal.only:
        # 素の Codex（plain）は直接参照だけが資料を読む手段のため、直読を許可しないと何も調べられない。黙って空振りの回答を返さず、実行前に正直に失敗する（利用者向け文言は専門用語ゼロ）。
        msg = "この資料フォルダは今回読み取りの準備ができませんでした。管理者に確認を依頼してください。"
        yield from _not_run_result(ctx, decision, msg, "資料の読み取り準備に失敗",
                                   "素の Codex で直読の準備（秘匿ファイル列挙／範囲）に失敗")
        return True
    # 起動前の準備で決まった値を `st` へ渡す（以後の段と `_attempt` は `st` から読む）。
    st.ws_files, st._before_ws_files = ws_files, _before_ws_files
    st._direct_roots, st._deny_roots, st._sensitive_deny, st._direct_read_ok = (
        _direct_roots, _deny_roots, _sensitive_deny, _direct_read_ok)
    # 守ること: 窓口の到達は、指示文・AGENTS.md・出力の形・起動の引数を組む前に確かめる
    if direct_fallback.due(ctx, st):
        direct_fallback.switch(ctx, st, "prepare")
    _reset_tmp(st, st.run_dir)
    _assemble_launch(self, ctx, st, decision)
    log_turn_start(self, ctx, st)
    return False


def _assemble_launch(self, ctx, st, decision) -> None:
    """依頼文・起動の引数を組んで `st` へ置く（起動の直前に直接読む形へ切り替えたら、もう一度呼ぶ）。"""
    sp, _layer, _plain = st.sp, st._layer, st._plain
    # 個人ファイル（事前検索のヒット、または道具で探して読める名前の一覧）を足したプロンプトを組む。
    _codex_msg = personal_tools.prepare(ctx, st, ollama=self._ollama_base_url is not None)
    if direct_fallback.personal_skipped(ctx, st):
        _codex_msg += direct_fallback.PERSONAL_PROMPT

    def _build_prompt(with_history: bool) -> str:
        if st._personal.only:
            return self._prompt_personal(_codex_msg, with_history=with_history, lens=decision["lens"])
        if _plain:
            return self._prompt_plain(_codex_msg, decision["lens"], ctx.world, with_history=with_history,
                                      doc_focus=ctx.doc_focus, scope_paths=sp, tools=not st._direct_fallback)
        return self._prompt_mcp(_codex_msg, decision["lens"], ctx.world,
                                direct_read=st._direct_read_ok, layer=_layer, with_history=with_history,
                                doc_focus=ctx.doc_focus, scope_paths=sp)
    build_launch(self, ctx, st)
    # resume が成立する初回の試行（`build_launch` がセッション非永続で `resume_sid` を落とした場合を除く）は、Codex 側のセッションが履歴を持つため前置しない。新規セッションで始めるとき・resume 失敗後の作り直し（`_resume_fallback`）は履歴つきのプロンプトを使う。
    st.prompt_with_history = _build_prompt(True)
    st.prompt = _build_prompt(False) if st.resume_sid else st.prompt_with_history
    if st.resume_sid and not _plain and not st._personal.only and decision["lens"] != "author":
        from ... import research_followup
        st.prompt = research_followup.hint(ctx, st, self) + st.prompt


def relaunch_direct(self, ctx, st, decision) -> None:
    """通常の形で起動を組んだ後に窓口が落ちたターンを、直接読む形で組み直す。"""
    direct_fallback.reset_launch(st)
    direct_fallback.switch(ctx, st, "launch")
    _assemble_launch(self, ctx, st, decision)
    st._activity_settings.update(schema_level=st._schema_level_effective, **direct_fallback.SETTINGS_MARK)
    st._activity_settings.pop("late_schema", None)
