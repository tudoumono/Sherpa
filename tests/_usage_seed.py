"""利用統計（`sherpa.store.usage_agg`）の戻り値の全体を固定する仕込みと、比べる形への直し。

試験（tests/api/test_usage_golden.py）と期待値の作り直し・比べ（scripts/golden/usage_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- 仕込み: 使われていない過去の週（月曜始まり・JST）を探し、その週を期間にして会話・回答・巡・補助の呼び出し・監査・品質の採点を置く。
  名前・文言はすべて架空。監査の行は消せないので、次の回は別の週を選ぶ。
- 比べる形: 日時は期間の始まりからのずれ、利用者・会話・回答の ID は仕込んだ順の番号、並びの決まりの無い一覧は並べ替える。
- `sherpa` はモジュールの読み込み時に import しない（道具の子プロセスが別の木の `sherpa` を読むため）。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from _audit_at import audit_at

JST = timezone(timedelta(hours=9))
GOLDEN_DIR = Path(__file__).resolve().parent / "api" / "goldens" / "usage"
CASES = ("stats_week", "stats_two_weeks", "stats_empty_week", "export_turns", "export_aux_calls",
         "quality_stats", "quality_record")
WORLD_ONE, WORLD_TWO = "架空の資料フォルダ一", "架空の資料フォルダ二"
MODEL_A, MODEL_B, MODEL_C = "架空のモデル甲", "架空のモデル乙", "架空のモデル丙"
# 日本の時刻の決まりが今と違う 1948〜1951 年と 1888 年より前に掛からないよう、探す範囲をこの間に限る。
_ANCHOR = datetime(1990, 1, 1, tzinfo=JST)
_FLOOR = datetime(1952, 1, 7, tzinfo=JST)
# 期間の週 W0 の前後に置くもの: 前の週＝期間の外の 1 件・W1＝2 週の期間・W2＝空の週・W3 以降＝品質の採点の書き込み。
_WINDOW_BEFORE, _WINDOW_AFTER = timedelta(days=7), timedelta(days=42)
_WEEK_LOCK_KEY = int.from_bytes(hashlib.sha1(b"sherpa_usage_golden_week").digest()[:8], "big", signed=True)


@dataclass
class Seeded:
    """仕込んだものの一覧（比べる形への直しと後始末に使う）。"""
    base: datetime
    sfx: str
    uids: list[str] = field(default_factory=list)
    cids: list[int] = field(default_factory=list)
    mids: list[int] = field(default_factory=list)
    models: list[str] = field(default_factory=list)

    @property
    def run_prefix(self) -> str:
        return f"goldq{self.sfx}"

    def to_json(self) -> str:
        return json.dumps({**asdict(self), "base": self.base.isoformat()}, ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str) -> Seeded:
        data = json.loads(text)
        data["base"] = datetime.fromisoformat(data["base"])
        return cls(**data)


def _iso(at: datetime) -> str:
    return at.isoformat()


def _dsn() -> str:
    from sherpa import store
    return store._dsn()


def _week_is_unused(conn, base: datetime) -> bool:
    lo, hi = base - _WINDOW_BEFORE, base + _WINDOW_AFTER
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM messages WHERE created_at >= %s AND created_at < %s) "
        "  OR EXISTS (SELECT 1 FROM turn_metrics WHERE created_at >= %s AND created_at < %s) "
        "  OR EXISTS (SELECT 1 FROM audit_log WHERE created_at >= %s AND created_at < %s) "
        "  OR EXISTS (SELECT 1 FROM usage_events WHERE ts >= %s AND ts < %s) "
        "  OR EXISTS (SELECT 1 FROM depth_quality_runs WHERE executed_from < %s AND executed_to > %s)",
        (lo, hi, lo, hi, lo, hi, lo, hi, hi, lo)).fetchone()
    return not row[0]


def pick_week(conn) -> datetime:
    """`_ANCHOR` から過去へさかのぼり、前後の週も含めて行の無い週の月曜 0 時（JST）を返す。"""
    step = _WINDOW_BEFORE + _WINDOW_AFTER
    base = _ANCHOR
    while base - _WINDOW_BEFORE >= _FLOOR:
        if _week_is_unused(conn, base):
            return base
        base -= step
    raise RuntimeError("使われていない週が見つかりません")


# ---- 回答の形 ----

def _usage(provider, model=None, depth=None, tokens=None, cache_write=None) -> dict:
    usage: dict = {"provider": provider}
    if model:
        usage["model"] = model
    if depth:
        usage["depth_profile"] = depth
    if tokens:
        i, ci, o, r = tokens
        usage.update(input_tokens=i, cached_input_tokens=ci, output_tokens=o, reasoning_output_tokens=r)
    if cache_write is not None:
        usage["cache_write_tokens"] = cache_write
    return usage


def _activity(*agents) -> dict:
    out = []
    for role, (i, ci, o, r), cache_write in agents:
        tokens = {"input_tokens": i, "cached_input_tokens": ci, "output_tokens": o, "reasoning_output_tokens": r}
        if cache_write is not None:
            tokens["cache_write_tokens"] = cache_write
        out.append({"role": role, "model": MODEL_A, "rounds": [{}], "tools": {"search": {"calls": 1, "bytes": 10}},
                    "tokens": tokens})
    return {"v": 1, "agents": out}


def _claims(*items) -> list[dict]:
    return [{"status": status, **({"reason_code": code} if code is not None else {})} for status, code in items]


def _answers() -> dict[str, dict]:
    """ターンごとの回答（`messages.answer`）。名前は `_TURNS` の記号。"""
    return {
        "T1": {"usage": _usage("codex", MODEL_A, "standard", (100, 10, 20, 5), 0),
               "stop_kind": "completed", "completion": "complete", "duration_ms": 1200,
               "sources": [{"doc_id": "架空の資料1"}, {"doc_id": "架空の資料2"}], "notices": [],
               "call_stats": {"v": 1, "missing": 1, "opened": 2, "opened_unknown": False, "tools": [
                   {"tool": "search", "role": "parent", "calls": 3, "found": 5, "ms": 40, "errors": 0, "truncated": 0},
                   {"tool": "search", "role": "child", "calls": 2, "found": 1, "ms": 30, "errors": 1, "truncated": 1},
                   {"tool": "read", "role": "架空の役", "calls": 1, "found": 1, "ms": 9}]},
               "tool_use": {"v": 1, "verdict": "used", "nudged": True},
               "impact_list": {"v": 1, "traced": True, "more": 3, "hidden": 2,
                               "rows": [{"state": s} for s in ("candidate", "inspected", "used", "used", "unmapped")]},
               "limits": {"tool_result_clipped": 2, "search_truncated": 1, "repeated_tool_call": 1,
                          "total_budget_hit": True},
               "data": {"claims": _claims(("confirmed", None), ("unknown", "not_found"), ("unknown", ""),
                                          ("inferred", None)),
                        "evidence_gate": {"missing_codes": ["source", "source", "design"]}},
               "investigation": {"complete": True, "continuations": 1, "counts": {"done": 2}}},
        "T2": {"usage": _usage("codex", MODEL_A, "standard"),
               "activity": _activity(("parent", (200, 0, 30, 0), 5), ("child", (50, 0, 5, 0), None)),
               "stop_kind": "completed", "completion": "complete", "duration_ms": 5000, "sources": [],
               "notices": [{"kind": "no_tool_use", "text": "架空の注記"}],
               "call_stats": {"v": 1, "missing": 0, "opened": 0, "opened_unknown": True, "tools": []},
               "tool_use": {"v": 1, "verdict": "unused", "nudged": True},
               "impact_list": {"v": 1, "traced": False, "rows": []},
               "limits": {"auto_continues": 2, "tool_calls_exhausted": True},
               "data": {"claims": _claims(("unknown", "out_of_scope")), "evidence_gate": {"missing_codes": []}}},
        "T3": {"usage": _usage("codex", MODEL_A, "standard", (0, 0, 0, 0)),
               "activity": _activity(("parent", (500, 100, 50, 7), 30)),
               "stop_kind": "timeout", "completion": "failed", "duration_ms": 9000, "codex_error_code": "E_TIMEOUT",
               "limits": {}, "sources": [{"doc_id": "架空の資料3"}]},
        "T4": {"usage": _usage("openai", MODEL_B, None, (2, 0, 1, 0)),
               "stop_kind": "completed", "completion": "complete", "duration_ms": 100},
        "T5": {"usage": _usage("openai", MODEL_B, "light", (30, 0, 6, 0), 12),
               "stop_kind": "completed", "completion": "complete", "duration_ms": 800,
               "sources": [{"doc_id": "架空の資料4"}], "notices": [{"kind": "架空の注記の種類", "text": "架空"}],
               "call_stats": {"v": 1, "missing": 2, "opened": 4, "opened_unknown": False,
                              "tools": [{"tool": "read", "role": "parent", "calls": 1, "found": 1, "ms": 5}]},
               "limits": {"search_truncated": 3, "backend_unavailable_graph": True, "context_compactions": 1}},
        "T6": {"usage": _usage("openai", MODEL_B, "light", (7, 0, 3, 0)),
               "stop_kind": "架空の終わり方", "duration_ms": 600, "data": {"claims": []}},
        "T7": {"duration_ms": 700, "limits": {"search_truncated": 4, "graph_reingest_required": True}},
        "T8": {"usage": _usage("openai", MODEL_B, "light", (5, 0, 1, 0)),
               "stop_kind": "stopped_by_user", "completion": "stopped", "duration_ms": 300,
               "limits": {"synthesis_truncated": True}},
        "T10": {"usage": _usage("codex", MODEL_A, "deep", (40, 0, 4, 0), 0),
                "stop_kind": "completed", "completion": "complete", "duration_ms": 2500,
                "sources": [{"doc_id": "架空の資料5"}], "impact_list": {"v": 1, "traced": True, "rows": [{"state": "candidate"}]},
                "data": {"claims": _claims(("unknown", "not_found")), "evidence_gate": {"missing_codes": []}}},
        "T11": {"usage": _usage("ollama", MODEL_C, None, (9, 0, 1, 0)),
                "stop_kind": "timeout", "completion": "failed", "duration_ms": 4000,
                "limits": {"depth_escalated": True, "backend_unavailable_fulltext": True},
                "data": {"claims": _claims(("confirmed", None)), "evidence_gate": {"missing_codes": ["source", 3]}}},
        "T12": {"usage": _usage("openai", MODEL_B, "light", (11, 0, 2, 0), 0), "duration_ms": 1500,
                "sources": [{"doc_id": "架空の資料6"}]},
        "T0": {"usage": _usage("codex", MODEL_A, "standard", (1, 0, 1, 0)),
               "stop_kind": "completed", "completion": "complete", "duration_ms": 111},
        "T13": {"usage": _usage("codex", MODEL_A, "standard", (3, 0, 1, 0)),
                "stop_kind": "completed", "completion": "complete", "duration_ms": 222},
    }


def _at(days: int = 0, hours: int = 0, minutes: int = 0, seconds: int = 0) -> timedelta:
    return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


# 会話（利用者の記号・資料フォルダ・続けた会話か）と、そのターン（記号・lens・質問の時刻・個人利用か）。
# 回答の無いターンは lens が None。返答は質問の 20 秒後。
_CONVERSATIONS = (
    ("a", WORLD_ONE, True, (("T1", "qa", _at()), ("T2", "impact", _at(1, 9, 30)), ("T3", "qa", _at(1, 10)))),
    ("a", WORLD_TWO, False, (("T4", "clarify", _at(3, 14)), ("T5", "investigate", _at(3, 14, 5)))),
    ("b", WORLD_ONE, True, (("T6", "chat", _at(2, 20)), ("T7", "troubleshoot", _at(2, 20, 10)),
                            ("T8", "qa", _at(2, 20, 20)), ("T9", None, _at(2, 21)))),
    ("c", WORLD_TWO, False, (("T10", "author", _at(5, 23, 30)), ("T11", "qa", _at(5, 23, 40)))),
    ("b", WORLD_ONE, False, (("T12", "qa", _at(6, 23, 59, 30)),)),
    ("a", WORLD_ONE, False, (("T0", "qa", _at(seconds=-10)), ("T13", "qa", _at(7)))),
)
_PERSONAL_TURNS = {"T10"}
_REPLY_AFTER = timedelta(seconds=20)


class _Builder:
    def __init__(self, base: datetime, sfx: str):
        self.seeded = Seeded(base=base, sfx=sfx, uids=[f"gold{c}{sfx}" for c in "abc"])
        self.turn_user: dict[str, int] = {}
        self.turn_time: dict[str, datetime] = {}
        self.turn_conv: dict[str, int] = {}
        self._times: list[tuple[int, datetime]] = []

    def uid(self, who: str) -> str:
        return self.seeded.uids["abc".index(who)]

    def model(self, name: str) -> str:
        model = f"{name}-{self.seeded.sfx}"
        if model not in self.seeded.models:
            self.seeded.models.append(model)
        return model

    def message(self, cid: int, role: str, at: datetime, **kw) -> int:
        from sherpa import store
        mid = store.add_message(cid, role, "架空の本文", **kw)["id"]
        self.seeded.mids.append(mid)
        self._times.append((mid, at))
        return mid

    def conversations(self, answers: dict[str, dict]) -> None:
        import psycopg
        from sherpa import store
        for who, world, session, turns in _CONVERSATIONS:
            cid = store.create_conversation(user_id=self.uid(who), world=world)["id"]
            self.seeded.cids.append(cid)
            if session:
                with psycopg.connect(_dsn()) as c:
                    c.execute("UPDATE conversations SET codex_session_id=%s WHERE id=%s", (f"架空-{self.seeded.sfx}", cid))
            for name, lens, offset in turns:
                at = self.seeded.base + offset
                self.turn_time[name], self.turn_conv[name] = at, cid
                self.turn_user[name] = self.message(cid, "user", at, personal=name in _PERSONAL_TURNS)
                if lens is not None:
                    self.message(cid, "assistant", at + _REPLY_AFTER, lens=lens, answer=answers[name])

    def place(self) -> None:
        import psycopg
        with psycopg.connect(_dsn()) as c:
            for mid, at in self._times:
                c.execute("UPDATE messages SET created_at=%s WHERE id=%s", (at, mid))
            c.execute("UPDATE turn_metrics tm SET created_at = m.created_at FROM messages m "
                      "WHERE m.id = tm.message_id AND tm.conversation_id = ANY(%s)", (self.seeded.cids,))

    def audit(self, who: str, action: str, at: datetime, *, resource: str = "架空の対象", detail=None) -> None:
        audit_at(at, self.uid(who), action, "usage-golden", resource, detail=detail, outcome="success")

    def event(self, kind: str, at: datetime, *, model: str, provider: str = "openai", who: str | None = None,
              turn: str | None = None, **kw) -> None:
        from sherpa import store
        store.add_usage_event(kind=kind, provider=provider, model=self.model(model), ts=at,
                              user_id=self.uid(who) if who else None,
                              conversation_id=self.turn_conv[turn] if turn else None, **kw)


def _round_meta(round_no, *, citations, claims, reasons, limits, verdict, stop, missing) -> dict:
    confirmed, inferred, unknown = claims
    return {"round": round_no, "citations_delta": citations, "verdict": verdict, "stop": stop, "lens": "qa",
            "missing_codes": missing, "limits": limits, "roles": {},
            "claims": {"confirmed": confirmed, "inferred": inferred, "unknown": unknown, "reason_codes": reasons}}


def _seed_events(b: _Builder) -> None:
    """巡（`chat-round`）と補助の呼び出し。時刻はどれも別（利用明細の並びを決めるため）。"""
    t = b.turn_time
    b.event("chat-round", t["T1"] + _at(seconds=30), model="m-round", provider="codex", who="a", turn="T1",
            input_tokens=10, output_tokens=5, elapsed_ms=100,
            meta=_round_meta(1, citations=2, claims=(1, 0, 1), reasons={"not_found": 1},
                             limits={"search_truncated": 1, "total_budget_hit": True, "tool_result_clipped": 0},
                             verdict="insufficient", stop="", missing=["source"]))
    b.event("chat-round", t["T1"] + _at(seconds=60), model="m-round", provider="codex", who="a", turn="T1",
            input_tokens=20, output_tokens=6, elapsed_ms=150,
            meta=_round_meta(2, citations=1, claims=(2, 1, 0), reasons={}, limits={},
                             verdict="sufficient", stop="sufficient", missing=[]))
    b.event("chat-round", t["T2"] + _at(seconds=30), model="m-round", provider="codex", who="a", turn="T2",
            meta=_round_meta(1, citations=0, claims=(0, 0, 2), reasons={"out_of_scope": 2},
                             limits={"auto_continues": 1}, verdict="insufficient", stop="budget",
                             missing=["design", ""]))
    # 同じ深さ×経路で巡番号の違う小数の引用の増分（巡番号 1・2 の 2・1 と合わせ、足す順を変えると合計が変わる値）。
    for n, (round_no, citations) in enumerate(((3, 0.3), (4, 0.4), (5, 0.01)), start=1):
        b.event("chat-round", t["T3"] + _at(seconds=30 * n), model="m-round", provider="codex", who="a", turn="T3",
                input_tokens=n, output_tokens=n, elapsed_ms=10 * n,
                meta=_round_meta(round_no, citations=citations, claims=(0, 1, 0), reasons={}, limits={},
                                 verdict="sufficient", stop="", missing=[]))
    b.event("chat-round", t["T6"] + _at(seconds=30), model="m-round", who="b", turn="T6",
            input_tokens=7, output_tokens=2, elapsed_ms=70,
            meta=_round_meta(3, citations=0.5, claims=(1, 1, 0), reasons={}, limits={"search_truncated": 1.5},
                             verdict="sufficient", stop="sufficient", missing=[]))
    b.event("chat-round", t["T9"] + _at(seconds=30), model="m-round", who="b", turn="T9",
            input_tokens=4, output_tokens=1, elapsed_ms=40,
            meta=_round_meta(1, citations=0, claims=(0, 0, 0), reasons={}, limits={},
                             verdict="insufficient", stop="", missing=[]))
    b.event("chat-sub", t["T1"] + _at(seconds=10), model="m-sub", who="a", turn="T1", input_tokens=100,
            cached_input_tokens=0, output_tokens=50, reasoning_output_tokens=0, cache_write_tokens=0,
            calls=2, elapsed_ms=20)
    b.event("vlm", t["T1"] + _at(seconds=20), model="m-intent", who="a", turn="T1")
    b.event("chat-review", t["T6"] + _at(seconds=10), model="m-review", who="b", turn="T6", input_tokens=1000,
            output_tokens=10, cache_write_tokens=7, elapsed_ms=40)
    b.event("embed", b.seeded.base + _at(4), model="m-embed", provider="ollama", who="b", input_tokens=300,
            output_tokens=0, elapsed_ms=15)
    b.event("vlm", b.seeded.base + _at(4, 1), model="m-intent2", input_tokens=55, output_tokens=5, elapsed_ms=12)
    b.event("chat-sub", t["T10"] + _at(seconds=10), model="m-sub2", who="c", turn="T10", input_tokens=80,
            output_tokens=8, elapsed_ms=30)
    b.event("chat-sub", b.seeded.base - _at(seconds=5), model="m-sub", who="a", turn="T0", input_tokens=9,
            output_tokens=9, elapsed_ms=9)


def _seed_audit(b: _Builder) -> None:
    """ログイン・ダウンロード・アップロード・共有と、回答の経路・停止（`chat.turn`）。最後の 1 件は期間の外。"""
    base, t, conv = b.seeded.base, b.turn_time, b.turn_conv
    b.audit("a", "auth.login", base + _at(0, 8))
    b.audit("a", "auth.login", base + _at(1, 8))
    for offset in (_at(0, 9), _at(1, 11), _at(1, 11, 5)):
        b.audit("a", "document.downloaded", base + offset)
    b.audit("b", "auth.login", base + _at(2, 19))
    b.audit("b", "workspace.file_uploaded", base + _at(2, 19, 30))
    b.audit("b", "share.created", base + _at(6, 12))
    for who, turn, provider in (("a", "T1", "codex"), ("a", "T5", "openai"), ("b", "T6", "openai"),
                                ("c", "T10", "codex"), ("c", "T11", "架空の経路")):
        b.audit(who, "chat.turn", t[turn] + _at(seconds=25), resource=f"conv:{conv[turn]}",
                detail={"provider": provider})
    b.audit("b", "chat.turn", t["T8"] + _at(seconds=25), resource=f"conv:{conv['T8']}",
            detail={"provider": "openai", "stopped": True, "message_id_user": b.turn_user["T8"]})
    b.audit("a", "document.downloaded", base - _at(hours=1))


def _seed_quality(b: _Builder) -> None:
    """品質の採点の行。最後の 1 件は実行期間が週をまたぐ（週の期間には入らず、2 週の期間に入る）。"""
    from sherpa.store.usage_agg import quality, summary, export
    base, prefix = b.seeded.base, b.seeded.run_prefix
    for n, (rounds, condition, counts, start, end, cost) in enumerate((
            (0, "main", {"correct": 5, "wrong_assertion": 1, "missing": 2, "unrated": 1}, _at(1), _at(1, 2), 1.25),
            (2, "depth2-standard", {"correct": 3, "missing": 1}, _at(2), _at(3), None),
            (2, "depth2-standard", {"correct": 4, "regressed": 1, "unrated": "架空"}, _at(4), _at(4, 1), 0.5),
            (1, "depth2-quick", {"correct": 1}, _at(6), _at(8), 0.25)), start=1):
        quality.record_depth_quality_run(rounds, counts, condition=condition, executed_from=_iso(base + start),
                                   executed_to=_iso(base + end), cost_usd=cost, ts=base + start,
                                   run_id=f"{prefix}-{n}")


def _seed_users(b: _Builder) -> None:
    """表示名を持つ利用者が 2 人（a・b）。c は利用者の行を持たない（表示名は ID のまま）。"""
    from sherpa import store
    store.upsert_user(b.uid("a"), display_name="架空の利用者一")
    store.upsert_user(b.uid("b"), display_name="架空の利用者二")


def seed(base: datetime | None = None) -> Seeded:
    """仕込む。`base` を省くと使われていない週を探す（探して仕込み終えるまで、ほかの仕込みを待たせる）。"""
    import psycopg
    sfx = str(time.time_ns())[-13:]
    with psycopg.connect(_dsn(), autocommit=True) as lock:
        lock.execute("SELECT pg_advisory_lock(%s)", (_WEEK_LOCK_KEY,))
        try:
            b = _Builder(base or pick_week(lock), sfx)
            try:
                _seed_users(b)
                b.conversations(_answers())
                b.place()
                _seed_events(b)
                _seed_audit(b)
                _seed_quality(b)
            except BaseException:
                cleanup(b.seeded)
                raise
        finally:
            lock.execute("SELECT pg_advisory_unlock(%s)", (_WEEK_LOCK_KEY,))
    return b.seeded


def cleanup(s: Seeded) -> None:
    """仕込んだ会話・利用の記録・品質の採点・利用者だけを消す（監査の行は残る）。"""
    import psycopg
    with psycopg.connect(_dsn(), autocommit=True) as c:
        c.execute("DELETE FROM usage_events WHERE conversation_id = ANY(%s) OR user_id = ANY(%s) OR model = ANY(%s)",
                  (s.cids, s.uids, s.models))
        c.execute("DELETE FROM depth_quality_runs WHERE run_id LIKE %s", (s.run_prefix + "-%",))
        c.execute("DELETE FROM conversations WHERE id = ANY(%s)", (s.cids,))
        c.execute("DELETE FROM users WHERE uid = ANY(%s)", (s.uids,))


# ---- 入口を呼ぶ ----

def _window(s: Seeded, start_days: int, end_days: int) -> dict:
    return {"time_from": _iso(s.base + _at(start_days)), "time_to": _iso(s.base + _at(end_days))}


def slot_base(s: Seeded, slot: int) -> datetime:
    """品質の採点を書き込む週（道具の比べでは古い木と今の木で別の週を使う）。"""
    return s.base + _at(21 + 7 * slot)


def raw_case(name: str, s: Seeded, slot: int = 0):
    """ケースの入口を呼び、生の戻り値を返す。"""
    from sherpa.store.usage_agg import quality, summary, export
    if name == "stats_week":
        return summary.usage_stats(**_window(s, 0, 7))
    if name == "stats_two_weeks":
        return summary.usage_stats(**_window(s, 0, 14))
    if name == "stats_empty_week":
        return summary.usage_stats(**_window(s, 14, 21))
    if name == "export_turns":
        return list(export.usage_export_turns(**_window(s, 0, 7)))
    if name == "export_aux_calls":
        return list(export.usage_export_aux_calls(**_window(s, 0, 7)))
    if name == "quality_stats":
        return quality.depth_quality_stats(**_window(s, 0, 7))
    if name == "quality_record":
        start = slot_base(s, slot)
        kw = {"condition": "depth2-deep", "executed_from": _iso(start + _at(hours=1)),
              "executed_to": _iso(start + _at(hours=2)), "cost_usd": 0.75, "run_id": f"{s.run_prefix}-rec{slot}"}
        first = quality.record_depth_quality_run(3, {"correct": 2, "wrong_assertion": 1}, **kw)
        again = quality.record_depth_quality_run(3, {"correct": 9}, **kw)
        stats = quality.depth_quality_stats(time_from=_iso(start), time_to=_iso(start + _at(7)))
        return {"inserted": first, "again": again, "stats": stats}
    raise KeyError(name)


# ---- 比べる形 ----

_ISO_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:\d{2}|Z)$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def normalize(obj, s: Seeded, base: datetime | None = None):
    """日時を `base`（既定は期間の始まり）からのずれ、ID を仕込んだ順の番号にする。`heatmap` は並べ替える。"""
    base = base or s.base
    base_day = base.astimezone(JST).date()
    uid = {u: f"user{n:02d}" for n, u in enumerate(s.uids, start=1)}
    cid = {c: f"conv{n:02d}" for n, c in enumerate(s.cids, start=1)}
    mid = {m: f"msg{n:02d}" for n, m in enumerate(s.mids, start=1)}

    def offset(at: datetime) -> str:
        sec = (at - base).total_seconds()
        return f"t{int(sec):+d}s" if sec.is_integer() else f"t{sec:+}s"

    def walk(v, key=None):
        if isinstance(v, dict):
            return {k: walk(x, k) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            out = [walk(x) for x in v]
            return sorted(out, key=lambda c: (c["weekday"], c["hour"])) if key == "heatmap" else out
        if isinstance(v, datetime):
            return offset(v)
        if isinstance(v, date):
            return f"d{(v - base_day).days:+d}"
        if isinstance(v, int) and not isinstance(v, bool):
            if key in ("conversation_id", "cid"):
                return cid.get(v, f"?{v}")
            if key == "message_id":
                return mid.get(v, f"?{v}")
            return v
        if isinstance(v, str):
            if v in uid:
                return uid[v]
            if _ISO_DATETIME.match(v):
                return offset(datetime.fromisoformat(v.replace("Z", "+00:00")))
            if _ISO_DATE.match(v):
                return walk(date.fromisoformat(v))
            return v.replace(s.sfx, "#")
        return v

    return json.loads(json.dumps(walk(obj), ensure_ascii=False, default=str))


def snapshot(name: str, s: Seeded, slot: int = 0):
    """ケースの戻り値を比べる形にしたもの。"""
    base = slot_base(s, slot) if name == "quality_record" else None
    return normalize(raw_case(name, s, slot), s, base)


def golden_path(name: str) -> Path:
    return GOLDEN_DIR / f"{name}.json"


def read_golden(name: str):
    return json.loads(golden_path(name).read_text(encoding="utf-8"))


def write_golden(name: str, data) -> None:
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    golden_path(name).write_text(pretty(data), encoding="utf-8")


def pretty(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1) + "\n"


def same(a, b) -> bool:
    """鍵の並びを除いて、値と型（整数と小数の別を含む）まで同じか。"""
    return json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(b, sort_keys=True, ensure_ascii=False)


def diff_rows(old, new, path: str = "", limit: int = 40) -> list[str]:
    """2 つの値の違う所を、欄の道筋つきで並べる（`limit` 件まで）。"""
    rows: list[str] = []

    def walk(a, b, p):
        if len(rows) >= limit:
            return
        if isinstance(a, dict) and isinstance(b, dict):
            for k in list(a) + [k for k in b if k not in a]:
                if k not in a or k not in b:
                    rows.append(f"{p}.{k}: {a.get(k, '(無し)')!r} -> {b.get(k, '(無し)')!r}")
                else:
                    walk(a[k], b[k], f"{p}.{k}")
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                rows.append(f"{p}: 件数 {len(a)} -> {len(b)}")
            for i, (x, y) in enumerate(zip(a, b)):
                walk(x, y, f"{p}[{i}]")
        elif a != b or type(a) is not type(b):
            rows.append(f"{p}: {a!r} -> {b!r}")

    walk(old, new, path)
    return rows[:limit]
