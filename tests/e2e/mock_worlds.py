from __future__ import annotations

WORLD = {"world_id": "w1", "label": "4期更改", "root_path": "/mnt/c/ProjectA",
         "storage_mode": "external_reference"}


# 優先と除外（GET /admin/path-rules）の既定のフォルダの木と、フォルダ直下のファイル。
PATH_RULES_FOLDERS = [
    {"path": "4期", "label": "4期", "depth": 0, "count": 5},
    {"path": "4期/02_設計", "label": "02_設計", "depth": 1, "count": 3},
    {"path": "4期/03_開発", "label": "03_開発", "depth": 1, "count": 2},
]
PATH_RULES_FILES = {"": ["README.md"], "4期": ["4期/概要.md"]}


SCOPES = {
    "world": "w1",
    "label": "4期更改",
    "scopes": [
        {"path": "4期", "label": "4期", "depth": 0, "count": 4},
        {"path": "4期/02_設計", "label": "02_設計", "depth": 1, "count": 2},
        {"path": "4期/02_設計/01_基本設計", "label": "01_基本設計", "depth": 2, "count": 2},
        {"path": "4期/03_開発", "label": "03_開発", "depth": 1, "count": 2},
        {"path": "4期/03_開発/01_ソース", "label": "01_ソース", "depth": 2, "count": 2},
    ],
}

PREVIEW = {
    "auto_builds": [], "correction_revision": "", "corrections": {}, "settings_pending": False,
    # 関係の詳細は GET /ingest/preview/graph で取得する。
    "world": "w1", "label": "4期更改", "issues": [],
    # グラフを今は組み立てられない理由（組み立てられるときは None）。
    "graph_note": None,
    # 一覧を出せない理由（台帳が空で、資料フォルダを歩く期限を超えたとき）。
    "documents_note": None,
    # 資料の画面のツリー用のフォルダの一覧（資料の無いフォルダも含む）。`folders_partial` は走査が期限で止まったこと。
    "folders": [], "folders_truncated": False, "folders_partial": False,
    # 表の印用の優先と除外（読み取りだけ）。読めないときは None。
    "path_rules": [],
    "counts": {"entities": 4, "relations": 3,
               "deprecated": 0, "hidden": 0, "documents": 3},
    # フェーズ7-1: 実 doc（doc_ledger.py::preview_documents）は phase/category/label/reason も常に持つ
    # （旧モックは欠落＝実ドリフト是正。reason は失敗時のみ非 None・他は None）。
    "documents": [
        {"name": "4期/02_設計/01_基本設計/税計算仕様書.md", "folder": "4期/02_設計/01_基本設計",
         "branch": "office", "doctype": "md", "analyzer": None, "state": "ready", "top_scope": "4期",
         "phase": None, "category": "01_基本設計", "label": "使えます", "reason": None},
        {"name": "4期/03_開発/01_ソース/TAXCALC.cbl", "folder": "4期/03_開発/01_ソース",
         "branch": "source", "doctype": "cobol", "analyzer": "cobol", "state": "ready", "top_scope": "4期",
         "phase": None, "category": "01_ソース", "label": "使えます", "reason": None},
        {"name": "4期/03_開発/01_ソース/BILLGEN.cbl", "folder": "4期/03_開発/01_ソース",
         "branch": "source", "doctype": "cobol", "analyzer": "cobol", "state": "failed",
         "reason": "変換エラー", "top_scope": "4期",
         "phase": None, "category": "01_ソース", "label": "変換に失敗しました"},
        # S2「どう読み取ったか」バッジ用: 旧形式(.xls)を LibreOffice で変換→照合で差分ありの Office 文書。
        {"name": "4期/02_設計/01_基本設計/旧料金表.xls", "folder": "4期/02_設計/01_基本設計",
         "branch": "office", "doctype": "Excel(旧)", "analyzer": None, "state": "ready", "top_scope": "4期",
         "phase": None, "category": "01_基本設計", "label": "使えます（MD化）", "reason": None,
         "provenance": {"method": "ooxml", "confidence": 1.0,
                        "legacy_backend": "libreoffice", "has_conflicts": True}},
        # S2: 画像PDF を視覚読み取り（markitdown_ocr=VLM・tesseract 撤去後の唯一の OCR）した文書。
        {"name": "4期/02_設計/01_基本設計/スキャン図面.pdf", "folder": "4期/02_設計/01_基本設計",
         "branch": "office", "doctype": "PDF", "analyzer": None, "state": "ready", "top_scope": "4期",
         "phase": None, "category": "01_基本設計", "label": "使えます（画像OCR）", "reason": None,
         "provenance": {"method": "markitdown_ocr", "confidence": 0.4}},
    ],
    "entities": [], "relations": [],
}

