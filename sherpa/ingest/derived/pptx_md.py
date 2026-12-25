"""PowerPoint の人向け MD（スライドの順・図形ごとの文字・前面の図形に隠れた文字）。"""
from __future__ import annotations

import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from .. import pptx_flat
from ..observation_vocab import FILL_OPAQUE, FILL_UNKNOWN
from . import human_refresh


_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


# ---- .pptx（ppt/slides/slideN.xml 直読み）----

_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PR = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _slide_order(z) -> list[str]:
    """表示順のスライド名（`ppt/presentation.xml` の sldIdLst → rels で解決）。失敗時は番号順。"""
    names = [n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)]
    numeric = sorted(names, key=lambda n: int(re.search(r"(\d+)", n).group(1)))
    try:
        pres = ET.fromstring(z.read("ppt/presentation.xml"))
        rids = [s.get(f"{_R}id") for s in pres.iter(f"{_PR}sldId")]
        rels = ET.fromstring(z.read("ppt/_rels/presentation.xml.rels"))
        tgt = {r.get("Id"): r.get("Target") for r in rels.iter(f"{_RELS}Relationship")}
        ordered = []
        for rid in rids:
            t = tgt.get(rid)
            if not t:
                continue
            name = ("ppt/" + t[3:]) if t.startswith("../") else ("ppt/" + t.lstrip("/")
                    if not t.startswith("ppt/") else t)
            if name in names:
                ordered.append(name)
        # presentation に出ない（削除残り等）スライドは番号順で後ろに付ける
        ordered += [n for n in numeric if n not in ordered]
        return ordered or numeric
    except Exception:
        return numeric


# 注記を「対象の直後」へ差し込むための目印。図の文字の差し込み口（`figures`）に載せ、組み立ての後で注記の行へ置き換える
_NOTE_MARK = "\x00note\x00"
_NOTE_BLOCK_PREFIX = "図の中の文字（元の値）\n- " + _NOTE_MARK


def _pptx_slide_notes(notes, slide_part: str, root) -> tuple[list[str], dict[int, list[str]]]:
    """スライドの注記を `(スライドの見出し直後の行, spTree 直下の子の位置 → 注記の行)` にする。

    入れ子の図形の注記は、それを含む最上位の図形の位置にまとめる。
    """
    from .. import human_md, observation_vocab; from ..evidence import pptx

    tree = root.find(f"{_PR}cSld/{_PR}spTree")
    children = list(tree) if tree is not None else []
    top_positions = [i for i, child in enumerate(children) if pptx._ppt_kind(child) is not None]
    heading_lines: list[str] = []
    by_child: dict[int, list[str]] = {}
    elements = notes.elements
    for element in notes.evidence.elements:
        if element.locator.part != slide_part:
            continue
        if element.type == "slide":
            if element.visibility == "hidden":
                label = observation_vocab.VISIBILITY_REASON_LABELS["hidden_slide"]
                heading_lines.append(human_md.NOTE_PREFIX + observation_vocab.visibility_line(
                    "hidden_slide", label, human=True, subject="このスライド"))
            continue
        if element.type not in human_md.OBJECT_TYPES or element.extension.get("origin") == "document-ir-v2-adapter":
            continue
        block = notes.block(element)
        if not block:
            continue
        top = element
        while top.parent_id in elements and elements[top.parent_id].type != "slide":
            top = elements[top.parent_id]
        z = top.extension.get("z_order")
        if not isinstance(z, int) or not 1 <= z <= len(top_positions):
            continue
        by_child.setdefault(top_positions[z - 1], []).append(block)
    return heading_lines, by_child


