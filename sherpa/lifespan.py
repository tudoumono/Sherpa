"""FastAPI lifespan（起動処理の呼び出し順の集約）。

起動時の順序（各処理は `sherpa/startup/` の置き場所のモジュールの名前で呼ぶ）:
① ログ設定（`log_setup.configure_logging()`・request_id filter の再適用） ② スキーマ初期化 ③ 0.18.x の Web アプリがプロセス内で動かしていた取り込み run（ワーカーに拾われていない extracting）の中断への格下げと、前の版が積んだ queued の依頼の版の付け替え
③' 持ち主の居ないチャットの回収（中断にして、会話に途中までの記録と注記を残す）。回答の実行は回答のワーカー（別のプロセス・`sherpa.answer_worker`）が行う
④ 監査 writer・配送待ちの送り手の起動（外部 API の Codex ジョブは回答のワーカーが取り出して実行する） ⑤ env の初回シード ⑥ 起動検査（`_warn_*`・`CHANGE_ME` と既定 admin パスワードの検査は
auth bootstrap より前に置く） ⑦ auth bootstrap・孤児 reconcile・TTL sweep（起動時 1 回＋定期）・`turn_metrics` 補完・Web アプリの心拍。
取り込みはこのプロセスでは動かさない（取り込みワーカー `ingest.ingest_worker` が依頼を拾う）。中断した取り込みの再開もワーカーが行う。
周期の回収（`chat_run_journal.recover_loop`）は ⑦ の掃除と同じ止める合図で動く。
shutdown では新規の依頼の受付を止め（取り込みを持たないのですぐ終わる）、writer・送り手・PG プール・Neo4j driver をクローズする。
循環 import を避けるため `sherpa.startup` の参照は lifespan 実行時の遅延 import にする。
設計: docs/design/operations.md「起動・停止・状態」
"""
from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager

from sherpa import log_setup, ops_stop, outbox_sender, proxy_bypass, store, webhooks
from sherpa.ext import audit, request_id
from sherpa.ext import AUDIT_OUTBOX_KIND

_log = logging.getLogger("sherpa")


def _reconcile_ingest_runs() -> None:
    # ワーカーに拾われていない `status='extracting'` の run は、0.18.x の Web アプリがプロセス内で動かしていて強制死で残った孤児。
    # failed（中断）へ格下げする。ワーカーが拾った run（claimed_by あり）はワーカーが生死を見て扱う
    try:
        downgraded = store.downgrade_orphaned_extracting_runs(legacy_only=True)
        if downgraded:
            _log.warning("起動時に中断された取り込み run を検知し failed へ格下げしました: ids=%s", downgraded)
    except Exception as e:
        _log.warning("起動時の孤児 run 格下げに失敗しました（DB 不達の可能性）: %s", e)
    # 前の版の Web アプリが積んだまま拾われていない依頼（queued）の版を、この Web アプリの版に付け替える（同じ版のワーカーだけが拾うため、残すと誰も拾わず資料フォルダを塞ぐ）
    try:
        from sherpa import app_version
        restamped = store.restamp_queued_runs(app_version.current())
        if restamped:
            _log.info("前の版が積んだ取り込みの依頼を、この版へ付け替えました: ids=%s", restamped)
    except Exception as e:
        _log.warning("取り込みの依頼の版の付け替えに失敗しました（DB 不達の可能性）: %s", e)


def _recover_chats() -> None:
    """持ち主の居ないチャット（前のプロセスが消えて「実行中」のまま残った・取り出されないまま残った）を中断にし、会話に途中までの記録と注記を残す。"""
    try:
        from sherpa import chat_run_journal
        recovered = chat_run_journal.recover_unfinished()
        if recovered:
            _log.warning("起動時に中断されたチャットを回収しました: turn_ids=%s", recovered)
    except Exception as e:
        _log.warning("起動時の中断チャットの回収に失敗しました（DB 不達の可能性）: %s", e)


def _start_chat_recovery(stop: threading.Event) -> threading.Thread | None:
    """持ち主の居ないチャットの周期の回収（`chat_run_journal.recover_loop`）を起こす（回答のワーカーが居ない・死んだままのときも回収が止まらないように）。"""
    try:
        from sherpa import chat_run_journal
        t = threading.Thread(target=chat_run_journal.recover_loop, args=(stop,), daemon=True, name="chat-recover")
        t.start()
        return t
    except Exception as e:
        _log.warning("チャットの回収の見張りの起動に失敗しました（起動は続行します）: %s", e)
        return None


def _flush_chat_writes() -> None:
    """積んだ書き込み（予約の取り消し）を、DB を閉じる前に 1 回試す。"""
    try:
        from sherpa import turn_runner
        turn_runner.flush_pending()
    except Exception as e:
        _log.warning("積んだ書き込みの書き直しに失敗しました（best-effort）: %s", e)


