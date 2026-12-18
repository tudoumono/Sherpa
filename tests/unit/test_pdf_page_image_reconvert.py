"""1 文書の差し替え（derived.publish.publish_one）で、回答時に描いたページ画像（{rel}.pages/）を古い原本の分として残さない。"""
import xlsxwriter

from sherpa.ingest.derived import publish
from tests._replace_row import offline_row


def test_publish_one_removes_rendered_page_images_of_the_replaced_document(tmp_path):
    src = tmp_path / "kb"
    src.mkdir()
    der = tmp_path / "derived" / "md"
    wb = xlsxwriter.Workbook(src / "a.xlsx")
    wb.add_worksheet("s").write(0, 0, "甲の値")
    wb.close()
    publish.build_derived(src, der, row=offline_row("w"))
    pages = der.parent / "rag" / "a.xlsx.pages"
    pages.mkdir()
    (pages / "p0001.old.png").write_bytes(b"x")
    rep = publish.derive_one(src, der, (src / "a.xlsx").resolve(), "a.xlsx", row=offline_row("w"))
    assert not rep.get("error")
    publish.publish_one(der, "a.xlsx", row=offline_row("w"))
    assert not pages.exists()
    assert "甲の値" in (der.parent / "rag" / "a.xlsx.rag.md").read_text(encoding="utf-8")
