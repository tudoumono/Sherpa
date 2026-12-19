"""利用統計（部品 `sherpa.store.usage_agg`）の SQL の流れを固定する補助（集計を部品へ分ける前後で、DB へ送る文・引数・順番と接続の数が変わらないことの網）。

試験（test_usage_sql_golden.py）と期待値の作り直し・比べ（scripts/golden/usage_golden.py --sql）が共用する。test_ 接頭辞でないので収集されない。

- 置き場所 `sherpa.store.usage_agg.base` の `_connect`・`_ensure` と、監査を書く `sherpa.store._audit_insert` を偽物に差し替え、
  接続を開いた・閉じた・`execute(sql, params)`・名前つきカーソルを順に記録する（DB は使わない）。
- 偽の接続の `fetchall` は空のリスト、`fetchone` は無い鍵で 0 を返す空の行を返す（最後まで流れる）。
- 引数の日時は ISO 8601 の文字列で持つ。引数の並びは保つ。並べ替えるのは、中身が順不同の語彙（`_UNORDERED_VOCABS`・`frozenset` から
  作るので並びが実行ごとに変わる）とちょうど一致する文字列のリストだけ。
- `sherpa` はモジュールの読み込み時に import しない（道具の子プロセスが別の木の `sherpa` を読むため）。
"""
from __future__ import annotations

import contextlib
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "usage_sql"
_JST = timezone(timedelta(hours=9))
FROM, TO = "2001-02-05T00:00:00+09:00", "2001-02-12T00:00:00+09:00"
EXEC_FROM, EXEC_TO = "2001-02-06T09:00:00+09:00", "2001-02-06T18:00:00+09:00"


def _unordered_vocabs() -> list[frozenset]:
    """順不同の語彙（`frozenset`）。SQL の引数がこれと同じ文字列の組なら、並べ替えて持つ。"""
    from sherpa import stop_kind
    return [frozenset(stop_kind.STOP_KINDS)]


def _plain(v):
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (set, frozenset)):
        return sorted((_plain(x) for x in v), key=repr)
    if isinstance(v, (list, tuple)):
        items = [_plain(x) for x in v]
        if items and all(isinstance(x, str) for x in items) and frozenset(items) in _unordered_vocabs():
            return sorted(items)
        return items
    return v


class _Row(dict):
    def __missing__(self, key):
        return 0


class _Result:
    def fetchall(self):
        return []

    def fetchone(self):
        return _Row()


class _Cursor:
    def __init__(self, rec: Recorder, conn: int, name):
        self._rec, self._conn, self._name = rec, conn, name
        self.itersize = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._rec.log("cursor_close", self._conn, name=self._name, itersize=self.itersize)
        return False

    def execute(self, sql, params=None):
        self._rec.log("cursor_execute", self._conn, name=self._name, sql=sql, params=_plain(params))

    def __iter__(self):
        return iter(())


class _Conn:
    def __init__(self, rec: Recorder, n: int):
        self._rec, self.n = rec, n

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *exc):
        self._rec.log("close", self.n, error=exc_type.__name__ if exc_type else None)
        return False

    def execute(self, sql, params=None):
        self._rec.log("execute", self.n, sql=sql, params=_plain(params))
        return _Result()

    def cursor(self, name=None, **kw):
        self._rec.log("cursor", self.n, name=name, **{k: _plain(v) for k, v in kw.items()})
        return _Cursor(self._rec, self.n, name)


class Recorder:
    """偽の接続を渡し、起きたことを順に `events` へ積む。"""

    def __init__(self):
        self.events: list[dict] = []
        self.connections = 0

    def log(self, op: str, conn: int, **kw) -> None:
        self.events.append({"op": op, "conn": conn, **kw})

    def connect(self, *args, **kw) -> _Conn:
        self.connections += 1
        self.log("connect", self.connections, **{k: _plain(v) for k, v in kw.items()})
        return _Conn(self, self.connections)

    def audit_insert(self, conn, actor, action, resource_type, resource_id=None, detail=None, **kw) -> None:
        self.log("audit_insert", conn.n, actor=actor, action=action, resource_type=resource_type,
                 resource_id=resource_id, detail=_plain(detail), **{k: _plain(v) for k, v in kw.items()})


