from __future__ import annotations

import time

import pytest

from sherpa import path_rules
from sherpa.ingest import ocr_priority

DAY_NS = 86_400 * 1_000_000_000
NOW = time.time_ns()


def _context(manifest, priority_paths=()):
    rules = path_rules.Rules([path_rules.Rule(kind=path_rules.KIND_PRIORITY, path=p) for p in priority_paths])
    return ocr_priority.WorldContext(rules=rules, last_manifest=manifest)


@pytest.mark.parametrize("age_days, expected", [(1, 30), (90, 30), (91, 20), (365, 20), (366, 10), (1095, 10), (1096, 0)])
def test_freshness_bonus_steps_by_age_of_the_source(age_days, expected):
    context = _context({"a.docx": [NOW - age_days * DAY_NS, 0, 1]})
    assert ocr_priority.bonus(context, "a.docx", now_ns=NOW) == expected


def test_priority_folder_adds_fifty_and_unknown_source_adds_nothing_else():
    context = _context({"hot/a.docx": [NOW - 2000 * DAY_NS, 0, 1]}, priority_paths=("hot",))
    assert ocr_priority.bonus(context, "hot/a.docx", now_ns=NOW) == 50
    assert ocr_priority.bonus(context, "hot/missing.docx", now_ns=NOW) == 50
    assert ocr_priority.bonus(context, "cold/missing.docx", now_ns=NOW) == 0


def test_bonus_never_lets_a_pasted_image_pass_a_scan_page():
    from sherpa.ingest import ocr_router

    context = _context({"hot/a.pdf": [NOW, 0, 1]}, priority_paths=("hot",))
    top = ocr_priority.bonus(context, "hot/a.pdf", now_ns=NOW)
    assert ocr_router.RASTER_PRIORITY_MAX + top < ocr_router.SCAN_PAGE_PRIORITY


def test_refresh_worker_passes_the_bonus_of_each_document(monkeypatch, tmp_path):
    import test_ocr_worker as w
    from sherpa.ingest import ocr_worker

    generation_root, refresh = w._refresh_world(tmp_path, "hot/a.xlsx", 8)
    seen = []
    monkeypatch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": True})
    w._patch_refresh(monkeypatch, refresh, [], [])
    monkeypatch.setattr(ocr_worker.ocr_jobs, "enqueue_manifest_jobs", lambda *args, **kwargs: seen.append(kwargs) or [{"id": 1}])
    monkeypatch.setattr(ocr_priority, "context_for", lambda world: _context({}, priority_paths=("hot",)))

    assert w._run_refresh(generation_root).status == "refresh_completed"
    assert seen[0]["priority_bonus"] == ocr_priority.PRIORITY_FOLDER_BONUS
