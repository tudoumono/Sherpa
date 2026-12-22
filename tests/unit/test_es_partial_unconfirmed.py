"""変更ありの更新の ES の段（`es.partial.update_world`）: 道を決める間に ES の状態を確かめられない（接続の失敗・時間切れ・5xx・429・
索引が無い以外の 404）ときは全体を作り直さず、公開中の索引と控えに触れずに見送る。索引が本当に無い（404 index_not_found）・
読めた上で版の印が違うときは今までどおり全体を作り直す。ES が戻った次の更新で、見送った変更が入る。外部境界（ES の HTTP・控えの表・埋め込み）だけ差し替える。
"""
from __future__ import annotations

import copy
import http.client
import types
import urllib.error

import pytest
from _es_doc_fake import _http, index_not_found
from _es_partial_world import WORLD, Harness, seed_world

from sherpa import es_publish
from sherpa.es import base, build
from sherpa.ingest.runs import es_step
from sherpa.routers.world_admin import run_summary
from sherpa.store import replace_rows

_AVAILABLE = base.available

_UNCONFIRMED = {
    "401": lambda p: _http(p, 401),
    "403": lambda p: _http(p, 403),
    "500": lambda p: _http(p, 500),
    "503": lambda p: _http(p, 503, {"error": {"type": "no_shard_available_action_exception"}, "status": 503}),
    "timeout": lambda p: TimeoutError("timed out"),
    "url_error": lambda p: urllib.error.URLError(ConnectionResetError(54, "Connection reset by peer")),
    "disconnected": lambda p: http.client.RemoteDisconnected("Remote end closed connection without response"),
    "404_not_es": lambda p: _http(p, 404),
    "404_other": lambda p: _http(p, 404, {"error": {"type": "search_context_missing_exception"}, "status": 404}),
}
_READS = [("GET", "/_count"), ("GET", "/_mapping"), ("GET", "/_stats/docs"), ("GET", "/_alias/"), ("GET", "/_cat/indices/")]


def _ready(monkeypatch, tmp_path) -> Harness:
    h = Harness(monkeypatch, tmp_path)
    seed_world(h.world)
    assert h.update("sig0")["update"]["mode"] == "full"
    return h


def _published(h: Harness) -> tuple:
    """公開中の索引（別名の先・中の断片）と控え。"""
    return h.es.aliases[h.es.alias], copy.deepcopy(h.es.chunks()), copy.deepcopy(h.marks.sets[WORLD])


def _rebuilt(h: Harness) -> bool:
    return any(m == "PUT" and p.count("/") == 1 and not p.startswith("/_") for m, p, _b in h.es.log)


def _text_of(h: Harness, rel: str) -> str:
    return "\n".join(b.get("text") or "" for b in h.es.chunks().values() if b.get("doc_id") == rel)


@pytest.mark.parametrize("kind", sorted(_UNCONFIRMED))
@pytest.mark.parametrize("method,path", _READS)
def test_unconfirmed_es_state_skips_without_rebuilding_and_the_next_update_applies_it(monkeypatch, tmp_path, kind, method, path):
    h = _ready(monkeypatch, tmp_path)
    before = _published(h)
    h.es.log.clear()
    h.es.fail.append((method, path, _UNCONFIRMED[kind](path)))
    h.world.text("手順/t00.md", ["見送られる書き換え"])
    res = h.update("sig1")
    assert res["error"] == "es_unreachable" and res["update"]["mode"] == "partial", res
    assert not _rebuilt(h) and _published(h) == before
    h.es.fail.clear()
    res = h.update("sig2")
    assert res.get("error") is None and res["update"]["mode"] == "partial", res
    assert "見送られる書き換え" in _text_of(h, "手順/t00.md")
    assert h.marks.sets[WORLD]["docs"]["手順/t00.md"] != before[2]["docs"]["手順/t00.md"]


def test_es_refusing_with_429_while_deciding_stays_overloaded(monkeypatch, tmp_path):
    h = _ready(monkeypatch, tmp_path)
    before = _published(h)
    h.es.log.clear()
    h.es.fail.append(("GET", "/_count", _http("/_count", 429)))
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["error"] == "es_overloaded" and not _rebuilt(h) and _published(h) == before


def test_a_truly_missing_index_is_rebuilt(monkeypatch, tmp_path):
    h = _ready(monkeypatch, tmp_path)
    h.es.indices.clear()
    h.es.aliases.clear()
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["update"] == {"mode": "full", "reason": "marks_stale"} and res.get("error") is None, res
    assert "書き換えた" in _text_of(h, "手順/t00.md")


