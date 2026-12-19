"""引き継ぐ会話の発言を新しい会話へ複製し、質問と回答を結び直す。"""
from psycopg.types.json import Json


def copy_messages(c, new_cid, messages):
    ids = [m["id"] for m in messages if m.get("id") is not None]
    sent_to = {r["id"]: r["sent_to"] for r in c.execute(
        "SELECT id, sent_to FROM messages WHERE id = ANY(%s)", (ids,)).fetchall()} if ids else {}
    questions = {}
    for m in messages:
        answer = m.get("answer")
        if isinstance(answer, dict) and "user_message_id" in answer:
            answer = {**answer, "user_message_id": questions.get(answer["user_message_id"])}
        inserted = c.execute(
            "INSERT INTO messages (conversation_id, role, content, lens, route, trace, answer, personal, sent_to) "
            "VALUES (%s,%s,%s,%s,NULL,NULL,%s,FALSE,%s) RETURNING id",  # route/trace は常に NULL・personal=FALSE。送り先の印は写す。
            (new_cid, m["role"], m["content"], m.get("lens"),
             Json(answer) if answer is not None else None, sent_to.get(m.get("id")))).fetchone()
        if m["role"] == "user" and m.get("id") is not None:
            questions[m["id"]] = inserted["id"]
