"""`sherpa/ingest/arms/ooxml_arm.py::_build_docx_ir` の出力の固定のケース（開発用データの原本と、XML から組んだ合成の原本）。"""
from __future__ import annotations

import _function_golden_ooxml as fo

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_PIC = "http://schemas.openxmlformats.org/drawingml/2006/picture"
_WPS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS = f'xmlns:w="{_W}" xmlns:r="{_R}" xmlns:wp="{_WP}" xmlns:a="{_A}" xmlns:pic="{_PIC}" xmlns:wps="{_WPS}"'


def targets():
    return [fo.arm()]


def _r(text, props="") -> str:
    rpr = f"<w:rPr>{props}</w:rPr>" if props else ""
    return f'<w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r>'


def _hidden(text) -> str:
    return _r(text, "<w:vanish/>")


def _strike(text) -> str:
    return _r(text, "<w:strike/>")


def _deleted(text) -> str:
    return f'<w:del w:id="1" w:author="架空"><w:r><w:delText>{text}</w:delText></w:r></w:del>'


def _link(text, *, rid=None, anchor=None) -> str:
    attrs = (f' r:id="{rid}"' if rid else "") + (f' w:anchor="{anchor}"' if anchor else "")
    return f"<w:hyperlink{attrs}>{_r(text)}</w:hyperlink>"


def _anchor(doc_id, name, *, text=None, behind="0") -> str:
    txbx = (f"<a:graphic><a:graphicData><wps:wsp><wps:txbx><w:txbxContent><w:p>{_r(text)}</w:p>"
            "</w:txbxContent></wps:txbx></wps:wsp></a:graphicData></a:graphic>") if text else ""
    return (f'<w:r><w:drawing><wp:anchor behindDoc="{behind}"><wp:docPr id="{doc_id}" name="{name}"/>'
            f"{txbx}</wp:anchor></w:drawing></w:r>")


def _inline_picture() -> str:
    return ('<w:r><w:drawing><wp:inline><wp:docPr id="90" name="画像"/><a:graphic><a:graphicData>'
            "<pic:pic/></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>")


def _p(*runs, style=None) -> str:
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{ppr}{''.join(runs)}</w:p>"


def _tc(*content, span=None, vmerge=None) -> str:
    props = (f'<w:gridSpan w:val="{span}"/>' if span else "") + (
        f'<w:vMerge w:val="{vmerge}"/>' if vmerge == "restart" else ("<w:vMerge/>" if vmerge else ""))
    tcpr = f"<w:tcPr>{props}</w:tcPr>" if props else ""
    return f"<w:tc>{tcpr}{''.join(content) or '<w:p/>'}</w:tc>"


def _tbl(*rows) -> str:
    return "<w:tbl>" + "".join(f"<w:tr>{''.join(cells)}</w:tr>" for cells in rows) + "</w:tbl>"


def _body() -> str:
    inner2 = _tbl([_tc(_p(_r("孫の表")))])
    inner1 = _tbl([_tc(_p(_r("子の表")), inner2), _tc(_p(_r("子の右")))])
    empty_nested = "<w:tbl/>"
    first_table = _tbl(
        [_tc(_p(_r("見出し左")), span=2), _tc(_p(_r("見出し右")))],
        [_tc(_p(_r("縦の結合")), vmerge="restart"),
         _tc(_p(_r("セルの本文"), _hidden("セルの隠し"), _deleted("セルの削除")),
             _p(_link("セルのリンク", rid="rIdUrl"), _anchor(30, "セルの箱", text="セルの箱の文字"))),
         _tc(_p(_r("右下")), inner1, empty_nested)],
        [_tc(_p(), vmerge="continue"), _tc(_p(_r("下中"))), _tc(_p(_r("下右")))],
    )
    return "".join([
        _p(_deleted("冒頭の削除だけ")),
        _p(_r("第一章"), _anchor(10, "見出しの図形", text="見出しの図形の文字", behind="1"), style="Heading1"),
        _p(_r("本文の始まり"), _hidden("隠しの文字"), _strike("取り消しの文字"), _deleted("削除の文字"),
           _link("外のリンク", rid="rIdUrl"), _link("目印のリンク", anchor="目印"),
           _link("解決できないリンク", rid="rIdMissing"), _anchor(11, "本文の箱", text="本文の箱の文字"),
           _inline_picture()),
        first_table,
        _p(_anchor(12, "本文の無い段落の図形"), _deleted("途中の削除")),
        "<w:tbl/>",
        _tbl([_tc(_p(_r("後の表")), span=70)]),
        _p(_anchor(13, "箱だけの段落", text="箱だけの文字")),
        _p(_r("節"), style="見出し2"),
        _p(_r("終わりの段落")),
    ])


