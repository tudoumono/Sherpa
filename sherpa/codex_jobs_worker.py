"""Codex ジョブ（外部 API の非同期 Codex 実行）の取り出しと実行。永続ジョブ（`store/codex_jobs.py`）を実際に Codex で実行する。
取り出しと実行は回答のワーカー（`answer_worker.run`）が `start`／`stop_dispatch`／`wait_jobs` で動かす。API は受付の点検（`check_available`・`capability`）だけを使う。
設計: docs/design/codex.md「Codex ジョブ API（外部 API）」／docs/design/interfaces.md「Codex ジョブ・受付」

- Codex の起動方法は新設せず、チャットと同じ実行経路（`agents.get_provider`→`CodexProvider.run(ctx)`）・サンドボックス・壁時計上限を使う。
  会話を DB に永続する `stream_message` は呼ばず、`chat_service` の `_resolve_scope`/`_sources`/`_is_stopped_terminal` と `chat_finalize._finalize` だけ借りる。
- `Ctx.route` は常に `lens="qa"`。
- uid は実在ユーザーと衝突しない技術 uid（`_CODEX_JOB_UID`）を常に渡す。Codex が作ったファイルは
  `data/users/{_CODEX_JOB_UID}/workspace/` に隔離される。
- 同時実行は global 上限をチャットと合算で DB で数える（`store.codex_jobs.claim_queued_jobs_within`）。
  空きの分だけ取り出し、取り出したジョブごとに実行枠の行を持ち、ジョブ終了時（全経路・`_execute_job` の outer `finally`）に返す。
  `_running`（job_id→停止の合図とスレッド）は取消と停止の合図に使い、容量計算には使わない。
- 取消: 見張りが自分の実行中のジョブの状態を DB から読み、`running` でなくなったジョブの停止の合図を立てる（実行中のジョブが無い間は読まない）。
- 停止の合図で止まったジョブは `failed(interrupted)` で終える（取消は DB が先に `cancelled` なので書き換わらない）。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from . import agentic_search, chat_finalize, chat_service, chat_turns, external_send_review, job_methods, path_rules, store, turn_runner, worlds
from . import scope as scope_mod
from . import scope_infer, scope_sel
from .agents import Ctx, CodexProvider, get_provider
from .store import codex_jobs as store_jobs
from .store import investigation_records as store_investigation

_log = logging.getLogger("sherpa")

# 実在ユーザーと衝突しない技術 uid。英数字のみ（`_safe_workspace_authoring` の slug 正規表現を満たす）。
_CODEX_JOB_UID = "ext-codex-job"

_POLL_INTERVAL_S = 2.0
# 期限切れ掃除は poll を間引いて走らせる（2 秒×150≒5 分間隔）。
_EXPIRE_SWEEP_EVERY_N_POLLS = 150


@dataclass
class _Running:
    stop_event: threading.Event
    thread: threading.Thread | None = None


_state_lock = threading.Lock()
_running: dict[str, _Running] = {}  # job_id -> 停止の合図とスレッド（このプロセスが実行中のジョブ）
_dispatcher_thread: threading.Thread | None = None
_stop_dispatcher = threading.Event()
_poll_count = 0
_owner: str | None = None  # 取り出したジョブの持ち主として書く名前（`start` が決める）
_claim_unsure = False  # 取り出しの応答を失い、取り出せたかが分からない回の後か
_watcher: threading.Thread | None = None
_WATCH_WAKE = threading.Event()


def _register_running(job_id: str, stop_event: threading.Event) -> _Running:
    entry = _Running(stop_event)
    with _state_lock:
        _running[job_id] = entry
    _WATCH_WAKE.set()
    return entry


def _unregister_running(job_id: str) -> None:
    with _state_lock:
        _running.pop(job_id, None)


def _ensure_watcher() -> None:
    """取消の見張り（プロセスに 1 本）が居なければ起こす。"""
    global _watcher
    with _state_lock:
        if _watcher is None or not _watcher.is_alive():
            _watcher = threading.Thread(target=_watch_loop, daemon=True, name="codex-job-cancel-watch")
            _watcher.start()


def _watch_loop() -> None:
    """自分が実行中のジョブのうち、DB で `running` でなくなったもの（取消など）の停止の合図を立てる。実行中のジョブが無い間は DB を読まない。"""
    failures = 0
    while True:
        with _state_lock:
            watching = {jid: r.stop_event for jid, r in _running.items() if not r.stop_event.is_set()}
        if not watching:
            _WATCH_WAKE.wait()
            _WATCH_WAKE.clear()
            continue
        try:
            for jid in store_jobs.not_running(list(watching)):
                watching[jid].set()
            failures = 0
        except Exception as e:
            failures += 1
            if failures <= 3:
                _log.warning("codex job: 取消の確かめで状態を読めませんでした: %s: %s", type(e).__name__, e)
        time.sleep(turn_runner.STOP_WATCH_SECONDS)


class CodexUnavailable(RuntimeError):
    """受付時点で Codex が実行可能でない（受付の 503 の根拠）。"""


class McpUnavailable(CodexUnavailable):
    """受付時に道具のサーバーの応答を確認できなかった。"""


class ExternalSendHeld(CodexUnavailable):
    """管理者の外部への送信の確認を待っているため、仕事を外部へ送らない。"""


def _codex_settings(system_settings: dict | None = None) -> dict:
    """ジョブの実行に使う設定。接続先・モデルはシステムの設定（`store.get_system_run_settings`）を使い、頭脳は常に Codex に固定する。
    外部への送信の確認（`external_send_review.review_job`）を通し、確認待ちなら `ExternalSendHeld`、Ollama で続けるなら接続先を Ollama にした写しを返す。
    受付と実行の両方がここを通る。`system_settings` を省略すると全体設定を読む。
    """
    sys_settings = system_settings if system_settings is not None else store._read_system_settings_fresh()
    try:
        return external_send_review.review_job({**store.get_system_run_settings(), "agent": "codex"}, sys_settings)
    except external_send_review.ExternalSendHeld as e:
        raise ExternalSendHeld(str(e)) from e


def _job_provider(job_id: str, sys_settings: dict):
    """実行する仕事の頭脳。外部への送信の確認を待っているときは None（送らない）。"""
    try:
        settings = _codex_settings(sys_settings)
    except ExternalSendHeld:
        _log.warning("codex job: 外部への送信の確認を待っているため送りません job_id=%s", job_id)
        return None
    return get_provider(settings, system_settings=sys_settings)


def _answer_worker_alive() -> bool:
    from . import app_version, chat_run_journal
    return chat_run_journal.answer_worker_alive(app_version.current())


def _selected_provider(system, method_id, revision):
    from . import chat_methods

    settings, pending = job_methods.resolve(system, method_id, revision)
    provider = get_provider(settings, system_settings=pending)
    if not chat_methods.matches_provider(provider, settings, pending):
        raise job_methods.MethodUnavailable
    return provider, settings, pending


def _authorized_provider(job):
    system = store._read_system_settings_fresh()
    principal = store_jobs.key_principal(job["id"])
    if not principal:
        raise job_methods.MethodUnavailable
    owner = principal["owner_uid"]
    if owner is not None and (not system.get("user_api_keys_allowed")
                              or "codex" not in (system.get("user_api_keys_permissions") or ())):
        raise job_methods.MethodUnavailable
    allowed = worlds.accessible_world_ids(owner or principal["created_by"])
    if allowed is not None and job["world"] not in allowed:
        raise job_methods.MethodUnavailable
    if job.get("method_id") is None and job.get("method_revision") is None:
        return _job_provider(job["id"], system)
    return _selected_provider(system, job.get("method_id"), job.get("method_revision"))[0]


def _check_mcp() -> None:
    """受付時点の窓口だけを確認する。実行時の鍵と権限の検証は省略しない。"""
    from .mcp_http import endpoint
    try:
        if endpoint.reachable(timeout=1.0):
            return
    except Exception:
        pass
    raise McpUnavailable("調査用の道具のサーバーが応答しません")


def check_available(method_id=None, revision=None) -> None:
    """Codex が今実行可能かを確認する（受付の 503 判定）。不可なら `CodexUnavailable`（詳細はログのみ）。
    ① 同じ版の生きている回答のワーカーが居ること（チャットの受付と同じ判定）。
    ② 管理者の既定の頭脳が Codex（`CodexProvider`）へ解決すること。
    ③ 道具のサーバーの応答と `health._ai_check_codex`（CLI 導入・ログイン・Ollama 接続先/モデルの存在）が例外を出さないこと。
    `sherpa/ext/` は `agents`/`health` を import しない契約のため、判定はここに置く。
    """
    from . import health
    if not _answer_worker_alive():
        raise CodexUnavailable("回答のワーカーが動いていません")
    sys_settings = store._read_system_settings_fresh()
    if method_id is None:
        settings = _codex_settings(sys_settings)
        provider = get_provider(settings, system_settings=sys_settings)
    else:
        provider, settings, sys_settings = _selected_provider(sys_settings, method_id, revision)
    if not isinstance(provider, CodexProvider):
        raise CodexUnavailable("既定の構成が Codex ではありません")
    _check_mcp()
    try:
        health._ai_check_codex(settings, sys_settings)
    except Exception as e:
        raise CodexUnavailable(str(e)) from e


def capability() -> tuple[bool, bool, str | None]:
    """discovery 用の `(configured, available, reason)`。`check_available` と同じ判定を、閉じた語彙の理由に畳んで返す。"""
    import shutil
    from . import health
    try:
        sys_settings = store._read_system_settings_fresh()
        settings = _codex_settings(sys_settings)
        if not isinstance(get_provider(settings, system_settings=sys_settings), CodexProvider):
            return False, False, "not_configured"
    except Exception:
        return False, False, "not_configured"
    if not shutil.which("codex"):
        return True, False, "codex_cli_missing"
    try:
        if not _answer_worker_alive():
            return True, False, "backend_unreachable"
    except Exception:
        return True, False, "backend_unreachable"
    try:
        _check_mcp()
        health._ai_check_codex(settings, sys_settings)
    except Exception:
        return True, False, "backend_unreachable"
    return True, True, None


def _max_global() -> int:
    """チャットの同時実行上限（`chat_turns.effective_limits()` の global 値）。"""
    _per_user, glob = chat_turns.effective_limits()
    return glob


def _qa_route(msg: str) -> dict:
    return {"lens": "qa", "input": msg, "reason": "ext_codex_job", "confident": True}


def _finalize_or_fail(job_id: str, result: dict | None) -> dict | None:
    """回答を整えて返す。回答が無い・失敗・停止の回答は完了として返さず `failed` にして None を返す（連携先が状態だけで失敗を検知できるように）。途中まで（`partial`）は完了のまま呼び出し側が保存する。"""
    env = chat_finalize._finalize(result["env"], result["decision"]) if result is not None else None
    completion, stop_kind = (env or {}).get("completion"), (env or {}).get("stop_kind")
    if env is not None and completion not in ("failed", "stopped"):
        return env
    store_jobs.mark_failed(job_id, error_code="timeout" if stop_kind == "timeout" else "codex_failed",
                           completion=completion, stop_kind=stop_kind)
    return None


def _execute_job(job: dict, stop_event: threading.Event) -> None:
    """1 ジョブを実行し、終了状態を DB へ書く（`queued`→`running` は呼び出し元の `claim_queued_jobs()` が済み）。
    例外は内部で捕捉して `codex_failed` で終端化し、呼び出し元へ伝播させない。
    `dispatch_cycle` が確保した外部実行枠は、全終了経路で outer `finally` が解放する。
    """
    job_id = job["id"]
    try:
        from .publication.answers import execution
        with execution(job["world"]):
            _execute_bound_job(job, stop_event)
    except Exception:
        _log.exception("codex job: 予期しない例外で終端化します job_id=%s", job_id)
        try:
            store_jobs.mark_failed(job_id, error_code="codex_failed")
        except Exception:
            _log.exception("codex job: failed への終端化自体にも失敗しました job_id=%s", job_id)
    finally:
        _unregister_running(job_id)
        _release_slot(job_id)  # dispatch_cycle が確保した枠を返す（全終了経路共通）


def _execute_bound_job(job: dict, stop_event: threading.Event) -> None:
    job_id = job["id"]
    t0 = time.monotonic()
    current = store_jobs.get_job(job_id)
    if not current or current.get("status") != "running":
        # claim 後・停止の登録前に取り消された。Codex を起動しない。
        return
    if stop_event.is_set() or store_jobs.not_running([job_id]):
        store_jobs.mark_failed(job_id, error_code="interrupted")
        return
    try:
        res = worlds.resolve_external_world(job["world"])
    except worlds.ExternalResolverError as e:
        _log.warning("codex job: world resolver 到達不可 job_id=%s: %s", job_id, e)
        store_jobs.mark_failed(job_id, error_code="codex_failed")
        return
    if res.status != "ok":
        _log.warning("codex job: world が見つかりません job_id=%s world=%s", job_id, job["world"])
        store_jobs.mark_failed(job_id, error_code="codex_failed")
        return
    root = res.path
    with worlds.pin_world_root(job["world"], root):
        job_scope = scope_sel.from_wire(job["scope_paths"], job.get("scope_all"))
        try:
            if scope_sel.is_none(job_scope) or not scope_mod.valid_scope_paths(
                    job["world"], job_scope, root=root, strict=True):
                store_jobs.mark_failed(job_id, error_code="codex_failed")
                return
        except (OSError, scope_infer.ScopeWalkDeadlineExceeded):
            store_jobs.mark_failed(job_id, error_code="codex_failed")
            return
        scope_meta = chat_service._resolve_scope(
            job["query"], job["world"], job_scope, depth_profile=job["depth"])
        availability = agentic_search.tool_availability()
        try:
            provider = _authorized_provider(job)
        except job_methods.MethodUnavailable:
            store_jobs.mark_failed(job_id, error_code="method_unavailable")
            return
        if not isinstance(provider, CodexProvider):
            # 受付〜実行の間に管理者が構成を変えた場合の多層防御。
            _log.warning("codex job: 既定の構成が Codex ではありません job_id=%s", job_id)
            store_jobs.mark_failed(job_id, error_code="codex_failed")
            return
        ctx = Ctx(message=job["query"], world=job["world"], route=_qa_route,
                  scope_meta=scope_meta,
                  make_sources=lambda docs: chat_service._sources(docs, job["world"], scope_sel.from_meta(scope_meta)),
                  uid=_CODEX_JOB_UID, stop_event=stop_event,
                  tools_availability=availability)
        result = None
        if stop_event.is_set() or store_jobs.not_running([job_id]):
            store_jobs.mark_failed(job_id, error_code="method_unavailable" if job.get("method_id") else "interrupted")
            return
        try:
            for ev in provider.run(ctx):
                if stop_event.is_set() and not chat_service._is_stopped_terminal(ev):
                    continue
                if isinstance(ev, dict) and ev.get("type") == "_result":
                    result = ev
                    break
        except Exception:
            _log.exception("codex job: provider.run が例外を送出しました job_id=%s", job_id)
            store_jobs.mark_failed(job_id, error_code="interrupted" if stop_event.is_set() else "codex_failed")
            return
        if stop_event.is_set():
            # 停止の合図での終わりは、部分的な回答があっても結果を持たせない。取消は DB が先に `cancelled` なので書き換わらず、停止だけが `failed(interrupted)` になる。
            store_jobs.mark_failed(job_id, error_code="interrupted")
            return
        env = _finalize_or_fail(job_id, result)
        if env is None:
            return
        elapsed_ms = round((time.monotonic() - t0) * 1000)
        sources = [{"doc_id": s["doc_id"], **({"note": s["note"]} if s.get("note") else {})}
                   for s in (env.get("sources") or []) if s.get("doc_id")]
        unconfirmed_items = list((env.get("investigation") or {}).get("unconfirmed_items") or [])
        # ジョブの結果にも調査の記録を載せる（チャット経路と同じ切り詰めルール・ジョブと一緒に期限切れで消える）。
        _investigation_record = result.get("investigation_record")
        investigation = None
        if _investigation_record is not None and (_investigation_record.get("extras") or {}).get("ledger") != "none":
            _manifest, _items, _coverage, _reviews, _truncated = store_investigation.trim_to_budget(
                _investigation_record.get("manifest"),
                _investigation_record.get("items") or {},
                _investigation_record.get("coverage") or {},
                _investigation_record.get("reviews") or [])
            investigation = {"complete": bool(_investigation_record.get("complete")),
                             "truncated": _truncated,
                             "manifest": _manifest,
                             "items": _items, "coverage": _coverage, "reviews": _reviews}
        kept = path_rules.filter_output({"sources": sources, "unconfirmed_items": unconfirmed_items, "investigation": investigation}, job["world"])  # 保存の前の最後の網（管理者の除外の資料を落とす）
        if store_jobs.not_running([job_id]):
            store_jobs.mark_failed(job_id, error_code="interrupted")
            return
        store_jobs.mark_completed(job_id, answer=env.get("headline") or "", sources=kept["sources"],
                                  unconfirmed_items=kept["unconfirmed_items"], elapsed_ms=elapsed_ms,
                                  investigation=kept["investigation"], completion=env.get("completion"), stop_kind=env.get("stop_kind"))


def _release_slot(job_id: str) -> None:
    turn_runner.must_write(lambda: store_jobs.release_slot(job_id), f"外部ジョブの実行枠（job_id={job_id}）")


def dispatch_cycle() -> None:
    """空きの分だけ `queued` ジョブを `running`・持ち主 `_owner` にし、ジョブごとに専用スレッドを起こす（副作用は DB 状態遷移とスレッド起動のみ）。
    ① 取消の見張りを起こす（起こせなければ取り出さない）。
    ② 前の回で取り出しの応答を失っていたら、自分が取り出したのに起動していないジョブを失敗にして枠を返す。
    ③ 全体の上限の空き（チャットの未完了ターン＋実行枠）を数え、取り出しと枠の確保を 1 つのトランザクションで行う。
    ④ ジョブごとにスレッドを起こす（`_start_job`）。各ジョブの枠は `_execute_job` の outer `finally` が返す。
    守ること: 取り出した後は、どのジョブも起動するか失敗で終えて枠を返すまで、例外で回を抜けない。
    """
    global _claim_unsure
    _ensure_watcher()
    if _claim_unsure:
        with _state_lock:
            launched = list(_running)
        failed = store_jobs.fail_unlaunched(_owner, launched)
        _claim_unsure = False
        if failed:
            _log.warning("codex job: 取り出しの応答を失って起動できなかったジョブを失敗にしました job_ids=%s", failed)
    limit = _max_global()
    _claim_unsure = True
    jobs = store_jobs.claim_queued_jobs_within(limit, owner=_owner)
    _claim_unsure = False
    for job in jobs:
        _start_job(job)


def _start_job(job: dict) -> None:
    """取り出したジョブ 1 件のスレッドを起こす。起こせなければ、手元の登録を外し、枠を返し、`failed(codex_failed)` で終える。"""
    job_id = job["id"]
    stop_event = threading.Event()
    # スレッド起動前に登録する（起動直後の取消・停止の合図が届くように）。起動失敗時は下の except で解除する。
    entry = _register_running(job_id, stop_event)
    try:
        entry.thread = threading.Thread(target=_execute_job, args=(job, stop_event), daemon=True,
                                        name=f"codex-job-{job_id[:8]}")
        entry.thread.start()
    except Exception:
        _log.exception("codex job: スレッド起動に失敗しました job_id=%s", job_id)
        _unregister_running(job_id)
        _release_slot(job_id)  # スレッドが起動しなかった＝_execute_job の finally は走らない
        turn_runner.must_write(lambda: store_jobs.mark_failed(job_id, error_code="codex_failed"),
                               f"外部ジョブの失敗（job_id={job_id}）")


def _run_loop() -> None:
    global _poll_count
    while not _stop_dispatcher.is_set():
        try:
            dispatch_cycle()
            _poll_count += 1
            if _poll_count % _EXPIRE_SWEEP_EVERY_N_POLLS == 0:
                store_jobs.expire_due_jobs()
        except Exception:
            _log.exception("codex jobs dispatcher: 1周期の処理に失敗しました")
        _stop_dispatcher.wait(_POLL_INTERVAL_S)


def start(owner: str) -> None:
    """取り出しのループを起こす（回答のワーカーが起動時に呼ぶ）。取り出したジョブの持ち主として `owner` を書く。
    持ち主の居ないジョブの回収は `chat_run_journal.recover_unfinished` が行う。
    """
    global _dispatcher_thread, _owner, _claim_unsure
    _owner = owner
    _claim_unsure = False
    _stop_dispatcher.clear()
    _dispatcher_thread = threading.Thread(target=_run_loop, daemon=True, name="codex-jobs-dispatcher")
    _dispatcher_thread.start()


def _signal_all() -> list[tuple[str, _Running]]:
    with _state_lock:
        running = list(_running.items())
    for _, r in running:
        r.stop_event.set()
    return running


def stop_dispatch() -> None:
    """取り出しを止め、実行中のジョブ全部に停止の合図を立てる（待たない）。"""
    _stop_dispatcher.set()
    _signal_all()


def wait_jobs(deadline: float) -> list[str]:
    """取り出しのループと実行中のジョブが終わるのを `deadline`（`time.monotonic()` の値）まで待つ。終わらなかった job_id を返す。
    守ること: 先に `stop_dispatch` を呼ぶ。
    """
    t = _dispatcher_thread
    if t is not None:
        t.join(timeout=max(0.0, deadline - time.monotonic()))
    running = _signal_all()
    for _, r in running:
        if r.thread is not None:
            r.thread.join(timeout=max(0.0, deadline - time.monotonic()))
    return [jid for jid, r in running if r.thread is not None and r.thread.is_alive()]
