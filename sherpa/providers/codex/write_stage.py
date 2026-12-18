"""書く段の柵: 調べる時間の期限を窓口へ渡し、期限の後も道具を使い続ける実行を止めて書く段の文で resume し、
回答として返せる本文が無いまま終わったときは記録から作った資料の一覧を本文の代わりに返す。
状態はターンの時間の状態（`st._wall_clock_state`）に置く。
設計: docs/design/codex.md「書く段の柵と返す本文の組」
"""
from __future__ import annotations

import time

from ... import layer as layer_mod
from ... import research_deadline, scope as scope_mod, tool_call_log
from ...ingest import text_kind
from .process import _kill_session, _killpg
from . import answer_body

# 書く余裕（絶対の上限の前に調べるのをやめる秒）。絶対の上限が短いときは上限の 1/6 まで縮める。
WRITE_MARGIN_S = 300
# 期限の後に、道具の呼び出しかシェルのコマンドがこの回数続いたら実行を止める。
STOP_AFTER_CALLS = 2
_LIST_MAX = 20

_ANSWER_RULE = "最終回答はそのまま利用者に見せるので、利用者の元の質問への回答として書き、この指示や途中の経緯には触れないでください。"
WRITE_PROMPT = research_deadline.WRITE_STAGE_TEXT + _ANSWER_RULE
WRITE_PROMPT_SCHEMA = (research_deadline.WRITE_STAGE_TEXT + "`status` を `final` にしてください。"
                       "`final` の `answer` はそのまま利用者に見せるので、利用者の元の質問への回答として書き、"
                       "この指示や途中の経緯には触れないでください。")

# 回答の代わりに一覧だけを返すときの見出しと、その注記の種類（失敗の印。保存と利用統計の `notice_kinds` で数える）。
LIST_KIND = "listing_failed"
LIST_HEADING = ("回答を書けなかったため、調べた記録から資料の一覧だけを返します（AI の回答ではありません）。"
                "中身はどれも未確認として扱ってください。")
PARTIAL_HEADING = "書き終える前の途中の内容（未確定）:\n\n"


def _clock(st) -> dict:
    return st._wall_clock_state


