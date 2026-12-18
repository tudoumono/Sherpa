"""振り分けの一覧（`{doc}.ocr_route.json`）から、PDF のページ（物理・1 始まり）→ 選ばれた入力が引けること。

画像を持つスキャンのページ・画像も文字も無いページ・文字の層があるページの 3 ページの PDF を変換して確かめる。
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import json
import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import pytest  # noqa: E402

from sherpa.ingest import ocr_router  # noqa: E402
from sherpa.ingest.derived import publish  # noqa: E402
from tests._replace_row import offline_row  # noqa: E402
from tests._scan_pdf import three_page_pdf  # noqa: E402


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SHERPA_MCP_ARMS", "ooxml,pdf_text")
    monkeypatch.setenv("SHERPA_MD_WORKERS", "1")
    monkeypatch.delenv("SHERPA_OCR_ENABLED", raising=False)
    monkeypatch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": True})


def _selected_by_page(route: dict) -> dict[int, list[tuple[str, str]]]:
    """選ばれた入力を、決定の detail のページで引く（ページ → [(入力の種類, route_input_id)]）。"""
    found: dict[int, list[tuple[str, str]]] = {}
    for decision in route["decisions"]:
        if decision["status"] == "selected":
            found.setdefault(decision["detail"]["page"], []).append(
                (decision["input_kind"], decision["route_input_id"]))
    return found


def test_selected_input_of_each_pdf_page_is_found_from_the_route_manifest(tmp_path):
    src = tmp_path / "src"
    three_page_pdf(src / "scan.pdf")
    md_dir = tmp_path / "out" / "md"
    rep = publish.build_derived(src, md_dir, row=offline_row("w"))
    assert rep["failed"] == 0 and rep["converted"] == 1

    raw = (md_dir.parent / "ir" / "scan.pdf.ocr_route.json").read_text(encoding="utf-8")
    route = json.loads(raw)
    ocr_router.from_json_str(raw)
    selected = _selected_by_page(route)

    assert sorted(selected) == [1, 2]
    assert [kind for kind, _ in selected[1]] == ["asset"]
    assert [kind for kind, _ in selected[2]] == ["page_render"]
    page_render = next(d for d in route["decisions"] if d["route_input_id"] == selected[2][0][1])
    assert page_render["page_render"]["page_1_based"] == 2
    text_page = [d for d in route["decisions"] if d["detail"].get("page") == 3]
    assert text_page and all(d["status"] == "excluded" for d in text_page)
