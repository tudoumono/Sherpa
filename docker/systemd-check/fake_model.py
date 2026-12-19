#!/usr/bin/env python3
"""確かめ用の偽の Responses API（https・127.0.0.1）。scripts/bench/answer_load_check.py の偽のモデルと同じ台本（道具を 1 回呼んでから文字の回答）を返す。
1 回の応答の前に待つ秒数は DELAY_FILE の数字で変えられる（停止・起こし直しの確かめで回答を実行中のまま保つため）。

使い方: python fake_model.py <port> <cert.pem> <key.pem> <delay_file>
"""
from __future__ import annotations

import ssl
import sys
from pathlib import Path

APP = Path("/opt/sherpa/Sherpa")
sys.path[:0] = [str(APP), str(APP / "scripts/bench")]

import answer_load_check as alc


class _DelayFromFile(alc.FakeModel):
    """応答の前の待ちを、毎回ファイルから読む偽のモデル。"""

    def __init__(self, delay_file: Path):
        self._delay_file = delay_file
        super().__init__(0.0, grep=1, fulltext=0, names=0)

    @property
    def delay(self) -> float:
        try:
            return float(self._delay_file.read_text().strip() or 0)
        except (OSError, ValueError):
            return 0.0

    @delay.setter
    def delay(self, _value) -> None:
        pass


def main() -> int:
    port, cert, key, delay_file = int(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4])
    from http.server import ThreadingHTTPServer
    model = _DelayFromFile(delay_file)
    model.server.server_close()
    server = ThreadingHTTPServer(("127.0.0.1", port), alc._model_handler(model))
    server.daemon_threads = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    print(f"fake model: https://127.0.0.1:{port}/openai/v1", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