def _doc(body) -> str:
    return f'<?xml version="1.0"?><w:document {_NS}>{body}</w:document>'


def _part(tag, paras) -> str:
    return f'<?xml version="1.0"?><w:{tag} {_NS}>{paras}</w:{tag}>'


def _notes(tag, rows) -> str:
    sep = f'<w:{tag} w:type="separator" w:id="-1"><w:p>{_r("---")}</w:p></w:{tag}>'
    body = "".join(f'<w:{tag} w:id="{i}"><w:p>{_r(text)}</w:p></w:{tag}>' for i, text in rows)
    return _part(f"{tag}s", sep + body)


def _full_entries() -> list:
    rels = (f'<?xml version="1.0"?><Relationships xmlns="{_RELS}">'
            f'<Relationship Id="rIdUrl" Type="{_R}/hyperlink" Target="https://example.invalid/doc" TargetMode="External"/>'
            "</Relationships>")
    comments = _part("comments", f'<w:comment w:id="0" w:author="架空の査読者" w:date="2020-01-01T00:00:00Z">'
                     f"<w:p>{_r('コメントの本文')}</w:p></w:comment>"
                     f'<w:comment w:id="x1" w:author="" w:date=""><w:p/></w:comment>')
    return [
        ("word/document.xml", _doc(f"<w:background><pic:pic/></w:background><w:body>{_body()}</w:body>")),
        ("word/_rels/document.xml.rels", rels),
        ("word/header10.xml", _part("hdr", _p(_r("十番目のヘッダ")))),
        ("word/header2.xml", _part("hdr", _p(_r("二番目のヘッダ")) + _p(_strike("旧")))),
        ("word/header3.xml", _part("hdr", _p())),
        ("word/footer1.xml", _part("ftr", _p(_r("フッタ")))),
        ("word/footnotes.xml", _notes("footnote", [(1, "脚注の一"), (2, "脚注の二")])),
        ("word/endnotes.xml", _notes("endnote", [(1, "文末脚注")])),
        ("word/comments.xml", comments),
    ]


def _synthetic(name, entries):
    def case(tmp):
        p = fo.write_zip(tmp / f"{name}.docx", entries())
        return fo.full(p, p.name)
    return case


def _raw(name, data: bytes):
    def case(tmp):
        p = tmp / f"{name}.docx"
        p.write_bytes(data)
        return fo.full(p, p.name)
    return case


CASES = {
    "synthetic/full": _synthetic("full", _full_entries),
    "synthetic/side_parts_without_body": _synthetic(
        "side_parts_without_body", lambda: [("word/document.xml", _doc(""))] + _full_entries()[2:]),
    "synthetic/empty_body": _synthetic("empty_body", lambda: [("word/document.xml", _doc("<w:body/>"))]),
    "synthetic/missing_document_part": _synthetic(
        "missing_document_part", lambda: [("word/footnotes.xml", _notes("footnote", [(1, "脚注だけ")]))]),
    "synthetic/broken_xml": _synthetic("broken_xml", lambda: [("word/document.xml", "<w:document><broken")]),
    "synthetic/broken_side_parts": _synthetic("broken_side_parts", lambda: [
        ("word/document.xml", _doc(f"<w:body>{_p(_r('本文だけ'))}</w:body>")),
        ("word/header1.xml", "<w:hdr><broken"), ("word/footnotes.xml", "<broken"),
        ("word/comments.xml", "<broken"), ("word/_rels/document.xml.rels", "<broken")]),
    "synthetic/not_a_zip": _raw("not_a_zip", b"not a zip file"),
    **fo.fixture_cases(".docx"),
}
