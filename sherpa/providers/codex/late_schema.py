"""出力の形をあとから付ける: 調べる実行には `--output-schema` を付けず、調べ終えたら同じセッションを resume して形の指定つきで 1 回まとめる。
設計: docs/design/codex.md「出力の形をあとから付ける（一時的な回避策）」
"""
from __future__ import annotations

import os

from ..base import _node
from .codex_attempt import _absorb_last_message_fallback, _attempt
from .process import _read_last_message_fallback
from .turn_candidates import _absorb_mcp_sidecar, _salvage_body, _update_structured_state

ENV_MODELS = "SHERPA_CODEX_LATE_SCHEMA_MODELS"

_SHAPE_HEAD = (
    "新しい調査はしないでください。ここまでに調べた内容だけで、決められた形で回答を出してください。"
    "調べ終えて利用者に答えられるなら `status` を `final` に、まだ調べることが残っているなら `in_progress` にして"
    "`next_step` に次にやることを書いてください。"
)
_SHAPE_TAIL = "`claims` には根拠にした資料と箇所を入れてください。"
# 調べる実行が最後の回答を出しているとき（本文はその回答を使う）
SHAPE_PROMPT = (
    _SHAPE_HEAD
    + "`answer` には結論を 1〜3 文で書いてください（詳しい本文は直前の回答をそのまま使うので、書き直さないでください）。"
    + _SHAPE_TAIL
)
# 調べる実行が最後の回答を出さずに終わったとき（本文はまとめる実行の answer を使う）
SHAPE_PROMPT_FULL = (
    _SHAPE_HEAD
    + "`answer` には利用者の元の質問への回答の本文（結論と根拠）を書いてください。そのまま利用者に見せるので、この指示や途中の経緯には触れないでください。"
    + _SHAPE_TAIL
)


def _listed_models() -> set[str]:
    return {m.strip() for m in os.environ.get(ENV_MODELS, "").split(",") if m.strip()}


def split_schema_args(provider, st, schema_args: list[str]) -> list[str]:
    """`--output-schema` の引数を控え、あとから付ける構成なら毎回の起動引数から外す（戻り値＝起動引数へ足す分）。
    Codex(Ollama) 構成で、このターンのモデル名が環境変数の一覧と完全一致するときだけ有効。"""
    st._schema_argv = schema_args
    st._late_schema = provider._ollama_base_url is not None and provider.model in _listed_models()
    return [] if st._late_schema else schema_args


def _shape_due(ctx, st) -> bool:
    """調べる実行の後にまとめる実行を流すか（正常終了・調べる実行が自分で形どおりの final を出していない・確認で終わっていない・停止していない・resume できる）。"""
    stopped = (ctx.stop_event is not None and ctx.stop_event.is_set()) or st._wall_clock_state["hit"]
    final_ready = st._latest_structured is not None and st._latest_structured.get("status") == "final"
    return (st._late_schema and st.attempt_returncode == 0 and st.got_any_line
            and not final_ready
            and st.codex_question is None and not stopped
            and st._session_persistence_enabled and bool(st.thread_id or st.resume_sid))


def _shape(self, ctx, st, decision):
    """まとめる実行を 1 回流す。形が読めれば本文を調べる実行の最後の回答（`st._late_body`）に差し替え、読めなければまとめる実行を無かったことにする。"""
    # ① 調べる実行の値を控える
    saved_len, pre_structured = len(st._agent_msgs), len(st._structured_answers)
    saved = (st._agent_partial, st._attempt_msgs_start, st._latest_structured,
             st.got_any_line, st.attempt_returncode, st._turn_failed, st._turn_failed_code)
    ran_tools, question = st._attempt_ran_tools, st.codex_question
    tool_use = {k: getattr(st._tool_use, k) for k in st._tool_use.__slots__}
    # ② 形の指定つきで resume する
    yield _node(f"cx-shape-{st._attempt_no + 1}", "think", "回答をまとめる",
                "調べた内容から、回答と根拠を整理します", "done")
    yield from _attempt(self, ctx, st, decision, True,
                        prompt_text=SHAPE_PROMPT if st._late_body[1] else SHAPE_PROMPT_FULL, shape=True)
    _absorb_last_message_fallback(st)
    _update_structured_state(st)
    # ③ まとめる実行は調べる実行の値を変えない
    st._attempt_ran_tools, st.codex_question = ran_tools, question
    for k, v in tool_use.items():
        setattr(st._tool_use, k, v)
    shaped = st._structured_answers[pre_structured:]
    if st._latest_structured is None and not shaped:
        del st._agent_msgs[saved_len:]
        (st._agent_partial, st._attempt_msgs_start, st._latest_structured,
         st.got_any_line, st.attempt_returncode, st._turn_failed, st._turn_failed_code) = saved
        return
    # ④ 本文は調べる実行の最後の回答（取れていなければ、まとめる実行の answer のまま）
    if st._late_body[1]:
        for s in [*shaped, st._latest_structured]:
            if s is not None:
                s["answer"] = st._late_body[1]


def run_attempt(self, ctx, st, decision, use_resume: bool, prompt_text: str | None = None):
    """調べる実行を 1 回流して取り込み、あとから付ける構成なら本文を控え、条件を満たせば続けてまとめる実行を 1 回流す。無効なときは `_attempt` と取り込みだけ。"""
    yield from _attempt(self, ctx, st, decision, use_resume, prompt_text=prompt_text)
    _absorb_last_message_fallback(st)
    _update_structured_state(st)
    _absorb_mcp_sidecar(st)
    if st._late_schema:
        # 最後の回答は、Codex が `-o` に書く最終メッセージ（道具の前の途中経過は入らない。出さずに終われば空）。
        # 最後の回答を出さずに終わった調べる実行では、前の調べる実行の本文を残す。受理の境界かセッションが変わったら残さない
        last = _read_last_message_fallback(st._last_message_path)
        era = (st._structured_answers_valid_from, st._resume_fallback_happened)
        body = _salvage_body(last) if last and last != st._stale_last_message else ""
        if body or st._late_body[0] != era:
            st._late_body = (era, body)
    if _shape_due(ctx, st):
        yield from _shape(self, ctx, st, decision)
