"""ES の部分更新から全体の作り直しへ戻す境目（`es.partial`）: 変わった文書 10%・削除した断片 25%・連続失敗 2 回・版の印の違い・控えの欠け。
資源の不足（ディスクの空き・ES のメモリ）で失敗したときは全体へ移らず、続けて失敗した回数にも数えない。
"""
from __future__ import annotations

import pytest

from sherpa.es import partial as es_partial
from sherpa.ingest import background
from _es_partial_world import Harness, WORLD, seed_world


@pytest.mark.parametrize("changed,published,want", [
    (99, 1000, None), (100, 1000, "changed_docs"), (101, 1000, "changed_docs"), (0, 0, None), (1, 0, "changed_docs"),
])
def test_changed_documents_boundary(changed, published, want):
    assert es_partial.threshold_reason(changed=changed, published=published, deleted=0, live=10, failures=0) == want


@pytest.mark.parametrize("deleted,live,want", [(249, 751, None), (250, 750, "deleted_chunks"), (251, 749, "deleted_chunks"), (0, 0, None)])
def test_deleted_chunks_boundary(deleted, live, want):
    assert es_partial.threshold_reason(changed=0, published=10, deleted=deleted, live=live, failures=0) == want


@pytest.mark.parametrize("failures,want", [(0, None), (1, None), (2, "partial_failed_twice"), (3, "partial_failed_twice")])
def test_consecutive_failures_boundary(failures, want):
    assert es_partial.threshold_reason(changed=0, published=10, deleted=0, live=10, failures=failures) == want


def _ready(monkeypatch, tmp_path, **kw) -> Harness:
    h = Harness(monkeypatch, tmp_path)
    seed_world(h.world, **kw)
    assert h.update("sig0")["update"]["mode"] == "full"
    return h


def test_denominator_is_the_published_documents_not_the_source_files(monkeypatch, tmp_path):
    """分母は公開中の索引の文書（ES に入れない文書を含めない）。19 文書のうち 1 件は 5.3%・2 件は 10.5%。"""
    h = _ready(monkeypatch, tmp_path, n_text=10, n_office=8)
    for i in range(6):
        h.world.source(f"src/p{i}.cbl")
    h.world.text("手順/t00.md", ["1 件だけ書き換えた"])
    assert h.update("sig1")["update"]["mode"] == "partial"
    h.world.text("手順/t01.md", ["2 件目"])
    h.world.text("手順/t02.md", ["3 件目"])
    res = h.update("sig2")
    assert res["update"] == {"mode": "full", "reason": "changed_docs", "changed": 2, "published": 19}
    assert res.get("error") is None and h.marks.sets[WORLD]["index"] == h.es.aliases[h.es.alias]


def test_deleted_chunks_of_the_live_index_send_it_to_the_full_rebuild(monkeypatch, tmp_path):
    h = _ready(monkeypatch, tmp_path)
    live = h.es.indices[h.es.aliases[h.es.alias]]
    n = len(live["docs"])
    h.world.text("手順/t00.md", ["書き換えた"])
    live["deleted"] = n // 3 - 1              # 24.x%
    assert h.update("sig1")["update"]["mode"] == "partial"
    live = h.es.indices[h.es.aliases[h.es.alias]]
    live["deleted"] = len(live["docs"]) // 3 + 1   # 25.x%
    h.world.text("手順/t01.md", ["書き換えた"])
    assert h.update("sig2")["update"] == {"mode": "full", "reason": "deleted_chunks"}


def test_two_consecutive_failures_send_the_next_update_to_the_full_rebuild(monkeypatch, tmp_path):
    import urllib.error
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    h.es.fail.append(("POST", "/_clone/", urllib.error.URLError("down")))
    for i, sig in enumerate(("sig1", "sig2")):
        h.world.text("手順/t00.md", [f"書き換え {i}"])
        res = h.update(sig)
        assert res["update"]["mode"] == "partial" and res["error"] == "clone_failed"
        assert h.es.aliases[h.es.alias] == live and h.marks.sets[WORLD]["failures"] == i + 1
    h.es.fail.clear()
    res = h.update("sig3")
    assert res["update"] == {"mode": "full", "reason": "partial_failed_twice"} and res.get("error") is None
    assert h.marks.sets[WORLD]["failures"] == 0


