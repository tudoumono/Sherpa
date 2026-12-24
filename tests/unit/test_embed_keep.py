"""前の埋め込みを残す（残す一覧 `kept`）・違うモデルを混ぜない（宛先の印）・接続先の障害で欠けた索引を公開しない、の試験。
本物の SQLite のキャッシュで `build.index_world`（部分更新は `partial.update_world`）の入口から流す。
偽物は埋め込みの 1 回の送信（`embeddings._embed_batch_once`）と ES（`base._req`・索引の作成と付け替え）だけ。
"""
from __future__ import annotations

import io
import json
import math
import sqlite3
import urllib.error

import pytest

from sherpa import corpus_docs, doc_text, embeddings, es_publish, metering, worlds
from sherpa.es import base, build, checkpoints, doc_replace, embed_cache, embed_fill, embed_keep, freshness, indices
from sherpa.ingest import background
from sherpa.routers import es_failure
from tests._replace_row import offline_row

W = "w"
URL_A = "http://emb-a.invalid:11434"


def _ec(model="m-a", dim=4, url=URL_A) -> dict:
    return {"provider": "ollama", "url": url, "model": model, "dim": dim, "parallel": 1}


def _vec(text: str, dim: int, flavor: int) -> list:
    s = sum(map(ord, text))
    return [float(((s * (i + 3)) % 17 + 1) * ((-1) ** i if flavor else 1)) for i in range(dim)]


class _Endpoint:
    """埋め込みの接続先の偽物。宛先ごとに動き（ok・503・refused・n 回だけ ok の後 503）と、返すベクトルの種類（flavor）を決める。"""

    def __init__(self):
        self.mode: dict = {}
        self.flavor: dict = {}
        self.reject: set = set()   # 400 を返す文の一部
        self.ok_texts: list = []
        self.calls = 0

    def once(self, texts, c, timeout=0):
        self.calls += 1
        url = c["url"]
        mode = self.mode.get(url, "ok")
        if isinstance(mode, int):
            if mode <= 0:
                mode = "503"
            else:
                self.mode[url] = mode - 1
                mode = "ok"
        if mode == "503":
            raise urllib.error.HTTPError(url, 503, "unavailable", {}, io.BytesIO(b"{}"))
        if mode == "refused":
            raise urllib.error.URLError(ConnectionRefusedError(61, "refused"))
        if any(r in t for t in texts for r in self.reject):
            raise urllib.error.HTTPError(url, 400, "bad", {}, io.BytesIO(b"{}"))
        self.ok_texts.extend(texts)
        return [_vec(t, c["dim"], self.flavor.get(url, 0)) for t in texts]


