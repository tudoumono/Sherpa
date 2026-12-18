"""`sherpa/ingest/arms/ooxml_arm.py::_build_pptx_ir` の出力の固定のケース（開発用データの原本と、XML から組んだ合成の原本）。"""
from __future__ import annotations

import _function_golden_ooxml as fo
import _image_builders

_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS = f'xmlns:a="{_A}" xmlns:p="{_P}" xmlns:r="{_R}"'
_REL_SLIDE = f"{_R}/slide"
_REL_NOTES = f"{_R}/notesSlide"
_REL_IMAGE = f"{_R}/image"
_RECT = '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
_SOLID = '<a:solidFill><a:srgbClr val="336699"/></a:solidFill>'
_M = 1_000_000


def targets():
    return [fo.arm()]


def _xfrm(x, y, cx, cy) -> str:
    return f'<a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'


def _c_nv_pr(shape_id, name) -> str:
    return f'<p:cNvPr id="{shape_id}" name="{name}"/>' if shape_id is not None else f'<p:cNvPr name="{name}"/>'


def _sp(shape_id, name, box, *, text=None, fill="") -> str:
    body = f"<p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody>" if text else ""
    geom = _RECT if fill else ""
    return (f"<p:sp><p:nvSpPr>{_c_nv_pr(shape_id, name)}<p:cNvSpPr/><p:nvPr/></p:nvSpPr>"
            f"<p:spPr>{_xfrm(*box)}{geom}{fill}</p:spPr>{body}</p:sp>")


def _pic(shape_id, name, box) -> str:
    return (f"<p:pic><p:nvPicPr>{_c_nv_pr(shape_id, name)}<p:cNvPicPr/><p:nvPr/></p:nvPicPr>"
            f'<p:blipFill><a:blip r:embed="rIdImg"/></p:blipFill><p:spPr>{_xfrm(*box)}</p:spPr></p:pic>')


def _group(shape_id, name, inner) -> str:
    return (f"<p:grpSp><p:nvGrpSpPr>{_c_nv_pr(shape_id, name)}<p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>"
            f"<p:grpSpPr/>{inner}</p:grpSp>")


def _slide(shapes, *, show=None) -> str:
    attr = f' show="{show}"' if show is not None else ""
    return f'<?xml version="1.0"?><p:sld {_NS}{attr}><p:cSld><p:spTree>{shapes}</p:spTree></p:cSld></p:sld>'


def _rels(rows) -> str:
    body = "".join(f'<Relationship Id="{i}" Type="{t}" Target="{target}"/>' for i, t, target in rows)
    return f'<?xml version="1.0"?><Relationships xmlns="{_RELS}">{body}</Relationships>'