def _pptx_md(p: Path, *, ir=None) -> str | None:
    """PPTX の人間向け MD。

    図形・画像・OLE などの状態・関係・未解析／未対応の通知は、Evidence IR から作り、その図形の文字の直後に「※」の行で足す。
    スライドの文字は従来どおり `_pptx_slide_texts_by_shape` が作る（失敗したスライドは `pptx_flat` が注記つきの平らな文字にする）。注記は図の文字と同じ差し込み口（`figures`）に載せて位置を決める。
    """
    from .. import metafile_text
    from ..ooxml import powerpoint

    out = []
    cache: dict[str, list[str]] = {}
    with zipfile.ZipFile(p) as z:
        order = _slide_order(z)
        notes = _pptx_notes(p, z, ir)
        for i, n in enumerate(order, 1):
            root = ET.fromstring(z.read(n))
            figures = metafile_text.pptx_slide_figures(p, n, cache)
            heading_lines: list[str] = []
            if notes is not None:
                heading_lines, by_child = _pptx_slide_notes(notes, n, root)
                figures = {k: [list(block) for block in v] for k, v in figures.items()}
                for index, blocks in by_child.items():
                    figures.setdefault(index, []).extend([_NOTE_MARK + block] for block in blocks)
            texts = pptx_flat.slide_texts(
                lambda: _pptx_slide_texts_by_shape(root, figures, powerpoint.slide_picture_fills(z, n, root),
                                                  powerpoint.slide_inherited_covers_bbox(z, n, root)),
                root, figures, _figure_text_line, p, i)
            if notes is not None:
                texts = [t.removeprefix(_NOTE_BLOCK_PREFIX) if t.startswith(_NOTE_BLOCK_PREFIX) else t for t in texts]
            if texts or heading_lines:
                out.append(f"## スライド {i}")
                out.extend(heading_lines)
                out.extend(texts)
    return "\n\n".join(out) if out else None


def _pptx_notes(p: Path, z: zipfile.ZipFile, ir=None):
    """PPTX の注記の元（Evidence IR）。作れなければ None。位置の言葉に使うスライドの大きさも渡す。"""
    from ..ooxml import powerpoint as pptx_ooxml

    return human_refresh._evidence_notes(p, ir=ir, slide_size=pptx_ooxml.slide_size(z), inline=True)


# ---- 幾何オクルージョン（覆い図形の座標判定・pptx）----
# 覆い図形に隠されたテキストへ、MD 本文に直接マーカー行を自動出力する（対象は .pptx のみ・座標が EMU で明確）。
# 属性ベースの隠し（w:vanish・veryHidden シート・非表示スライド等）は対象外。
_HIDDEN_MARKER = "**［隠し候補：前面の図形に覆われた文字］**"


def _figure_text_line(lines: list[str]) -> str:
    """メタファイル図の描画命令にある文字（元の値）を 1 つのブロックにする（人間向け MD 用）。"""
    return "図の中の文字（元の値）\n" + "\n".join("- " + line for line in lines)


def _pptx_shape_texts_list(sp) -> list[str]:
    """`p:txBody` 内の非空テキスト行（run 単位・順序保持。取り消し線の run は `ooxml.powerpoint.text_lines` が括る）。"""
    from ..ooxml import powerpoint
    txbody = sp.find(f"{_PR}txBody")
    if txbody is None:
        return []
    return powerpoint.text_lines(txbody)


def _pptx_bbox(sp) -> tuple[int, int, int, int] | None:
    """`p:spPr/a:xfrm` から bbox（x0,y0,x1,y1・EMU）。rot 付き/欠落は None（幾何判定に参加しない）。"""
    spPr = sp.find(f"{_PR}spPr")
    if spPr is None:
        return None
    xfrm = spPr.find(f"{_A}xfrm")
    if xfrm is None:
        return None
    rot = xfrm.get("rot")
    if rot is not None and rot.strip() not in ("", "0"):
        return None                                            # 回転あり＝幾何判定に参加しない（保守的）
    off = xfrm.find(f"{_A}off")
    ext = xfrm.find(f"{_A}ext")
    if off is None or ext is None:
        return None
    try:
        x, y = int(off.get("x")), int(off.get("y"))
        cx, cy = int(ext.get("cx")), int(ext.get("cy"))
    except (TypeError, ValueError):
        return None
    return (x, y, x + cx, y + cy)