PREVIEW_GRAPH = {
    # GET /ingest/preview/graph（sherpa/preview_service.py::build_preview_graph）の実形状。
    "world": "w1", "issues": [], "graph_note": None,
    "counts": {"entities": 4, "relations": 3,
               "deprecated": 0, "hidden": 0, "documents": 3},
    # S3: 実形状（sherpa/preview_service.py::build_preview の entities）は top_scope/phase/path を
    # 持つ（旧モックの "parent" キーは実 API に存在しない＝実ドリフト是正）。
    # `analyzer`＝担当アナライザの来歴（コード分のみ非 None・§7 裁定2）。ソース正典化（K12）で
    # extraction_method は撤去済み（全件 static＝表示不要）。「消費税率(Parameter・analyzer=None)」は
    # 「税計算仕様書.md(Document・analyzer=None＝Documentはコード分析対象外)」に置換。
    "entities": [
        {"name": "税計算仕様書.md", "label": "Document", "top_scope": "4期", "phase": None,
         "path": "4期/02_設計/01_基本設計/税計算仕様書.md", "value": None,
         "status": "active", "analyzer": None},
        {"name": "TAX-RATE", "label": "DataItem", "top_scope": "4期", "phase": None,
         "path": "4期/03_開発/01_ソース/TAXCALC.cbl", "value": None,
         "status": "active", "analyzer": "cobol"},
    ],
    # フェーズ7-1（response_model 実測）で発見した実ドリフト是正: 実 relations
    # （preview_service.py::build_preview）は src_label/dst_label も常に持つ（旧モックは欠落）。
    # ソース正典化（K3）: REALIZES→DOCUMENTS（via=mention）に置換。
    "relations": [
        {"src": "税計算仕様書.md", "type": "DOCUMENTS", "dst": "TAX-RATE",
         "status": "active", "doc": "税計算仕様書.md", "src_label": "Document", "dst_label": "DataItem"},
    ],
    # ソース正典化（K12・実 schemas.py で確認済み）: `merges`（名寄せ・旧 REALIZES 由来）は
    # response_model から丸ごと撤去済み（`IngestPreviewMerge`/`IngestPreviewMergeMember` 削除）。
}


def world_diff_response(path: str | None, world_id: str | None = None, label: str | None = None,
                        registered: bool = False, added: list | None = None,
                        changed: list | None = None, removed: list | None = None,
                        total: int = 2, indexed: int = 0) -> dict:
    """POST /worlds/diff の mock 応答（実形状＝worlds.py::_diff_payload と同キー＝ "world_id" も
    常に持つ）。既定値は未登録フォルダ（追加2件・未取込）を表す。登録済みで変更なしの例は
    呼び出し側で `added=[]`・`total=indexed` を渡す。"""
    return {"ok": True, "registered": registered, "world_id": world_id, "label": label,
            "root_path": path,
            "added": added if added is not None else ["4期/税計算仕様書.md", "4期/TAXCALC.cbl"],
            "changed": changed or [], "removed": removed or [], "total": total, "indexed": indexed}


