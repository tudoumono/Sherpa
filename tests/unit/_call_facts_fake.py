"""偽の codex の中で、子の道具のサーバーの代わりに、事実の欄（`facts`）つきの呼び出しの記録の行を書く断片。

置き場とターンの ID は、偽の窓口の鍵の控え（`tests/_mcp_window_fake.py`・Codex のプロセスの環境変数 `SHERPA_MCP_HTTP_KEY`）
から読む（本物の道具のサーバーが鍵の文脈から読むのと同じ値）。偽の codex は `python3` で動くので標準のものだけを使う。
"""
from __future__ import annotations

import json

import _mcp_window_fake

DEFINE = _mcp_window_fake.READ_CONTEXT + r'''
def _write_call_facts(rows, turn=None, directory=None, proc=4343):
    import json as _json, pathlib as _pl
    env = _mcp_key_context()
    d = _pl.Path(directory or env["SHERPA_MCP_CALL_LOG_DIR"])
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"calls-{proc}-1.jsonl"
    done = len(path.read_text(encoding="utf-8").splitlines()) if path.is_file() else 0
    with open(path, "a", encoding="utf-8") as f:
        for i, r in enumerate(rows, start=done + 1):
            if isinstance(r, str):
                f.write(r + "\n")
                continue
            row = {"v": 1, "turn": env.get("SHERPA_MCP_TURN_ID", "") if turn is None else turn, "conv": None,
                   "attempt": None, "proc": proc, "seq": i, "call_id": f"{proc}:{i}", "ts": float(i),
                   "status": "ok", **r}
            f.write(_json.dumps(row, ensure_ascii=False) + "\n")
'''


def snippet(rows: list, *, turn: str | None = None, directory: str | None = None) -> str:
    """`rows`（`{"tool": ..., "facts": {...}}` か、壊れた行の文字列）を記録へ書く偽 codex の断片。
    `turn` を渡すと別のターンの行として書く。`directory` を渡すとその置き場へ書く（偽の置き場）。"""
    return (DEFINE + f"_write_call_facts(__import__('json').loads({json.dumps(json.dumps(rows, ensure_ascii=False))}), "
            f"turn={turn!r}, directory={directory!r})\n")