def _pptx_fill_kind(el, picture_fills: dict[str, str] | None = None, *, has_text: bool = False) -> str:
    """`p:sp` と `p:pic` の塗りの区分（`observation_vocab.FILL_*`）。文字の有無にかかわらず塗りを読む。

    opaque のときだけ背面の文字を覆う候補（［隠し候補］）になる。`has_text` は `p:sp` が文字を持つか（塗りなしで文字だけなら
    none_with_text）。`picture_fills` は埋め込み画像の関係 ID → 区分
    （`ooxml.powerpoint.slide_picture_fills`）。引けない画像は unknown。
    """
    from .. import drawing_fill
    if el.tag == f"{_PR}pic":
        fills = picture_fills or {}
        return drawing_fill.picture_fill_kind(
            el, lambda embed, link: fills.get(embed, FILL_UNKNOWN) if embed else FILL_UNKNOWN)
    return drawing_fill.shape_fill_kind(el.find(f"{_PR}spPr"), el.find(f"{_PR}style"), has_text=has_text)


def _pptx_covers_bbox(el, inherited_covers_bbox: dict | None = None) -> bool:
    """`p:sp`・`p:pic` が覆う範囲を外接矩形と同一視してよいか。

    形状の指定が直接あればそれで決める（ドーナツ・楕円・カスタム形状などは False）。指定が無いプレースホルダーは、
    レイアウト・マスターから受け継いだ形状（`inherited_covers_bbox`＝`ooxml.powerpoint.slide_inherited_covers_bbox`）で決め、
    解決できなければ False。プレースホルダーでない図形の形状の指定が無ければ、図形は False・画像は True（`drawing_fill.covers_bounding_box`）。
    """
    from .. import drawing_fill
    from ..ooxml import powerpoint
    sp_pr = el.find(f"{_PR}spPr")
    if drawing_fill.explicit_geometry_covers_bounding_box(sp_pr) is None:
        placeholder = powerpoint._placeholder(el)
        if placeholder is not None:
            return (inherited_covers_bbox or {}).get(placeholder, False)
    return drawing_fill.covers_bounding_box(sp_pr, picture=el.tag == f"{_PR}pic")


def _pptx_hides_behind(el, picture_fills: dict[str, str] | None, inherited_covers_bbox: dict | None = None,
                       *, has_text: bool = False) -> bool:
    """この図形の外接矩形が重なる背面の文字を隠す候補にしてよいか（塗りが opaque で、形が外接矩形と同一視できる）。"""
    return (_pptx_fill_kind(el, picture_fills, has_text=has_text) == FILL_OPAQUE
            and _pptx_covers_bbox(el, inherited_covers_bbox))


def _bbox_intersection_ratio(inner: tuple, outer: tuple) -> float:
    """`inner` 矩形が `outer` 矩形とどれだけ重なるか（交差面積 ÷ inner 面積・0.0-1.0）。"""
    ix0, iy0, ix1, iy1 = inner
    ox0, oy0, ox1, oy1 = outer
    if ox1 <= ix0 or ix1 <= ox0 or oy1 <= iy0 or iy1 <= oy0:     # 大半の組は離れているので先に外す
        return 0.0
    inner_area = max(0, ix1 - ix0) * max(0, iy1 - iy0)
    if inner_area <= 0:
        return 0.0
    dx = min(ix1, ox1) - max(ix0, ox0)
    dy = min(iy1, oy1) - max(iy0, oy0)
    if dx <= 0 or dy <= 0:
        return 0.0
    return (dx * dy) / inner_area