def test_count_not_found_after_alias_resolved_is_not_a_consistent_snapshot(monkeypatch, tmp_path):
    h = _ready(monkeypatch, tmp_path)
    before = _published(h)
    h.es.log.clear()
    h.es.fail.append(("GET", "/_count", index_not_found(h.es.alias)))
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["error"] == "es_unreachable" and _published(h) == before and not _rebuilt(h)


def test_a_confirmed_version_difference_after_a_skipped_update_is_rebuilt(monkeypatch, tmp_path):
    """見送った回の後でも、読めた上で公開中の索引の印が今と違えば、次の更新は全体を作り直す。"""
    h = _ready(monkeypatch, tmp_path)
    h.es.fail.append(("GET", "/_mapping", _http("/_mapping", 503)))
    h.world.text("手順/t00.md", ["書き換えた"])
    assert h.update("sig1")["error"] == "es_unreachable"
    h.es.fail.clear()
    h.es.indices[h.es.aliases[h.es.alias]]["meta"]["mapping_version"] = "0"
    res = h.update("sig2")
    assert res["update"] == {"mode": "full", "reason": "version:mapping_version"} and res.get("error") is None, res
    assert "書き換えた" in _text_of(h, "手順/t00.md")


def _first_root_fails(h: Harness, exc: Exception) -> None:
    """ES への最初の `GET /`（届くかの確かめ）だけを `exc` で失敗させる。"""
    real, left = h.es.req, [1]

    def req(method, path, body=None, ndjson=False, timeout=None):
        if path == "/" and left:
            left.pop()
            raise exc
        return real(method, path, body, ndjson=ndjson, timeout=timeout)
    h.es.req = req


@pytest.mark.parametrize("exc", [_http("/", 503), TimeoutError("timed out")], ids=["503", "timeout"])
def test_an_unconfirmed_reachability_check_skips_without_rebuilding(monkeypatch, tmp_path, exc):
    h = _ready(monkeypatch, tmp_path)
    monkeypatch.setattr(base, "available", _AVAILABLE)
    before = _published(h)
    h.es.log.clear()
    _first_root_fails(h, exc)
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res.get("error") == "es_unreachable" and res["update"]["mode"] == "partial", res
    assert not _rebuilt(h) and _published(h) == before


def _refused():
    return urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))


def test_a_refused_connection_is_skipped_as_unreachable_and_not_recorded_as_ok(monkeypatch, tmp_path):
    """ES に全く届かない回は見送り（`available: false`・失敗の名前 `es_unreachable`）、画面は正常と出さず、戻った次の更新で入る。"""
    h = _ready(monkeypatch, tmp_path)
    monkeypatch.setattr(base, "available", _AVAILABLE)
    before = _published(h)
    real = h.es.req
    h.es.req = lambda *a, **k: (_ for _ in ()).throw(_refused())
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["available"] is False and res["error"] == "es_unreachable" and res["update"]["mode"] == "partial", res
    assert _published(h) == before and h.marks.sets[WORLD]["failures"] == 0
    state, _text, kept = run_summary._es_reflect_state([es_step._es_summary(res), {"available": True, "chunks": 5}], None)
    assert state == "failed" and kept is True
    h.es.req = real
    res = h.update("sig2")
    assert res.get("error") is None and res["update"]["mode"] == "partial", res
    assert "書き換えた" in _text_of(h, "手順/t00.md")


def test_es_coming_back_right_after_a_refused_check_is_not_rebuilt(monkeypatch, tmp_path):
    h = _ready(monkeypatch, tmp_path)
    monkeypatch.setattr(base, "available", _AVAILABLE)
    before = _published(h)
    h.es.log.clear()
    _first_root_fails(h, _refused())
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res.get("error") == "es_unreachable", res
    assert not _rebuilt(h) and _published(h) == before


@pytest.mark.parametrize("body", [{"error": "route missing", "status": 404},
                                  {"error": "alias [other] missing", "status": 404},
                                  {"error": "aliases [a,b] missing", "status": 404}],
                         ids=["route", "other_alias", "several"])
def test_an_alias_404_that_does_not_name_the_alias_is_unconfirmed(monkeypatch, tmp_path, body):
    h = _ready(monkeypatch, tmp_path)
    before = _published(h)
    h.es.log.clear()
    h.es.fail.append(("GET", "/_alias/", _http("/_alias/", 404, body)))
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res.get("error") == "es_unreachable", res
    assert not _rebuilt(h) and _published(h) == before


class _BrokenBody:
    def read(self, *a):
        raise http.client.IncompleteRead(b"")

    def close(self):
        pass


