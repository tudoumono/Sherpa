"""資料フォルダの管理のエンドポイントの共有の土台（ルーター・ロガー・文言と定数・進み具合の平文・受付の補助・ログインと管理者の判定）。"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import psycopg
from fastapi import APIRouter, HTTPException

from sherpa import store, world_admin_service
from sherpa.deps import (  # noqa: F401  兄弟の部品は base を通して引く
    _WORLD_PATTERN,
    _WorldField,
    _browse_roots,
    _current_user,
    _require_admin,
    _resolve_world,
    _under_roots,
)
from sherpa.grep_tool import valid_world  # noqa: F401  兄弟の部品は base を通して引く
from sherpa.ingest.runs import stage_progress
from sherpa.preview_service import build_preview, build_preview_graph  # noqa: F401  兄弟の部品は base を通して引く

_log = logging.getLogger("sherpa")
_GRAPH_UNAVAILABLE_MESSAGE = "取り込み状況を読み込めませんでした。時間をおいてやり直してください"

# 短時間ロック（recount/reconvert 等）の待ち上限。他の排他処理（rebind/delete 等）と競合したら長時間ブロックせず 409 を返して再試行を促す。
_EXTRACT_LOCK_TIMEOUT_MS = 10_000

_INGEST_UNAVAILABLE_MESSAGE = "取り込み台帳を読めませんでした。時間をおいてやり直してください"

# `extraction_snapshot.flags` は際限なく増えうる（`runs.failed_list._failed_files_summary` の 200 件上限と同様）ため、status 応答では打ち切って total/truncated を併記する。
_STATUS_FLAGS_LIMIT = 200

_STAGE_LABELS = {
    "accepted": "受け付けました",
    "scanning": "フォルダを確認中",
    "office_md": "資料を読み取り中",
    "graph_build": "資料どうしの関係を確認中",
    "es_index": "検索できるように登録中",
    "finalize": "仕上げ中",
    "deleting": "検索用データを削除中",
}
_STEP_LABELS = {
    "archive_extract": "圧縮ファイルの中身を確認しています",
    "staging_clean": "前回の作りかけを片付けています",
    "prefetch_plan": "資料を読み取る順序を準備しています",
    "prefetch_close": "資料の読み取り準備を片付けています",
    "cache_prune": "古い読み取り結果を片付けています",
    "ocr_routes": "画像の中の文字を読む準備をしています",
    "publish": "読み取った資料を使える状態にしています",
    "graph_defs": "ソース資料を読み取っています",
    "graph_links": "ソース資料どうしの関係を確認しています",
    "graph_mentions": "資料に書かれた名前を確認しています",
    "ledger_rows": "資料の一覧を作っています",
    "neo4j_load": "資料どうしの関係を保存しています",
    "ledger_write": "資料の一覧を保存しています",
    "embed_vectors": "意味でも探せるように登録しています",
    "embed_cache": "検索の準備結果を整理しています",
    "es_bulk": "検索できるように登録しています",
    "es_swap": "新しい検索結果へ切り替えています",
    "es_compact": "検索用データを整理しています",
    "fill_vectors": "意味で探すための情報を補っています",
    "reconcile": "使われなくなった検索用データを片付けています",
    "scan_report": "取り込みの件数を数えています",
    "mem_wait": "メモリの空きを待っています",
}

# 単一登録契約（標準 MVP は登録元フォルダを全体で 1 本）の下で、まだ存在しない world を新規登録する試みを仲裁する固定キー（`world_create` 専用）。
# 暫定 wid ごとに `background._REGISTRY` へ登録すると別フォルダの競合登録が衝突せず、負けた方が 202 受付済みのまま背景で failed になるため、新規登録の試みは全てこの固定キーで仲裁する（単一 worker 前提）。`op`/`fingerprint` が一致（同一 path/label/world_id の二重クリック）すれば合流、不一致なら受付前に 409。ただし DB の先読みと登録の間のごく短い窓で競合した場合は、202 を返したあと背景で failed になりうる。
_NEW_WORLD_REGISTRY_KEY = "__new_world__"


def _plain_progress(progress: dict | None) -> dict | None:
    """内部の段キーは保ったまま、画面へ返す名前だけを平文へ置き換える。"""
    if not isinstance(progress, dict):
        return None
    out = dict(progress)
    out["stage_label"] = _STAGE_LABELS.get(out.get("stage"), "取り込みを進めています")
    if out.get("step"):
        if out["step"] == "low_disk":
            out["step_label"] = "ディスクの空きを確認しています"
        else:
            out["step_label"] = _STEP_LABELS.get(out["step"], "現在の作業を進めています")
    return out


def _run_worker_or_503(wid: str, fn):
    """worker 層の呼び出し（`run`/`_run_locked`/`rerun`）を実行し、想定外の例外（PG/Neo4j 接続断・台帳読取失敗等）を捕捉して固定文言の 503 に変換する共通ハンドラ。best-effort で `ingest_runs` に理由付き failed を記録してから 503 を返す。
    `HTTPException`・`psycopg.errors.LockNotAvailable` 等、呼び出し元が個別に判定するステータスはそのまま伝播させる。worker 側が既に理由付きで記録済みの例外（`_sherpa_ingest_run_recorded` 属性）は再記録しない。
    """
    try:
        return fn()
    except (HTTPException, psycopg.errors.LockNotAvailable):
        raise
    except Exception as e:
        if not getattr(e, "_sherpa_ingest_run_recorded", False):
            try:
                store.add_ingest_run(wid, status="failed", source_doc_ids=[],
                                     extraction_snapshot={"docs": 0, "nodes": 0, "edges": 0,
                                                           "flags": [{"doc": None, "action": "blocked",
                                                                      "reason": f"unexpected_error:{e.__class__.__name__}"}],
                                                           "degraded": True},
                                     created_by="admin")
            except Exception:
                _log.warning("失敗記録（ingest_runs）自体に失敗しました（best-effort）", exc_info=True)
        _log.warning("worker 呼び出しが想定外の例外で失敗しました wid=%s", wid, exc_info=True)
        raise HTTPException(503, _INGEST_UNAVAILABLE_MESSAGE) from e


def _initial_progress() -> dict:
    """受付時（`create_run`）に run 行と同時に確定する初期進捗。実際の最初の段は各操作の背景本体が上書きする。"""
    return {"stage": "accepted", "stage_label": stage_progress.STAGE_LABELS["accepted"],
            "done": None, "total": None, "updated_at": datetime.now(timezone.utc).isoformat()}


def _fingerprint(payload: dict) -> str:
    """正規化 payload の fingerprint（多重クリック合流の一致判定用・プロセス内の等価比較のみ）。canonical JSON 文字列をそのまま使う。"""
    import json
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)

# router に tags を持たせない（各デコレータの tags と二重になりルート表 golden が一致しなくなる）。
ingest_preview_router = APIRouter()
worlds_router = APIRouter()
ingest_runs_router = APIRouter()


def _world_admin_http_error(exc: world_admin_service.WorldAdminError) -> HTTPException:
    """service 層の分類済みエラーを HTTP status code へ対応付ける（メッセージはそのまま返す）。"""
    if isinstance(exc, world_admin_service.WorldAdminValidationError):
        return HTTPException(422, str(exc))
    if isinstance(exc, world_admin_service.WorldAdminNotFoundError):
        return HTTPException(404, str(exc))
    if isinstance(exc, world_admin_service.WorldAdminConflictError):
        return HTTPException(409, str(exc))
    return HTTPException(503, str(exc))


_public_world = world_admin_service.public_world
