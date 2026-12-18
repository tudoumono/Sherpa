"""NOTIFY-1: 非同期処理の完了/要対応通知（`sherpa/notifications.py`）を DB/ES/Neo4j 無しで pin する。

通知源（取り込み run・LLM 成形を知らせないこと・OCR の読み取りの一部失敗）を個別に固定し、admin 限定の絞り込みを検証する。
"""
from __future__ import annotations

from sherpa import notifications
from sherpa.ingest import background
from sherpa.ingest.derived import ocr_routes, sigs
from sherpa.ingest.runs import ocr_catchup, stage_progress
from sherpa.store import ocr_documents


def _label(world_id="w1", label="資料フォルダ1"):
    return {world_id: label}


# ---- _world_labels: world_id の生露出防止（VOCAB-1）-----------------------------------------------

def test_world_labels_falls_back_to_placeholder_when_unnamed(monkeypatch):
    """ラベル未設定（空/None）は世界_id を生で見せず固定プレースホルダに丸める（利用者向け通知に
    内部識別子を出さない）。RV是正（rv-periphery #8・2026-09-05）: label が world_id と同値でも、
    それは管理者が明示設定した正規のラベル（`worlds.register` は label を world_id へ自動コピー
    しない）——「実質未設定」とみなして丸めるのは誤り。"""
    monkeypatch.setattr(notifications.store, "list_worlds_db", lambda: [
        {"world_id": "w1", "label": "資料フォルダ1"},   # 正式ラベルあり→そのまま
        {"world_id": "w2", "label": ""},                # ラベル空→プレースホルダ
        {"world_id": "w3", "label": None},               # ラベル未設定（None）→プレースホルダ
        {"world_id": "w4", "label": "w4"},               # ラベル＝ID（管理者の明示選択）→そのまま尊重
    ])
    labels = notifications._world_labels()
    assert labels["w1"] == "資料フォルダ1"
    assert labels["w2"] == notifications._UNNAMED_WORLD_LABEL
    assert labels["w3"] == notifications._UNNAMED_WORLD_LABEL
    assert labels["w4"] == "w4"
    assert "w2" not in labels["w2"]   # 未設定分は world_id が文言に生で出ない


# ---- a) 取り込み run の完了/失敗（全利用者） -----------------------------------------------------

def test_ingest_run_success_notification(monkeypatch):
    monkeypatch.setattr(notifications.store, "get_latest_run_summary",
                        lambda wid: {"status": "auto_published", "extraction_snapshot": {},
                                     "created_at": "2026-09-03T01:00:00+00:00"})
    items = notifications._ingest_run_notifications(_label())
    assert len(items) == 1
    assert items[0]["status"] == "done"
    assert items[0]["admin_only"] is False
    assert "取り込みが完了しました" in items[0]["message"]


def test_ingest_run_failed_notification(monkeypatch):
    monkeypatch.setattr(notifications.store, "get_latest_run_summary",
                        lambda wid: {"status": "failed", "extraction_snapshot": {},
                                     "created_at": "2026-09-03T01:00:00+00:00"})
    items = notifications._ingest_run_notifications(_label())
    assert items[0]["status"] == "failed"
    assert "失敗しました" in items[0]["message"]


def test_ingest_run_extracting_is_not_a_notification(monkeypatch):
    monkeypatch.setattr(notifications.store, "get_latest_run_summary",
                        lambda wid: {"status": "extracting", "extraction_snapshot": {}})
    assert notifications._ingest_run_notifications(_label()) == []


def test_ingest_run_missing_run_is_skipped(monkeypatch):
    monkeypatch.setattr(notifications.store, "get_latest_run_summary", lambda wid: None)
    assert notifications._ingest_run_notifications(_label()) == []


# ---- 警告つきの取り込みは「完了しました」と言わない ------------------------------------------------

def test_ingest_run_with_flags_is_not_announced_as_completed(monkeypatch):
    monkeypatch.setattr(notifications.store, "get_latest_run_summary",
                        lambda wid: {"status": "auto_published_with_flags", "extraction_snapshot": {},
                                     "created_at": "2026-09-03T01:00:00+00:00"})
    items = notifications._ingest_run_notifications(_label())
    assert items[0]["status"] == "warn"
    assert "完了しました" not in items[0]["message"]
    assert "取り込み状況をご確認ください" in items[0]["message"]


# ---- AI 整形は、利用量の記録から完了を作らない ---------------------------------------------------------

def test_llm_render_usage_event_does_not_make_a_completion_notification(monkeypatch):
    """利用量は整形の成否と独立に記録される。記録があっても、管理者への通知に AI 整形の完了を出さない。"""
    monkeypatch.setattr(notifications, "_world_labels", lambda: _label())
    monkeypatch.setattr(notifications.store, "get_latest_run_summary", lambda wid: None)
    monkeypatch.setattr(ocr_routes, "ocr_enabled", lambda: False)
    assert notifications.list_notifications(is_admin=True) == []