class _ES:
    """ES の偽物。公開中の索引（別名の指す先）の `_meta`・作った物理索引・bulk の中身を持つ。"""

    def __init__(self):
        self.published: dict | None = None
        self.pub_name: str | None = None
        self.created: list = []
        self.metas: dict = {}
        self.bodies: dict = {}
        self.ids: dict = {}
        self.knn_calls = 0
        self.mapping_down = False
        self.bare_404 = False                                      # 本文の無い 404（索引が無いと確かめられない）

    def req(self, method, path, body=None, **kw):
        if path.endswith("/_mapping") and method == "GET":
            if self.mapping_down:
                raise urllib.error.URLError(OSError("down"))
            if self.bare_404:
                raise urllib.error.HTTPError(path, 404, "missing", {}, io.BytesIO(b""))
            if self.published is None:
                raise urllib.error.HTTPError(path, 404, "missing", {}, io.BytesIO(
                    json.dumps({"error": {"type": "index_not_found_exception"}, "status": 404}).encode()))
            return {self.pub_name: {"mappings": {"_meta": dict(self.published)}}}
        if "_bulk" in path:
            idx = path.strip("/").split("/")[0]
            lines = [json.loads(ln) for ln in body.strip().split("\n")]
            self.bodies.setdefault(idx, []).extend(lines[1::2])
            self.ids.setdefault(idx, []).extend(next(iter(a.values()))["_id"] for a in lines[0::2])
            return {"errors": False, "items": []}
        if path.endswith("/_search") and self.pub_name:
            return self._search(body)
        return {}

    def _search(self, body: dict) -> dict:
        rows = [(i, b) for i, b in zip(self.ids.get(self.pub_name, []), self.published_bodies()) if "embedding" in b]
        if "knn" in body:
            self.knn_calls += 1
            q = body["knn"]["query_vector"]
            want = set(body["knn"]["filter"]["ids"]["values"])
            return {"hits": {"hits": [{"_id": i, "_score": (1 + _cos(q, b["embedding"])) / 2} for i, b in rows if i in want]}}
        return {"hits": {"hits": [{"_id": i, "_source": {"text": b["text"]}} for i, b in rows[:body.get("size", 10)]]}}

    def ensure_index(self, w, dim=None, emeta=None):
        name = f"{W}-g{len(self.created) + 1}"
        self.created.append(name)
        self.metas[name] = dict(emeta or {})
        indices._building[w] = name
        return True

    def activate(self, w, new_idx, row=None):
        self.published, self.pub_name = dict(self.metas[new_idx]), new_idx
        return es_publish.ACTIVATED

    def published_bodies(self) -> list:
        return self.bodies.get(self.pub_name, [])


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SHERPA_MCP_PATH_RULES", "{}")
    state = {"ec": _ec(), "texts": {f"d{i}.md": f"本文{i}" for i in range(6)}}
    ep, es = _Endpoint(), _ES()
    monkeypatch.setattr(embed_fill, "_EMBED_FLUSH_CHUNKS", 2)
    monkeypatch.setattr(worlds, "derived_dir", lambda w: tmp_path / w)
    monkeypatch.setattr(worlds, "world_dir", lambda w, *a, **k: None)
    monkeypatch.setattr(corpus_docs, "world_documents",
                        lambda w, **kw: [{"name": n, "rel": n, "ext": ".md", "branch": "office"} for n in sorted(state["texts"])])
    monkeypatch.setattr(doc_text, "read_world_doc_text", lambda w, d: state["texts"][d["name"]])
    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(base, "_embed_system_settings_snapshot", dict)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: state["ec"])
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    monkeypatch.setattr(embeddings, "_embed_batch_once", ep.once)
    monkeypatch.setattr(embeddings, "_sleep", lambda s: None)
    monkeypatch.setattr(metering, "record", lambda *a, **k: None)
    monkeypatch.setattr(base, "_http", lambda method, path, body, ndjson, timeout: es.req(method, path, body))
    monkeypatch.setattr(indices, "ensure_index", es.ensure_index)
    monkeypatch.setattr(build, "_activate_index", es.activate)
    monkeypatch.setattr(build, "_drop_stale_physicals", lambda w, **k: True)
    monkeypatch.setattr(build, "_rebuild_space_shortfall", lambda w: None)
    monkeypatch.setattr(build, "_discard_building", lambda w: indices._building.pop(w, None))
    monkeypatch.setattr(build, "_write_marks", lambda *a, **k: None)
    monkeypatch.setattr(freshness, "_confirm_content_sig",
                        lambda w, sig, idx=None, **kw: es.metas[idx].__setitem__("content_sig", sig))
    embed_fill._embed_failed_at.clear()
    return state, ep, es


def _run(state) -> dict:
    return build.index_world(W, content_sig="sig", row=offline_row(W))


def _rows() -> dict:
    conn = sqlite3.connect(str(embed_cache._embed_cache_db_path(W)))
    try:
        return dict(conn.execute("SELECT key, vec FROM kv3").fetchall())
    finally:
        conn.close()


def _keys(ec, texts) -> set:
    return {embed_cache._chunk_key(ec, t) for t in texts}


def _vectors(es) -> int:
    return sum("embedding" in b for b in es.published_bodies())


def _cos(a, b) -> float:
    return math.fsum(x * y for x, y in zip(a, b)) / math.sqrt(math.fsum(x * x for x in a) * math.fsum(y * y for y in b))


def _sent(ep) -> list:
    """送った文から、宛先の確かめの決まった文を除いたもの。"""
    return [t for t in ep.ok_texts if t not in getattr(embed_keep, "REF_TEXTS", ())]


def _drop_target() -> None:
    conn = sqlite3.connect(str(embed_cache._embed_cache_db_path(W)))
    conn.execute("DROP TABLE target")
    conn.commit()
    conn.close()


# ---- K1: 前の埋め込みを残す ----

