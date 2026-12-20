"""指定した範囲の DrawingML。接続端と矢印の指定を分け、画像は同じ原本の埋め込みだけを照合する。"""
from __future__ import annotations

import hashlib
import zipfile
from pathlib import PurePosixPath
from xml.etree import ElementTree as ET

from .. import redact_keys
from ..ingest import text_kind
from ..ingest.ooxml import rels
from . import base

_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_XDR = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_X = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_MAX_SHAPES = 200
_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_MAX_PART_BYTES = 8 * 1024 * 1024


def _connector(node, ns: str) -> dict:
    arrow_at = []
    result = {"arrow_at": arrow_at}
    for side, conn, marker in (("start", "stCxn", "headEnd"), ("end", "endCxn", "tailEnd")):
        endpoint = node.find(f"{ns}nvCxnSpPr/{ns}cNvCxnSpPr/{_A}{conn}")
        if endpoint is not None:
            result[side + "_id"] = int(endpoint.get("id"))
        tip = node.find(f"{ns}spPr/{_A}ln/{_A}{marker}")
        if tip is not None and tip.get("type") in ("triangle", "stealth", "arrow"):
            arrow_at.append(side)
    return result


def _slide_asset(slide, rid):
    rel = slide.part.rels[rid]
    if not rel.is_external and rel.reltype == _R[1:-1] + "/image":
        return str(rel.target_part.partname), rel.target_part.blob
    return None


def _part(zf, name: str) -> bytes:
    if zf.getinfo(name).file_size > _MAX_PART_BYTES:
        raise ValueError("図形の部品が大きすぎます")
    return zf.read(name)


def _targets(zf, part, kind):
    return {r.id: rels.resolve_target(part, r.target)
            for r in rels.load_relationships(lambda name: _part(zf, name), part)
            if r.id and r.target and r.mode in (None, "Internal") and r.type == _R[1:-1] + "/" + kind}


def _anchor_position(anchor):
    start = anchor.find(_XDR + "from")
    if start is None:
        return None
    col, row = (int(start.findtext(_XDR + key)) + 1 for key in ("col", "row"))
    return col, row