@asynccontextmanager
async def lifespan(app):
    _maintenance_stop = threading.Event()
    _maintenance_threads: list = []  # 起動時掃除・定期掃除のスレッド（終了時に PG プールを閉じる前に join する）
    # `request_id._attach_request_id_filter()` が作成済み logger の handlers を毎回スキャンするため、必ずそれより前に呼ぶ（失敗は起動を止めない）
    try:
        log_setup.configure_logging()
    except Exception as e:
        _log.warning("サブシステム別ログの設定に失敗しました（起動は続行します）: %s", e)
    # ログ設定が完了しているはずの起動処理の先頭で request_id filter を再度付け直す（冪等・失敗は起動を止めない）
    try:
        request_id._attach_request_id_filter()
    except Exception as e:
        _log.warning("request_id ログ filter の再適用に失敗しました（起動は続行します）: %s", e)
    # 認証の形・本番の DB 接続設定の誤りは、DB と設定に触る前に起動を拒否する
    from sherpa.startup import checks
    checks._check_auth_mode()
    checks._check_pg_config()
    # schema 初期化（advisory lock で直列化）。DB 不達でも起動は止めない
    try:
        store.init_schema()
    except Exception as e:
        _log.warning("起動時のスキーマ初期化に失敗しました（DB 不達の可能性・lazy 初期化にフォールバックします）: %s", e)
    proxy_bypass.apply()
    _reconcile_ingest_runs()
    _recover_chats()
    # /ext/v1 監査書込み専用 writer スレッド。起動に失敗しても起動処理は止めず ERROR ログを残す（writer は自己回復する）
    if not audit._audit_writer.start():
        _log.error("ext_api audit writer の起動に失敗しました（旧世代のスレッドがまだ停止して"
                  "いない可能性）。旧世代の終了後、次回の submit()/start() で自己回復します。")
    # 配送待ち（Webhook 通知・書けなかった外部 API 監査）の送り手。取り込みワーカーが終わった後の分もここが引き継ぐ。失敗しても起動は止めない
    try:
        outbox_sender.start({"webhook": webhooks.KIND, "ext_audit": AUDIT_OUTBOX_KIND})
    except Exception as e:
        _log.warning("配送待ちの送り手の起動に失敗しました（起動は続行します）: %s", e)
    try:
        # yield 復帰後（shutdown 中）に例外が起きても writer の stop() は必ず実行する（try/finally）
        from sherpa import model_catalog
        from sherpa.startup import auth_boot, env_seed, env_seed_prefs, maintenance
        env_seed._seed_settings_from_env()
        env_seed._seed_ollama_url_from_env()  # OLLAMA_URL は独立マーカーで一度だけシード
        env_seed._seed_openai_endpoint_from_env()
        env_seed_prefs._seed_depth_profile_from_env()
        env_seed_prefs._seed_screen_settings_from_env()
        env_seed_prefs._seed_user_agent_from_env()
        env_seed._seed_vlm_ollama_url_from_env()  # _seed_ollama_url_from_env の後
        proxy_bypass.apply()  # シードで入った Ollama の接続先を例外へ足す
        model_catalog.seed_catalog_once()
        auth_boot._purge_personal_keys_if_disabled_on_startup()
        checks._warn_change_me_placeholders()
        checks._warn_default_admin_password()
        checks._warn_auth_disabled_in_production()
        auth_boot._auth_bootstrap_on_startup()
        checks._warn_fixtures()
        checks._warn_test_db_isolated()
        checks._warn_codex_sandbox_disabled()
        checks._warn_multi_worker_chat_turns()
        checks._warn_browse_roots_missing()
        checks._warn_mcp_window_unreachable()
        checks._warn_answer_worker_missing()
        maintenance._reconcile_orphans()
        _maintenance_threads.append(maintenance._sweep_expired_on_startup(_maintenance_stop))
        _maintenance_threads += [maintenance._start_workspace_maintenance_loop(_maintenance_stop), _start_chat_recovery(_maintenance_stop)]
        maintenance._backfill_turn_metrics_on_startup()
        from sherpa.ingest import worker_state
        worker_state.mark_web_ready()  # stop.sh が、取り込みを持たない（すぐ止められる）版だと見分ける印
        if not os.environ.get("SHERPA_TEST_DB_ISOLATED"):
            from sherpa import log_maintenance
            _maintenance_threads.append(log_maintenance.start(log_setup.run_dir(), _maintenance_stop))
            _maintenance_threads.append(worker_state.start_web_heartbeat(_maintenance_stop))  # 取り込み画面の版の照合
        yield
    finally:
        _maintenance_stop.set()
        ops_stop.shutdown()
        _flush_chat_writes()
        # 新規の依頼の受付を止める（積み済みの依頼は取り込みワーカーが続ける）
        try:
            from sherpa.ingest import background, worker_state
            background.stop_accepting()
            worker_state.clear_web_ready()
        except Exception as e:
            _log.warning("取り込み依頼の受付停止に失敗しました（best-effort）: %s", e)
        audit._audit_writer.stop()  # 新規受付を止め、既存 queue を回収してから終了する
        outbox_sender.stop()
        # 掃除スレッドの DB 利用が収まるのを待つ（停止イベントは上で立て済み・best-effort）
        for _t in _maintenance_threads:
            if _t is not None:
                _t.join(timeout=10.0)
        # PG プールのクローズ（背景処理の DB 利用が収まった後に閉じる）
        try:
            from sherpa.store import db as store_db
            store_db.close_pg_pool()
        except Exception as e:
            _log.warning("PG プールの shutdown クローズに失敗しました（best-effort）: %s", e)
        # Neo4j driver シングルトンのクローズ
        try:
            from sherpa import runtime_deps
            runtime_deps.close_neo4j_driver()
        except Exception as e:
            _log.warning("Neo4j driver の shutdown クローズに失敗しました（best-effort）: %s", e)
