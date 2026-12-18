"""旧形式（.xls）へ変換して戻した Excel で、図形の位置がどれだけずれ、文字を添えるセルが変わるかを記録する。

LibreOffice（soffice）が無い環境では飛ばす。ずれは直さず、図形ごとの EMU のずれと添えるセルの前後を出力に残す。
非表示の行・列にかかる図形は、変換で行・列の大きさが 0 になり位置が動く（限界として記録だけする）。
"""
from __future__ import annotations

import pathlib
import subprocess

import pytest

from sherpa.ingest import evidence, evidence_ir, shape_overlay
from sherpa.ingest.arms.legacy_convert import soffice

SOURCE = pathlib.Path(__file__).resolve().parents[2] / "fixtures/eval/xlsx_shape_overlay/inputs/SHAPE-OVERLAY.xlsx"
_HIDDEN_SHEET = "非表示"


def _convert(bin_path: str, src: pathlib.Path, fmt: str, outdir: pathlib.Path, profile: pathlib.Path) -> pathlib.Path:
    outdir.mkdir(parents=True, exist_ok=True)
    cmd = [bin_path, "--headless", "--convert-to", fmt, "--outdir", str(outdir),
           f"-env:UserInstallation={profile.as_uri()}", str(src)]
    result = subprocess.run(cmd, capture_output=True, timeout=180, check=False)
    out = outdir / f"{src.stem}.{fmt}"
    if result.returncode != 0 or not out.is_file():
        pytest.skip(f"soffice で変換できない環境（終了コード {result.returncode}）")
    return out


def _shapes(ir: evidence_ir.EvidenceIR) -> dict[tuple[str, str], tuple[list[int] | None, list[str]]]:
    """(シート, 図形の文字) → (EMU の矩形, 文字を添える所)。添える所はセルの範囲、表の外は向きと最寄りのセル。"""
    places = shape_overlay.build(ir).places
    return {
        (element.locator.sheet, " ".join(str(element.value).split())): (
            element.extension.get("bbox_emu"),
            [f"表の外・{place.side}・{place.nearest_cell}" if place.nearest_cell else place.range_text
             for place in places.get(element.element_id, [])])
        for element in ir.elements if element.type in ("shape", "textbox") and element.value
    }


@pytest.mark.slow
def test_shapes_survive_an_xls_round_trip_and_the_shift_is_recorded(tmp_path):
    bin_path = soffice._soffice_bin()
    if bin_path is None:
        pytest.skip("soffice が無い")
    profile = tmp_path / "profile"
    xls = _convert(bin_path, SOURCE, "xls", tmp_path / "xls", profile)
    back = _convert(bin_path, xls, "xlsx", tmp_path / "back", profile)
    before, after = _shapes(evidence.extract(SOURCE)), _shapes(evidence.extract(back))
    assert set(after) == set(before)
    for key, (rect, ranges) in sorted(before.items()):
        moved_rect, moved_ranges = after[key]
        shift = max(abs(a - b) for a, b in zip(rect, moved_rect, strict=True))
        print(f"{key[0]}「{key[1]}」: EMU のずれ {shift}・添えるセル {ranges} → {moved_ranges}")
        if key[0] != _HIDDEN_SHEET:
            assert moved_ranges == ranges, key
