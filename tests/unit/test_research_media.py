"""資料の文字・画像の使い分けと、形式ごとの続きの読み方。"""
from __future__ import annotations

import pptx

from sherpa import codex_agents_md, codex_skills
from sherpa.original_read import slides


def test_pdf_reading_guidance_is_conditional_even_without_image_input(tmp_path):
    for image in (False, True):
        codex_agents_md.write_agents_md(tmp_path, image_input=image, direct_read=False)
        md = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
        assert "文字層で足りれば OCR は不要" in md and "pdf_page_ocr" in md
        assert "低信頼" in md and "数値・識別子" in md
        assert "文字の並びから矢印" in md
        assert ("pdf_page_image" in md) == image
        assert ("pdf_thumbnails" in md) == image
    codex_agents_md.write_agents_md(tmp_path, layer="code", direct_read=False)
    assert "pdf_page_ocr" not in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")


def test_office_continuation_guide_is_available_on_demand(tmp_path):
    codex_skills.deploy_skills(tmp_path, "example", tmp_path / "users", authoring_skills=False)
    folder = tmp_path / ".agents/skills/investigate-spec"
    entry = (folder / "SKILL.md").read_text(encoding="utf-8")
    assert "references/reading.md" in entry
    details = (folder / "references/reading.md").read_text(encoding="utf-8")
    for key in ("next_range", "next_cols_range", "table_start", "table_row_start", "unread_shapes",
                "next_text_offset", "next_char", "file_truncated"):
        assert key in details


def test_slide_note_can_be_the_only_source_of_an_exception(tmp_path):
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "原則承認"
    slide.notes_slide.notes_text_frame.text = "夜間申請を除く"
    path = tmp_path / "条件.pptx"
    prs.save(path)
    with path.open("rb") as f:
        result = slides.pptx_slides(f, pages="1")
    assert result["slides"][0]["notes"] == "夜間申請を除く"
    assert result["slides"][0]["texts"] == ["原則承認"]
