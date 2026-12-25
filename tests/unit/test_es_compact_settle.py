"""索引を詰める前の待ち（`es.bulk._compact_building`）: 写しを捨ててよいと確かめられたときだけ早く抜け、それ以外は上限まで待つ。
外部境界 `es.base._http`・停止の確認・時計だけ差し替える。
"""
from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from sherpa.es import base, bulk, checkpoints

READY = {
    "_shards": {"total": 2, "successful": 1, "failed": 0},      # 複製は 1 台構成では割り当てられない
    "indices": {"idx": {"shards": {"0": [{
        "routing": {"primary": True},
        "commit": {"user_data": {"local_checkpoint": "9"}},
        "seq_no": {"max_seq_no": 9},
        "retention_leases": {"leases": [{"retaining_seq_no": 10}, {"retaining_seq_no": 10}]},
    }]}}},
}
SHARDS = ("indices", "idx", "shards")
PRIMARY = (*SHARDS, "0", 0)
LEASES = (*PRIMARY, "retention_leases", "leases")
COMMITTED = (*PRIMARY, "commit", "user_data", "local_checkpoint")


def _with(path: tuple, value) -> dict:
    out = copy.deepcopy(READY)
    node = out
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return out


@pytest.fixture
def run(monkeypatch):
    """`answers` を順に照会へ返して詰め、`(待ち終えた時刻, 照会した時刻)` を返す（最後の答えは繰り返す）。"""
    def go(answers: list, stop=lambda now: None) -> tuple:
        clock, probes, settled = [0.0], [], []

        def http(method, path, body=None, ndjson=False, timeout=None):
            if "level=shards" in path:
                assert 0 < timeout <= 3
                probes.append(clock[0])
                answer = answers[min(len(probes), len(answers)) - 1]
                if isinstance(answer, Exception):
                    raise answer
                return answer
            if path.endswith("/_stats/segments"):
                settled.append(clock[0])
                return {"indices": {"idx": {"primaries": {"segments": {"count": 1}}}}}
            return {}

        def sleep(sec):
            clock[0] += sec

        monkeypatch.setattr(base, "_http", http)
        monkeypatch.setattr(checkpoints, "_stop_point", lambda: stop(clock[0]))
        monkeypatch.setattr(bulk, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
        bulk._compact_building("w", "idx")
        return settled[0], probes
    return go


def test_leaves_early_once_commit_and_all_leases_passed_the_last_write(run):
    behind = _with((*LEASES, 1, "retaining_seq_no"), 9)
    assert run([behind, READY]) == (10, [5, 10])


@pytest.mark.parametrize("path, value", [
    (("_shards", "failed"), 1),
    (("_shards", "failed"), None),
    (("_shards",), {}),
    (("indices",), {}),
    (SHARDS, {}),
    ((*SHARDS, "0"), []),
    ((*SHARDS, "1"), [{"routing": {"primary": False}}]),
    (COMMITTED, "8"),
    (COMMITTED, "x"),
    (COMMITTED, 9),
    ((*PRIMARY, "commit", "user_data"), {}),
    ((*PRIMARY, "seq_no", "max_seq_no"), None),
    (LEASES, []),
    ((*LEASES, 1, "retaining_seq_no"), "10"),
])
def test_waits_to_the_limit_when_not_confirmed(run, path, value):
    assert run([_with(path, value)])[0] == 35


def test_a_failed_probe_is_not_retried_and_waits_to_the_limit(run):
    assert run([OSError("boom"), READY]) == (35, [5])


def test_stop_is_still_checked_after_a_failed_probe(run):
    class Stop(Exception):
        pass

    def stop(now):
        if now >= 7:
            raise Stop

    with pytest.raises(Stop):
        run([OSError("boom")], stop)
