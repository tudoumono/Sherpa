"""公開済みの本文を開けない場合に、選択範囲内の現原本をその場で読む。"""
from __future__ import annotations

import io
import os
import time
from pathlib import Path

from .... import redact_keys
from ....original_read import DIRECT_FORMATS as _DIRECT_FORMATS, base as limits, failures, guard
from . import base, doc_paths, missing_doc


def _original_lines(f, ext, until):
    if ext == ".xls":
        from ....original_read import legacy_excel
        return legacy_excel.lines(f, until)
    from ....original_read import office_lines
    return office_lines.office_lines(f, ext, until)


def _direct_buffer(f, ext, deadline):
    until = time.monotonic() + limits._max_seconds()
    if deadline is not None:
        until = min(deadline, until)
    before = os.fstat(f.fileno())
    if before.st_size > limits._max_bytes():
        return None, dict(limits._SIZE_ERROR, error_code="document_limit")
    if ext in {".xlsx", ".docx", ".pptx"}:
        error = guard._precheck_office(f)
        if error:
            error.setdefault("error_code", "read_unknown" if error == guard._OFFICE_OPEN_ERROR else "document_limit")
            return None, error
    buf = io.BytesIO()
    cap = min(base._READ_AROUND_FILE_CAP_BYTES, 16 * 1024 * 1024)
    with limits.call_deadline(until):
        lines = _original_lines(f, ext, until)
        for line in redact_keys.iter_redacted_lines(lines, base._redact_plain):
            if time.monotonic() >= until:
                raise TimeoutError
            encoded = line.encode("utf-8")
            if len(encoded) > base._READ_LINE_MAX_BYTES or buf.tell() + len(encoded) + 1 > cap:
                return None, {"error_code": "document_limit", "error": "原本から取り出した本文が読み取り上限を超えました。"}
            buf.write(encoded + b"\n")
    after = os.fstat(f.fileno())
    if (before.st_ctime_ns, before.st_size) != (after.st_ctime_ns, after.st_size):
        return None, {"error": "読み取り中に原本が変更されました。もう一度確認してください。"}
    if not buf.tell():
        return None, {"error_code": "empty_text", "error": "原本に読み取れる文字がありません。"}
    buf.seek(0)
    return buf, None


def open_text(world, doc_id, sp, layer, deadline):
    f, error = doc_paths._open_doc_stream(world, doc_id, sp, layer)
    if error is None:
        if Path(doc_id).suffix.lower() not in _DIRECT_FORMATS:
            return f, None
        try:
            if os.fstat(f.fileno()).st_size:
                return f, None
        except OSError:
            pass
        f.close()
        error = {"error_code": "read_io_failed", "error": "変換済みの本文が空です。"}
    ext = Path(doc_id).suffix.lower()
    if (ext not in _DIRECT_FORMATS or layer == "code" or
            (error.get("error") != missing_doc.INVALID_DOC_MESSAGE and error.get("error_code") != "read_io_failed")):
        return None, error
    return open_original(world, doc_id, sp, deadline, error)


def open_original(world, doc_id, sp, deadline, error):
    """比較の両側で同じ原本表現を使う。"""
    ext = Path(doc_id).suffix.lower()
    resolved = doc_paths._safe_original_path(world, doc_id, sp, kinds=_DIRECT_FORMATS)
    if not resolved:
        return None, error
    root, rel, _, st = resolved
    f, failure = doc_paths._open_verified_original(root, rel, st)
    if failure:
        return None, failure
    try:
        with f:
            buf, failure = _direct_buffer(f, ext, deadline)
        if buf is not None:
            return buf, None
    except Exception as exc:
        return None, failures.result(exc)
    failure.setdefault("error_code", "read_io_failed")
    return None, failure


def original_pair(world, docs, scope_paths, deadline):
    texts = []
    until = time.monotonic() + limits._max_seconds()
    if deadline is not None:
        until = min(until, deadline)
    if any(Path(doc).suffix.lower() not in _DIRECT_FORMATS for doc in docs):
        return None, {"reason": "比較できる本文を両方の資料から取得できませんでした。"}
    for side, doc in zip(("左", "右"), docs):
        stream, failure = open_original(world, doc, scope_paths, until, {
            "error": "対象範囲内で読み取り可能な原本を確認できません。", "error_code": "original_unavailable"})
        if stream is None:
            return None, {"reason": f"{side}側の資料で比較を中止しました。{failure['error']}",
                          "error_code": failure["error_code"]}
        with stream:
            texts.append(stream.read().decode("utf-8"))
    return texts, None