@contextlib.contextmanager
def recording():
    """置き場所 `sherpa.store.usage_agg.base` の `_connect`・`_ensure` と `sherpa.store._audit_insert` を差し替える（抜けると戻す）。"""
    from sherpa import store
    from sherpa.store.usage_agg import base
    rec = Recorder()
    saved = (base._connect, base._ensure, store._audit_insert)
    base._connect, base._ensure, store._audit_insert = rec.connect, (lambda *a, **kw: None), rec.audit_insert
    try:
        yield rec
    finally:
        base._connect, base._ensure, store._audit_insert = saved


def _agg(name: str):
    import importlib
    return importlib.import_module(f"sherpa.store.usage_agg.{name}")


CASES = {
    "usage_stats": lambda: _agg("summary").usage_stats(time_from=FROM, time_to=TO),
    "usage_export_turns": lambda: list(_agg("export").usage_export_turns(time_from=FROM, time_to=TO)),
    "usage_export_aux_calls": lambda: list(_agg("export").usage_export_aux_calls(time_from=FROM, time_to=TO)),
    "depth_quality_stats": lambda: _agg("quality").depth_quality_stats(time_from=FROM, time_to=TO),
    "record_depth_quality_run": lambda: _agg("quality").record_depth_quality_run(
        2, {"correct": 3, "missing": 1, "unrated": -1}, condition="depth2-standard", executed_from=EXEC_FROM,
        executed_to=EXEC_TO, cost_usd=0.5, run_id="架空の採点-1", audit_actor="架空の管理者"),
    "record_depth_quality_run_with_ts": lambda: _agg("quality").record_depth_quality_run(
        0, None, condition="main", executed_from=EXEC_FROM, executed_to=EXEC_TO,
        ts=datetime(2001, 2, 7, 12, 0, tzinfo=_JST)),
}


def case_flow(name: str) -> dict:
    """ケースの関数を偽の接続で呼び、接続の数・起きたことの列・戻り値を返す。"""
    with recording() as rec:
        result = CASES[name]()
    return {"connections": rec.connections, "events": rec.events,
            "result": json.loads(json.dumps(result, ensure_ascii=False, default=str))}


def golden_path(name: str) -> Path:
    return GOLDEN_DIR / f"{name}.json"


def read_golden(name: str) -> dict:
    return json.loads(golden_path(name).read_text(encoding="utf-8"))


def pretty(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1) + "\n"


def write_golden(name: str, data: dict) -> None:
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    golden_path(name).write_text(pretty(data), encoding="utf-8")


def _brief(event: dict | None) -> str:
    if event is None:
        return "(無し)"
    sql = " ".join(str(event.get("sql", "")).split())
    return f"{event['op']}#{event['conn']} {sql[:120]}"


def diff_rows(old: dict, new: dict, case: str = "") -> list[str]:
    """接続の数と、最初に食い違った出来事（番号・種類・SQL の頭）を並べる。"""
    rows = []
    if old.get("connections") != new.get("connections"):
        rows.append(f"{case} 接続の数: {old.get('connections')} -> {new.get('connections')}")
    a, b = old.get("events", []), new.get("events", [])
    for i in range(max(len(a), len(b))):
        x, y = (a[i] if i < len(a) else None), (b[i] if i < len(b) else None)
        if x != y:
            rows.append(f"{case} 出来事 [{i}] / 全 {len(a)} -> {len(b)} 件")
            rows.append(f"  old: {_brief(x)}")
            rows.append(f"  new: {_brief(y)}")
            if x and y and x.get("sql") == y.get("sql"):
                rows.append(f"  引数: {x.get('params')} -> {y.get('params')}")
            break
    if old.get("result") != new.get("result"):
        rows.append(f"{case} 戻り値が違う")
    return rows