# ---- c) OCR の一部失敗（admin のみ） ----------------------------------------------------

def _counts(**values):
    counts = dict.fromkeys((
        "reading_jobs", "reading_documents", "processed", "failed", "awaiting_publication",
    ), 0)
    return {**counts, **values, "updated_at": "2026-09-03T03:00:00+00:00"}


def _stub_ocr_ready(monkeypatch):
    monkeypatch.setattr(ocr_routes, "ocr_enabled", lambda: True)
    monkeypatch.setattr(notifications.worlds, "observation_tree_dir", lambda wid: "/observations/w1/md-observations")
    monkeypatch.setattr(notifications.worlds, "derived_md_dir", lambda wid: "/derived/w1/md")
    monkeypatch.setattr(ocr_documents, "progress_counts", lambda wid: _counts(processed=1))
    monkeypatch.setattr(notifications.store, "get_latest_run_summary", lambda wid: None)


def test_ocr_partial_failure_is_reported_not_called_completed(monkeypatch):
    """一部の画像の読み取りが失敗していたら、「完了しました」ではなく成功・失敗の件数を出す（待機 0 件を成功と見なさない）。"""
    _stub_ocr_ready(monkeypatch)
    monkeypatch.setattr(ocr_documents, "progress_counts", lambda wid: _counts(processed=1, failed=1))
    items = notifications._ocr_notifications(_label())
    assert len(items) == 1
    assert "完了しました" not in items[0]["message"]
    assert "1件成功、1件失敗" in items[0]["message"] and "反映には更新が必要" not in items[0]["message"]
    assert items[0]["action"] is None


def test_ocr_completion_without_failure_is_not_notified(monkeypatch):
    """失敗の無い OCR の完了は知らせない（読み終えた文字は反映の回が検索へ入れる）。"""
    _stub_ocr_ready(monkeypatch)
    assert notifications._ocr_notifications(_label()) == []


def test_ocr_pending_skipped_while_jobs_running(monkeypatch):
    _stub_ocr_ready(monkeypatch)
    monkeypatch.setattr(ocr_documents, "progress_counts", lambda wid: _counts(reading_jobs=2, failed=1))
    assert notifications._ocr_notifications(_label()) == []


def test_ocr_pending_skipped_when_no_observation_published(monkeypatch):
    monkeypatch.setattr(ocr_routes, "ocr_enabled", lambda: True)
    monkeypatch.setattr(notifications.worlds, "observation_tree_dir", lambda wid: None)
    assert notifications._ocr_notifications(_label()) == []


def test_ocr_notifications_short_circuit_when_ocr_disabled(monkeypatch):
    monkeypatch.setattr(ocr_routes, "ocr_enabled", lambda: False)
    called = []
    monkeypatch.setattr(notifications.worlds, "observation_tree_dir",
                        lambda wid: called.append(wid) or None)
    assert notifications._ocr_notifications(_label()) == []
    assert called == []                          # 無効時は world を一切走査しない


# ---- 全体の組み立て（役割による絞り込み・並び順） ---------------------------------------------------

def test_list_notifications_hides_admin_only_from_non_admin(monkeypatch):
    monkeypatch.setattr(notifications, "_world_labels", lambda: _label())
    monkeypatch.setattr(notifications.store, "get_latest_run_summary",
                        lambda wid: {"status": "auto_published", "extraction_snapshot": {},
                                     "created_at": "2026-09-03T01:00:00+00:00"})
    monkeypatch.setattr(ocr_routes, "ocr_enabled", lambda: False)

    non_admin = notifications.list_notifications(is_admin=False)
    admin = notifications.list_notifications(is_admin=True)

    assert [it["kind"] for it in non_admin] == ["ingest_run"]
    assert {it["kind"] for it in admin} == {"ingest_run"}


def test_list_notifications_sorts_newest_first(monkeypatch):
    monkeypatch.setattr(notifications, "_world_labels", lambda: {"w1": "A", "w2": "B"})

    def _run(wid):
        ts = "2026-09-03T01:00:00+00:00" if wid == "w1" else "2026-09-03T05:00:00+00:00"
        return {"status": "auto_published", "extraction_snapshot": {}, "created_at": ts}
    monkeypatch.setattr(notifications.store, "get_latest_run_summary", _run)
    monkeypatch.setattr(ocr_routes, "ocr_enabled", lambda: False)

    items = notifications.list_notifications(is_admin=False)
    assert [it["world"] for it in items] == ["w2", "w1"]
