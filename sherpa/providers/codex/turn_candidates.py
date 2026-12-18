"""1 回の実行（attempt）の最終出力から、回答の候補・継続の要否・呼び出しの記録の事実の取り込みを決める補助。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import json

from ... import tool_call_log
from .answer_body import Body
from .continuation import _needs_continuation
from .process import _read_last_message_fallback
from .structured import _parse_structured, _parse_structured_v2


def _continuation_msgs(st) -> list[str]:
    """`_needs_continuation` へ渡す completed message＝最新 attempt の分（`_agent_msgs[_attempt_msgs_start:]`）。その attempt が agent_message を1つも出さず（`_agent_partial` も空）に終わった場合は、それ以前の蓄積（`_agent_msgs` 全件）で判定する。"""
    latest = st._agent_msgs[st._attempt_msgs_start:]
    return latest if (latest or st._agent_partial) else st._agent_msgs


def _stamp_msg_idx(st, parsed: dict, text: str, pos: int | None = None) -> dict:
    """構造化候補に、元の出力の `_agent_msgs` 上の位置（`msg_idx`）を付ける（差し戻した後の続きを、この位置の次から数える）。
    `pos` が無いときは、最新 attempt の出力で同じ文のものの位置（`-o` が既にある出力と同じ文のとき）、無ければ末尾。"""
    if pos is None:
        _same = [i for i in range(st._attempt_msgs_start, len(st._agent_msgs)) if st._agent_msgs[i].strip() == text.strip()]
        pos = _same[-1] if _same else len(st._agent_msgs) - 1
    parsed["msg_idx"] = pos
    return parsed


def _update_structured_state(st) -> None:
    """`_schema_on` のとき、最新 attempt の最終出力（`-o` を第一候補・無ければ最後の完了 agent_message）を `_parse_structured` で検証し、`_latest_structured` を更新する（継続要否の判定はこの1件だけを見る）。毎 attempt 終了直後に呼ぶ。`_schema_on` が偽なら何もしない。
    見出し候補（`_structured_answers`）には最新 attempt の agent_message 全件を順に検証して合格したものを積む（後続の message が壊れていても先の有効な `final` を失わないため）。最終候補（`-o` 優先）は、最後の agent_message と同一テキストでない別ソースのときだけ追加で積む。
    """
    if not st._schema_on:
        return
    _parse_fn = _parse_structured_v2 if st._schema_v2 else _parse_structured
    _latest_msgs = st._agent_msgs[st._attempt_msgs_start:]
    for _i, _m in enumerate(_latest_msgs):
        _parsed = _parse_fn(_m)
        if _parsed is not None:
            st._structured_answers.append(_stamp_msg_idx(st, _parsed, _m, st._attempt_msgs_start + _i))
    _fb = _read_last_message_fallback(st._last_message_path, st._answer_notices, st._attempt_no)
    if _fb and _fb == st._stale_last_message:
        _fb = None  # `_absorb_last_message_fallback` と同じ staleness 規則
    _last_msg = _latest_msgs[-1] if _latest_msgs else None
    _final_text = _fb or _last_msg
    st._latest_structured = _parse_fn(_final_text) if _final_text else None
    if st._latest_structured is not None and _final_text != _last_msg:
        st._structured_answers.append(_stamp_msg_idx(st, st._latest_structured, _final_text))


def _continuation_pending(st) -> bool:
    """継続要否。`_schema_on` は最新 attempt の構造化出力の status で判定する（無し/不正/`in_progress` はすべて未完了）。無効時は平文ヒューリスティック。"""
    if st._schema_on:
        return st._latest_structured is None or st._latest_structured["status"] == "in_progress"
    return _needs_continuation(_continuation_msgs(st), st._agent_partial)


def _candidate_choice(st) -> tuple[dict | None, int | None, str]:
    """`_candidate_final` の選択結果（候補・受理境界以降の final の中の位置・選んだ理由 refs_block／claims／last／none）。"""
    # 回答の後に届いた通知（`<subagent_notification>`）への短い返事も `final` で来る。最後の1件を鵜呑みにせず、出典の行（『参照した資料』）を持つ最後の final、次に主張（`claims`）を持つ最後の final を優先する。
    _finals = [s for s in st._structured_answers[st._structured_answers_valid_from:]
               if s.get("status") == "final"]
    for _reason, _has in (("refs_block", lambda s: "参照した資料" in (s.get("answer") or "")),
                          ("claims", lambda s: bool(s.get("claims")))):
        for i in range(len(_finals) - 1, -1, -1):
            if _has(_finals[i]):
                return _finals[i], i, _reason
    return (_finals[-1], len(_finals) - 1, "last") if _finals else (None, None, "none")


def _candidate_final(st) -> dict | None:
    """`_structured_answers_valid_from` 以降で最後の `final`（見出し/主張として採用しうる候補）。継続の判定は `_latest_structured` ではなくこの候補の有無で見る（final の後に in_progress が出ても、その final は見出し選択の対象になり得るため）。`_pick_structured_body`/`_pick_structured_claims` もこの関数を使い、継続の判定と見出し選択が別々の final を見ないようにする。"""
    return _candidate_choice(st)[0]


_TRUNCATED_NOTICE = "回答が途中で切れた可能性があります。\n\n"
# 構造化出力から本文を取り出せなかったときの決まった文（本物の回答ではない）。
NO_ANSWER_TEXT = "回答を取り出せませんでした。もう一度お試しください。"
# 受理しなかった final（道具ゼロの促しの前の回答）を、調べ直しで新しい final が得られずに返すときの注記。
_REJECTED_FINAL_NOTICE = "資料とソースを調べ直す前の回答です（調べ直した後の回答は得られませんでした）。\n\n"


def _top_level_answer(text: str, key: str = "answer") -> str:
    """途中で切れていてもよい JSON オブジェクトから、最上位キー `key`（既定 `answer`）の文字列値だけを取り出す（入れ子の値・配列・文字列以外は対象外）。取れなければ空文字。"""
    n, i, depth = len(text), 0, 0
    while i < n:
        c = text[i]
        if c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            if depth == 1 and text[i + 1:j] == key:
                k = j + 1
                while k < n and text[k] in " \t\r\n":
                    k += 1
                if k < n and text[k] == ":":
                    k += 1
                    while k < n and text[k] in " \t\r\n":
                        k += 1
                    if k < n and text[k] == '"':
                        m = k + 1
                        while m < n and text[m] != '"':
                            m += 2 if text[m] == "\\" else 1
                        frag = text[k + 1:m]
                        for cut in (frag, frag[:-1]):  # 末尾が `\` で切れた断片は 1 文字落として復号する
                            try:
                                return json.loads(f'"{cut}"').strip()
                            except ValueError:
                                continue
                    return ""
            i = j
        i += 1
    return ""


def _unfenced_json(text: str) -> str:
    """全体が 1 つのコードブロック（言語の指定が無いか json）で、中身が JSON オブジェクトらしいときだけ中身を返す（閉じの囲みは無くてもよい）。それ以外は元の文字列のまま。"""
    head, sep, rest = text.partition("\n")
    if not sep or not head.startswith("```") or head[3:].strip().lower() not in ("", "json"):
        return text
    lines = rest.rstrip().split("\n")
    if lines[-1].strip() == "```":
        lines.pop()
    if any(ln.lstrip().startswith("```") for ln in lines):
        return text
    inner = "\n".join(lines).strip().removesuffix("```").rstrip()
    return inner if inner.startswith("{") else text


def _salvage_body(text: str) -> str:
    """構造化として解釈できなかった出力から、利用者へ見せられる本文を取り出す。JSON らしい出力（コードブロックに包まれたものを含む）は最上位の `answer` 文字列だけ、JSON でない平文はそのまま使う。取れなければ空文字。"""
    _t = _unfenced_json((text or "").strip())
    if not _t:
        return ""
    if _t.startswith(("{", "[")):
        return _top_level_answer(_t) if _t.startswith("{") else ""
    return _t


def _cut_json(text: str) -> bool:
    """途中で切れた JSON か。"""
    text = _unfenced_json((text or "").strip())
    if not text.startswith("{"):
        return False
    try:
        json.loads(text)
    except ValueError:
        return True
    return False


def own_status(declared: str | None, text: str) -> str | None:
    """本文を書いた出力の状態。出力が final／in_progress を書いていればそれ、書いていなければ作業宣言だけの本文を in_progress、ほかは状態なし。"""
    if declared in ("final", "in_progress"):
        return declared
    return "in_progress" if _needs_continuation([text]) else None


def _declared_status(text: str) -> str:
    """JSON らしい出力（コードブロックに包まれたものを含む・途中で切れていてもよい）が最上位に書いた `status`。無ければ空文字。"""
    t = _unfenced_json((text or "").strip())
    return _top_level_answer(t, "status") if t.startswith("{") else ""


def _salvaged_body(text: str) -> Body | None:
    """形の読めない出力から取り出した本文の組（取れなければ None）。"""
    body = _salvage_body(text)
    if not body:
        return None
    return Body(body, own_status(_declared_status(text), body), _cut_json(text), "salvaged")


def _body_of(cand: dict, origin: str | None = None) -> Body:
    """候補の組（本文・状態・切れた印・出どころ・主張と照らし合わせ）。状態は候補の status の 1 つだけ。"""
    return Body(cand["answer"].strip(), cand.get("status"), bool(cand.get("cut")),
                origin or cand.get("origin", "model"), claims=list(cand.get("claims") or []),
                claims_invalid=int(cand.get("claims_invalid") or 0),
                reconciliation=list(cand.get("reconciliation") or []),
                reconciliation_invalid=int(cand.get("reconciliation_invalid") or 0))


def _candidate_bodies(st) -> list[tuple[Body, dict | None]]:
    """受理の境界より後の候補を、届いた順の組の並びにする（`(組, 元の候補)`・途中で切れた出力から取り出した組は元の候補なし）。
    形の読めた候補と、形の読めない途中で切れた出力（その位置に候補が無いもの）を、出力の位置の順に並べる。"""
    valid = st._structured_answers[st._structured_answers_valid_from:]
    before = st._structured_answers[:st._structured_answers_valid_from]
    start = before[-1].get("msg_idx", -1) + 1 if before else 0
    taken = {c.get("msg_idx") for c in valid}
    items = [(c.get("msg_idx", len(st._agent_msgs)), i, _body_of(c), c) for i, c in enumerate(valid)]
    for pos, m in enumerate([*st._agent_msgs, st._agent_partial]):
        if pos < start or pos in taken or not m or not _cut_json(m):
            continue
        body = _salvaged_body(m)
        if body is not None:
            items.append((pos, -1, body, None))
    return [(b, c) for _p, _i, b, c in sorted(items, key=lambda x: (x[0], x[1]))]


def _rejected_choice(st, bodies: list[tuple[Body, dict | None]]) -> tuple[Body, list]:
    """差し戻した final の組と、その後の途中の内容の注記（続きの本文ごとに出どころを 1 つに決め、その印だけで切れたかを見る）。"""
    rejected = [x for x in st._structured_answers[:st._structured_answers_valid_from]
                if x.get("status") == "final" and (x.get("answer") or "").strip()][-1]
    answer = rejected["answer"].strip()
    followup = st._agent_msgs[rejected.get("msg_idx", st._attempt_msgs_start - 1) + 1:]
    partials: dict[str, bool] = {}
    for text, cut in [*((b.text, b.cut) for b, c in bodies if c is not None),
                      *((_salvage_body(m), _cut_json(m)) for m in [*followup, st._agent_partial])]:
        if text and text != answer:
            partials.setdefault(text, cut)
    notes = [("truncated", _TRUNCATED_NOTICE)] if rejected.get("cut") or any(partials.values()) else []
    notes.append(("ledger_unfinished", _REJECTED_FINAL_NOTICE))
    if partials:
        notes.append(("partial_followup", "続きの調査で得た途中の内容（未確定）:\n\n" + "\n\n".join(partials)))
    return _body_of(rejected, "rejected"), notes


def _select(st) -> tuple[Body | None, dict, list]:
    """返す本文の組を 1 か所で選ぶ（副作用なし・`(組, 選び方, 足す注記)`）。
    ① 受理の境界より後の final（出典の行を持つ最後・主張を持つ最後・最後の順。途中で切れた final は、切れていない final が無く、
    形の読めた候補より後に届いたときだけ）
    ② 差し戻した final ③ 受理の境界より後の最後の途中の回答 ④ 形の読めない出力から取り出した本文 ⑤ 決まった文。"""
    bodies = [(b, c) for b, c in _candidate_bodies(st) if b.text]
    cut_note = [("truncated", _TRUNCATED_NOTICE)]
    # ① 受理の境界より後の final
    finals = [(b, c) for b, c in bodies if b.status == "final" and c is not None and c.get("status") == "final"]
    for reason, has in (("refs_block", lambda b: "参照した資料" in b.text), ("claims", lambda b: bool(b.claims)),
                        ("last", lambda b: True)):
        for i in range(len(finals) - 1, -1, -1):
            if has(finals[i][0]):
                return finals[i][0], {"picked_index": i, "reason": reason}, cut_note if finals[i][0].cut else []
    none = {"picked_index": None, "reason": "none"}
    last_cand = max((i for i, (_b, c) in enumerate(bodies) if c is not None), default=-1)
    cut_finals = [b for b, c in bodies[last_cand + 1:] if b.status == "final"]  # 形の読めた候補より後に届いた、途中で切れた final
    if cut_finals:
        return cut_finals[-1], none, cut_note
    # ② 差し戻した final
    if any(x.get("status") == "final" and (x.get("answer") or "").strip()
           for x in st._structured_answers[:st._structured_answers_valid_from]):
        body, notes = _rejected_choice(st, bodies)
        return body, none, notes
    # ③ 最後の途中の回答
    if bodies:
        return bodies[-1][0], none, cut_note if bodies[-1][0].cut else []
    # ④ 形の読めない出力（壁時計の打ち切り等で JSON が途中で切れた）。最新 attempt の出力を先に見る
    if st._agent_msgs or st._agent_partial:
        latest = st._agent_msgs[st._attempt_msgs_start:]
        for m in [*reversed([*latest, st._agent_partial]), *reversed(st._agent_msgs[:st._attempt_msgs_start])]:
            body = _salvaged_body(m)
            if body is not None:
                return body, none, cut_note
        return Body(NO_ANSWER_TEXT, None, False, "none"), none, []
    return None, none, []


def _pick_structured_body(st) -> Body | None:
    """返す本文の組を選び（`_select`）、選び方と注記をターンの状態へ移して、その組を返す。"""
    body, pick, notes = _select(st)
    st._candidate_pick = pick
    for note in notes:
        if note[0] != "truncated" or not any(isinstance(n, tuple) and n[0] == "truncated" for n in st._answer_notices):
            st._answer_notices.append(note)
    return body


def _absorb_call_facts(st) -> None:
    """呼び出しの記録の事実を毎 attempt 終了直後（自動継続の判定より前）に取り込む（待つと、`ask_user` があっても in_progress のまま自動継続を回してしまう）。読んだ doc_id は `_mcp_read_docs`/`_mcp_listed_docs` へ重複なく合流させる。
    非サンドボックス経路（`codex_home is None`）は model-shell が記録の置き場へ偽の行を書き得るため、読取記録・確認カード・障害コードは取り込まず、打ち切りの件数だけを取り込む。
    """
    if st._call_log_dir is None:
        return
    facts = tool_call_log.call_facts(st._call_log_dir, st.turn_uid, st._shape_attempts)
    if st.codex_home is not None:
        for _c in facts.faults:
            if _c not in st._mcp_error_codes:
                st._mcp_error_codes.append(_c)
        # 記録の置き場が model-shell から不可視（permission profile の `:root deny` 配下）のときだけ、出典・会話の制御に効く事実を信用する。
        for _d in facts.reads:
            if _d not in st._mcp_read_docs:
                st._mcp_read_docs.append(_d)
        for _d in facts.listed:
            if _d not in st._mcp_listed_docs and _d not in st._mcp_read_docs:
                st._mcp_listed_docs.append(_d)
        if st.codex_question is None and facts.ask is not None:
            st.codex_question = facts.ask
    # 記録は毎回先頭から全件を読み直すため、`+=` で加算せず最新の全量スナップショットで上書きする（二重計上しない）。
    st._mcp_tool_result_clipped = facts.limits["tool_result_clipped"]
    st._mcp_search_truncated = facts.limits["search_truncated"]
    st._mcp_coverage_write_failed = facts.limits["coverage_write_failed"]
    st._wall_clock_state["refused"] = facts.limits["write_stage_refused"]


def _chosen(st) -> Body | None:
    """選んだ本文の組（仕上げで選び終えていればそれ、まだならここで選ぶ）。"""
    return st._body if getattr(st, "_body", None) is not None else _select(st)[0]


def _pick_structured_claims(st) -> list[dict]:
    """選んだ本文の組と同じ出力の `claims`（v1 形・`_schema_v2` 無効時は空リスト）。"""
    if not st._schema_v2:
        return []
    body = _chosen(st)
    return list(body.claims) if body is not None else []


def _pick_structured_claims_invalid(st) -> int:
    """選んだ本文の組と同じ出力の `claims_invalid`（形式不正で除かれた主張の件数）。v1 形・`_schema_v2` 無効時は 0。"""
    if not st._schema_v2:
        return 0
    body = _chosen(st)
    return body.claims_invalid if body is not None else 0


def _pick_structured_reconciliation(st) -> tuple[list[dict], int]:
    """選んだ本文の組と同じ出力の照らし合わせ `(行, 形式不正で除かれた件数)`。v1 形・`_schema_v2` 無効時は `([], 0)`。"""
    if not st._schema_v2:
        return [], 0
    body = _chosen(st)
    return (list(body.reconciliation), body.reconciliation_invalid) if body is not None else ([], 0)
