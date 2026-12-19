"""原本から消えた文書の OCR の記録の片付けと、使われていない推論の結果の取り置きの掃除（展開の回の終わり）の確認。
本物の Postgres・Neo4j・ES・取り込みの回と展開の回を使う。差し替えるのは OCR のエンジン（外部の境界）だけ。名前は架空。"""
from __future__ import annotations

import shutil
import threading
import zipfile
from datetime import datetime, timezone

import pytest
from _ocr_forget_world import (  # noqa: F401  (ocr_world は fixture)
    OTHER, PIC, PIC2, W, _Engine, _cache_count, _expand, _ir_root, _kept, _observation, _publish, _read_all, _tracked, _unpublished, _update, _workbook, ocr_world)

from sherpa import app_version, store, worlds
from sherpa.es import base as es_base
from sherpa.ingest import background, derived_generation, ingest_worker, ocr_engine, ocr_text, ocr_tidy
from sherpa.store import db, ocr_documents, ocr_jobs, ocr_refresh_runs
from sherpa import scope_sel


def test_deleted_document_leaves_no_ocr_record_and_unused_cache_is_pruned(ocr_world):
    """原本から消した文書は、仕事の行・文書の状態・観測のファイル・grep 用の平文・検索・反映の対象に残らず、使われていない取り置きだけが消える。"""
    _read_all()
    text = ocr_text.document_path(ocr_text.tree_dir(worlds.observation_dir(W)), PIC)
    assert _observation(PIC).is_file() and _observation(PIC2).is_file() and _cache_count() == 1 and text.is_file()
    with db._connect() as c:
        c.execute("INSERT INTO ocr_result_cache (world, input_fingerprint, engine_profile_hash, result_hash, result_payload, "
                  "last_used_at) VALUES (%s,%s,%s,%s,'{}'::jsonb, now() - interval '1 hour')",
                  (W, "sha256:" + "0" * 64, ocr_engine.profile_hash(), "sha256:" + "1" * 64))
    (ocr_world / PIC).unlink()
    _update()
    assert _expand() == "refresh_completed"
    assert _tracked(PIC) == {"documents": 0, "jobs": 0} and not _observation(PIC).exists() and not text.exists()
    _kept(PIC2)
    assert _cache_count() == 1 and not (worlds.derived_rag_dir(W) / (PIC + ".rag.md")).exists()   # 使われる取り置きは残る
    assert es_base._req("POST", f"/{es_base._index(W)}/_search", {"size": 1, "query": {"term": {"doc_id": PIC}}})["hits"]["hits"] == []


def test_document_deleted_before_it_was_read_is_not_retried_forever(ocr_world):
    """読む前に原本から消した文書は、片付けの後に仕事が残らず、公開が要る文書にも残らない。"""
    (ocr_world / PIC).unlink()
    _update()
    assert _expand() == "refresh_completed"
    _read_all()
    assert _tracked(PIC) == {"documents": 0, "jobs": 0}
    assert _unpublished() == []


def test_document_whose_inputs_vanished_keeps_no_jobs_or_observation(ocr_world):
    """中身が変わって OCR の入力が無くなった文書は、仕事の行と観測のファイルが残らず、公開が要る文書にもならない（空の公開として残る）。"""
    _read_all()
    _workbook(ocr_world / PIC, "図の無い中身")
    _update()
    assert _expand() == "refresh_completed"
    _read_all()
    assert _tracked(PIC)["jobs"] == 0 and not _observation(PIC).exists()
    assert _unpublished() == []
    doc = ocr_documents.publication_material(W, PIC, engine_profile_hash=ocr_engine.profile_hash())
    assert doc["published_hash"] == ocr_text.publication_hash([])                  # 空の公開として残る


def test_forgetting_waits_for_a_publication_in_progress_and_a_later_publication_writes_nothing(ocr_world):
    """片付けは公開と同じ文書の lock を待つ（平文は更新が先に消している）。片付けの後の公開は何も書かない。"""
    _read_all()
    (ocr_world / PIC).unlink()
    _update()
    expansion = threading.Thread(target=_expand)
    with ocr_documents.document_lock(W, PIC):                                    # 公開の途中
        expansion.start()
        expansion.join(timeout=2)
        waiting = expansion.is_alive()                                         # 片付けは lock を待っている
    expansion.join(timeout=60)
    assert waiting
    assert not expansion.is_alive() and not _observation(PIC).exists()
    assert _tracked(PIC) == {"documents": 0, "jobs": 0}
    _publish({"world": W, "source_rel_path": PIC, "engine_profile_hash": ocr_engine.profile_hash()})
    assert not _observation(PIC).exists() and _tracked(PIC)["documents"] == 0