def world_ingest_accepted_response(world_id: str = "w1", *, run_id: int = 501,
                                   joined: bool = False) -> dict:
    """POST /worlds・POST /worlds/{wid}/refresh 等の mock 応答
    （ING-3・即受付契約＝実形状は `worlds.py::WorldIngestAcceptedResponse` と同キー）。取り込み
    本体は背景実行のため、この応答自体は完了結果（`summary` 等）を持たない——利用者向けの
    最終状態は別途 `GET /worlds/{wid}/status`（`WORLD_STATUS_RESP`）をポーリングして得る。
    `run_id`（ING-3）は受付処理自身が O(1) の INSERT で確保するため常に非 null。"""
    return {"ok": True, "world_id": world_id, "run_id": run_id, "joined": joined,
            "note": "既存の取り込みに合流しました。" if joined
                    else "受け付けました。状況は取り込み状況でご確認ください。"}


WORLD_OPTIONS_RESP = {"worlds": ["w1"], "labels": {"w1": "4期更改"}}

# GET /worlds/{wid}/status（sherpa/routers/world_admin/status.py::world_status）: last_synced_at/
# last_run_status/last_run_warnings は旧モックに無かった（S3 実ドリフト是正）。
# フェーズ7-1（response_model 実測）で発見した実ドリフト是正: 実 GET /worlds/{wid}/status
# （corpus_docs.py::scan_report 経由）は scanned/by_doctype/skipped_ext も常に持つ（旧モックは欠落）。
# ING-1/ING-2: `failure_reason_catalog`/`partial_extraction_advice` は静的辞書（実体は
# `sherpa.ingest.failure_reasons`）だがこの mock ファイルは sherpa を import しない流儀のため、
# 同じ形（`dict[str, {"label","advice"}]`）の代表例を手書きする（TypeAdapter は形だけを見る）。
_FAILURE_REASON_CATALOG_MOCK = {
    "legacy_conversion_timeout": {"label": "タイムアウト", "advice": "時間をおいて再試行してください。"},
    "other": {"label": "その他の失敗", "advice": "管理者にお問い合わせください。"},
}
_PARTIAL_EXTRACTION_ADVICE_MOCK = "本文の一部しか読み取れていない可能性があります。開いて確認し、必要なら保存し直すか再変換してください。"

WORLD_STATUS_RESP = {"ok": True, "source_reachable": True, "world_id": "w1", "label": "4期更改", "root_path": "/mnt/c/ProjectA",
                     "last_synced_at": "2026-07-03T09:00:00+00:00", "resolve_settings_pending": False,
                     "ocr_remaining": {"counted": True, "shown": False}, "scanned": 3, "indexed": 3, "by_doctype": {"設計書": 1, "ソース": 2},
                     "office_md": 1, "skipped_office": 0, "office_failed": 0,
                     "skipped_other": 0, "skipped_ext": {}, "analyzer_declined": 0,
                     "analyzer_declined_as_document": 0, "unreadable": 0,
                     "sensitive_excluded": 0, "unreachable_as_text": 0, "unreachable_as_text_by_ext": {},
                     "unreachable_by_reason": {}, "encoding_partial_count": 0,
                     "walk_skipped": {}, "ingest_notices": [],
                     "counts_as_of": "2026-07-03T09:00:00+00:00",
                     "graph_nodes": 4, "graph_edges": 3, "es_chunks": 6,
                     "es_state": "ok", "es_error": None, "es_index_kept": None,
                     "last_run_id": 500,
                     "last_run_status": "auto_published", "last_run_warnings": [], "last_run_blocked": [],
                     "last_run_interrupted": False, "last_run_flags_total": 0, "last_run_flags_truncated": False,
                     "last_completed_at": "2026-07-03T09:00:00+00:00",
                     "last_completed_counts": {"as_of": "2026-07-03T09:00:00+00:00", "scanned": 3,
                                               "indexed": 3, "office_failed": 0},
                     "last_failure_message": None, "ingest_active": False,
                     "actions": {name: {"allowed": True, "reason": None} for name in
                                 ("recount", "refresh", "rag_regenerate_rules", "delete", "reconvert")},
                     "failed_files": None, "partial_extraction_suspected": None, "stage_summary": None,
                     "running_progress": None,
                     "failure_reason_catalog": _FAILURE_REASON_CATALOG_MOCK,
                     "partial_extraction_advice": _PARTIAL_EXTRACTION_ADVICE_MOCK}
