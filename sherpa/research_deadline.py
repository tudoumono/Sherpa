"""調べる時間の期限（窓口が Sherpa の道具を断り始める壁時計の時刻）の受け渡しと、期限の後に道具の代わりに返す文。
親は鍵の文脈 `SHERPA_MCP_RESEARCH_DEADLINE` に期限（UNIX 時刻の秒）を入れ、窓口はそれを読んで断る。
"""
from __future__ import annotations

import json
import time

ENV = "SHERPA_MCP_RESEARCH_DEADLINE"
# 期限による拒否の印（拒否の応答の `error` と、呼び出しの記録の事実 limits の語で同じ）。
REFUSED_CODE = "write_stage_refused"

WRITE_STAGE_TEXT = ("書く段です。道具を使わず、ここまでの結果で最終回答を書いてください。"
                    "確かめていない影響先と資料は『未確認』と書いてください。")


def parse(raw) -> float | None:
    """鍵の文脈の値を期限にする。無い・読めない・正でないときは None（期限なし）。"""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def refusal_body() -> dict:
    """期限の後に道具の代わりに返す応答の本体。"""
    return {"error": REFUSED_CODE, "message": WRITE_STAGE_TEXT}


def is_refusal(result) -> bool:
    """MCP の道具の結果（`content` を持つ dict）が、期限による拒否か。"""
    content = result.get("content") if isinstance(result, dict) else None
    for part in content if isinstance(content, list) else []:
        try:
            body = json.loads(part.get("text") or "") if isinstance(part, dict) else None
        except ValueError:
            continue
        if isinstance(body, dict) and body.get("error") == REFUSED_CODE:
            return True
    return False


def passed(deadline: float | None, now: float | None = None) -> bool:
    """期限を過ぎたか（期限なしは常に False）。"""
    return deadline is not None and (time.time() if now is None else now) >= deadline
