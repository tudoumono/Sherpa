"""出力の形をあとから付ける: 調べる実行には `--output-schema` を付けず、調べ終えたら同じセッションを resume して形の指定つきで 1 回まとめる。
設計: docs/design/codex.md「出力の形をあとから付ける（一時的な回避策）」
"""
from __future__ import annotations

import os

from ... import codex_agents_md
from ..base import _node
from . import write_stage
from .codex_attempt import _absorb_last_message_fallback, _attempt
from .process import _read_last_message_fallback
from .turn_candidates import _absorb_call_facts, _salvaged_body, _update_structured_state

ENV_MODELS = "SHERPA_CODEX_LATE_SCHEMA_MODELS"

_SHAPE_HEAD = (
    "今回は新しい調査はしないでください。ここまでに調べた内容だけで、決められた形で回答を出してください。"
    "調べ終えて利用者に答えられるなら `status` を `final` に、まだ調べることが残っているなら `in_progress` にして"
    "`next_step` に次にやることを書いてください。"
)
_SHAPE_TAIL = "`claims` には根拠にした資料と箇所を入れてください。"
# 調べる実行が最後の回答を出しているとき（本文はその回答を使う）
SHAPE_PROMPT = (
    _SHAPE_HEAD
    + "`answer` には結論を 1〜3 文で書いてください（詳しい本文は直前の回答をそのまま使うので、書き直さないでください）。"
)
# 調べる実行が最後の回答を出さずに終わったとき（本文はまとめる実行の answer を使う）
SHAPE_PROMPT_FULL = (
    _SHAPE_HEAD
    + "`answer` には利用者の元の質問への回答の本文（結論と根拠）を書いてください。そのまま利用者に見せるので、この指示や途中の経緯には触れないでください。"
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
    stopped = ((ctx.stop_event is not None and ctx.stop_event.is_set()) or st._wall_clock_state["hit"]
               or write_stage.stopped(st))
    final_ready = st._latest_structured is not None and st._latest_structured.get("status") == "final"
    return (st._late_schema and st.attempt_returncode == 0 and st.got_any_line
            and not final_ready
            and st.codex_question is None and not stopped
            and st._session_persistence_enabled and bool(st.thread_id or st.resume_sid))


def _kept_body(st):
    """まとめる実行の本文に差し替える、調べる実行の最後の回答の組（途中の回答と書いたものは差し替えない・無ければ None）。"""
    body = st._late_body[1]
    return body if body is not None and body.status != "in_progress" else None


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
    st._shape_attempts.add(st._attempt_no + 1)  # この実行の質問は、呼び出しの記録からも取り込まない
    prompt = SHAPE_PROMPT if _kept_body(st) is not None else SHAPE_PROMPT_FULL
    if st._schema_v2:
        prompt += _SHAPE_TAIL
    sid = st.thread_id or st.resume_sid
    if sid != st._schema_instructions_sid:
        layer = None if st._direct_read_ok else st._layer
        prompt += "\n" + codex_agents_md.deferred_schema_instructions(st._schema_v2, layer)
    yield from _attempt(self, ctx, st, decision, True, prompt_text=prompt, shape=True)
    if st.attempt_returncode == 0 and st.got_any_line:
        st._schema_instructions_sid = sid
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
    # ④ 本文は調べる実行の最後の回答（組の本文と切れた印だけを差し替え、状態はまとめる実行のまま。取れていなければ、まとめる実行の answer のまま）
    kept = _kept_body(st)
    if kept is not None:
        for s in [*shaped, st._latest_structured]:
            if s is not None:
                s.update(answer=kept.text, cut=kept.cut)


def run_attempt(self, ctx, st, decision, use_resume: bool, prompt_text: str | None = None):
    """調べる実行を 1 回流して取り込み、あとから付ける構成なら本文を控え、条件を満たせば続けてまとめる実行を 1 回流す。無効なときは `_attempt` と取り込みだけ。"""
    known = len(st._structured_answers)
    yield from _attempt(self, ctx, st, decision, use_resume, prompt_text=prompt_text)
    _absorb_last_message_fallback(st)
    _update_structured_state(st)
    _absorb_call_facts(st)
    if st._late_schema:
        # 最後の回答は、Codex が `-o` に書く最終メッセージ（道具の前の途中経過は入らない。出さずに終われば空）。
        # 最後の回答を出さずに終わった調べる実行では、前の調べる実行の本文を残す。受理の境界かセッションが変わったら残さない
        last = _read_last_message_fallback(st._last_message_path, st._answer_notices, st._attempt_no)
        era = (st._structured_answers_valid_from, st._resume_fallback_happened)
        body = _salvaged_body(last) if last and last != st._stale_last_message else None
        if body is not None or st._late_body[0] != era:
            st._late_body = (era, body)
        if body is None and st._late_body[1] is not None:
            # この実行が最終メッセージを出さずに終わった: 控えた本文を、この実行が足した途中の回答（短い一文など）に置き換えさせない
            st._structured_answers[known:] = [a for a in st._structured_answers[known:] if a["status"] != "in_progress"]
        if body is not None:
            # 最後の回答より前の途中の回答（本文と根拠）は残さず、この本文を途中の回答として控える（まとめる実行が失敗しても、この本文が回答になる）
            shaped_itself = st._latest_structured is not None  # 最後の回答が、自分で決められた形になっている
            old = known if shaped_itself else len(st._structured_answers)
            st._structured_answers[era[0]:old] = [a for a in st._structured_answers[era[0]:old]
                                                  if a["status"] == "final" and a.get("origin") != "late"]
            if not shaped_itself:
                # 状態は本文を書いた出力の状態（final／in_progress／状態なし）の 1 つだけ
                st._structured_answers.append({"status": body.status, "answer": body.text, "next_step": None, "claims": [],
                                               "cut": body.cut, "origin": "late", "msg_idx": len(st._agent_msgs) - 1})
    if _shape_due(ctx, st):
        yield from _shape(self, ctx, st, decision)