def test_job_read_during_forgetting_does_not_bring_the_document_back(ocr_world):
    """読んでいる途中の仕事が片付けの後に終わっても、文書の状態の行と観測のファイルは作り直されない。"""
    job = ocr_jobs.lease_next("forget-test", lease_seconds=300, engine_profile_hash=ocr_engine.profile_hash())
    assert job["source_rel_path"] in (PIC, PIC2)
    rel = job["source_rel_path"]
    (ocr_world / rel).unlink()
    _update()
    assert _expand() == "refresh_completed"
    assert ocr_jobs.complete_job(job["id"], job["lease_token"], observation_set_hash="sha256:" + "2" * 64,
                                 result_payload={"observations": []}) is None
    _publish({"world": W, "source_rel_path": rel, "engine_profile_hash": ocr_engine.profile_hash()})
    assert _tracked(rel) == {"documents": 0, "jobs": 0} and not _observation(rel).exists()


def test_document_deleted_while_ocr_is_off_is_cleaned_when_ocr_is_turned_back_on(ocr_world, monkeypatch):
    """OCR を切っている間に消した文書は、OCR を入れ直した後の更新と展開で片付く。"""
    _read_all()
    monkeypatch.setenv("SHERPA_OCR_ENABLED", "0")
    (ocr_world / PIC).unlink()
    _update()
    assert _tracked(PIC)["documents"] == 1                                      # 切の間は片付かない
    monkeypatch.delenv("SHERPA_OCR_ENABLED")
    _update()
    assert _expand() == "refresh_completed"
    assert _tracked(PIC) == {"documents": 0, "jobs": 0} and not _observation(PIC).exists()


def test_expansion_left_from_before_ocr_was_off_does_not_forget_documents_rebuilt_while_off(ocr_world, monkeypatch):
    """展開の回が残ったまま OCR を切り、切のまま全体を作り直して（一覧が無い）入に戻しても、記録・観測・取り置きは消えない。"""
    _read_all()
    _workbook(ocr_world / "added.xlsx", "展開を残すために足した資料")
    _update()                                                                    # 展開の回が積まれる（まだ流さない）
    monkeypatch.setenv("SHERPA_OCR_ENABLED", "0")
    from sherpa.ingest.runs import full_run
    assert full_run.rerun(W)["status"] in {"auto_published", "auto_published_with_flags"}
    assert not list(_ir_root().rglob("*.ocr_route.json"))                       # 切の作り直しは一覧を書かない
    monkeypatch.delenv("SHERPA_OCR_ENABLED")
    assert _expand() == "refresh_completed"
    _kept(PIC), _kept(PIC2)
    assert _cache_count() == 1


@pytest.mark.parametrize("missing", [(".ocr_route.json",), (".ocr_route.json", ".evidence.json")])
def test_document_whose_route_alone_is_missing_is_kept(ocr_world, missing):
    """証跡はあるが一覧だけが無い文書（切の間の入れ直し・旧い派生の引き継ぎ）と、原本は残るが派生に証跡も一覧も無い文書（未対応になった文書）は、
    展開の回が走っても記録と取り置きが残る。"""
    _read_all()
    for suffix in missing:
        (_ir_root() / (PIC + suffix)).unlink()
    ocr_refresh_runs.enqueue_refresh_run(W, derived_generation.active_generation_id(worlds.derived_dir(W)), ocr_engine.profile_hash(), force=True)
    assert _expand() == "refresh_completed"
    _kept(PIC)
    assert _cache_count() == 1