def test_a_success_between_failures_resets_the_count(monkeypatch, tmp_path):
    import urllib.error
    h = _ready(monkeypatch, tmp_path)
    h.es.fail.append(("POST", "/_clone/", urllib.error.URLError("down")))
    h.world.text("手順/t00.md", ["1"])
    assert h.update("sig1")["error"] == "clone_failed"
    h.es.fail.clear()
    assert h.update("sig2").get("error") is None and h.marks.sets[WORLD]["failures"] == 0


@pytest.mark.parametrize("key,value,reason", [
    ("mapping_version", "0", "version:mapping_version"), ("arms_sig", "other", "version:arms_sig"),
    ("analyzer_config_sig", "other", "version:analyzer_config_sig"), ("human_md_sig", "other", "version:human_md_sig"),
    ("chunk_lines", 7, "version:chunk_lines"), ("embed_model", "other", "version:embed"),
    ("settings_sig", "other", "version:settings_sig"), ("doc_count", 1, "count_mismatch"),
])
def test_a_different_version_mark_sends_it_to_the_full_rebuild(monkeypatch, tmp_path, key, value, reason):
    h = _ready(monkeypatch, tmp_path)
    h.es.indices[h.es.aliases[h.es.alias]]["meta"][key] = value
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["update"] == {"mode": "full", "reason": reason} and res.get("error") is None


@pytest.mark.parametrize("damage,reason", [("missing", "marks_missing"), ("stale", "marks_stale")])
def test_missing_or_stale_marks_send_it_to_the_full_rebuild(monkeypatch, tmp_path, damage, reason):
    h = _ready(monkeypatch, tmp_path)
    if damage == "missing":
        h.marks.sets.clear()
    else:
        h.marks.sets[WORLD]["index"] = "前の索引"
    h.world.text("手順/t00.md", ["書き換えた"])
    assert h.update("sig1")["update"] == {"mode": "full", "reason": reason}


def _no_full_rebuild(h: Harness, live: str) -> None:
    assert h.es.aliases[h.es.alias] == live and list(h.es.indices) == [live]
    assert not any(m == "PUT" and p.count("/") == 1 and not p.startswith("/_") for m, p, _b in h.es.log)


def test_disk_shortage_stops_without_moving_to_the_full_rebuild(monkeypatch, tmp_path):
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    h.es.log.clear()
    h.es.free = 1024 ** 3
    h.world.text("手順/t00.md", ["書き換えた"])
    monkeypatch.setattr(background, "in_run", lambda: True)
    with pytest.raises(background.LowDiskStop):
        h.update("sig1")
    _no_full_rebuild(h, live)
    assert h.marks.sets[WORLD]["failures"] == 0


def test_es_memory_pressure_fails_without_counting_or_moving_to_the_full_rebuild(monkeypatch, tmp_path):
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    h.es.log.clear()
    h.es.bulk_status = 429
    for sig in ("sig1", "sig2", "sig3"):
        h.world.text("手順/t00.md", [f"書き換えた {sig}"])
        res = h.update(sig)
        assert res["error"] == "es_overloaded" and res["update"]["mode"] == "partial"
    _no_full_rebuild(h, live)
    assert h.marks.sets[WORLD]["failures"] == 0


def test_memory_error_fails_without_counting(monkeypatch, tmp_path):
    from sherpa.es import doc_replace
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    monkeypatch.setattr(doc_replace, "_send_new", lambda *a, **k: (_ for _ in ()).throw(MemoryError()))
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["error"] == "memory_short" and h.marks.sets[WORLD]["failures"] == 0
    assert h.es.aliases[h.es.alias] == live and list(h.es.indices) == [live]


@pytest.mark.parametrize("method,path", [
    ("PUT", "/_block/write"), ("POST", "/_clone/"), ("POST", "/_count"), ("PUT", "/_mapping"), ("POST", "/_refresh"),
])
def test_es_refusing_with_429_inside_the_clone_is_not_counted(monkeypatch, tmp_path, method, path):
    """複製の書き込み禁止・複製・複製の中の件数・`_meta` の更新・refresh を ES が 429 で断っても、資源の不足として全体へ移らず数えない。"""
    from _es_doc_fake import _http
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    h.es.log.clear()
    h.es.fail.append((method, path, _http(path, 429)))
    for sig in ("sig1", "sig2", "sig3"):
        h.world.text("手順/t00.md", [f"書き換えた {sig}"])
        res = h.update(sig)
        assert res["error"] == "es_overloaded" and res["update"]["mode"] == "partial", res
    _no_full_rebuild(h, live)
    assert h.marks.sets[WORLD]["failures"] == 0


