"""窓口の起動。127.0.0.1 だけで待ち、uvicorn の worker は 1 つ（文脈の表をプロセス内に持つため）。"""
from __future__ import annotations

import sys

import uvicorn

from .. import log_setup, proxy_bypass
from .server import HOST, create_app, port_from_env


def main() -> None:
    try:
        log_setup.configure_logging(owner="mcp")
    except Exception as e:
        print(f"ログの設定に失敗しました（続行します）: {type(e).__name__}", file=sys.stderr)
    proxy_bypass.apply()
    port = port_from_env()
    uvicorn.run(create_app(port), host=HOST, port=port, workers=1, timeout_graceful_shutdown=10)


if __name__ == "__main__":
    main()
