"""FastAPI を読まない共有の依存（個人 workspace の置き場・Neo4j の driver とセッション）。API と回答の実行の両方が読む。
守ること: `fastapi`・`starlette` を import しない。
"""
from __future__ import annotations

import atexit
import logging
import os
import threading
from contextlib import contextmanager
from pathlib import Path

_log = logging.getLogger("sherpa")

# 個人 workspace のルート。env 読みはここだけ。
_USERS_DIR = Path(os.environ.get("SHERPA_USERS_DIR", "data/users"))


def _neo4j_driver_config() -> tuple[str, str, str]:
    from sherpa.ingest.world_neo4j import default_neo4j_uri  # 接続先の既定は world_neo4j に一本化
    return (
        default_neo4j_uri(),
        os.environ.get("NEO4J_USER", "neo4j"),
        os.environ.get("NEO4J_PASSWORD", "sherpa_dev"),
    )


# driver はプロセス内シングルトン。接続先タプルが変わったら作り直す（スレッドセーフ）。
_neo4j_driver_lock = threading.Lock()
_neo4j_driver = None
_neo4j_driver_key: tuple[str, str, str] | None = None


def _driver():
    """プロセス内シングルトンの Neo4j driver（スレッドセーフ・接続先が変わったら作り直す）。接続は `.session()` 使用時まで遅延する。"""
    global _neo4j_driver, _neo4j_driver_key
    key = _neo4j_driver_config()
    with _neo4j_driver_lock:
        if _neo4j_driver is not None and _neo4j_driver_key == key:
            return _neo4j_driver
        stale = _neo4j_driver
        from neo4j import GraphDatabase

        from sherpa import graph_connection
        drv = GraphDatabase.driver(
            key[0], auth=(key[1], key[2]),
            notifications_min_severity="OFF",   # 未使用エッジ型の警告などを抑止
            **graph_connection.limits(),
        )
        _neo4j_driver = drv
        _neo4j_driver_key = key
    if stale is not None:
        try:
            stale.close()
        except Exception:
            pass
    # ロック内で確定したローカル参照を返す（shutdown との競合で None を返さない）。
    return drv


def close_neo4j_driver() -> None:
    """Neo4j driver を閉じる（`lifespan` の shutdown から）。未生成なら何もしない・多重呼び出し可。"""
    global _neo4j_driver, _neo4j_driver_key
    with _neo4j_driver_lock:
        drv, _neo4j_driver, _neo4j_driver_key = _neo4j_driver, None, None
    if drv is not None:
        try:
            drv.close()
        except Exception:
            _log.warning("Neo4j driver のクローズに失敗しました（プロセス終了時のベストエフォート）", exc_info=True)


atexit.register(close_neo4j_driver)


@contextmanager
def neo4j_session():
    """Neo4j セッションの open/close。streaming は generator の内側で使うこと（iteration 前に session が閉じる）。
    driver は共有し、session だけ毎回 open/close する。接続の確かめは最初の問い合わせまで遅らせる。
    """
    from sherpa import graph_connection
    drv = _driver()
    with drv.session() as s:
        yield graph_connection.CheckedSession(s, drv, _neo4j_driver_config()[0])