def test_missing_vector_scan_refused_with_429_is_not_counted(monkeypatch, tmp_path):
    from _es_doc_fake import _http
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    h.es.log.clear()
    h.es.fail.append(("POST", "scroll=", _http("scroll", 429)))
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["error"] == "es_overloaded" and res["update"]["mode"] == "partial", res
    _no_full_rebuild(h, live)
    assert h.marks.sets[WORLD]["failures"] == 0


def test_missing_vector_scan_failure_preserves_the_published_index(monkeypatch, tmp_path):
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    h.es.log.clear()
    h.es.fail.append(("POST", "scroll=", ValueError("unexpected response")))
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["error"] == "es_unreachable" and res["update"]["mode"] == "partial"
    _no_full_rebuild(h, live)
    assert h.marks.sets[WORLD]["failures"] == 0


def test_missing_vector_scan_answered_with_5xx_is_skipped_without_counting(monkeypatch, tmp_path):
    from _es_doc_fake import _http
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    h.es.log.clear()
    h.es.fail.append(("POST", "scroll=", _http("scroll", 500)))
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["error"] == "es_unreachable" and res["update"]["mode"] == "partial", res
    _no_full_rebuild(h, live)
    assert h.marks.sets[WORLD]["failures"] == 0


def test_memory_error_while_deciding_fails_without_counting(monkeypatch, tmp_path):
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    h.es.log.clear()
    monkeypatch.setattr(es_partial, "_current_marks", lambda *a, **k: (_ for _ in ()).throw(MemoryError()))
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["error"] == "memory_short" and res["update"]["mode"] == "partial", res
    _no_full_rebuild(h, live)
    assert h.marks.sets[WORLD]["failures"] == 0


def test_documents_to_resend_count_toward_the_changed_documents(monkeypatch, tmp_path):
    """ベクトルを取り直す文書も入れ替える数に含める。変わった 1 件＋取り直す 4 件＝5/21（23.8%）で全体へ。"""
    h = _ready(monkeypatch, tmp_path)
    live = h.es.indices[h.es.aliases[h.es.alias]]
    for body in live["docs"].values():
        if body["doc_id"] in {"手順/t01.md", "手順/t02.md", "手順/t03.md", "手順/t04.md"}:
            body.pop("embedding", None)
            body["vector_status"] = "missing"
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    published = len(h.marks.sets[WORLD]["docs"])
    assert res["update"] == {"mode": "full", "reason": "changed_docs", "changed": 1, "published": published, "resend": 4}
    assert res.get("error") is None


@pytest.mark.parametrize("key,now", [("human_md_sig", "_human_md_render_sig"), ("arms_sig", "_arms_config_sig")])
def test_an_unknown_version_mark_defers_the_update(monkeypatch, tmp_path, key, now):
    """公開中の索引の印が未確定（None）で、今の版も取れない（None）ときは更新を見送る。"""
    from sherpa.es import freshness
    h = _ready(monkeypatch, tmp_path)
    h.es.indices[h.es.aliases[h.es.alias]]["meta"][key] = None
    monkeypatch.setattr(freshness, now, lambda *a, **k: None)
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["error"] == "es_unreachable" and res["update"]["reason"] == "version:unconfirmed"


def test_stop_request_is_checked_before_publishing_even_with_nothing_to_replace(monkeypatch, tmp_path):
    """ES に入れる文書が変わらない（ソースだけ書き換えた）部分更新でも、公開の前の区切りで止める要求が効き、公開中の索引はそのまま。"""
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    h.world.source("src/sample.cbl")
    (h.world.wd / "src/sample.cbl").write_text("       PROGRAM-ID. CHANGED.\n", encoding="utf-8")
    background.bind_run(1)
    background.request_stop()
    try:
        with pytest.raises(background.StopRequested):
            h.update("sig1")
    finally:
        background._stop_event.clear()
        background.unbind_run()
    assert h.es.aliases[h.es.alias] == live and list(h.es.indices) == [live]
    assert h.marks.sets[WORLD]["index"] == live and h.marks.sets[WORLD]["failures"] == 0


