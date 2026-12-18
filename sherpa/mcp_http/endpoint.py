"""HTTP の窓口の宛先（待つ場所・URL・閉じる口の道筋）。`mcp` ライブラリを読み込まず、回答の側（共有の仮想環境）からも読める。
設計: docs/design/codex.md「MCP の道具」
"""
from __future__ import annotations

import http.client
import os

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
PORT_ENV = "SHERPA_MCP_HTTP_PORT"
MCP_PATH = "/mcp"
CLOSE_PATH = "/close"


def port_from_env() -> int:
    try:
        p = int(os.environ.get(PORT_ENV, "") or DEFAULT_PORT)
    except ValueError:
        return DEFAULT_PORT
    return p if 0 < p < 65536 else DEFAULT_PORT


def mcp_url(port: int | None = None) -> str:
    return f"http://{HOST}:{port or port_from_env()}{MCP_PATH}"


WINDOW = "window"
OTHER = "other"
DOWN = "down"


def _ask(port: int, method: str, path: str, timeout: float) -> tuple[int, str, bytes]:
    conn = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        return resp.status, resp.getheader("WWW-Authenticate") or "", resp.read(512)
    finally:
        conn.close()


def probe(port: int | None = None, timeout: float = 1.0) -> str:
    """127.0.0.1 のそのポートにいるのが窓口か（`WINDOW`）・別のものか（`OTHER`）・何も応答しないか（`DOWN`）。プロキシを通さない。
    窓口とみなすのは ① 鍵なしの GET `/mcp` が 401 で `WWW-Authenticate` が `Bearer` ② 鍵なしの POST `/close` が 401 で `invalid_key`、の両方。"""
    port = port or port_from_env()
    try:
        status, auth, _ = _ask(port, "GET", MCP_PATH, timeout)
    except (OSError, http.client.HTTPException):
        return DOWN
    if status != 401 or not auth.lower().startswith("bearer"):
        return OTHER
    try:
        status, _, body = _ask(port, "POST", CLOSE_PATH, timeout)
    except (OSError, http.client.HTTPException):
        return OTHER
    return WINDOW if status == 401 and b'"invalid_key"' in body else OTHER


def reachable(port: int | None = None, timeout: float = 1.0) -> bool:
    """窓口が応答するか（`probe` が `WINDOW`）。"""
    return probe(port, timeout) == WINDOW