def _pptx_slide_texts_by_shape(root, figures: dict[int, list[list[str]]] | None = None,
                               picture_fills: dict[str, str] | None = None,
                               inherited_covers_bbox: dict | None = None) -> list[str]:
    """`p:cSld/p:spTree` 直下を文書順（=z順・背面→前面）で歩き、shape 単位でテキストを取る。

    各テキスト shape について、後（前面）にある occluder 候補（不透明に塗った空 shape／不透明の画像）と bbox の交差比が閾値以上なら
    「隠し候補」とマークし、直前に独立行のマーカーを出す。`p:grpSp`（グループ）内は幾何判定せず、テキストのみ再帰抽出する。
    """
    from ..evidence import drawing as evidence_drawing
    from ..ooxml import powerpoint
    cSld = root.find(f"{_PR}cSld")
    if cSld is None:
        raise ValueError("p:cSld が見つからない")               # フォールバックへ
    spTree = cSld.find(f"{_PR}spTree")
    if spTree is None:
        raise ValueError("p:spTree が見つからない")

    # 文書順の子要素を分類: テキストshape候補（p:sp）／occluder候補（不透明に塗った p:sp or 不透明の p:pic）／グループ
    children = list(spTree)
    entries = []                                                # [{kind, sp, texts, bbox, occluder}]
    for el in children:
        tag = el.tag
        if tag == f"{_PR}sp":
            texts = _pptx_shape_texts_list(el)
            bbox = _pptx_bbox(el)
            has_text = bool(texts)
            is_occluder = _pptx_hides_behind(el, picture_fills, inherited_covers_bbox, has_text=has_text) and bbox is not None
            entries.append({"kind": "sp", "texts": texts, "bbox": bbox,
                             "occluder": is_occluder, "has_text": has_text})
        elif tag == f"{_PR}pic":
            bbox = _pptx_bbox(el)
            entries.append({"kind": "pic", "texts": [], "bbox": bbox,
                             "occluder": bbox is not None and _pptx_hides_behind(el, picture_fills, inherited_covers_bbox),
                             "has_text": False})
        elif tag == f"{_PR}grpSp":
            group_texts = _pptx_group_texts(el)
            entries.append({"kind": "grpSp", "texts": group_texts, "bbox": None,
                             "occluder": False, "has_text": bool(group_texts)})
        elif tag == f"{_PR}graphicFrame":
            texts = powerpoint.text_lines(el)
            entries.append({"kind": "graphicFrame", "texts": texts, "bbox": None,
                             "occluder": False, "has_text": bool(texts)})
        else:                                                   # p:cxnSp／未知要素等: テキストのみ拾う
            texts = powerpoint.text_lines(el)
            entries.append({"kind": "other", "texts": texts, "bbox": None,
                             "occluder": False, "has_text": bool(texts)})

    out: list[str] = []
    n = len(entries)
    for i, entry in enumerate(entries):
        figure_blocks = [_figure_text_line(lines) for lines in (figures or {}).get(i, [])]
        if not entry["has_text"]:
            out.extend(figure_blocks)                            # 図（pic・graphicFrame）の直後に出す
            continue
        hidden = False
        if entry["kind"] == "sp" and entry["bbox"] is not None:
            for j in range(i + 1, n):                            # 後続（前面）の occluder 候補のみ
                other = entries[j]
                if not other["occluder"] or other["bbox"] is None:
                    continue
                if _bbox_intersection_ratio(entry["bbox"], other["bbox"]) >= evidence_drawing._OCCLUSION_RATIO:
                    hidden = True
                    break
        if hidden:
            out.append(_HIDDEN_MARKER)
        out.extend(entry["texts"])
        out.extend(figure_blocks)
    return out


def _pptx_group_texts(grp) -> list[str]:
    """`p:grpSp` 内のテキストのみ再帰抽出（幾何判定は行わない＝グループ内 shape は occluder 候補にも
    被occlude対象にもしない）。ネストした `p:grpSp` も辿る。"""
    from ..ooxml import powerpoint
    out: list[str] = []
    for el in grp:
        if el.tag == f"{_PR}grpSp":
            out.extend(_pptx_group_texts(el))
        else:
            out.extend(powerpoint.text_lines(el))
    return out
