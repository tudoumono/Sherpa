"""チャットターンの出来事の列（`chat_turn_events`）の読み書き。1 ターン分の思考イベントを番号（`seq`・1 から）付きで残し、購読が cursor から読む。
中身は SSE へそのまま流す JSON の文字列で、解釈しない。件数・バイト・最後の番号は `chat_turn_runs` の行が持つ（表の作成は `store/chat_runs.py`）。
設計: docs/design/chat.md「停止と同時実行」
"""
from __future__ import annotations

import json

from .chat_runs import UNFINISHED, UNFINISHED_SQL, _ensure_table
from .db import _connect

# 1 ターンの上限（件数・バイト）。超えたら古い方から捨てる。先頭 1 件と直近 1 件は必ず残す。
MAX_EVENTS = 2000
MAX_BYTES = 2_000_000


def append(turn_id: str, payload: dict) -> bool:
    """出来事を 1 件足す。行が無い（会話ごと消えた）ときは足さずに False。
    ① 行の番号・件数・バイトを進める ② 出来事を足す ③ 上限を超えた分を、先頭（`seq=1`）と今足した 1 件を残して古い方から捨て、捨てた数を数える。
    """
    body = json.dumps(payload, ensure_ascii=False, default=str)
    nbytes = len(body.encode("utf-8"))
    _ensure_table()
    with _connect() as c:
        row = c.execute(
            "UPDATE chat_turn_runs SET event_seq=event_seq+1, event_count=event_count+1, event_bytes=event_bytes+%s "
            "WHERE turn_id=%s RETURNING event_seq, event_count, event_bytes", (nbytes, turn_id)).fetchone()
        if row is None:
            return False
        c.execute("INSERT INTO chat_turn_events (turn_id, seq, body, nbytes) VALUES (%s,%s,%s,%s)",
                  (turn_id, row["event_seq"], body, nbytes))
        count, total, trimmed, freed = row["event_count"], row["event_bytes"], 0, 0
        while count > 2 and (count > MAX_EVENTS or total > MAX_BYTES):
            gone = c.execute(
                "DELETE FROM chat_turn_events WHERE turn_id=%s AND seq=("
                "  SELECT min(seq) FROM chat_turn_events WHERE turn_id=%s AND seq > 1) RETURNING nbytes",
                (turn_id, turn_id)).fetchone()
            if gone is None:
                break
            count, total = count - 1, total - gone["nbytes"]
            trimmed, freed = trimmed + 1, freed + gone["nbytes"]
        if trimmed:
            c.execute("UPDATE chat_turn_runs SET event_count=event_count-%s, event_bytes=event_bytes-%s, "
                      "events_trimmed=events_trimmed+%s WHERE turn_id=%s", (trimmed, freed, trimmed, turn_id))
    return True


def read_after(turn_id: str, cursor: int) -> tuple[bool, list[tuple[int, str]]] | None:
    """`cursor`（seq）より後の出来事と、ターンが終わっているか。行が無い・会話に結び付く前のときは None。
    守ること: 終わりの状態と出来事は 1 つの問い合わせで読む（終わったと見えたときは、それまでの出来事が全部入っている）。
    """
    _ensure_table()
    with _connect() as c:
        rows = c.execute(
            "SELECT r.status, r.conversation_ref, e.seq, e.body FROM chat_turn_runs r "
            "LEFT JOIN chat_turn_events e ON e.turn_id=r.turn_id AND e.seq > %s "
            "WHERE r.turn_id=%s ORDER BY e.seq", (cursor, turn_id)).fetchall()
    if not rows or rows[0]["conversation_ref"] is None:
        return None
    return rows[0]["status"] not in UNFINISHED, [(r["seq"], r["body"]) for r in rows if r["seq"] is not None]


def sweep_finished(ttl_seconds: float, max_total_bytes: int) -> list[str]:
    """終わったターンの出来事を捨て、捨てたターンに印（`events_cleared_at`）を付ける。捨てたターンの ID を返す。
    ① 終わってから `ttl_seconds` を過ぎたもの ② 残りの合計が `max_total_bytes` を超える分を、終わった古い順に。実行中のターンは捨てない。
    ③ 終わった行のうち会話の無いもの（会話を消されて保持を過ぎた・結び付く前の予約）は、行ごと消す（出来事も連鎖で消える）。
    ④ 捨てたターンのうち、開始から終わりまでの間の回答が会話にあるものは、途中記録（`progress`）も外す。
    守ること: 会話に回答が無いターンの途中記録は外さない。
    """
    _ensure_table()
    with _connect() as c:
        cleared = [r["turn_id"] for r in c.execute(
            f"SELECT turn_id FROM chat_turn_runs WHERE NOT {UNFINISHED_SQL} AND events_cleared_at IS NULL "
            "AND COALESCE(finished_at, started_at) < now() - make_interval(secs => %s)", (ttl_seconds,)).fetchall()]
        held = c.execute(
            f"SELECT turn_id, event_bytes FROM chat_turn_runs WHERE NOT {UNFINISHED_SQL} AND events_cleared_at IS NULL "
            "AND NOT (turn_id = ANY(%s)) ORDER BY COALESCE(finished_at, started_at), turn_id", (cleared,)).fetchall()
        total = sum(r["event_bytes"] for r in held)
        for r in held:
            if total <= max_total_bytes:
                break
            cleared.append(r["turn_id"])
            total -= r["event_bytes"]
        c.execute(f"DELETE FROM chat_turn_runs WHERE NOT {UNFINISHED_SQL} AND conversation_id IS NULL AND ("
                  "conversation_ref IS NULL OR COALESCE(finished_at, started_at) < now() - make_interval(secs => %s))",
                  (ttl_seconds,))
        if cleared:
            c.execute("UPDATE chat_turn_runs r SET events_cleared_at=now(), event_count=0, event_bytes=0, "
                      "  progress=CASE WHEN EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id=r.conversation_id "
                      "    AND m.role='assistant' AND m.created_at >= r.started_at AND m.created_at <= r.finished_at) "
                      "  THEN NULL ELSE r.progress END "
                      "WHERE r.turn_id = ANY(%s)", (cleared,))
            c.execute("DELETE FROM chat_turn_events WHERE turn_id = ANY(%s)", (cleared,))
    return cleared
