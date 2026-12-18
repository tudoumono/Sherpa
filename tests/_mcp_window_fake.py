"""試験用: 道具のサーバーの HTTP の窓口の境界（応答の確かめ・閉じる口・鍵の発行と無効化）を偽物にする。

窓口のプロセスは起こさない。鍵の発行が受け取った文脈（記録の置き場・ターンの ID など）は控えのファイル
（1 鍵 1 ファイルの JSON）に書き、鍵の値を「`KEY_PREFIX` ＋控えの場所」にする。偽の Codex は、Codex の
プロセスの環境変数 `SHERPA_MCP_HTTP_KEY` から控えを読む（`READ_CONTEXT` の断片）。
"""
from __future__ import annotations

import importlib
import itertools
import json
from pathlib import Path

KEY_PREFIX = "smk-fake:"

# 偽の Codex（`python3` で動く）に埋める断片。鍵の控えの文脈を dict で返す（偽の鍵でなければ空）。
READ_CONTEXT = r'''
def _mcp_key_context():
    import json as _json, os as _os, pathlib as _pl
    key = _os.environ.get("SHERPA_MCP_HTTP_KEY", "")
    if not key.startswith("smk-fake:"):
        return {}
    try:
        return _json.loads(_pl.Path(key[len("smk-fake:"):]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
'''


def install(setattr, keys_dir, record=None) -> None:
    """`setattr(obj, name, value)`（monkeypatch.setattr など）で窓口の境界を差し替える。
    `record` を渡すと、境界の呼び出しを 1 件ずつ list で渡す（固定の出力の記録用）。"""
    endpoint = importlib.import_module("sherpa.mcp_http.endpoint")
    turn = importlib.import_module("sherpa.providers.codex.mcp_http_turn")
    keys = importlib.import_module("sherpa.store.mcp_keys")
    keys_dir = Path(keys_dir)
    numbers = itertools.count(1)
    note = record or (lambda row: None)

    def probe(port=None, timeout=1.0):
        note(["mcp_http_probe", timeout])
        return endpoint.WINDOW

    def request(port, method, path, headers, timeout):
        note(["mcp_http", method, path, sorted(headers)])
        return 200

    def issue(context, *, user_id, world, ttl_sec):
        ctx = keys.validate_context(context)
        note(["mcp_key_issue", user_id, world, round(ttl_sec), sorted(ctx), ctx])
        keys_dir.mkdir(parents=True, exist_ok=True)
        path = keys_dir / f"{next(numbers)}.json"
        path.write_text(json.dumps(ctx, ensure_ascii=False), encoding="utf-8")
        return KEY_PREFIX + str(path)

    def revoke(key):
        note(["mcp_key_revoke", key])
        return True

    setattr(endpoint, "probe", probe)
    setattr(turn, "_request", request)
    setattr(keys, "issue_key", issue)
    setattr(keys, "revoke_key", revoke)


def context_of(key: str) -> dict:
    """偽の鍵の控えの文脈（偽の鍵でなければ空）。"""
    if not isinstance(key, str) or not key.startswith(KEY_PREFIX):
        return {}
    return json.loads(Path(key[len(KEY_PREFIX):]).read_text(encoding="utf-8"))
