"""`pdf_page_ocr`: PDF の 1 ページの OCR を急ぎで頼み、期限まで待って、読めた文字を返す（道具の中では推論しない）。
設計: docs/design/codex.md「MCP の道具」、docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import hashlib
import time
from typing import Callable

from .... import image_input, redact_keys
from . import base, doc_paths, missing_doc

POLL_SEC = 1.0
RETURN_MARGIN_SEC = 3.0
WORKER_FRESH_SEC = 60
_STOP_CHECK_SEC = 0.1
OBSERVATION_KIND = "AI画像観測（原本確定値ではない。OCR だけでは矢印の向き・接続・条件分岐は未確認）"

_NO_TEXT_NOTICE = ("このページから読めた文字はありません。OCR で読めなかっただけの場合があるので、"
                   "これを「文字が無い」「該当なし」の根拠にしないでください。")
_PARTIAL_NOTICE = ("時間内にこのページの一部だけを読み終えました。読めた分だけを返しています。"
                   "残りは「該当なし」の根拠にしないでください。")
_UNVERIFIED_NOTICE = "このページの文字を OCR で確かめられませんでした。この結果を「該当なし」の根拠にしないでください。"
_IMAGE_HINT = "ページを画像で見るなら pdf_page_image を使ってください。"
_NO_IMAGE_HINT = "画像でも確かめられないので、このページの中身は確かめられなかったと書いてください。"
_NO_TARGET_ERROR = "このページは OCR の対象に選ばれていません。文字の層は pdf_pages で読めます。"

_UNVERIFIED_ERRORS = {
    "ocr_off": "OCR が止まっています",
    "ocr_worker_unavailable": "OCR のワーカーが動いていません",
    "ocr_memory_wait": "OCR のワーカーが空きメモリを待っています",
    "ocr_route_missing": "このページの OCR の対象を確かめられません",
    "ocr_source_changed": "資料が更新されたため、このページの OCR を確かめられません",
    "ocr_read_failed": "このページの OCR に失敗しました",
}


def _hint() -> str:
    return _IMAGE_HINT if image_input.mcp_image_input() else _NO_IMAGE_HINT


def _unverified(code: str, job_error_code: str | None = None) -> dict:
    out = {"error": _UNVERIFIED_ERRORS[code], "error_code": code, "notice": f"{_UNVERIFIED_NOTICE}{_hint()}"}
    if job_error_code:
        out["job_error_code"] = job_error_code
    return out


def _busy() -> dict:
    from ....mcp_http import limits
    return {"error": limits.BUSY_ERROR, "notice": f"{limits.BUSY_NOTICE}{_hint()}"}


def _page_arg(raw) -> int | None:
    if isinstance(raw, str) and raw.strip().isdigit():
        raw = int(raw)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1 else None


def _availability(profile: str) -> str | None:
    """OCR を今使えないときの理由のコード。使えれば None（今ある生存の記録を読むだけ）。"""
    from ....store import ocr_jobs
    summary = ocr_jobs.worker_availability_summary(profile, stale_seconds=WORKER_FRESH_SEC)
    usable = [row for row in summary["workers"]
              if row["available"] and row["model_hashes_valid"] and row["status"] != "stopping"]
    if not usable:
        return "ocr_worker_unavailable"
    if all((row.get("metadata") or {}).get("memory_wait") for row in usable):
        return "ocr_memory_wait"
    return None


def _sleep(seconds: float, should_stop: Callable[[], bool] | None) -> bool:
    """`seconds` 秒待つ。途中で `should_stop` が真になったら True を返してやめる。"""
    end = time.monotonic() + max(seconds, 0.0)
    while True:
        if should_stop is not None and should_stop():
            return True
        left = end - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(_STOP_CHECK_SEC, left))


def wait_for_results(world: str, manifest, ids: list[str], *, profile: str, deadline: float,
                     should_stop: Callable[[], bool] | None = None) -> list[dict]:
    """急ぎを頼み、対象の行が全部終わるか、期限の `RETURN_MARGIN_SEC` 秒前か、`should_stop` が真になるまで 1 秒ごとに読む。

    守ること: 待つ間は DB の接続を持たない（読むたびに取って返す）。
    """
    from ....store import ocr_rush
    rush_seconds = max(deadline - time.monotonic(), 1.0)
    results = ocr_rush.request_rush(world, manifest, ids, engine_profile_hash=profile, rush_seconds=rush_seconds)
    while not all(row["status"] not in ("queued", "leased") for row in results):
        left = deadline - RETURN_MARGIN_SEC - time.monotonic()
        if left <= 0 or _sleep(min(POLL_SEC, left), should_stop):
            break
        results = ocr_rush.rush_results(world, manifest, ids, engine_profile_hash=profile)
    return results


def _fit(out: dict, lines: list[str], tr_max_bytes: int) -> dict:
    """読めた行を、最終形の JSON が `tr_max_bytes` に収まるだけ残す（末尾から落とし、`line_count` を返した行の数にする）。"""
    full = {**out, "text": "\n".join(lines)}
    if base._result_byte_size(full) <= tr_max_bytes:
        return full

    def clipped(count: int) -> dict:
        return {**out, "text": "\n".join(lines[:count]), "line_count": count, "truncated": True, "byte_clipped": True}
    lo, hi = 0, len(lines)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if base._result_byte_size(clipped(mid)) <= tr_max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return clipped(lo)


def _redact_in_reading_order(texts: list[str]) -> list[str]:
    """ページの全部の行を読む順に 1 本の状態つきで伏せ字にする（信頼度で絞る前）。行の数と並びは変えない。"""
    pieces = [text.split("\n") for text in texts]
    flat = iter(redact_keys.redact_window_lines([piece for group in pieces for piece in group], base._redact_plain))
    return ["\n".join(next(flat) for _ in group) for group in pieces]


def _finish(doc_id: str, page: int, results: list[dict], tr_max_bytes: int) -> dict:
    """待ちの結果を、完了・途中まで・混雑・確かめきれなかった、のどれかの形にする。"""
    statuses = [row["status"] for row in results]
    if any(status == "missing" for status in statuses):
        return _unverified("ocr_source_changed")
    failed = next((row for row in results if row["status"] in ("failed", "stale", "cancelled")), None)
    if failed is not None:
        return _unverified("ocr_read_failed", failed.get("error_code") or failed["status"])
    done = [row for row in results if row["status"] == "succeeded"]
    if not done:
        return _busy()
    observed = [line for row in done for line in row["lines"]]
    redacted = _redact_in_reading_order([line["text"] or "" for line in observed])
    kept = [text for text, line in zip(redacted, observed) if line["use_for_answer"]]
    low = sum(1 for line in observed if not line["use_for_answer"])
    out = base._redact_deep({
        "doc_id": doc_id, "page": page, "line_count": len(kept), "low_confidence_lines": low,
        "inputs": {"total": len(results), "done": len(done)}, "observation_kind": OBSERVATION_KIND,
    })
    if len(done) < len(results):
        out.update({"truncated": True, "notice": _PARTIAL_NOTICE})
    elif not kept:
        out["notice"] = _NO_TEXT_NOTICE
    return _fit(out, kept, tr_max_bytes)


def _source_error(resolved, expected: str, deadline, should_stop) -> dict | None:
    """返す文字が現在の PDF に対応するときだけ通す。"""
    root, rel, path, st = resolved
    stream, error = doc_paths._open_verified_original(root, rel, st)
    if error:
        return _unverified("ocr_source_changed")
    digest = hashlib.sha256()
    try:
        with stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                if (deadline is not None and time.monotonic() >= deadline) or (should_stop and should_stop()):
                    return _busy()
                digest.update(block)
        after = path.stat()
    except OSError:
        return _unverified("ocr_source_changed")
    if ((after.st_dev, after.st_ino, after.st_ctime_ns, after.st_mtime_ns, after.st_size)
            != (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
            or "sha256:" + digest.hexdigest() != expected):
        return _unverified("ocr_source_changed")
    return None


def run_page_ocr(args: dict, world: str, sp, layer, deadline: float | None, tr_max_bytes: int,
                 should_stop: Callable[[], bool] | None = None) -> tuple[dict, set, list, list]:
    """`pdf_page_ocr` を実行し、`run_tool` と同じ 4 つ組を返す。`should_stop` が真になったら待ちをやめる。"""
    # ① 入口と設定を確かめる ② 保存済みの結果を引く ③ 必要なら急ぎを頼む ④ 返す前に原本を照合する
    docs: set = set()
    if layer == "code":
        return ({"error": "探す対象がソースに限定されています"}, docs, [], [])
    doc_id = str(args.get("doc_id") or "")
    page = _page_arg(args.get("page"))
    if page is None:
        return ({"error": "page は 1 以上の物理ページ番号で指定してください",
                 "error_code": base._READ_INVALID_ARGS_ERROR_CODE}, docs, [], [])
    resolved = doc_paths._safe_original_path(world, doc_id, sp, kinds=doc_paths._PDF_KINDS)
    if resolved is None:
        return (missing_doc.invalid_doc_result(world, doc_id, sp, layer, deadline=deadline), docs, [], [])
    rel = resolved[1]
    from ....ingest import ocr_engine, ocr_page_target, ocr_switch
    from ....store import ocr_rush
    if not ocr_switch.enabled():
        return (_unverified("ocr_off"), docs, [], [])
    target = ocr_page_target.page_target(world, rel, page)
    if target.manifest is None:
        return (_unverified("ocr_route_missing"), docs, [], [])
    if target.manifest.source_rel_path != rel:
        return (_unverified("ocr_source_changed"), docs, [], [])
    if target.status == ocr_page_target.NO_TARGET:
        error = _source_error(resolved, target.manifest.source_content_hash, deadline, should_stop)
        if error:
            return (error, docs, [], [])
        return ({"error": _NO_TARGET_ERROR, "error_code": "ocr_no_target"}, docs, [], [])
    if target.status != ocr_page_target.FOUND:
        return (_unverified("ocr_route_missing"), docs, [], [])
    ids = [item.route_input_id for item in target.decisions]
    profile = ocr_engine.profile_hash()
    results = ocr_rush.rush_results(world, target.manifest, ids, engine_profile_hash=profile)
    if not all(row["status"] == "succeeded" for row in results):
        reason = _availability(profile)
        if reason is not None:
            return (_unverified(reason), docs, [], [])
        limit = deadline if deadline is not None else time.monotonic() + RETURN_MARGIN_SEC
        results = wait_for_results(world, target.manifest, ids, profile=profile, deadline=limit, should_stop=should_stop)
    result = _finish(doc_id, page, results, tr_max_bytes)
    if not result.get("error"):
        error = _source_error(resolved, target.manifest.source_content_hash, deadline, should_stop)
        if error:
            return (error, docs, [], [])
        if not ocr_switch.enabled():
            return (_unverified("ocr_off"), docs, [], [])
        docs.add(doc_id)
    return (result, docs, [], [])
