"""読み取りの固定試験で使う Neo4j の応答。"""
import hashlib


class _Record(dict):
    def data(self):
        return dict(self)

    def value(self, key=0):
        return list(self.values())[key] if isinstance(key, int) else self[key]


class _Result:
    def __init__(self, rows: list):
        self._rows = [_Record(r) for r in rows]

    def __iter__(self):
        return iter(self._rows)

    def single(self, strict: bool = False):
        return self._rows[0] if self._rows else None

    def data(self):
        return [dict(r) for r in self._rows]

    def values(self):
        return [list(r.values()) for r in self._rows]

    def peek(self):
        return self._rows[0] if self._rows else None

    def consume(self):
        return None

    def fetch(self, n):
        out, self._rows = self._rows[:n], self._rows[n:]
        return out


def _neo_error(kind: str) -> BaseException:
    from neo4j.exceptions import ClientError, ServiceUnavailable
    if kind == "unavailable":
        return ServiceUnavailable("graph down (fake)")
    if kind == "timeout":
        class _Timeout(ClientError):
            code = "Neo.ClientError.Transaction.TransactionTimedOut"
        return _Timeout("fake timeout")
    return ClientError("fake internal error")


def _neo_rows(rows):
    """ケースの行。`"ERA_OK"`・`"ERA_OLD"` は世代の確かめの行にする。"""
    if rows in ("ERA_OK", "ERA_OLD"):
        from sherpa.ingest import world_neo4j
        return [{"c": 1, "era": world_neo4j.GRAPH_SCHEMA_ERA if rows == "ERA_OK" else "old-era"}]
    return rows


class _FakeSession:
    def __init__(self, world):
        self.w = world

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        return None

    def run(self, query, parameters=None, **kw):
        params = {**(parameters or {}), **kw}
        q = " ".join(str(getattr(query, "text", query)).split())
        self.w.log("neo4j", q[:70] + "…" + hashlib.sha1(q.encode()).hexdigest()[:8],
                   {k: params[k] for k in sorted(params)})
        for rule in self.w.spec.get("neo") or []:
            if all(part in q for part in rule[0].split("&&")):
                if isinstance(rule[1], dict) and "raise" in rule[1]:
                    raise _neo_error(rule[1]["raise"])
                return _Result(_neo_rows(rule[1]))
        return _Result([])

    def execute_read(self, fn, *a, **kw):
        return fn(self, *a, **kw)


class _FakeDriver:
    def __init__(self, world):
        self.w = world

    def session(self, **kw):
        if (self.w.spec.get("neo_open") or "") == "unavailable":
            raise _neo_error("unavailable")
        return _FakeSession(self.w)

    def verify_connectivity(self):
        return None

    def close(self):
        return None