def _notes(text) -> str:
    return (f'<?xml version="1.0"?><p:notes {_NS}><p:cSld><p:spTree><p:sp><p:txBody>'
            f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:notes>")


def _presentation(rids, *, size=(12 * _M, 9 * _M)) -> str:
    ids = "".join(f'<p:sldId id="{256 + n}" r:id="{rid}"/>' for n, rid in enumerate(rids))
    sz = f'<p:sldSz cx="{size[0]}" cy="{size[1]}"/>' if size else ""
    return f'<?xml version="1.0"?><p:presentation {_NS}><p:sldIdLst>{ids}</p:sldIdLst>{sz}</p:presentation>'


def _first_slide_shapes() -> str:
    return "".join([
        _sp(2, "背面A", (0, 0, 4 * _M, 2 * _M), text="塗りで隠れる文字"),
        _sp(3, "塗りの前面", (0, 0, 4 * _M, 2 * _M), fill=_SOLID),
        _sp(4, "背面B", (5 * _M, 0, 2 * _M, 2 * _M), text="画像で隠れる文字"),
        _pic(None, "ID の無い画像", (5 * _M, 0, 2 * _M, 2 * _M)),
        _sp(6, "背面C", (0, 3 * _M, 2 * _M, 1 * _M), text="上書きされる文字"),
        _sp(7, "前面の文字", (0, 3 * _M, 2 * _M, 1 * _M), text="上書きの文字", fill="<a:noFill/>"),
        _sp(8, "背面D", (0, 6 * _M, 1 * _M, 1 * _M), text="隠れた前面文字の下"),
        _sp(9, "隠れる前面の文字", (0, 6 * _M, 1 * _M, 2 * _M), text="隠れた上書き", fill="<a:noFill/>"),
        _sp(10, "隠す塗り", (0, int(6.2 * _M), 1 * _M, int(1.8 * _M)), fill=_SOLID),
        _sp(11, "画面の外", (20 * _M, 20 * _M, 1 * _M, 1 * _M), text="画面の外の文字"),
        _group(12, "まとまり", _sp(13, "中の図形", (0, 0, _M, _M), text="まとまりの中の文字")),
        _sp(14, "文字の無い図形", (8 * _M, 8 * _M, _M, _M)),
        _sp(15, "右端", (10 * _M, 0, _M, _M), text="横長の画面の右端"),
        _sp(16, "背面E", (2 * _M, 4 * _M, 2 * _M, _M), text="二つに上書きされる文字"),
        _sp(17, "前面の文字一", (2 * _M, 4 * _M, 2 * _M, _M), text="先の上書き", fill="<a:noFill/>"),
        _sp(18, "前面の文字二", (2 * _M, 4 * _M, 2 * _M, _M), text="後の上書き", fill="<a:noFill/>"),
    ])


def _deck_entries() -> list:
    return [
        ("ppt/presentation.xml", _presentation(["rId2", "rId1"])),
        ("ppt/_rels/presentation.xml.rels", _rels([
            ("rId1", _REL_SLIDE, "slides/slide1.xml"), ("rId2", _REL_SLIDE, "slides/slide2.xml")])),
        ("ppt/slides/slide2.xml", _slide(_first_slide_shapes())),
        ("ppt/slides/_rels/slide2.xml.rels", _rels([("rIdImg", _REL_IMAGE, "../media/image1.png")])),
        ("ppt/media/image1.png", _image_builders.opaque_png()),
        ("ppt/slides/slide1.xml", _slide(
            _sp(2, "隠しスライドの図形", (0, 0, _M, _M), text="隠しスライドの文字")
            + _sp(3, "隠しスライドの二つ目", (2 * _M, 0, _M, _M), text="二つ目の文字"), show="0")),
        ("ppt/slides/_rels/slide1.xml.rels", _rels([("rId9", _REL_NOTES, "../notesSlides/notesSlide1.xml")])),
        ("ppt/notesSlides/notesSlide1.xml", _notes("隠しスライドのノート")),
    ]


def _broken_entries() -> list:
    return [
        ("ppt/slides/slide1.xml", _slide(_sp(2, "前のスライド", (0, 0, _M, _M), text="前の文字"))),
        ("ppt/slides/_rels/slide1.xml.rels", _rels([("rId9", _REL_NOTES, "../notesSlides/notesSlide1.xml")])),
        ("ppt/notesSlides/notesSlide1.xml", _notes("前のノート")),
        ("ppt/slides/slide2.xml", "<p:sld><broken"),
        ("ppt/slides/_rels/slide2.xml.rels", _rels([("rId9", _REL_NOTES, "/ppt/notesSlides/notesSlide2.xml")])),
        ("ppt/notesSlides/notesSlide2.xml", _notes("壊れたスライドのノート")),
        ("ppt/slides/slide3.xml", _slide(_sp(2, "後のスライド", (0, 0, _M, _M), text="後の文字"))),
    ]


def _numeric_entries() -> list:
    return [
        ("ppt/slides/slide10.xml", _slide(_sp(2, "十枚目", (30 * _M, 0, _M, _M), text="十枚目の文字"))),
        ("ppt/slides/slide2.xml", _slide(_sp(2, "二枚目", (30 * _M, 0, _M, _M), text="二枚目の文字"))),
        ("ppt/slides/_rels/slide2.xml.rels", "<Relationships><broken"),
        ("ppt/slides/slide1.xml", _slide(_sp(2, "一枚目", (0, 0, _M, _M), text="一枚目の文字"), show="1")),
        ("ppt/slides/_rels/slide1.xml.rels", _rels([("rId9", _REL_NOTES, "../notesSlides/missing.xml")])),
    ]


def _empty_notes_entries() -> list:
    return [
        ("ppt/presentation.xml", _presentation(["rId1"], size=None)),
        ("ppt/_rels/presentation.xml.rels", _rels([("rId1", _REL_SLIDE, "slides/slide1.xml")])),
        ("ppt/slides/slide1.xml", _slide(_sp(2, "一つ", (0, 0, _M, _M), text="文字"))),
        ("ppt/slides/_rels/slide1.xml.rels", _rels([("rId9", _REL_NOTES, "../notesSlides/notesSlide1.xml")])),
        ("ppt/notesSlides/notesSlide1.xml", _notes("")),
    ]


def _synthetic(name, entries):
    def case(tmp):
        p = fo.write_zip(tmp / f"{name}.pptx", entries())
        return fo.full(p, p.name)
    return case


def _raw(name, data: bytes):
    def case(tmp):
        p = tmp / f"{name}.pptx"
        p.write_bytes(data)
        return fo.full(p, p.name)
    return case


CASES = {
    "synthetic/deck": _synthetic("deck", _deck_entries),
    "synthetic/broken_slide": _synthetic("broken_slide", _broken_entries),
    "synthetic/numeric_order": _synthetic("numeric_order", _numeric_entries),
    "synthetic/empty_notes": _synthetic("empty_notes", _empty_notes_entries),
    "synthetic/no_slides": _synthetic("no_slides", lambda: [("ppt/presentation.xml", _presentation([]))]),
    "synthetic/not_a_zip": _raw("not_a_zip", b"not a zip file"),
    **fo.fixture_cases(".pptx"),
}

# 1 秒近くかかるケース（印 slow）。
SLOW = {"eval/office_ja/inputs/OJA-PPTX-LARGE-TABLE.pptx"}
