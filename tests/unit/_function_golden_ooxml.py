"""OOXML の 3 本（`_build_docx_ir`・`_build_xlsx_ir`・`_build_pptx_ir`）の出力の固定の共通部分。

- 開発用データの原本（根拠の固定と同じ集まり）は、全文の SHA-256（並べ替えた JSON と、鍵の挿入順のままの JSON の 2 つ）と要素の種類ごとの件数を持つ。
- 合成の原本は、鍵の挿入順のままの全体と、並べ替えた JSON の SHA-256 を持つ。
- どちらも入口の `OoxmlArm.convert` を通したときの「中間の形が作れたか」・notes・直に作った形と同じかを持つ。
- 合成の原本は zip の時刻を固定した `ZipInfo` で書く（いつ作っても同じバイト列）。
"""
from __future__ import annotations

import gc
import hashlib
import io
import json
import re
import warnings
import zipfile
from collections import Counter
from dataclasses import asdict
from pathlib import Path

import _evidence_golden as eg

ROOT = eg.ROOT
_BUILDERS = {".docx": "_build_docx_ir", ".xlsx": "_build_xlsx_ir", ".pptx": "_build_pptx_ir"}
_FIXED_TIME = (2020, 1, 1, 0, 0, 0)


def arm():
    from sherpa.ingest.arms import ooxml_arm
    return ooxml_arm


def fixture_sources(suffix: str) -> list[str]:
    return [rel for rel in eg.sources() if rel.lower().endswith(suffix)]


def write_zip(path: Path, entries: list[tuple[str, bytes | str]]) -> Path:
    """`entries` を並べた順に、時刻を固定して書く。"""
    with zipfile.ZipFile(path, "w") as z:
        for name, data in entries:
            info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, data.encode("utf-8") if isinstance(data, str) else data)
    return path


_CORE_TIME_RE = re.compile(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:)")


def repack_openpyxl(wb, path: Path, extra: list[tuple[str, bytes | str]] = (),
                    edits: dict[str, list[tuple[str, str]]] | None = None) -> Path:
    """openpyxl のブックを保存し、時刻を固定した zip に詰め直す（`extra` は後ろに足す部品・`edits` は部品ごとの置き換え）。"""
    buf = io.BytesIO()
    wb.save(buf)
    entries: list[tuple[str, bytes | str]] = []
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as z:
        for name in z.namelist():
            data = z.read(name)
            if name == "docProps/core.xml":
                data = _CORE_TIME_RE.sub(rb"\g<1>2020-01-01T00:00:00Z\g<2>", data)
            for old, new in (edits or {}).get(name, []):
                assert data.count(old.encode("utf-8")) == 1, (name, old)
                data = data.replace(old.encode("utf-8"), new.encode("utf-8"))
            entries.append((name, data))
    return write_zip(path, entries + list(extra))


def _mask(ir, label: str):
    if ir is not None:
        ir.source.path = label
    return ir


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ordered(ir) -> str:
    return json.dumps(asdict(ir), ensure_ascii=False)


def _build(p: Path, label: str):
    """直に作った形（例外は型と文）・その JSON 2 種・閉じ忘れたファイルの数（ResourceWarning）。"""
    ooxml_arm, document_ir = arm(), _document_ir()
    gc.collect()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        try:
            ir = _mask(getattr(ooxml_arm, _BUILDERS[p.suffix.lower()])(p), label)
        except Exception as e:
            ir = {"raises": type(e).__name__, "message": str(e)}
        gc.collect()
    unclosed = sum(1 for w in caught if issubclass(w.category, ResourceWarning))
    if ir is None or isinstance(ir, dict):
        return ir, None, unclosed
    return ir, (document_ir.to_json_str(ir), _ordered(ir)), unclosed


def _document_ir():
    from sherpa.ingest import document_ir
    return document_ir


def _convert(p: Path, label: str, direct_json) -> dict:
    result = arm().OoxmlArm().convert(p)
    if result is None:
        return {"result": None}
    doc = _mask(result.document, label)
    out = {"document": doc is not None, "notes": list(result.notes), "md": result.md is not None}
    if doc is not None:
        out["same_as_direct"] = direct_json is not None and (_document_ir().to_json_str(doc), _ordered(doc)) == direct_json
    return out


def digest(p: Path, label: str) -> dict:
    """開発用データの原本の値（SHA-256 と件数）。"""
    ir, js, unclosed = _build(p, label)
    out: dict = {"unclosed": unclosed}
    if js is None:
        out["ir"] = ir
    else:
        out.update({
            "sha256": _sha(js[0]), "ordered_sha256": _sha(js[1]), "elements": len(ir.elements),
            "element_types": dict(sorted(Counter(e.type for e in ir.elements).items())),
            "picture_count": ir.picture_count,
        })
    out["convert"] = _convert(p, label, js)
    return out


def full(p: Path, label: str) -> dict:
    """合成の原本の値（鍵の挿入順のままの全体）。"""
    ir, js, unclosed = _build(p, label)
    out: dict = {"unclosed": unclosed}
    if js is None:
        out["ir"] = ir
    else:
        out["sha256"] = _sha(js[0])
        out["ir"] = asdict(ir)
    out["convert"] = _convert(p, label, js)
    return out


def fixture_cases(suffix: str) -> dict:
    def make(rel):
        return lambda tmp: digest(ROOT / rel, rel)
    return {rel.removeprefix("fixtures/"): make(rel) for rel in fixture_sources(suffix)}
