"""孤児派生物の掃除・期限切れの個人ファイルと Codex セッションとお知らせの掃除・定期の掃除・`turn_metrics` の補完のスレッド。"""
from __future__ import annotations

import contextlib
import time
import unicodedata

from sherpa import retention, store
from sherpa.deps import _remove_codex_session_dir
from sherpa.routers.extras import settings_view

from . import common


def _reconcile_orphans():
    """起動時に孤児派生物（ES/Neo4j/派生MD）を別スレッドで自動掃除する（best-effort・起動を止めない）。"""
    import threading

    def _run():
        try:
            from sherpa import reconcile
            reconcile.reconcile_derivatives()
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name="sherpa-reconcile").start()


def _sweep_expired_workspace() -> dict:
    """期限切れ個人 workspace ファイルを掃除する（TTL 自動掃除）。

    - DB 取得失敗なら一切削除しない。
    - 物理ファイルは `files_dir` 配下に resolve/relative_to で閉じ込め確認後のみ削除する。symlink は削除しない。
    - 無効化ユーザーの行は `expired_workspace_files()` が除外済み。物理削除失敗は best-effort（台帳 status='expired' は記録する）。
    - 共有 RAG（ES/Neo4j）には触れない。
    """
    try:
        rows = store.expired_workspace_files()  # DB 不可なら例外 → 呼出元が握る
    except Exception as e:
        common._log.warning("sweep_expired: DB unreachable, skipping sweep: %s", e)
        return {"skipped": "db_unreachable"}

    deleted, failed = 0, 0
    for row in rows:
        fid = row["id"]
        uid = row["user_id"]
        rel_path = row["rel_path"]

        # 台帳の条件付き UPDATE（claim）を先に実行し、成功した場合のみ物理削除する（再アップロード/無効化との競合を防ぐ）
        try:
            claimed = store.claim_workspace_file_expired(fid)
        except Exception as e:
            common._log.warning("sweep_expired: ledger claim failed uid=%s fid=%s: %s", uid, fid, e)
            failed += 1
            continue  # DB 障害 = 物理削除しない

        if claimed is None:
            # 条件不成立（再アップロード・無効化等）= skip
            common._log.debug("sweep_expired: claim not matched uid=%s fid=%s (already handled or disabled)",
                       uid, fid)
            continue

        # claim 成功 → advisory lock（`workspace_file_lock`・upload と sweep を (uid, rel_path) 単位で直列化）を取得してから物理削除する
        try:
            with store.workspace_file_lock(uid, rel_path):
                # lock 内で DB を再確認（lock 取得前に re-upload が完了していれば skip）
                if not store.no_live_upload_for_path(uid, rel_path):
                    common._log.warning(
                        "sweep_expired: re-upload detected under lock, skipping uid=%s rel=%s",
                        uid, rel_path)
                    failed += 1
                    continue

                # 実物は今の置き場＋利用者＋rel_path で探す（台帳の original_path は置き場を変える前の絶対パスでありうる）
                if (not isinstance(rel_path, str) or rel_path in ("", ".", "..")
                        or any(c in rel_path for c in ("/", "\\", "\x00"))):
                    common._log.warning("sweep_expired: unsafe rel_path rejected uid=%s fid=%s", uid, fid)
                    failed += 1
                    continue
                files_dir = common._USERS_DIR.resolve() / uid / "workspace" / "files"
                p = files_dir / rel_path
                # symlink 脱出防止: resolve 前の raw パスで `is_symlink()` を確認する
                if p.is_symlink():
                    common._log.warning("sweep_expired: symlink rejected uid=%s rel=%s", uid, rel_path)
                    failed += 1
                    continue
                # resolve して files_dir 配下に収まることを確認してから削除する
                try:
                    p.resolve().relative_to(files_dir.resolve())
                except ValueError:
                    common._log.warning("sweep_expired: path outside files_dir, skipping uid=%s rel=%s",
                                 uid, rel_path)
                    failed += 1
                    continue
                p.unlink(missing_ok=True)
        except Exception as e:
            common._log.warning("sweep_expired: physical delete failed uid=%s fid=%s: %s", uid, fid, e)
            failed += 1
            continue
        deleted += 1

    if deleted or failed:
        common._log.info("sweep_expired: deleted=%d failed=%d", deleted, failed)
    return {"deleted": deleted, "failed": failed}