def test_nothing_is_forgotten_without_the_place_or_with_another_generation(ocr_world, tmp_path):
    """派生の置き場が無い・世代が今のものでない・原本の置き場（資料フォルダの根）が見えないときは、原本から消えた文書でも片付けない。"""
    _read_all()
    (ocr_world / PIC).unlink()
    _update()
    started = datetime.now(timezone.utc)
    for root, current in ((tmp_path / "no-such-place", lambda: True), (_ir_root(), lambda: False)):
        ocr_tidy.after_expansion(W, root, is_current=current, tick=lambda: None, started_at=started)
        assert not ocr_tidy._gone(W, PIC, root, current)
        assert _tracked(PIC)["documents"] == 1
    hidden = ocr_world.with_name(ocr_world.name + ".hidden")
    ocr_world.rename(hidden)
    try:
        assert not ocr_tidy._gone(W, PIC, _ir_root(), lambda: True)
    finally:
        hidden.rename(ocr_world)
    assert ocr_tidy._gone(W, PIC, _ir_root(), lambda: True)


def test_place_replaced_while_checking_does_not_count_as_gone(ocr_world, monkeypatch):
    """確かめの途中で公開名が別の置き場に入れ替わると、調べた置き場に証跡が無くても「消えた」としない。"""
    _read_all()
    (ocr_world / PIC).unlink()
    _update()
    root = _ir_root()
    backup = root.with_name(root.name + ".swap-test")
    real_fstat = ocr_tidy.os.fstat

    def swap_then_fstat(fd):
        if not backup.exists():
            root.rename(backup)
            shutil.copytree(backup, root)                                        # 公開名が別の置き場になる
        return real_fstat(fd)

    monkeypatch.setattr(ocr_tidy.os, "fstat", swap_then_fstat)
    try:
        assert not ocr_tidy._gone(W, PIC, root, lambda: True)
    finally:
        monkeypatch.setattr(ocr_tidy.os, "fstat", real_fstat)
        shutil.rmtree(root)
        backup.rename(root)
    assert ocr_tidy._gone(W, PIC, root, lambda: True)


def test_cache_of_a_changed_document_is_kept_until_its_new_jobs_are_read(ocr_world, monkeypatch):
    """読み終えた文書の中身を変えて更新し、展開の回の終わりまで流しても取り置きは残り、変わっていない画像はエンジンを呼ばずに取り置きから返る。
    古い中身の grep 用の平文は展開で消え、読み直した後に新しい中身で書かれる。"""
    _read_all()
    text = ocr_text.document_path(ocr_text.tree_dir(worlds.observation_dir(W)), PIC)
    old_content = ocr_text.read_header(text)["content"]
    (ocr_world / PIC2).unlink()
    with zipfile.ZipFile(ocr_world / PIC, "a") as book:
        book.writestr("customXml/extra.xml", "<x/>")                         # 画像は同じで、中身のハッシュだけ変わる
    _update()
    assert _expand() == "refresh_completed" and _tracked(PIC)["jobs"] > 0 and _cache_count() == 1
    assert not text.exists()
    calls: list = []
    monkeypatch.setattr(_Engine, "predict", lambda self, *a, **k: calls.append(1))
    _read_all()
    assert calls == [] and _observation(PIC).is_file() and _unpublished() == []
    assert ocr_text.read_header(text)["content"] != old_content


def test_update_drops_the_text_of_deleted_and_changed_documents_without_waiting_for_ocr(ocr_world, monkeypatch):
    """通常の更新が原本の変更と削除を見つけた時点で、その文書の grep 用の平文が消える。OCR の展開が積み残ったままでも、OCR を切っていても。"""
    _read_all()
    tree = ocr_text.tree_dir(worlds.observation_dir(W))
    assert ocr_text.list_texts(tree) == [PIC, PIC2]
    with zipfile.ZipFile(ocr_world / PIC2, "a") as book:
        book.writestr("customXml/extra.xml", "<x/>")                         # 画像は同じで、中身のハッシュだけ変わる
    _update()                                                                    # 展開の回は積まれたまま流さない
    with db._connect() as c:
        assert c.execute("SELECT count(*) AS n FROM ocr_refresh_runs WHERE world=%s AND status='queued'", (W,)).fetchone()["n"] == 1
    assert ocr_text.list_texts(tree) == [PIC]
    monkeypatch.setenv("SHERPA_OCR_ENABLED", "0")
    (ocr_world / PIC).unlink()
    _workbook(ocr_world / OTHER, "ほかの資料 切の間に書き換えた")
    _update()
    assert ocr_text.list_texts(tree) == [] and _tracked(PIC)["documents"] == 1     # OCR の記録は切の間はそのまま
    from sherpa import grep_tool
    from sherpa.es import search
    assert [h["doc_id"] for h in grep_tool.grep_search("切の間に書き換えた", W, ocr=True, scope_paths=scope_sel.ALL)] == [OTHER]   # 通常の機能は OCR に依らない
    assert {h["doc_id"] for h in search.search(W, "切の間に書き換えた", vector=False, scope_paths=scope_sel.ALL)[0]} == {OTHER}


