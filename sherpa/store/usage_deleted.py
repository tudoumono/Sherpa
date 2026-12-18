"""会話を物理削除する前に、その会話の回答の利用量を `usage_events`（`kind='chat-deleted'`）へ合計して残す。
設計: docs/design/usage.md「削除した会話の利用量」
"""
from __future__ import annotations

from . import turn_metrics
from .usage_agg import turn_sql, vocab


def keep_usage_before_delete(c, conversation_id) -> int:
    """渡された接続 `c` のトランザクションの中で、会話 `conversation_id` の利用量の合計の行を書く。戻り値は書いた行の数。
    ① `turn_metrics` 行の欠けた回答を埋める（埋められない回答は、消す前の集計にも入っていないので飛ばす） ② 集計と同じ数え方で合計して書く。
    守ること: 会話の行を消す前に呼ぶ。②の例外は外へ出す（呼び出し側は会話も消さない）。
    """
    rows = c.execute(
        "SELECT m.id, m.created_at, m.lens, m.personal, m.answer FROM messages m "
        "LEFT JOIN turn_metrics tm ON tm.message_id = m.id "
        "WHERE m.conversation_id = %s AND m.role = 'assistant' AND m.answer IS NOT NULL "
        "  AND tm.message_id IS NULL ORDER BY m.id",
        (conversation_id,),
    ).fetchall()
    for r in rows:
        if isinstance(r["answer"], dict):
            turn_metrics.upsert_best_effort(c, message_id=r["id"], conversation_id=conversation_id,
                                            created_at=r["created_at"], lens=r["lens"], personal=r["personal"],
                                            answer=r["answer"])
    return c.execute(turn_sql._deleted_chat_usage_insert_sql(),
                     (vocab._DELETED_CHAT_KIND, conversation_id)).rowcount
