"""作成ターンの成果物を、検査した内容だけ登録する。"""
import os
import sys
from pathlib import Path

import pytest
from test_codex_turn_run import H, _run, registry


@pytest.fixture(autouse=True)
def source(tmp_path, monkeypatch):
    from sherpa import worlds
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    folder = tmp_path / "source"
    folder.mkdir()
    with worlds.pin_world_root("v1", folder):
        yield


def test_only_valid_output_saved(tmp_path, monkeypatch, registry):
    body = """
pathlib.Path('make.py').write_text('print(1)')
pathlib.Path('work.log').write_text('log')
pathlib.Path('bad.xlsx').write_text('not a workbook')
pathlib.Path('draft.tmp').write_text('draft')
pathlib.Path('memo.md').write_text('結果')
"""
    _, env, _ = _run(tmp_path, monkeypatch, body + H._msg("作成しました。"), "output-u1", lens="author")
    assert [row[1] for row in registry] == ["memo.md"]
    assert env["completion"] == "partial"


def test_aborted_authoring_keeps_share_guard_only(tmp_path, monkeypatch, registry):
    body = "pathlib.Path('draft.md').write_text('下書き')\n" + H._msg("作成しました。") + "\nsys.exit(1)\n"
    _, env, _ = _run(tmp_path, monkeypatch, body, "output-u2", lens="author")
    assert env["codex_wrote_files"] and not registry and not env.get("created_files")
    assert env["completion"] == "failed" and "作成しました" not in env["headline"]


def test_explicit_script_and_blank_template(tmp_path, monkeypatch, registry):
    body = """
import openpyxl
openpyxl.Workbook().save('empty.xlsx')
pathlib.Path('sample.py').write_text('print(1)')
"""
    _, env, _ = _run(tmp_path, monkeypatch, body + H._msg("作成しました。"), "output-u3", lens="author",
                     message="Excelの空のテンプレートとPythonスクリプトを作成")
    assert [row[1] for row in registry] == ["empty.xlsx", "sample.py"]
    assert Path(registry[1][2]).read_text() == "print(1)"
    assert env["completion"] == "complete"


def test_reopen_office_and_reject_empty_or_mislabeled(tmp_path, monkeypatch, registry):
    body = """
import docx, openpyxl, pptx
doc = docx.Document()
doc.save('blank.docx')
doc.add_heading('調査結果', 0)
doc.save('title_only.docx')
doc.add_table(rows=2, cols=2)
doc.save('empty_table.docx')
doc = docx.Document()
doc.add_table(rows=1, cols=1).cell(0, 0).text = '対象'
doc.save('report.docx')
doc.save('wrong.xlsx')
book = openpyxl.Workbook()
book.save('blank.xlsx')
book.active['A1'] = 0
book.save('data.xlsx')
deck = pptx.Presentation()
slide = deck.slides.add_slide(deck.slide_layouts[0])
deck.save('blank.pptx')
slide.shapes.title.text = 'タイトル'
deck.save('deck.pptx')
"""
    _run(tmp_path, monkeypatch, body + H._msg("作成しました。"), "output-u4", lens="author")
    assert [row[1] for row in registry] == ["data.xlsx", "deck.pptx", "report.docx"]


@pytest.mark.parametrize("request_text", ["結果をExcelで作成", "一覧をExcelで作成したい"])
def test_wrong_output_format(tmp_path, monkeypatch, registry, request_text):
    body = "pathlib.Path('out.md').write_text('結果')\n"
    _, env, _ = _run(tmp_path, monkeypatch, body + H._msg("作成しました。"), "output-u5", lens="author",
                     message=request_text)
    assert not registry and env["completion"] == "failed"


def test_workspace_limit_links_and_name_collision(tmp_path, monkeypatch, registry):
    folder = tmp_path / "users/output-u6/workspace/files"
    folder.mkdir(parents=True)
    (folder / "report.md").write_text("元のファイル")
    body = """
pathlib.Path('report.md').write_text('結果')
pathlib.Path('huge.txt').write_bytes(b'x' * (10 * 1024 * 1024 + 1))
pathlib.Path('link.md').symlink_to('report.md')
pathlib.Path('first.txt').write_text('共有実体')
pathlib.Path('other.txt').hardlink_to('first.txt')
"""
    _run(tmp_path, monkeypatch, body + H._msg("作成しました。"), "output-u6", lens="author")
    assert [row[1] for row in registry] == ["report_1.md"]
    assert (folder / "report.md").read_text() == "元のファイル"
    assert (folder / "report_1.md").read_text() == "結果"


def test_missing_file_is_not_success(tmp_path, monkeypatch, registry):
    _, env, _ = _run(tmp_path, monkeypatch, H._msg("作成しました。"), "output-u7", lens="author")
    assert not registry and env["completion"] == "failed"


def test_resume_invalid_event_does_not_reject_valid_retry(tmp_path, monkeypatch, registry):
    body = """
if "resume" in sys.argv:
    pathlib.Path("stale.md").write_text("draft")
    print("{broken")
    sys.exit(1)
pathlib.Path("new.md").write_text("done")
"""
    _, env, recs = _run(tmp_path, monkeypatch, body + H._msg("完了"), "retry-author", lens="author",
                        conversation_id=301, codex_session_id="SID-GONE")
    assert len(recs) == 2
    assert [row[1] for row in registry] == ["new.md"]
    assert any(n["kind"] == "resume_restarted" for n in env["notices"])


def test_input_format_is_not_required_output_and_broken_pdf_is_rejected(tmp_path, monkeypatch, registry):
    body = """
from pypdf import PdfWriter
pdf = PdfWriter()
pdf.add_blank_page(width=600, height=800)
pdf.write("converted.pdf")
pathlib.Path("bad.pdf").write_bytes(b"not PDF")
"""
    _, env, _ = _run(tmp_path, monkeypatch, body + H._msg("作成しました。"), "convert-author",
                      lens="author", message="Excelで作成した一覧をPDFに変換")
    assert [row[1] for row in registry] == ["converted.pdf"]
    assert env["completion"] == "partial"