def test_update_drops_the_text_of_a_document_overwritten_with_the_content_of_another(ocr_world):
    """別の資料と同じ中身に上書きした文書は、変換を取り置きから戻して証跡の時刻が平文より古くなっても、平文が消える。"""
    _read_all()
    shutil.copyfile(ocr_world / OTHER, ocr_world / PIC)
    _update()
    assert not _observation(PIC).exists() and _observation(PIC2).is_file()


def test_update_drops_old_text_written_after_the_new_evidence_was_staged(ocr_world, monkeypatch):
    """取り込みが新しい中身の証跡を作った後、公開の前に古い中身の平文が書かれても、公開の後に消える。"""
    from sherpa.ingest.runs import full_run
    _read_all()
    text = _observation(PIC2)
    old = text.read_bytes()
    text.unlink()
    with zipfile.ZipFile(ocr_world / PIC2, "a") as book:
        book.writestr("customXml/extra.xml", "<x/>")                         # 画像は同じで、中身のハッシュだけ変わる
    build = full_run._stage_es_build

    def build_then_old_text_is_published(rs):
        res = build(rs)
        text.write_bytes(old)                                                    # 公開中の古い証跡で確かめた OCR の公開が書く
        return res

    monkeypatch.setattr(full_run, "_stage_es_build", build_then_old_text_is_published)
    _update()
    assert not text.exists() and _observation(PIC).is_file()


def test_text_of_a_deleted_document_is_dropped_when_the_run_fails_after_publishing(ocr_world, monkeypatch):
    """派生を公開した後にグラフの切り替えで失敗した回でも、消した原本の平文は消える。"""
    from sherpa.ingest import world_neo4j
    _read_all()
    (ocr_world / PIC).unlink()

    def refuse(*args, **kwargs):
        raise RuntimeError("グラフの切り替えに失敗")

    monkeypatch.setattr(world_neo4j, "switch_world", refuse)
    run_id, _ = background.submit(W, "refresh", "{}")
    ingest_worker.process_one("forget-test", app_version.current())
    with db._connect() as c:
        assert c.execute("SELECT status FROM ingest_runs WHERE id=%s", (run_id,)).fetchone()["status"] == "failed"
    assert not _observation(PIC).exists() and _observation(PIC2).is_file()


def test_resumed_run_drops_the_text_when_the_run_that_published_was_killed(ocr_world):
    """派生を公開した後に worker が落ちた回を、派生を作り直さずに再開した回でも、消した原本の平文が消える。"""
    from _ingest_crash import run_worker_once
    _read_all()
    (ocr_world / PIC).unlink()
    background.submit(W, "refresh", "{}")
    assert run_worker_once(kill_on_http_send="POST /_aliases").returncode == -9   # 公開の窓の途中（派生は公開済み）
    assert _observation(PIC).is_file()
    stamp = (worlds.derived_md_dir(W) / ".ingest_no").stat().st_mtime_ns
    store.downgrade_orphaned_extracting_runs(W)
    _update()
    assert (worlds.derived_md_dir(W) / ".ingest_no").stat().st_mtime_ns == stamp   # 派生は作り直していない
    assert not _observation(PIC).exists() and _observation(PIC2).is_file()


def test_failed_cleanup_is_redone_over_every_text_by_the_next_run(ocr_world, monkeypatch):
    """古い平文の片付けが失敗したまま回が明細を確定しても、原本の変わらない次の回が平文の全部を照らして消す。"""
    _read_all()
    (ocr_world / PIC).unlink()
    remove = ocr_text.remove

    def refuse(*args, **kwargs):
        raise PermissionError(13, "消せない")

    monkeypatch.setattr(ocr_text, "remove", refuse)
    _update()
    assert _observation(PIC).is_file()
    monkeypatch.setattr(ocr_text, "remove", remove)
    _update()
    assert not _observation(PIC).exists() and _observation(PIC2).is_file()
