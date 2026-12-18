"""回答の記録（`messages.answer`）からターンを対応付ける CTE とトークンの列（試験が集計結果を照合する基準）。"""
from __future__ import annotations


# `messages.answer` JSON から直接ターンを対応付ける CTE。本番の集計は `turn_metrics` を読む `_build_usage_turns` を使い、`_USAGE_TURN_CTE`・`_usage_tok`・`_usage_token_sum_cols`・`_USAGE_TOKEN_WHERE` はテストが集計結果を照合する基準としてだけ使う。
# 対応付け: conversation 内で各 user メッセージの直後に来る最初の assistant メッセージだけをその user ターンの返答として数える。turn_no は user メッセージの累積カウントで、user 行と直後の assistant 行が同じ turn_no を持つことでペアリングする。`answer`（JSONB）もペアリングして持ち回る。
# `numbered` の基点スキャンは、期間内にメッセージを1件でも持つ会話 `touched`（DISTINCT conversation_id）への明示 JOIN に絞る（呼び出し側は `(start_ts, end_exclusive_ts)` をこの CTE 用にも渡す）。
# 絞りは会話単位で行う（行単位で `created_at` で間引くと id 順と created_at が逆転する並びで turn_no がずれ、別ターンの assistant が誤結合する）。
# `message_id`/`message_created_at`（assistant 側の messages.id/created_at）は利用明細エクスポート（`usage_export_turns`）が回答番号として使う。
_USAGE_TURN_CTE = (
    "WITH touched AS ("
    "  SELECT DISTINCT conversation_id FROM messages WHERE created_at >= %s AND created_at < %s"
    "), numbered AS ("
    "  SELECT m.id, m.conversation_id, m.role, m.lens, m.personal, m.answer, m.created_at, "
    "    c.user_id, c.version, "
    "    SUM(CASE WHEN m.role='user' THEN 1 ELSE 0 END) "
    "      OVER (PARTITION BY m.conversation_id ORDER BY m.id "
    "            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS turn_no "
    "  FROM touched t JOIN messages m ON m.conversation_id = t.conversation_id "
    "  JOIN conversations c ON c.id = m.conversation_id "
    "  WHERE c.deleted_at IS NULL AND c.origin='own' "
    "), assistant_replies AS ("
    "  SELECT DISTINCT ON (conversation_id, turn_no) conversation_id, turn_no, lens, answer, "
    "    id AS message_id, created_at AS message_created_at "
    "  FROM numbered WHERE role='assistant' AND turn_no > 0 "
    "  ORDER BY conversation_id, turn_no, id "
    "), turns AS ("
    "  SELECT n.user_id, n.version, n.conversation_id, n.created_at AS turn_created_at, "
    "    n.personal AS user_personal, ar.lens, ar.answer, ar.message_id, ar.message_created_at "
    "  FROM numbered n LEFT JOIN assistant_replies ar "
    "    ON ar.conversation_id = n.conversation_id AND ar.turn_no = n.turn_no "
    "  WHERE n.role='user' "
    ")"
)


# messages.answer->'usage' からトークン使用量を集計する SQL 断片。answer->'usage' は `{provider, model, input_tokens, cached_input_tokens, output_tokens, reasoning_output_tokens}`。想定外データ（非数値・欠落）は 0 に畳む。フィールド名はコード内リテラルのため f-string 埋め込みは安全。
def _usage_tok(field: str) -> str:
    return (f"CASE WHEN (answer->'usage'->>'{field}') ~ '^[0-9]+$' "
            f"THEN (answer->'usage'->>'{field}')::bigint ELSE 0 END")


def _usage_token_sum_cols() -> str:
    return ("COUNT(*) AS turns, "
            f"SUM({_usage_tok('input_tokens')}) AS input, "
            f"SUM({_usage_tok('cached_input_tokens')}) AS cached_input, "
            f"SUM({_usage_tok('output_tokens')}) AS output, "
            f"SUM({_usage_tok('reasoning_output_tokens')}) AS reasoning_output")


# usage を持つ user ターン（対応 assistant 返答に answer.usage がある）だけを集計対象にする WHERE 追加句。
_USAGE_TOKEN_WHERE = " AND jsonb_typeof(answer->'usage')='object' "