def arm(st) -> dict:
    """調べる時間の期限を決めて控え、窓口の鍵の文脈へ足す分を返す（絶対の上限が無ければ期限なし・空）。"""
    limit = st._wall_clock_limit_s
    if limit <= 0:
        return {}
    deadline = time.time() + limit - min(WRITE_MARGIN_S, limit // 6)
    _clock(st)["deadline"] = deadline
    return {research_deadline.ENV: f"{deadline:.3f}"}


def fenced(st) -> bool:
    """調べる時間の期限を過ぎたか。"""
    return research_deadline.passed(_clock(st).get("deadline"))


def stopped(st) -> bool:
    """直前の実行を柵で止めたか（まだ書く段の文を送っていない）。"""
    return bool(_clock(st).get("stopped"))


def _resumable(st) -> bool:
    return bool(st._session_persistence_enabled and (st.thread_id or st.resume_sid))


def should_stop(st, e: dict, item: dict) -> bool:
    """期限の後に終わった、期限による拒否の印を持つ道具の呼び出し・シェルのコマンドを数え、続いたら止める印を立てて True を返す。
    resume できないターンは止めない（柔らかい柵と絶対の上限に任せる）。"""
    if e.get("type") != "item.completed" or stopped(st) or not fenced(st) or not _resumable(st):
        return False
    kind = item.get("type")
    clock = _clock(st)
    if kind == "mcp_tool_call" and item.get("tool") != "ask_user" and not research_deadline.is_refusal(item.get("result")):
        clock["calls"] = 0  # 期限による拒否でない呼び出しを挟んだら、続いていない
        return False
    if not (kind == "command_execution" or (kind == "mcp_tool_call" and item.get("tool") != "ask_user")):
        return False
    clock["calls"] = clock.get("calls", 0) + 1
    if clock["calls"] < STOP_AFTER_CALLS:
        return False
    clock["stopped"] = True
    clock["stops"] = clock.get("stops", 0) + 1
    return True


def stop_if_due(st, e: dict, item: dict, proc, reap_lock, reaped: dict, shape: bool) -> None:
    """期限による拒否を見たら数え、`should_stop` が真なら、停止の操作と同じ手順（`_killpg` → `_kill_session`）でこの実行のプロセスを止める。まとめる実行（`shape`）は止めない。
    守ること: 回収済みの印（`reaped`）を `reap_lock` の中で見てから送る。"""
    if (e.get("type") == "item.completed" and item.get("type") == "mcp_tool_call"
            and research_deadline.is_refusal(item.get("result"))):
        _clock(st)["refused_seen"] = _clock(st).get("refused_seen", 0) + 1  # 窓口が断った事実（呼び出しの記録が欠けても残る）
    if shape or not should_stop(st, e, item):
        return
    with reap_lock:
        if not reaped["done"]:
            _killpg(proc)
            _kill_session(proc.pid)


def resume_due(st) -> bool:
    """柵で止めた実行を、書く段の文で 1 回だけ resume するか（呼び出し側は会話を続けられることを先に確かめる）。"""
    clock = _clock(st)
    return stopped(st) and not clock.get("prompted")


def begin_write(st) -> None:
    """書く段の文を送る直前に呼ぶ（止めた印を下ろし、数え直す）。"""
    clock = _clock(st)
    clock.update(stopped=False, prompted=True, calls=0)


def refused(st) -> int:
    """期限による拒否の回数（呼び出しの記録の事実と、この実行の出力で見た拒否の多い方）。"""
    clock = _clock(st)
    return max(clock.get("refused") or 0, clock.get("refused_seen") or 0)


def entered(st) -> bool:
    """書く段に入ったか（時間の上限・柵での停止・期限による拒否が 1 回でもあった）。"""
    clock = _clock(st)
    return bool(clock["hit"] or clock.get("stops") or refused(st))


def ending(st, overflow: bool, user_stopped: bool = False) -> dict:
    """ターンの終わり方を、選んだ本文の組（`st._body`）だけを見て 1 か所で決める。
    選んだ組が回答として返せない（途中の回答・決まった文・結論の無い計画書）か、書く段に入ったか文脈あふれのターンで組が無ければ、
    回答の代わりに一覧だけにする（`listed`＝失敗）。確認で終えたターンと利用者が止めたターンは一覧にしない。"""
    limited = entered(st) or overflow
    body = st._body
    listed = (st.codex_question is None and not user_stopped and not answer_body.genuine(body)
              and (body is not None or limited))
    # 途中の内容は、計画書の参照を追記する前の本文（選んだときの本文）を残す
    partial = ((st._adopted_answer or body.text) if listed and body is not None
               and body.origin not in ("none", "plan") and body.status == "in_progress" else "")
    return {"stopped": stopped(st), "overflow": overflow, "entered": entered(st), "listed": listed,
            "partial": partial, "user_stopped": user_stopped}


def _shown(st, doc) -> bool:
    """名前を出してよい資料か（出典の確かめと同じ: 秘匿でない・管理者の除外でない・範囲と層の中）。判定できなければ出さない。"""
    rules = st._rules
    if rules is None or st.sp is None or not isinstance(doc, str) or not doc:
        return False
    try:
        return (not text_kind.is_sensitive_doc_id(doc) and not rules.excluded(doc)
                and scope_mod.in_scope(doc, rules.extend_scope(st.sp)) and layer_mod.in_layer(doc, st._layer))
    except ValueError:
        return False


def _docs(st) -> tuple[list[str], list[str], int]:
    """（開いた資料, 見つけたが開いていない資料, 名前を出さなかった件数）。呼び出しの記録はサンドボックスの中のターンだけ使う。"""
    merged = st.call_log if st.codex_home is not None else None
    opened = set(st._mcp_read_docs)
    found: list[str] = []
    if merged is not None:
        opened |= tool_call_log.opened_docs(merged)
        found = [e["doc"] for e in tool_call_log.found_docs(merged, opened)[0] if not e["opened"]]
    opened_sorted = sorted(d for d in opened if isinstance(d, str))
    hidden = sum(1 for d in [*opened_sorted, *found] if not _shown(st, d))
    return [d for d in opened_sorted if _shown(st, d)], [d for d in found if _shown(st, d)], hidden


def _section(title: str, docs: list[str]) -> list[str]:
    if not docs:
        return []
    lines = [f"{title}（{len(docs)} 件）:", *(f"- {d}" for d in docs[:_LIST_MAX])]
    if len(docs) > _LIST_MAX:
        lines.append(f"- ほか {len(docs) - _LIST_MAX} 件")
    return lines + [""]


def listing(st) -> str:
    """本文の代わりに返す資料の一覧（AI は使わない）。"""
    opened, found, hidden = _docs(st)
    lines = _section("開いた資料", opened) + _section("見つけたが開いていない資料", found)
    if hidden:
        lines.append(f"ほかに {hidden} 件の資料は、名前を出せないため件数だけを示します。")
    elif not opened and not found:
        lines.append("調べた資料の記録がありません。")
    return "\n".join(lines).strip()
