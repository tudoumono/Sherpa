"""OCR の展開の回を積むきっかけと、OCR の振り分けの作り直し。"""
from __future__ import annotations

import logging

from ..derived import ocr_routes, publish
from ...store.replace_rows import ReplaceRow

# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる（`sherpa/log_setup.py`・`derived/base.py` と同じ系統）
_log = logging.getLogger("sherpa.ingest.convert")


def _enqueue_ocr_refresh(world, world_sig: str | None, *, force: bool = False) -> bool:
    """公開できた派生物に対して、OCR の作り直しを1行だけ積む（既定 OFF・best-effort）。

    ``force`` は終わった run も先頭から展開し直す（ルートの版が変わったときだけ渡す）。展開の途中の run が残っていれば False。

    積むのは「この署名の派生物を OCR し直す」という指示だけで、読む画像の展開は隔離 worker が公開済みのルート（`.ocr_route.json`）を辿って行う。
    ここでの失敗は取り込みの失敗にしない。積めたら True、積まなかった/失敗したら False（呼び出し元がルート版マーカーの確定に使う）。
    """
    if not ocr_routes.ocr_enabled() or not world_sig:
        return False
    try:
        from ...store import ocr_refresh_runs
        from .. import derived_generation, ocr_engine

        # 世代 ID は投入側と照合側で必ず同じ写像（`generation_id_for`）を使う
        run = ocr_refresh_runs.enqueue_refresh_run(
            world, derived_generation.generation_id_for(world_sig), ocr_engine.profile_hash(), force=force)
        # force で先頭から展開し直せなかった（展開の途中の run が残っている）ときは、確定させずに次の同期でやり直す
        return not force or (run["status"] == "queued" and run.get("cursor_rel_path") is None)
    except Exception:
        _log.warning(
            "OCR再実行のenqueueに失敗しました（取り込み自体は成功）: world=%s", world, exc_info=True)
        return False


def _refresh_ocr_routes(world, dmd, *, row: ReplaceRow) -> None:
    """OCR ルート版の drift を直す（Evidence/rag と独立・ルートだけ書き直し、ES には触れない）。振り分けに無くなった入力の行は、続く展開の回が消す。

    マーカーは、全件の書き直し・終端と OCR refresh の enqueue が成功した後にだけ確定する。
    """
    try:
        active_sig = (dmd / publish._WORLD_SIG_MARKER).read_text(encoding="utf-8").strip()
    except OSError:
        active_sig = ""
    if active_sig:
        route_result = ocr_routes.refresh_ocr_routes(dmd, row=row)
        if not route_result.get("ocr_routes_failed") and _enqueue_ocr_refresh(world, active_sig, force=True):
            ocr_routes.write_ocr_route_sig_marker(dmd)