class Diagram:
    """原本読取の 1 回に閉じた図形の記録。画像を使えないときは asset_hint を渡さない。"""

    def __init__(self, asset_hint):
        self.asset_hint = asset_hint
        self.budget = base._TimeBudget()
        self.shapes = []
        self.partial = False
        self.pictures = 0
        self.drawing = None

    def result(self) -> dict:
        note = ("原本の図形定義。Excel は左上アンカー、スライドは左上座標（EMU）。"
                "arrow_at は矢印の先端。空欄や接続先の欠落は未確認。端点順や OCR から向き・条件を推定しない。"
                "重なりや表示状態、画像内は未確認。")
        if any("open" in shape for shape in self.shapes):
            note += "文字で足りない図だけ open で原画像を確認。"
        if self.partial:
            note += "未取得の図形あり。"
        return {"shapes": self.shapes, "notice": note, "partial": self.partial}

    def _picture(self, node, ns, load):
        if self.asset_hint is None or self.pictures >= 8:
            return None
        crop = node.find(f"{ns}blipFill/{_A}srcRect")
        blip = node.find(f"{ns}blipFill/{_A}blip")
        transform = node.find(f"{ns}spPr/{_A}xfrm")
        if transform is not None and any(transform.get(k, "0") not in ("0", "false") for k in ("rot", "flipH", "flipV")):
            return None
        if (blip is None or blip.get(_R + "link") or not blip.get(_R + "embed")
                or (crop is not None and any(v != "0" for v in crop.attrib.values()))):
            return None
        self.pictures += 1
        asset = load(blip.get(_R + "embed"))
        if not asset:
            return None
        name, raw = asset
        suffix = PurePosixPath(name).suffix.lower()
        if suffix not in (".png", ".jpg", ".jpeg") or len(raw) > _MAX_IMAGE_BYTES or text_kind.is_sensitive_doc_id(name):
            return None
        digest = hashlib.sha256(raw).hexdigest()
        return self.asset_hint(digest + suffix, digest)

    def _add(self, node, ns, label, position, load):
        if len(self.shapes) >= _MAX_SHAPES or self.budget.tick(every=1):
            self.partial = True
            return
        kind = node.tag.removeprefix(ns)
        props = node.find(f"*/{ns}cNvPr")
        if kind not in ("sp", "cxnSp", "pic") or props is None or props.get("hidden") in ("true", "1"):
            self.partial = True
            return
        item = {"id": int(props.get("id")), "kind": kind, **position}
        if label:
            item["label"] = label[:512]
            if len(label) > 512:
                self.partial = True
        if kind == "cxnSp":
            item.update(_connector(node, ns))
        elif kind == "pic":
            opened = None if position.get("grouped") else self._picture(node, ns, load)
            if opened:
                item["open"] = opened
            else:
                item["image_unverified"] = True
        self.shapes.append(item)

    def slide_shape(self, slide, no, shape, label, depth):
        try:
            if slide.element.get("show") in ("false", "0"):
                self.partial = True
                return
            position = {"slide": no}
            if depth:
                position["grouped"] = True
            elif shape.left is not None and shape.top is not None:
                position["xy"] = [int(shape.left), int(shape.top)]
            self._add(shape.element, _P, label, position, lambda rid: _slide_asset(slide, rid))
        except (KeyError, TypeError, ValueError, AttributeError, OSError):
            self.partial = True

    def prepare_sheet(self, stream, ws):
        """選択シートの図形だけを開き、実寸の算出と窓の読取で共用する。"""
        sheet_path = getattr(ws, "_worksheet_path", None)
        if (stream is None or not sheet_path or getattr(ws, "sheet_state", "visible") != "visible"
                or self.budget.tick(every=1)):
            self.partial = True
            return
        try:
            with zipfile.ZipFile(stream) as zf:
                sheet = sheet_path.lstrip("/")
                root = ET.fromstring(_part(zf, sheet))
                drawing = root.find(_X + "drawing")
                self.partial = root.find(_X + "legacyDrawing") is not None
                if drawing is None:
                    return
                self.part = _targets(zf, sheet, "drawing")[drawing.get(_R + "id")]
                self.drawing = ET.fromstring(_part(zf, self.part))
        except (OSError, zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, TypeError):
            self.partial = True

    def dimensions(self, max_col, max_row, col_limit, row_limit):
        for anchor in self.drawing if self.drawing is not None else ():
            if self.budget.tick(every=1):
                self.partial = True
                break
            try:
                pos = _anchor_position(anchor)
                if pos and 1 <= pos[0] <= col_limit and 1 <= pos[1] <= row_limit:
                    max_col, max_row = max(max_col, pos[0]), max(max_row, pos[1])
                else:
                    self.partial = True
            except (TypeError, ValueError):
                self.partial = True
        return max_col, max_row

    def sheet(self, stream, bounds, clean):
        from openpyxl.utils import get_column_letter
        if self.drawing is None:
            return
        left, top, right, bottom = bounds
        try:
            with zipfile.ZipFile(stream) as zf:
                images = _targets(zf, self.part, "image") if self.asset_hint else {}

                def load(rid):
                    name = images.get(rid)
                    if name and zf.getinfo(name).file_size <= _MAX_IMAGE_BYTES:
                        return name, zf.read(name)
                    return None

                redact = redact_keys.KeyBlockRedactor(clean) if clean else str
                for anchor in self.drawing:
                    if self.budget.tick(every=1) or len(self.shapes) >= _MAX_SHAPES:
                        self.partial = True
                        break
                    label = redact("\n".join("".join(n.text or "" for n in p.iter(_A + "t"))
                                             for p in anchor.iter(_A + "p")))
                    pos = _anchor_position(anchor)
                    if pos is None:
                        self.partial = True
                        continue
                    col, row = pos
                    if not (left <= col <= right and top <= row <= bottom):
                        continue
                    cell = f"{get_column_letter(col)}{row}"
                    node = next((c for c in anchor if c.tag in (_XDR + "sp", _XDR + "pic", _XDR + "cxnSp")), None)
                    if node is None:
                        self.partial = True
                        continue
                    self._add(node, _XDR, label, {"anchor": cell}, load)
        except (OSError, zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, TypeError):
            self.partial = True