def test_switch_revert_and_release_keep_what_is_in_use(env):
    state, ep, es = env
    ec_a, ec_b = _ec(), _ec(model="m-b", dim=3)
    texts = list(state["texts"].values())
    assert _run(state).get("error") is None
    keys_a = _keys(ec_a, texts)
    assert set(_rows()) == keys_a
    state["ec"] = ec_b
    assert _run(state).get("error") is None and es.published["embed_model"] == "m-b"
    assert keys_a <= set(_rows()) and embed_keep.kept_status(W)["kept"] == 6
    ep.ok_texts.clear()
    state["ec"] = ec_a
    assert _run(state).get("error") is None
    assert ep.ok_texts == [] and _vectors(es) == 6 and es.published["embed_model"] == "m-a"
    with pytest.raises(embed_keep.KeepInUse):
        embed_keep.release(W, ec_b, es.published)
    assert embed_keep.release(W, ec_a, es.published) == 6
    assert set(_rows()) == keys_a and embed_keep.kept_status(W) == {"kept": 0, "kept_bytes": 0, "total": 6}
    assert _run(state).get("error") is None and ep.ok_texts == []
    del state["texts"]["d5.md"]
    assert _run(state).get("error") is None
    assert set(_rows()) == keys_a - _keys(ec_a, ["本文5"])   # モデルを替えない更新では、要らない分が今までどおり消える


def test_release_refuses_while_switching_or_unknown(env):
    state, _ep, es = env
    _run(state)
    state["ec"] = _ec(model="m-b", dim=3)
    _run(state)
    before = _rows()
    for ec, meta in ((_ec(), es.published), (_ec(model="m-b", dim=3), None), (_ec(model="m-b", dim=None), es.published)):
        with pytest.raises(embed_keep.KeepInUse):
            embed_keep.release(W, ec, meta)
    assert _rows() == before


def test_stop_in_the_middle_then_rerun_keeps_previous(env, monkeypatch):
    state, _ep, es = env
    _run(state)
    keys_a = set(_rows())
    state["ec"] = _ec(model="m-b", dim=3)
    calls = {"n": 0}

    def stop_point():
        calls["n"] += 1
        if calls["n"] == 3:
            raise background.StopRequested()

    monkeypatch.setattr(checkpoints, "_stop_point", stop_point)
    with pytest.raises(background.StopRequested):
        _run(state)
    assert keys_a <= set(_rows()) and es.published["embed_model"] == "m-a"
    calls["n"] = -10 ** 6
    assert _run(state).get("error") is None
    assert keys_a <= set(_rows()) and embed_keep.kept_status(W)["kept"] == 6


def test_kept_unwritable_deletes_nothing_and_stops(env, monkeypatch):
    state, _ep, es = env
    _run(state)
    before, pub = _rows(), es.pub_name
    state["ec"] = _ec(model="m-b", dim=3)
    monkeypatch.setattr(embed_cache, "_KEPT_DDL", "CREATE TABLE kept (")
    assert _run(state)["error"] == "embed_cache_write_failed"
    assert set(before) <= set(_rows()) and es.pub_name == pub


def test_failed_switch_back_keeps_both_models(env):
    """B へ切り替えた後、A へ戻す途中で接続先が落ち、B のまま全体を作り直しても、A の分は消えない。"""
    state, ep, es = env
    url_a, ec_a = "http://emb-a9.invalid:11434", None
    state["ec"] = ec_a = _ec(url=url_a)
    ec_b = _ec(model="m-b", dim=3)
    old = list(state["texts"].values())
    _run(state)
    state["ec"] = ec_b
    assert _run(state).get("error") is None
    state["ec"] = ec_a
    state["texts"]["z.md"] = "新しい本文"
    ep.mode[url_a] = 0                                             # 新しい分だけが取れない
    assert _run(state)["error"] == "embedding_incomplete" and es.published["embed_model"] == "m-b"
    state["ec"] = ec_b
    assert _run(state).get("error") is None
    assert _keys(ec_a, old) <= set(_rows())
    ep.mode[url_a] = "ok"
    ep.ok_texts.clear()
    state["ec"] = ec_a
    assert _run(state).get("error") is None
    assert _sent(ep) == ["新しい本文"]                              # 元へ戻すときの再計算は、足した分だけ


def test_switch_that_fails_after_embedding_does_not_mark_the_live_model_as_kept(env, monkeypatch):
    """埋め込みは取れたが索引を作れなかった切り替えの後、元の設定で手放しても、公開中の索引の分は消えない。"""
    state, _ep, es = env
    ec_a, ec_b = _ec(), _ec(model="m-b", dim=3)
    texts = list(state["texts"].values())
    _run(state)
    with monkeypatch.context() as m:
        m.setattr(indices, "ensure_index", lambda *a, **k: False)
        state["ec"] = ec_b
        assert _run(state)["error"] == "create_failed" and es.published["embed_model"] == "m-a"
    embed_keep.release(W, ec_a, es.published)
    assert _keys(ec_a, texts) <= set(_rows())


