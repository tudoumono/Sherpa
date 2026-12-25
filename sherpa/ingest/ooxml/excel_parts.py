"""Excel の外部リンクとシート別の画像枚数を関係部品から取得する。"""
import re
import zipfile
from xml.etree import ElementTree as ET

from .rels import load_relationships, resolve_target

_RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
# シートに画像が何枚あるかの存在だけを得るための最小限のネームスペース（図形解析は `sherpa/ingest/evidence/xlsx.py` の `_xlsx_objects` が担う）。
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_SML = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XDR = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"


_EXTERNAL_LINK_RELS_RE = re.compile(r"xl/externalLinks/_rels/[^/]+\.rels")


def external_link_targets(zf: zipfile.ZipFile) -> list[str]:
    """zip 内 `xl/externalLinks/_rels/*.rels` の `Target` 属性値一覧（ソート済み・重複も保持）。外部ブック参照の存在を示す来歴情報。パート欠落は空リスト。壊れた rels は無視して続行する。"""
    out: list[str] = []
    names = sorted(n for n in zf.namelist() if _EXTERNAL_LINK_RELS_RE.fullmatch(n))
    for n in names:
        try:
            root = ET.fromstring(zf.read(n))
        except (KeyError, ET.ParseError):
            continue
        for r in root.iter(f"{_RELS}Relationship"):
            target = r.get("Target")
            if target:
                out.append(target)
    return sorted(out)


def _load_rels(zf: zipfile.ZipFile, part: str) -> dict[str, str]:
    """`part` に対応する `_rels/*.rels` から `{Id: 解決済み絶対パートパス}` を返す（`TargetMode="External"` は除外）。パート・rels の欠落/破損は空 dict。"""
    return {
        rel.id: resolve_target(part, rel.target)
        for rel in load_relationships(zf.read, part)
        if rel.id and rel.target and rel.mode != "External"
    }


def picture_counts_by_sheet(zf: zipfile.ZipFile) -> dict[str, int]:
    """ブック内の各シート名 → そのシートの drawing part に含まれる画像（`xdr:pic`）の枚数。

    画像が0枚のシートはキーを持たない。壊れた/欠落したパートはそのシート分だけ黙って除外する。図形（`xdr:sp`）・チャート・SmartArt は数えない。
    """
    try:
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    except (KeyError, ET.ParseError):
        return {}
    wb_rels = _load_rels(zf, "xl/workbook.xml")
    out: dict[str, int] = {}
    for sheet in wb_root.findall(f"{_SML}sheets/{_SML}sheet"):
        name, rid = sheet.get("name"), sheet.get(f"{_R}id")
        sheet_part = wb_rels.get(rid) if rid else None
        if not name or not sheet_part:
            continue
        sheet_rels = _load_rels(zf, sheet_part)
        if not sheet_rels:  # 関係部品が無ければ画像も無い（シート本体を展開しない）
            continue
        try:
            sheet_root = ET.fromstring(zf.read(sheet_part))
        except (KeyError, ET.ParseError):
            continue
        drawing_ref = sheet_root.find(f"{_SML}drawing")
        if drawing_ref is None:
            continue
        drawing_rid = drawing_ref.get(f"{_R}id")
        drawing_part = sheet_rels.get(drawing_rid) if drawing_rid else None
        if not drawing_part:
            continue
        try:
            drawing_root = ET.fromstring(zf.read(drawing_part))
        except (KeyError, ET.ParseError):
            continue
        # `xdr:pic` は anchor（`oneCellAnchor`/`twoCellAnchor`）の子孫で、グループ化図形の中ではさらに深いため、`.iter()` で木全体から数える。
        count = sum(1 for _ in drawing_root.iter(f"{_XDR}pic"))
        if count:
            out[name] = count
    return out
