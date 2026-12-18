"""OCR の対象の振り分け（`.ocr_route.json`）を作る・作り直す。"""
from __future__ import annotations

import json
from pathlib import Path

from ...store.replace_rows import ReplaceRow
from .. import derived_numbers, substage
from .. import ocr_switch
from . import base


def ocr_enabled() -> bool:
    """OCR の対象づくり・予約が有効か（`ocr_switch.enabled`）。読み取り本体は隔離ワーカーが行う。"""
    return ocr_switch.enabled()


def write_ocr_route_sig_marker(dr) -> None:
    """`.ocr_route_sig` を確定する。OCR refresh の enqueue が成功した後にだけ呼ぶこと（先に確定すると enqueue 失敗時に再試行の入口を失う）。"""
    dr = Path(dr)
    from .. import ocr_router
    try:
        (dr / ocr_router.OCR_ROUTE_SIG_MARKER).write_text(ocr_router.ocr_route_sig_value() + "\n", encoding="utf-8")
    except OSError:
        pass


def ocr_route_refresh_needed(derived) -> bool:
    """公開中のルート（`.ocr_route.json`）が現行のルート版で作られていなければ True（OCR 有効時のみ）。"""
    from .. import ocr_router
    return ocr_enabled() and ocr_router.ocr_route_sig_drift(derived)


@derived_numbers.rewrites_layers("ir", derived_at=0)
def refresh_ocr_routes(derived, *, row: ReplaceRow) -> dict:
    """ルート版が古い／欠けている `.ocr_route.json` だけを、公開中の Evidence と assets から作り直す。

    振り分けに無くなった入力の仕事の行は、続く展開の回（`ocr_jobs.enqueue_manifest_jobs`）が消す。
    Evidence・rag.md・ES には触れない。マーカー（`.ocr_route_sig`）は呼び出し元が全件成功を確認して確定する。
    """
    from .. import evidence_ir, metafile_text, ocr_router

    dr = Path(derived)
    dr_ir = base._sibling_layer_dir(dr, "ir")
    dr_rag = base._sibling_layer_dir(dr, "rag")
    derived_numbers.begin(row, "ir")
    rewritten = failed = unavailable = 0
    for evidence_path in sorted(dr_ir.rglob("*.evidence.json")):
        rel = evidence_path.relative_to(dr_ir).as_posix()[: -len(".evidence.json")]
        route_path = dr_ir / f"{rel}.ocr_route.json"
        try:
            raw = route_path.read_text(encoding="utf-8") if route_path.is_file() else None
            if raw is None or json.loads(raw).get("router_profile") != ocr_router.OCR_ROUTER_PROFILE:
                ir = evidence_ir.read_json_file(evidence_path)
                metafile_text.materialize_children(dr_rag / f"{rel}.assets")
                assets = ocr_router.inventory_assets(dr_rag / f"{rel}.assets")
                manifest = ocr_router.build_manifest(ir, source_rel_path=rel, assets=assets)
                ocr_router.write_json_atomic(route_path, manifest)
                rewritten += 1
            else:
                manifest = ocr_router.from_json_str(raw)
            unavailable += sum(
                1 for d in manifest.decisions if ocr_router.render_unavailable(d))
        except Exception:
            failed += 1
            base._log.warning("OCRルートの書き直しに失敗しました（次回 sync で再試行）: %s", rel, exc_info=True)
    return {"ocr_routes_rewritten": rewritten, "ocr_routes_failed": failed,
            "metafile_render_unavailable": unavailable}


def _write_ocr_routes(stage_ir: Path, stage_rag: Path) -> dict:
    """OCR 実行とは独立に、Evidence 内の全ラスタ候補を決定的に分類する。

    「読む/読まない」を決めるだけで、画像の意味は推定せず OCR も走らせない。
    `{rel}.evidence.json` と出力の `{rel}.ocr_route.json` は ir 層ステージング（`stage_ir`）、
    asset inventory は rag 層ステージング（`stage_rag`）から読む。取り込みの小さな段「OCR の対象を決めています」が動いていれば文書ごとの進み具合を出す。
    """
    from .. import evidence_ir, ocr_router

    summary = {"documents": 0, "selected": 0, "excluded": 0, "failed_binding": 0, "metafile_render_unavailable": 0}
    step = substage.current("ocr_routes")
    paths = sorted(stage_ir.rglob("*.evidence.json"))
    if step is not None:
        step.tick(0, total=len(paths))
    for path in paths:
        if step is not None:
            step.tick(summary["documents"])
        rel = path.relative_to(stage_ir).as_posix()
        source_rel_path = rel[: -len(".evidence.json")]
        ir = evidence_ir.read_json_file(path)
        assets = ocr_router.inventory_assets(stage_rag / f"{source_rel_path}.assets")
        manifest = ocr_router.build_manifest(ir, source_rel_path=source_rel_path, assets=assets)
        ocr_router.write_json_atomic(stage_ir / f"{source_rel_path}.ocr_route.json", manifest)
        summary["documents"] += 1
        for decision in manifest.decisions:
            if decision.status in summary:
                summary[decision.status] += 1
            if ocr_router.render_unavailable(decision):
                summary["metafile_render_unavailable"] += 1     # 「未対応（LibreOffice が入っていません）」の図の数
    if step is not None:
        step.tick(summary["documents"])
    return summary


def _pdf_ocr_route_inputs(dr_ir: Path, dr_rag: Path, rel: str) -> tuple[int, object | None]:
    """生成済みの `{rel}.evidence.json` から OCR の対象（selected）の入力数と Evidence を返す。環境変数で OCR を止めている・読めないときは `(0, None)`。管理画面の入切には左右されない。"""
    if not ocr_switch.convert_mode_on():
        return 0, None
    from .. import evidence_ir, ocr_router
    try:
        ir = evidence_ir.read_json_file(dr_ir / (rel + ".evidence.json"))
        assets = ocr_router.inventory_assets(dr_rag / (rel + ".assets"))
        manifest = ocr_router.build_manifest(ir, source_rel_path=rel, assets=assets)
    except (OSError, ValueError):
        return 0, None
    return sum(1 for d in manifest.decisions if d.status == "selected"), ir