def test_late_alias_switch_is_settled_before_the_cache_is_pruned(env, monkeypatch):
    """付け替えの結果が分からずに終わった後、元のモデルへ戻す作り直しの間に前の付け替えが効いても、公開された索引の分は消えない。"""
    state, _ep, es = env
    ec_a, ec_b = _ec(), _ec(model="m-b", dim=3)
    texts = list(state["texts"].values())
    _run(state)
    state["ec"] = ec_b
    with monkeypatch.context() as m:
        m.setattr(build, "_activate_index", lambda *a, **k: es_publish.UNKNOWN)
        assert _run(state)["error"] == "alias_swap_unknown" and es.published["embed_model"] == "m-a"
    sent = es.created[-1]

    def settle(world, *, row):                                     # 控えていた付け替えが、決着を付けるときに効く
        es.published, es.pub_name = dict(es.metas[sent]), sent
        return True

    state["ec"] = ec_a
    with monkeypatch.context() as m:
        m.setattr(es_publish, "settle_sent", settle)
        m.setattr(build, "_drop_stale_physicals", lambda w, row=None: es_publish.settle_sent(w, row=row))
        m.setattr(indices, "ensure_index", lambda *a, **k: False)
        assert _run(state)["error"] == "create_failed" and es.published["embed_model"] == "m-b"
    assert _keys(ec_a, texts) | _keys(ec_b, texts) <= set(_rows())


def test_unsettled_alias_switch_stops_before_touching_the_cache(env, monkeypatch):
    state, ep, _es = env
    _run(state)
    before, ep.calls = _rows(), 0
    state["ec"] = _ec(model="m-b", dim=3)
    monkeypatch.setattr(es_publish, "settle_sent", lambda world, *, row: False)
    assert _run(state)["error"] == "delete_failed"
    assert _rows() == before and ep.calls == 0