def test_a_failed_partial_update_reports_embedding_metrics_like_the_full_rebuild(monkeypatch, tmp_path):
    from _es_doc_fake import _http
    h = _ready(monkeypatch, tmp_path)
    h.es.fail.append(("POST", "/_clone/", _http("clone", 500)))
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["error"] == "clone_failed" and res["embed_metrics"]["available"] is True


def test_es_refusing_the_alias_swap_with_429_is_not_counted(monkeypatch, tmp_path):
    """付け替えを ES が 429 ではっきり断った（効かなかった）ときも、資源の不足として全体へ移らず数えない。"""
    from _es_doc_fake import _http
    h = _ready(monkeypatch, tmp_path)
    live = h.es.aliases[h.es.alias]
    h.es.log.clear()
    h.es.fail.append(("POST", "/_aliases", _http("/_aliases", 429)))
    for sig in ("sig1", "sig2", "sig3"):
        h.world.text("手順/t00.md", [f"書き換えた {sig}"])
        res = h.update(sig)
        assert res["error"] == "es_overloaded" and res["update"]["mode"] == "partial", res
    _no_full_rebuild(h, live)
    assert h.marks.sets[WORLD]["failures"] == 0


def test_cloud_embedding_selected_but_unavailable_stops_like_the_full_rebuild(monkeypatch, tmp_path):
    """ベクトル無しで控えを作った後、明示に選んだクラウドの埋め込みが使えないときは、部分更新で BM25 のまま入れず全体の作り直しの道で打ち切る。"""
    from sherpa import embeddings
    h = Harness(monkeypatch, tmp_path)
    seed_world(h.world)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    assert h.update("sig0")["update"]["mode"] == "full"
    live = h.es.aliases[h.es.alias]
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: True)
    h.world.text("手順/t00.md", ["書き換えた"])
    res = h.update("sig1")
    assert res["update"] == {"mode": "full", "reason": "version:embedding_cloud_unavailable"}
    assert res["error"] == "embedding_cloud_unavailable" and h.es.aliases[h.es.alias] == live


@pytest.mark.parametrize("mode", ["partial", "full"])
def test_deferred_update_reuses_verified_cache_without_requests(monkeypatch, tmp_path, mode):
    from sherpa import embedding_choice, embeddings

    h = _ready(monkeypatch, tmp_path, n_text=25)
    before = h.es.indices[h.es.aliases[h.es.alias]]["docs"].values()
    first = next(body for body in before if body["doc_id"] == "手順/t00.md")
    h.world.text("手順/t01.md", ["手順書 0 の 0 行目 処理番号 JOB-0000"])
    h.world.text("手順/t02.md", ["新しい本文"])
    if mode == "full":
        for i in range(3, 6):
            h.world.text(f"手順/t{i:02d}.md", ["新しい本文"])
    monkeypatch.setattr(embeddings, "embed", lambda *a, **kw: pytest.fail("延期中の送信"))
    with embedding_choice.selected("defer"):
        result = h.update("sig1")
    assert result["update"]["mode"] == mode and not result.get("error"), result
    after = h.es.indices[h.es.aliases[h.es.alias]]["docs"].values()
    copied = next(body for body in after if body["doc_id"] == "手順/t01.md")
    assert copied["embedding"] == first["embedding"]
    assert result["vectors"] and result["reused"] and result["embedded"] == 0
    assert result["vectors_missing"] == sum(body.get("vector_status") == "missing" for body in after)
    assert result["vectors_missing"] == (1 if mode == "partial" else 4)


def test_deferred_rebuild_does_not_probe_or_reuse_changed_destination(monkeypatch, tmp_path):
    from sherpa import embedding_choice, embeddings
    from _es_partial_world import EC

    h = _ready(monkeypatch, tmp_path)
    monkeypatch.setitem(EC, "url", "https://other.invalid")
    monkeypatch.setattr(embeddings, "embed", lambda *a, **kw: pytest.fail("延期中の宛先確認"))
    for i in range(4):
        h.world.text(f"手順/t{i:02d}.md", ["新しい本文"])
    with embedding_choice.selected("defer"):
        result = h.update("sig1")
    assert result["update"]["mode"] == "full" and not result.get("error"), result
    assert not result["vectors"] and not result["reused"] and not result["embedded"]
    assert result["vectors_missing"] > 0 and not result.get("embed_degraded")
