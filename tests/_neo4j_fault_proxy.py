"""テスト用 Bolt 接続だけを、指定したクエリの送信直前で切断する。"""
from __future__ import annotations

import contextlib
import select
import socket
import threading
from urllib.parse import urlsplit


class FaultProxy:
    def __init__(self, upstream: str):
        parts = urlsplit(upstream)
        if parts.scheme != "bolt":
            raise ValueError("障害試験にはテスト用の bolt:// 接続先を指定してください")
        self._upstream = (parts.hostname or "127.0.0.1", parts.port or 7687)
        self.fired = threading.Event()
        self._marker, self._skip = b"", 0
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.uri = f"bolt://127.0.0.1:{self._listener.getsockname()[1]}"
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def arm(self, marker: str, skip: int = 0) -> None:
        self._marker, self._skip = marker.encode(), skip

    def restore(self) -> None:
        self._marker = b""
        self.fired.clear()

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        self._thread.join(timeout=1)

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            if self.fired.is_set():
                client.close()
                continue
            threading.Thread(target=self._pump, args=(client,), daemon=True).start()

    def _pump(self, client) -> None:
        tail = b""
        with client, contextlib.suppress(OSError), socket.create_connection(self._upstream, timeout=5) as server:
            server.settimeout(None)
            while not self.fired.is_set():
                ready, _, _ = select.select([client, server], [], [], 1)
                for src in ready:
                    data = src.recv(65536)
                    if not data:
                        return
                    marker = self._marker
                    if src is client and marker:
                        if marker in tail + data:
                            if not self._skip:
                                self.fired.set()
                                return
                            self._skip -= 1
                        tail = (tail + data)[1 - len(marker):]
                    (server if src is client else client).sendall(data)