def _gc_orphan_workspace_files() -> dict:
    """台帳に無い物理ファイル（孤児）を best-effort で掃除する。

    - DB 不可 / user 取得不可なら触らない。無効化ユーザーの領域は保持する。
    - `files_dir` 配下のみ・symlink は触らない・advisory lock で upload と直列化する。
    - 台帳の live rel_path 集合に無い物理ファイルのみ削除する（lock 内で `no_live_upload_for_path` を再確認する）。
    - 守ること: 名前は濁点の形をそろえて（NFC）台帳と比べる。Mac で控えを戻すと、ファイルの名前は分けた形（NFD）になっている。
      lock と再確認は、置いてある名前とそろえた名前の両方で行う（成果物の登録は、置いてある名前で lock する）。lock は名前の順に取る。
    - 共有 RAG（ES/Neo4j）には触れない。
    """
    base = common._USERS_DIR.resolve()
    if not base.is_dir():
        return {"skipped": "no_users_dir"}
    deleted, failed = 0, 0
    for udir in base.iterdir():
        if udir.is_symlink() or not udir.is_dir():
            continue
        uid = udir.name
        # 親コンポーネント（workspace/・files/）の symlink を拒否し、files_dir の実体が udir 配下に収まることを確認してから触る
        ws_dir = udir / "workspace"
        files_dir = ws_dir / "files"
        if ws_dir.is_symlink() or files_dir.is_symlink() or not files_dir.is_dir():
            continue
        try:
            files_dir.resolve().relative_to(udir.resolve())
        except ValueError:
            common._log.warning("gc_orphan: files_dir escapes user dir, skipping uid=%s", uid)
            continue
        try:
            u = store.get_user(uid)  # DB 不可 → 例外 → この uid は触らない
        except Exception as e:
            common._log.warning("gc_orphan: user lookup failed uid=%s: %s", uid, e)
            continue
        # user 不明（None）は削除しない。disabled も保持
        if u is None or u.get("status") == "disabled":
            continue
        try:
            live = store.live_workspace_rel_paths(uid)  # DB 不可 → 例外 → 触らない
        except Exception as e:
            common._log.warning("gc_orphan: live rel paths failed uid=%s: %s", uid, e)
            continue
        for p in sorted(files_dir.iterdir()):  # files/ 直下（rel_path = ファイル名）
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                rel = unicodedata.normalize("NFC", p.name)
                if rel in live or p.name in live:
                    continue  # 台帳に生きている = 正規ファイル（保持）
                names = sorted({p.name, rel})
                with contextlib.ExitStack() as locks:
                    for name in names:
                        locks.enter_context(store.workspace_file_lock(uid, name))
                    if not all(store.no_live_upload_for_path(uid, name) for name in names):
                        continue  # lock 中に upload 検出 = 保持
                    # lock 内で user 状態を再確認（scan 後に disabled 化されていれば保持）
                    try:
                        u2 = store.get_user(uid)
                    except Exception:
                        continue  # DB 不可 = 触らない
                    if u2 is None or u2.get("status") == "disabled":
                        continue
                    try:
                        p.resolve().relative_to(files_dir.resolve())  # base-confined 再確認
                    except ValueError:
                        common._log.warning("gc_orphan: outside files_dir uid=%s rel=%s", uid, rel)
                        failed += 1
                        continue
                    p.unlink(missing_ok=True)
                    deleted += 1
            except Exception as e:
                common._log.warning("gc_orphan: failed uid=%s file=%s: %s", uid, p.name, e)
                failed += 1
    if deleted or failed:
        common._log.info("gc_orphan: deleted=%d failed=%d", deleted, failed)
    return {"deleted": deleted, "failed": failed}


def _sweep_expired_codex_sessions() -> dict:
    """会話ごとの Codex resume セッション（`workspace/.codex-sessions/{cid}`）の TTL 掃除。

    保持日数は admin 設定 `codex_session_retention_days`（未設定は既定30日・`settings_view.effective_codex_session_retention_days` が判定。
    0 を明示したときはスイープしない）。判定はディレクトリ自体の mtime。
    - system_settings 取得不可・users_dir 不在なら削除しない。symlink は触らない。
    - 削除は `.codex-sessions/{cid}` 配下に閉じ込め確認（relative_to）してから行う。
    - 共有 RAG（ES/Neo4j）には触れない。実行中・再開可能・所有者不明の会話は残す。
    子エージェントの rollout も同じディレクトリ木のため `shutil.rmtree(cdir)` が一括で消す。
    """
    try:
        retention_days = settings_view.effective_codex_session_retention_days(store.get_system_settings())
    except Exception as e:
        common._log.warning("sweep_expired_codex_sessions: system_settings 取得失敗、skip: %s", e)
        return {"skipped": "settings_unreachable"}
    if retention_days <= 0:
        return {"skipped": "unlimited"}
    base = common._USERS_DIR.absolute()
    if not retention.safe_dir(base) or not base.is_dir():
        return {"skipped": "no_users_dir"}
    cutoff = time.time() - retention_days * 86400
    deleted, failed = 0, 0
    for udir in base.iterdir():
        sessions_root = udir / "workspace" / ".codex-sessions"
        if udir.is_symlink() or not udir.is_dir():
            continue
        if sessions_root.parent.is_symlink():
            if sessions_root.parent.exists():
                common._log.warning("sweep_expired_codex_sessions: sessions dir escapes user dir, skipping uid=%s", udir.name)
            continue
        if sessions_root.is_symlink() or not sessions_root.is_dir():
            continue
        for cdir in sessions_root.iterdir():
            try:
                if not retention.expired_session(cdir, cutoff):
                    continue
                with retention.session_guard(udir.name, int(cdir.name), lock=True) as reason:
                    if reason or not retention.expired_session(cdir, cutoff):
                        continue
                    _remove_codex_session_dir(cdir, sessions_root)
                    deleted += 1
            except Exception as e:
                common._log.warning("sweep_expired_codex_sessions: failed uid=%s cid=%s: %s", udir.name, cdir.name, e)
                failed += 1
    if deleted or failed:
        common._log.info("sweep_expired_codex_sessions: deleted=%d failed=%d", deleted, failed)
    return {"deleted": deleted, "failed": failed}