def test_a_404_whose_body_cannot_be_read_is_unconfirmed(monkeypatch, tmp_path):
    h = _ready(monkeypatch, tmp_path)
    before = _published(h)
    h.es.log.clear()
    h.es.fail.append(("GET", "/_count", urllib.error.HTTPError("/_count", 404, "err", {}, _BrokenBody())))
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res.get("error") == "es_unreachable", res
    assert not _rebuilt(h) and _published(h) == before


def test_the_full_rebuild_outside_the_watch_never_deletes_the_published_index(monkeypatch, tmp_path):
    """全体の作り直しの片付けで、別名の照会が本文の無い 404 なら、公開中の物理索引を消さない。"""
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    h.es.fail.append(("GET", "/_alias/", _http("/_alias/", 404)))
    h.use(h.es, h.marks)
    res = build.index_world(WORLD, content_sig="sig1", row=h.row)
    assert res.get("error") == "delete_failed", res
    assert live in h.es.indices and h.es.aliases[h.es.alias] == live


def test_settling_a_sent_swap_never_deletes_what_the_alias_may_point_to(monkeypatch, tmp_path):
    """前の回の付け替えの決着で、別名の照会が本文の無い 404 なら、送った索引（公開中かもしれない）を消さない。"""
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    row = types.SimpleNamespace(_offline=None, id=1, world=WORLD)
    monkeypatch.setattr(replace_rows, "read_row", lambda row_id: types.SimpleNamespace(old_things={es_publish.SENT_KEY: [live]}))
    monkeypatch.setattr(replace_rows, "forget_old", lambda *a, **k: None)
    h.es.fail.append(("GET", "/_alias/", _http("/_alias/", 404)))
    h.use(h.es, h.marks)
    assert es_publish.settle_sent(WORLD, row=row) is False
    assert live in h.es.indices


def test_a_nested_watch_keeps_what_it_saw_for_the_outer_watch(monkeypatch):
    monkeypatch.setattr(base, "_http", lambda *a, **k: (_ for _ in ()).throw(_http("/x", 503)))
    with base.watch_unconfirmed() as outer:
        with base.watch_unconfirmed() as inner, pytest.raises(urllib.error.HTTPError):
            base._req("GET", "/x")
        assert inner == ["/x"]
    assert outer == ["/x"]


@pytest.mark.parametrize("seen", ["refused", "unconfirmed"])
def test_a_partial_decision_is_not_run_when_the_decision_saw_a_refusal_or_unconfirmed_request(monkeypatch, seen):
    """道を決める間に 429 か確かめられない要求があれば、部分更新と決まっても入れずに見送る。"""
    from sherpa.es import base, partial

    def decide(world, content_sig, row):
        if seen == "refused":
            base.note_refused("/_search/scroll")
        else:
            base._unconfirmed.get().append("/_search/scroll")
        return partial._Decision(mode="partial")
    monkeypatch.setattr(partial, "_decide", decide)
    monkeypatch.setattr(partial, "_run_partial", lambda *a, **k: (_ for _ in ()).throw(AssertionError("部分更新を入れた")))
    dec, res = partial._attempt("w", "sig", None, row=None)
    assert res["error"] == (partial.bulk.OVERLOADED if seen == "refused" else partial.UNREACHABLE)


@pytest.mark.parametrize("method,path,error", [
    ("GET", "/_count", "count_failed"),
    ("PUT", "/_mapping", "meta_update_failed"),
])
def test_failed_final_stamp_does_not_replace_the_live_index(monkeypatch, tmp_path, method, path, error):
    h = _ready(monkeypatch, tmp_path)
    before = _published(h)
    h.es.fail.append((method, path, _http(path, 503)))
    h.use(h.es, h.marks)
    result = build.index_world(WORLD, content_sig="sig1", row=h.row)
    assert result["error"] == error
    assert _published(h) == before
    h.es.fail.clear()
    assert not build.index_world(WORLD, content_sig="sig1", row=h.row).get("error")
    assert h.es.aliases[h.es.alias] != before[0]


def test_marks_read_error_does_not_start_full_rebuild(monkeypatch, tmp_path):
    h = _ready(monkeypatch, tmp_path)
    before = _published(h)
    h.es.log.clear()

    def unavailable(*args, **kwargs):
        raise OSError("marks unavailable")

    monkeypatch.setattr(h.marks, "read", unavailable)
    result = h.update("sig1")
    assert result["error"] == "es_unreachable" and result["update"]["reason"] == "marks_unreadable"
    assert _published(h) == before and not _rebuilt(h)