@pytest.mark.parametrize("after", ["release", "rebuild"])
def test_crash_right_after_publishing_settles_the_kept_list_later(env, monkeypatch, after):
    """公開の直後に一覧を直せなくても、次の手放し・更新の前に直る（前の分は残り、使っている分は手放されない）。"""
    state, _ep, es = env
    ec_a, ec_b = _ec(), _ec(model="m-b", dim=3)
    texts = list(state["texts"].values())
    _run(state)
    state["ec"] = ec_b
    with monkeypatch.context() as m:
        m.setattr(embed_cache, "_settle_switch", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
        assert _run(state).get("error") is None and es.published["embed_model"] == "m-b"
    assert _keys(ec_a, texts) <= set(_rows())
    if after == "rebuild":
        assert _run(state).get("error") is None
        assert _keys(ec_a, texts) <= set(_rows()) and embed_keep.kept_status(W)["kept"] == 6
    assert embed_keep.release(W, ec_b, es.published) == 6
    assert set(_rows()) == _keys(ec_b, texts)


def _published_b_without_settling(env, monkeypatch):
    """A から B への公開の直後に、残す一覧を直せなかった状態を作る。"""
    state, _ep, es = env
    _run(state)
    state["ec"] = _ec(model="m-b", dim=3)
    with monkeypatch.context() as m:
        m.setattr(embed_cache, "_settle_switch", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
        assert _run(state).get("error") is None and es.published["embed_model"] == "m-b"


@pytest.mark.parametrize("fail", ["connect", "read"])
def test_unreadable_switch_note_stops_rebuild_and_release(env, monkeypatch, fail):
    """切り替えの控えを一時的に読めないとき、控えは無いとみなさず、作り直しも手放しも止める（前のモデルの分が消えない）。"""
    state, _ep, es = env
    _published_b_without_settling(env, monkeypatch)
    before, pub, real = _rows(), es.pub_name, embed_cache._embed_cache_connect

    class Locked(embed_cache._EmbedConn):
        def execute(self, sql, *a):
            if "switch_to" in sql:
                raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, *a)

    def once(world, create):
        if fail == "connect":
            return None
        conn = sqlite3.connect(str(embed_cache._embed_cache_db_path(world)), factory=Locked)
        return conn

    for act in ("release", "rebuild"):
        with monkeypatch.context() as m:
            calls = {"n": 0}

            def connect(world, create):
                calls["n"] += 1
                return once(world, create) if calls["n"] == 1 else real(world, create)
            m.setattr(embed_cache, "_embed_cache_connect", connect)
            if act == "release":
                with pytest.raises(OSError):
                    embed_keep.settle(W, es.published)
            else:
                assert _run(state)["error"] == "embed_cache_write_failed"
        assert _rows() == before and es.pub_name == pub


def test_settle_before_counting_shows_everything_that_release_deletes(env, monkeypatch):
    state, _ep, es = env
    _published_b_without_settling(env, monkeypatch)
    embed_keep.settle(W, es.published)
    shown = embed_keep.kept_status(W)["kept"]
    assert shown == 6 == embed_keep.release(W, state["ec"], es.published)


def test_unconfirmed_404_is_not_taken_as_no_index(env):
    """本文の無い 404 は「索引が無い」とみなさない: 欠けた索引を公開せず、違うモデルの分も送らない。"""
    state, ep, es = env
    _run(state)
    pub, before = es.pub_name, _rows()
    es.bare_404 = True
    assert es_publish.index_has_vectors(W) is True
    embed_cache._embed_cache_db_path(W).unlink()
    ep.calls = 0
    url2 = "http://emb-a2.invalid:11434"
    ep.flavor[url2] = 1
    state["ec"] = _ec(url=url2)
    assert _run(state)["error"] == "embedding_incomplete"
    assert ep.calls == 0 and es.pub_name == pub and before
    es.bare_404, es.published = False, None
    assert es_publish.index_has_vectors(W) is False                # 索引が無いと確かめられた 404


def test_unreadable_index_meta_deletes_nothing(env):
    state, _ep, es = env
    _run(state)
    before = set(_rows())
    del state["texts"]["d5.md"]
    es.mapping_down = True
    assert _run(state).get("error") is None
    assert set(_rows()) == before


def test_plan_and_status_without_cache_are_zero(env):
    assert embed_keep.kept_status(W) == {"kept": 0, "kept_bytes": 0, "total": 0}
    assert embed_keep.plan(W, 512) == {"rows": 0, "added_bytes": 0}
    state, _ep, _es = env
    _run(state)
    p = embed_keep.plan(W, 512)
    assert p["rows"] == 6 and p["added_bytes"] >= 6 * 512


# ---- K3: 接続先の障害で欠けた索引を公開しない ----

@pytest.mark.parametrize("mode", ["503", "refused"])
def test_dimension_change_with_dead_destination_changes_nothing(env, mode):
    state, ep, es = env
    _run(state)
    before, pub, created = _rows(), es.pub_name, list(es.created)
    state["ec"] = _ec(model="m-b", dim=3, url="http://emb-b.invalid:11434")
    ep.mode["http://emb-b.invalid:11434"] = mode
    r = _run(state)
    assert r["error"] == "embedding_incomplete" and r["embed_failed"] == 6
    assert _rows() == before                                       # ① キャッシュが 1 件も減らない
    assert es.pub_name == pub and es.created == created            # ② 前の索引のまま・新しい索引を作らない
    assert es_publish.embed_feature_matches(_ec(), es.published)   # ③ 設定を戻せば意味の検索の条件が戻る


def test_partial_failure_stops_then_resumes_with_only_missing_and_new_text(env):
    state, ep, es = env
    _run(state)
    pub = es.pub_name
    url_b = "http://emb-b.invalid:11434"
    state["ec"] = ec_b = _ec(model="m-b", dim=3, url=url_b)
    ep.mode[url_b] = 1                                             # ⑨ 最初のまとまりだけ取れて、途中から 503
    assert _run(state)["error"] == "embedding_incomplete" and es.pub_name == pub
    state["texts"]["d4.md"] = "本文4改"                             # ⑤ 止まっている間に原本が変わる
    ep.mode[url_b] = "ok"
    ep.ok_texts.clear()
    r = _run(state)
    assert r.get("error") is None and es.pub_name != pub and es.published["embed_model"] == "m-b"
    assert sorted(ep.ok_texts) == sorted(["本文2", "本文3", "本文4改", "本文5"])  # ④ 足りない分だけ（印は前の回で書いた）
    assert _vectors(es) == 6 and any(b["text"] == "本文4改" for b in es.published_bodies())
    assert _keys(ec_b, ["本文4改"]) <= set(_rows())


def test_first_registration_publishes_without_vectors(env):
    state, ep, es = env
    ep.mode[URL_A] = "503"
    r = _run(state)                                                # ⑥ 失うものが無い
    assert r.get("error") is None and r["vectors_missing"] == 6 and es.pub_name is not None


def test_text_rejected_with_400_does_not_stop(env):
    state, ep, es = env
    _run(state)
    pub = es.pub_name
    state["texts"]["d2.md"] = "長すぎる本文"
    ep.reject.add("長すぎる")
    r = _run(state)                                                # ⑧ 文のせいの失敗では止まらない
    assert r.get("error") is None and r["vectors_missing"] == 1 and es.pub_name != pub


def test_intentionally_disabled_publishes_and_keeps_cache(env):
    state, _ep, es = env
    _run(state)
    before = _rows()
    state["ec"] = None
    r = _run(state)                                                # ⑦ 意図して無効＝正常
    assert r.get("error") is None and "embed_model" not in es.published
    assert _rows() == before and embed_keep.kept_status(W)["kept"] == 6
    assert embed_keep.release(W, None, es.published) == 6 and _rows() == {}


def test_config_change_never_takes_the_partial_path():
    meta = {"embed_provider": "ollama", "embed_model": "m-a", "dim": 4,
            "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}
    assert es_publish.update_embed_target(_ec(), meta) == (_ec(), None)
    assert es_publish.update_embed_target(_ec(model="m-b", dim=3), meta)[1] == "embed_config_changed"
    assert es_publish.update_embed_target(_ec(dim=3), meta)[1] == "embed_config_changed"


@pytest.mark.parametrize("name", ["embedding_incomplete", "embed_model_mismatch"])
def test_new_error_names_have_a_screen_text(name):
    assert "直前の索引はそのまま使えます" in es_failure.es_error_text(name)
    assert es_failure.old_index_kept([{"available": True, "error": name}, {"available": True, "chunks": 3}])


# ---- K2: 同じ名前で中身の違うモデルを混ぜない ----

def test_same_name_different_model_at_new_destination_stops_and_changes_nothing(env):
    state, ep, es = env
    _run(state)
    before, pub, created = _rows(), es.pub_name, list(es.created)
    url2 = "http://emb-a2.invalid:11434"
    ep.flavor[url2] = 1
    state["ec"] = _ec(url=url2)
    assert _run(state)["error"] == "embed_model_mismatch"
    assert _rows() == before and es.pub_name == pub and es.created == created


def test_same_model_at_new_destination_checks_three_then_reuses(env, monkeypatch):
    state, ep, _es = env
    monkeypatch.setattr(embed_fill, "_EMBED_FLUSH_CHUNKS", 6)
    _run(state)
    state["ec"] = _ec(url="http://emb-a2.invalid:11434")
    ep.ok_texts.clear()
    assert _run(state).get("error") is None and len(ep.ok_texts) == 3
    ep.ok_texts.clear()
    assert _run(state).get("error") is None and ep.ok_texts == []


def test_unreachable_destination_sends_nothing_new_then_checks_right_after_recovery(env):
    state, ep, es = env
    _run(state)
    pub, before = es.pub_name, _rows()
    url3 = "http://emb-a3.invalid:11434"
    state["ec"] = _ec(url=url3)
    ep.mode[url3], ep.flavor[url3] = "refused", 1
    state["texts"]["d6.md"] = "本文6"
    r = _run(state)                                                # 届かない回は新しい分を送らない
    assert r["error"] == "embedding_incomplete" and es.pub_name == pub and _rows() == before
    del state["texts"]["d6.md"]
    assert _run(state).get("error") is None and es.pub_name != pub  # 全部がキャッシュに当たれば公開できる
    ep.mode[url3] = "ok"                                           # 時計を進めずにすぐ流し直す
    state["texts"]["d6.md"] = "本文6"
    before = _rows()
    assert _run(state)["error"] == "embed_model_mismatch" and _rows() == before


def test_unreachable_destination_is_checked_only_once_per_run(env, monkeypatch):
    """届かない宛先への確かめを、まとまりごとに（再送つきで）繰り返さない。"""
    state, ep, _es = env
    _run(state)                                   # 1 まとまり 2 件・全部で 3 まとまり
    state["ec"] = _ec(url="http://emb-a3.invalid:11434")
    ep.mode[state["ec"]["url"]] = "refused"
    calls = []
    real = embeddings.embed
    monkeypatch.setattr(embeddings, "embed", lambda *a, **k: calls.append(1) or real(*a, **k))
    assert _run(state).get("error") is None and len(calls) == 1


def test_old_cache_without_mark_is_checked_once(env, monkeypatch):
    state, ep, _es = env
    monkeypatch.setattr(embed_fill, "_EMBED_FLUSH_CHUNKS", 6)
    _run(state)
    _drop_target()
    ep.ok_texts.clear()
    ep.calls = 0
    assert _run(state).get("error") is None and ep.calls == 1 and len(_sent(ep)) == 3
    ep.ok_texts.clear()
    assert _run(state).get("error") is None and ep.ok_texts == []


def test_mark_table_of_the_earlier_shape_is_read_as_no_mark(env):
    state, ep, _es = env
    _run(state)
    conn = sqlite3.connect(str(embed_cache._embed_cache_db_path(W)))
    conn.execute("DROP TABLE target")
    conn.execute("CREATE TABLE target (ident TEXT PRIMARY KEY, sig TEXT NOT NULL) WITHOUT ROWID")
    conn.execute("INSERT INTO target VALUES ('x', 'y')")
    conn.commit()
    conn.close()
    ep.calls = 0
    assert _run(state).get("error") is None and ep.calls == 1      # 印が無いとみなして当たった文で確かめ、書き直す
    ep.calls = 0
    assert _run(state).get("error") is None and ep.calls == 0


@pytest.mark.parametrize("in_cache", [True, False])
def test_old_cache_without_mark_and_new_first_batch_checks_with_the_index(env, in_cache):
    """前の版のキャッシュ（印なし）で最初のまとまりが当たらない: 公開中の索引の文で確かめる（キャッシュに無ければ索引のベクトルと）。"""
    state, ep, es = env
    _run(state)
    _drop_target()
    if not in_cache:
        embed_cache._embed_cache_delete_keys(W, sorted(_keys(_ec(), [b["text"] for b in es.published_bodies()[:3]])))
    state["texts"].update({"a0.md": "新しい本文0", "a1.md": "新しい本文1"})
    ep.ok_texts.clear()
    assert _run(state).get("error") is None
    assert {"新しい本文0", "新しい本文1"} <= set(ep.ok_texts) and (es.knn_calls > 0) is not in_cache
    _drop_target()
    url2 = "http://emb-a2.invalid:11434"
    ep.flavor[url2] = 1
    state["ec"] = _ec(url=url2)
    state["texts"].update({"00.md": "新しい本文2", "01.md": "新しい本文3"})   # 最初のまとまりが全部当たらない
    before = _rows()
    assert _run(state)["error"] == "embed_model_mismatch" and _rows() == before


def test_different_model_name_same_dim_reuses_nothing(env):
    state, ep, _es = env
    _run(state)
    state["ec"] = _ec(model="m-other")
    ep.ok_texts.clear()
    r = _run(state)
    assert r.get("error") is None and r["reused"] == 0 and sorted(_sent(ep)) == sorted(state["texts"].values())


def test_partial_update_reports_mismatch_by_name(monkeypatch):
    def mismatch(*a, **k):
        raise embed_keep.EmbedModelMismatch(W)

    monkeypatch.setattr(doc_replace, "_embed", mismatch)
    plan = doc_replace._Plan()
    doc = doc_replace._DocPlan("a.md", None)
    assert doc_replace._send_group(W, None, _ec(), [(doc, [("id", {}, "本文", False)])], plan) == "embed_model_mismatch"


def test_keys_used_by_a_lookup_leave_the_kept_list(env):
    """部分更新・足し直しがキャッシュから使った分は、手放しで消えない。"""
    state, _ep, es = env
    _run(state)
    with sqlite3.connect(str(embed_cache._embed_cache_db_path(W))) as conn:
        conn.execute("INSERT INTO kept SELECT key FROM kv3")
    conn.close()
    used = sorted(_keys(_ec(), ["本文0", "本文1"]))
    assert set(embed_cache._embed_cache_lookup_batch(W, used, 4, in_use=True)) == set(used)
    assert embed_keep.kept_status(W)["kept"] == 4
    assert embed_keep.release(W, _ec(), es.published) == 4 and set(_rows()) == set(used)


def test_new_destination_with_all_new_first_batch_stops_and_keeps_nothing_of_it(env):
    """最初のまとまりが全部新しい文でも、送る前に確かめる。止まった回の新しい宛先の分はキャッシュに 1 件も残らない。"""
    state, ep, es = env
    _run(state)
    pub = es.pub_name
    state["texts"].update({"a0.md": "新しい本文0", "a1.md": "新しい本文1"})
    url2 = "http://emb-a2.invalid:11434"
    ep.flavor[url2] = 1
    state["ec"] = _ec(url=url2)
    before = _rows()
    for _ in range(2):                                             # 流し直してもまた止まる
        assert _run(state)["error"] == "embed_model_mismatch"
        assert _rows() == before and es.pub_name == pub
    state["ec"] = _ec()
    ep.ok_texts.clear()
    assert _run(state).get("error") is None                        # 元の宛先へ戻すと確かめ直さずに通る
    assert sorted(ep.ok_texts) == ["新しい本文0", "新しい本文1"]


def test_partial_update_with_only_new_text_at_new_destination_writes_nothing(monkeypatch, tmp_path):
    from _es_partial_world import EC, Harness, fake_embed, seed_world

    h = Harness(monkeypatch, tmp_path)
    seed_world(h.world)
    assert h.update("sig0").get("error") is None
    live = h.es.aliases[h.es.alias]
    chunks = dict(h.es.chunks())
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: {**EC, "url": "http://emb-other.invalid"})
    monkeypatch.setattr(embeddings, "embed", lambda texts, ec, **kw: [[-x for x in v] for v in fake_embed(texts, ec)])
    h.world.text("手順/新しい手順.md", ["まったく新しい手順の 1 行"])
    h.es.bulk_to.clear()
    res = h.update("sig1")
    assert res["error"] == "embed_model_mismatch"
    assert h.es.aliases[h.es.alias] == live and h.es.chunks() == chunks
    assert h.es.bulk_to == []                                     # 複製へも新しい断片を 1 件も書かない


def test_lost_cache_is_checked_with_the_index(env):
    """キャッシュが消えていても、公開中の索引のベクトルと同じモデルかを確かめる。"""
    state, ep, es = env
    _run(state)
    path = embed_cache._embed_cache_db_path(W)
    path.unlink()
    assert _run(state).get("error") is None and es.knn_calls > 0   # 同じモデルなら作り直せる
    path.unlink()
    pub, url2 = es.pub_name, "http://emb-a2.invalid:11434"
    ep.flavor[url2] = 1
    state["ec"] = _ec(url=url2)
    assert _run(state)["error"] == "embed_model_mismatch" and es.pub_name == pub and _rows() == {}


@pytest.mark.parametrize("response", [None, {}, {"timed_out": True, "hits": {"hits": []}},
                                       {"_shards": {"failed": 1}, "hits": {"hits": []}}])
def test_lost_cache_and_unreadable_index_sends_nothing(env, monkeypatch, response):
    """キャッシュが消えていて公開中の索引も読めなければ、初めて使うモデルとみなさず、何も送らない。"""
    state, ep, es = env
    _run(state)
    embed_cache._embed_cache_db_path(W).unlink()
    ep.calls, real = 0, es._search
    def unavailable(body):
        if response is None:
            raise OSError("down")
        return response

    monkeypatch.setattr(es, "_search", unavailable)
    vecs, _r, embedded = embed_fill._embed_fill(W, ["新しい本文"], _ec(url="http://emb-a2.invalid:11434"))
    assert vecs == [None] and embedded == 0 and ep.calls == 0
    monkeypatch.setattr(es, "_search", real)


def test_text_faults_three_groups_in_a_row_do_not_replace_the_index(env):
    state, ep, es = env
    _run(state)
    pub = es.pub_name
    state["texts"].update({f"a{i}.md": f"長すぎる本文{i}" for i in range(6)})
    state["texts"]["z.md"] = "本文z"
    ep.reject.add("長すぎる")
    r = _run(state)                                                # 3 まとまり続けて見限った後の残りは数える
    assert r["error"] == "embedding_incomplete" and es.pub_name == pub


def test_same_destination_and_first_registration_send_nothing_extra(env):
    state, ep, es = env
    _run(state)                                                    # 初回: 6 件を 2 件ずつ 3 回
    assert ep.calls == 3 and sorted(_sent(ep)) == sorted(state["texts"].values())
    ep.calls, ep.ok_texts[:] = 0, []
    state["texts"]["d2.md"] = "本文2改"
    assert _run(state).get("error") is None and ep.calls == 1 and ep.ok_texts == ["本文2改"]
    state["ec"] = None
    ep.calls = 0
    assert _run(state).get("error") is None and ep.calls == 0


def test_unwritable_mark_proceeds_and_checks_again_next_run(env, monkeypatch):
    state, ep, _es = env
    _run(state)
    state["ec"] = _ec(url="http://emb-a2.invalid:11434")
    ddl = embed_keep._TARGET_DDL
    monkeypatch.setattr(embed_keep, "_TARGET_DDL", "CREATE TABLE target (")
    ep.ok_texts.clear()
    assert _run(state).get("error") is None and len(ep.ok_texts) == 3   # 確かめは通ったので進む
    monkeypatch.setattr(embed_keep, "_TARGET_DDL", ddl)
    ep.ok_texts.clear()
    assert _run(state).get("error") is None and len(ep.ok_texts) == 3   # 印が無いので次の回でまた確かめる
    ep.ok_texts.clear()
    assert _run(state).get("error") is None and ep.ok_texts == []