def _sweep_expired_announcements() -> dict:
    """掲載終了日時（expire_at）を過ぎたお知らせを物理削除する（掲示板の公開/削除タイマー）。

    削除は `store.delete_expired_announcements()`（DELETE 文自体に条件を持たせ、削除の瞬間に各行の最新状態を再評価する）に一本化する。
    監査は fail-open（背景ポーラの自動処理のため、書けなくても削除は成功のまま）。
    """
    try:
        rows = store.delete_expired_announcements()  # DB 不可なら例外 → 呼出元が握って skip
    except Exception as e:
        common._log.warning("sweep_expired_announcements: DB unreachable, skipping: %s", e)
        return {"skipped": "db_unreachable"}
    deleted = 0
    for row in rows:
        deleted += 1
        try:
            store.audit("system:sweep", "announcement.expired_deleted", "announcement",
                        f"announcement:{row['id']}",
                        before_state={"title": row["title"], "category": row["category"],
                                     # 削除の根拠（掲載期間）を監査に残す
                                     "publish_at": row["publish_at"].isoformat() if row.get("publish_at") else None,
                                     "expire_at": row["expire_at"].isoformat() if row.get("expire_at") else None},
                        outcome="success", severity="info")
        except Exception as e:
            common._log.warning("sweep_expired_announcements: audit write failed id=%s (fail-open, "
                         "delete kept): %s", row["id"], e)
    if deleted:
        common._log.info("sweep_expired_announcements: deleted=%d", deleted)
    return {"deleted": deleted}


def _run_workspace_maintenance() -> None:
    """期限切れ TTL 掃除・孤児 GC・掲示板タイマーの自動削除・Codex resume セッションの保持期限掃除を順に best-effort 実行する（起動時と定期ループ共通）。"""
    try:
        _sweep_expired_workspace()
    except Exception as e:
        common._log.warning("workspace maintenance (sweep) error: %s", e)
    try:
        _gc_orphan_workspace_files()
    except Exception as e:
        common._log.warning("workspace maintenance (gc) error: %s", e)
    try:
        _sweep_expired_announcements()
    except Exception as e:
        common._log.warning("workspace maintenance (announcements sweep) error: %s", e)
    try:
        _sweep_expired_codex_sessions()
    except Exception as e:
        common._log.warning("workspace maintenance (codex session sweep) error: %s", e)


def _sweep_expired_on_startup(stop=None):
    """起動時に期限切れ workspace ファイル掃除＋孤児 GC を別スレッドで実行する（best-effort）。lifespan が起動時に呼ぶ。

    `stop`（threading.Event）が立っていれば実行せず終了する。起動したスレッドを返し、lifespan が終了時（PG プールを閉じる前）に join する。
    """
    import threading

    def _run():
        if stop is not None and stop.is_set():
            return
        try:
            _run_workspace_maintenance()
        except Exception:
            pass  # startup を止めない

    t = threading.Thread(target=_run, daemon=True, name="sherpa-ws-ttl")
    t.start()
    return t


# 個人ファイルの期限切れ掃除・孤児 GC などを繰り返す間隔（秒）。
WORKSPACE_MAINTENANCE_INTERVAL_SEC = 3600.0


def _start_workspace_maintenance_loop(stop):
    """個人ファイルの期限切れ掃除・孤児 GC・掲示板の自動削除・Codex セッションの保持期限掃除を `WORKSPACE_MAINTENANCE_INTERVAL_SEC` ごとに繰り返す常駐スレッドを起動する（best-effort・`stop`（threading.Event）が立つと終了）。起動時の 1 回は `_sweep_expired_on_startup` が行う。起動したスレッドを返す。"""
    import threading

    def _loop():
        while not stop.wait(WORKSPACE_MAINTENANCE_INTERVAL_SEC):
            try:
                _run_workspace_maintenance()
            except Exception as e:
                common._log.warning("workspace maintenance loop error: %s", e)

    t = threading.Thread(target=_loop, daemon=True, name="sherpa-ws-maintenance")
    t.start()
    return t


def _backfill_turn_metrics_on_startup():
    """起動時に `turn_metrics` の行が無い回答だけを別スレッドで補完する（best-effort・冪等・起動を止めない）。"""
    import threading

    def _run():
        try:
            from sherpa.store.turn_metrics import backfill_missing
            r = backfill_missing()
            common._log.info("turn_metrics 起動時補完: written=%s failed=%s", r["written"], r["failed"])
        except Exception as e:
            common._log.warning("turn_metrics 起動時補完に失敗しました（起動は続行・次回起動で再試行）: %s", e)

    threading.Thread(target=_run, daemon=True, name="sherpa-turn-metrics-backfill").start()
