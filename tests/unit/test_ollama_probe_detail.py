"""管理者向けの接続テストの失敗理由と秘密情報の非表示。"""
import socket
import urllib.error

import pytest

from sherpa.routers import ollama_probe


@pytest.mark.parametrize("error,expect", [
    (ConnectionRefusedError(), "拒否"), (socket.gaierror(), "名前"), (TimeoutError(), "時間切れ"),
    (ValueError("private"), "読めません"),
    (urllib.error.HTTPError("private", 401, "private", {}, None), "HTTP 401"),
])
def test_probe_failure_hint(error, expect):
    hint = ollama_probe.test_hint(error, 11434)
    assert expect in hint
    assert "private" not in hint
