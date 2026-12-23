"""回答の調査がグラフを読むときの Neo4j への接続。接続に短い期限を付け、つながらない相手へ続けてつなぎに行かない。

取り込み・構築の書き込みと動作確認の直接の接続は、ここを通らない。
守ること: 期限は接続の確立までに限る。つながった後の問い合わせの上限は、問い合わせごとの設定に任せる。
"""
from __future__ import annotations

import threading
import time

from . import mcp_context

CONNECT_SEC = 3.0
REST_SEC = 30.0  # 接続の失敗の後、同じ接続先へつなぎに行かない時間

_lock = threading.Lock()
_rest_until: dict[str, float] = {}  # 接続先 → つなぎ直してよくなる時刻（プロセスごと）


def limits() -> dict:
    """driver に渡す接続の期限（接続の確立・握手と認証を含む取得・再試行）。"""
    return {"connection_timeout": CONNECT_SEC, "connection_acquisition_timeout": CONNECT_SEC,
            "max_transaction_retry_time": CONNECT_SEC}


def verify(driver, uri: str, *, fresh: bool = False) -> None:
    """つながることを確かめる。つながらなければ例外（`DriverError`）を送出し、その接続先を `REST_SEC` の間休ませる。
    ① 休ませている間は、つなぎに行かずに同じ種類の例外を送出する ② 期限つきで確かめる ③ つながったら休みの記録を消す
    `fresh` は作ったばかりの driver（空き待ちが起きない）。取得の時間切れも接続の失敗とみなす。
    守ること: 認証の誤り・サーバーの過負荷・接続の空き待ちでは休ませない。動作確認は休みを無視し、失敗しても休みを設定しない。
    """
    from neo4j.exceptions import ConnectionAcquisitionTimeoutError, ServiceUnavailable

    checking = mcp_context.is_check()
    if not checking:
        with _lock:
            resting = time.monotonic() < _rest_until.get(uri, 0.0)
        if resting:
            raise ServiceUnavailable("関係グラフへの接続に失敗した直後のため、接続を試みませんでした")
    try:
        driver.verify_connectivity()
    except (ServiceUnavailable, ConnectionAcquisitionTimeoutError, OSError) as exc:
        if not checking and (fresh or not isinstance(exc, ConnectionAcquisitionTimeoutError)):
            with _lock:
                _rest_until[uri] = time.monotonic() + REST_SEC
        raise
    with _lock:
        _rest_until.pop(uri, None)


def open_driver(**options):
    """読み取り用の driver を作り、つながることを確かめて返す（閉じるのは呼び出し側）。つながらなければ閉じて例外を送出する。"""
    from neo4j import GraphDatabase

    from .ingest import world_neo4j
    env = world_neo4j._env()
    driver = GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]), **limits(), **options)
    try:
        verify(driver, env["uri"], fresh=True)
    except BaseException:
        driver.close()
        raise
    return driver


class CheckedSession:
    """最初の問い合わせの直前に接続を確かめるセッション。問い合わせをしないターンでは接続しない。"""

    def __init__(self, session, driver, uri: str):
        self._session, self._driver, self._uri = session, driver, uri
        self._checked = False

    def run(self, *args, **kwargs):
        if not self._checked:
            verify(self._driver, self._uri)
            self._checked = True
        return self._session.run(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._session, name)
