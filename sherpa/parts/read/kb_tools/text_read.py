"""本文を読む道具（read_around・read_doc・doc_outline）。"""
from __future__ import annotations

import io
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .... import mcp_context, redact_keys, search_cache
from .... import text_encoding
from . import base, direct_text, doc_paths, missing_doc


# doc_outline の見出し検出（ATX 形式・レベル 1〜3 のみ）。構造の当たり付けに要る大枠だけを返し、細部は read_doc／read_around に委ねる。`\s+` を要求して `#!/bin/sh` 等を誤検出しない
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$")

# 1 回の返却件数上限（見出し数の増幅を防ぐ）
_OUTLINE_MAX_HEADINGS = 200

_OUTLINE_TITLE_MAX_CHARS = 300


def _version(f) -> tuple[int, ...] | None:
    try:
        st = os.fstat(f.fileno())
    except OSError:
        return None
    return (*search_cache.stat_key(st), st.st_ctime_ns)


@contextmanager
def _reading(f, doc_id: str):
    """実際に読んだ原本の版だけを控える。派生 MD の版では原本の更新を判定できない。"""
    with f:
        ctx = mcp_context.current()
        if not ctx.turn_id or Path(doc_id).suffix.lower() in base._OFFICE_MD or doc_paths._ocr_origin(doc_id):
            yield
            return
        before = _version(f)
        yield
        if before is not None and before == _version(f):
            ctx.read_version = before


@dataclass
class _AroundWindow:
    """read_around が流し読みで集めた窓の行と、読み終えたときの状態。"""
    collected: list[tuple[int, str]]
    reached_eof: bool
    total_seen: int
    key_tracker: redact_keys.KeyBlockRedactor
    reader: object
    encoding_caution: object


def _around_window(f, doc_id: str, line: int, window: int, deadline: float | None) -> _AroundWindow:
    """開いた `f` を流し読みして `line` の前後 `window` 行を集める。`f` はここで閉じる。"""
    # ストリーミング窓抽出: 目標の終端 `e_target` に達したら打ち切る（ファイル全体を保持せず、総行数でのクランプも不要）
    s = max(0, line - 1 - window)  # 0-based 窓の開始
    e_target = line - 1 + window + 1  # 0-based 窓の終端（排他）
    collected: list[tuple[int, str]] = []
    reached_eof = True
    total_seen = 0
    key_tracker = redact_keys.KeyBlockRedactor(base._redact_plain)  # 窓より前の行を辿って鍵ブロックの内側かを確定する
    with _reading(f, doc_id):
        reader, it, encoding_caution = doc_paths._stream_doc_lines(f)
        for idx, t in enumerate(it):
            if deadline is not None and idx % base._READ_DEADLINE_CHECK_LINES == 0:
                base._raise_if_past(deadline)
            if idx >= e_target:
                reached_eof = False
                break
            total_seen = idx + 1
            if idx >= s:
                collected.append((idx + 1, t))
            else:
                key_tracker.track(t)
    return _AroundWindow(collected, reached_eof, total_seen, key_tracker, reader, encoding_caution)


def _around_result(win: _AroundWindow, doc_id: str, full_text: str, full_lines: list[str], line: int,
                   window: int, window_requested: int, limit: int | None) -> dict:
    """本文を UTF-8 で `limit` バイトまでに切った結果。切れたら次に渡す位置（next_line／next_char）も付ける。"""
    collected, reader = win.collected, win.reader
    around_next: dict = {}
    body = full_text if limit is None else base._clip_utf8_bytes(full_text, limit)
    clipped = limit is not None
    if clipped:
        # 返した範囲の次（read_doc の start_line／start_char に渡す位置）。行の途中で切れたらその行の続き
        kept = body.split("\n")
        if kept[-1] == "":
            kept.pop()
        if kept and kept[-1] == full_lines[len(kept) - 1]:
            if len(kept) < len(collected):
                around_next = {"next_line": collected[len(kept)][0]}
        elif kept:
            no = collected[len(kept) - 1][0]
            done = len(kept[-1]) - len(f"{no}: ")
            around_next = {"next_line": no, **({"next_char": done} if done > 0 else {})}
        else:
            around_next = {"next_line": collected[0][0]}
    # `encoding_caution` は `text` より前に置く（後ろだと大きな本文の陰で切り落とされる）
    result: dict = {"doc_id": doc_id}
    if win.encoding_caution:  # 対象外にしないが符号化の読み取りが不確実な資料の印
        result["encoding_caution"] = win.encoding_caution
    result["text"] = body
    if clipped:
        result["text_truncated"] = True
        result.update(around_next)
    if reader.truncated or reader.line_overflowed:
        result["file_truncated"] = True  # 読み取りの上限（ファイル 64MiB・単一行 2MiB）で一部を読めていない
        if reader.line_overflowed:
            result["line_overflowed"] = True
    if window_requested > window:
        result["window_clamped"] = {"requested": window_requested, "used": window}
    if win.reached_eof and not reader.truncated and line > win.total_seen:
        result["line_beyond_eof"] = True  # 指定した行はファイルの末尾より後ろ
        result["total_lines"] = win.total_seen
    return result


def _fit_around(win: _AroundWindow, doc_id: str, full_text: str, full_lines: list[str], line: int,
                window: int, window_requested: int, tr_max_bytes: int) -> dict:
    """read_around の結果の JSON が `tr_max_bytes` に入る最大の本文の長さを探して結果を返す。"""
    # 本文を予算ちょうどまで詰めると封筒（doc_id・next_line など）の分で予算を超えるため、最終形の JSON が予算内に入る最大の長さを探す
    result = _around_result(win, doc_id, full_text, full_lines, line, window, window_requested, None)
    if base._result_byte_size(result) > tr_max_bytes:
        lo, hi = 0, len(full_text.encode("utf-8"))
        result = _around_result(win, doc_id, full_text, full_lines, line, window, window_requested, 0)
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = _around_result(win, doc_id, full_text, full_lines, line, window, window_requested, mid)
            if base._result_byte_size(cand) <= tr_max_bytes:
                result = cand
                lo = mid + 1
            else:
                hi = mid - 1
    return result


def _run_read_around(args: dict, world: str, sp, layer, deadline: float | None, window_cap: int | None,
                     tr_max_bytes: int) -> tuple[dict, set, list, list]:
    """`read_around`（指定した行の前後）を実行し、`run_tool` と同じ 4 つ組を返す。"""
    docs: set = set()
    cites: list = []
    cards: list = []
    doc_id = str(args.get("doc_id") or "")
    try:
        line = int(args.get("line") or 1)
        # LLM が window を省略した既定値にも `window_cap` を使う
        window = int(args.get("window") or (window_cap or base.READ_WINDOW))
        window_requested = window
    except (TypeError, ValueError):
        return ({"error": "line/window は整数で",
                "error_code": base._READ_INVALID_ARGS_ERROR_CODE}, docs, cites, cards)
    # 上限は 200 を後退させず、`READ_WINDOW`／`window_cap` が 200 を超えたときだけ追随する（既定・LLM 指定のどちらの値にも適用する）
    window = max(1, min(window, max(200, window_cap or base.READ_WINDOW)))
    # 層外は `_safe_doc_path` に `layer` を渡し、`classify_document` 確定後の判定で拒否する。symlink TOCTOU 対策は `_open_doc_stream` に集約済み
    f, err = direct_text.open_text(world, doc_id, sp, layer, deadline)
    if err is not None:
        return (missing_doc.explain(err, world, doc_id, sp, layer, deadline=deadline), docs, cites, cards)
    win = _around_window(f, doc_id, line, window, deadline)
    red_lines = redact_keys.redact_window_lines([t for _, t in win.collected], base._redact_plain,
                                                win.key_tracker.in_key_block)
    text = "\n".join(f"{i}: {r}" for (i, _), r in zip(win.collected, red_lines))
    full_text = text
    full_lines = full_text.split("\n")
    docs.add(doc_paths._ocr_origin(doc_id) or doc_id)  # OCR の平文は原本を読んだ資料にする
    result = _fit_around(win, doc_id, full_text, full_lines, line, window, window_requested, tr_max_bytes)
    if isinstance(f, io.BytesIO):
        result["read_source"] = "original"
    return (result, docs, cites, cards)


def _read_doc_lines(f, doc_id: str, world: str, start: int, target_end: int, deadline: float | None) -> tuple[list[str], int, object, object]:
    """開いた `f` を流し読みし、`[start-1, target_end)` の行（伏せ字済み）・総行数・`file_truncated`・`encoding_caution` を返す。`f` はここで閉じる。"""
    window_lines: list[str] = []
    total = 0
    key_tracker = redact_keys.KeyBlockRedactor(base._redact_plain)  # 窓より前の行を辿って鍵ブロックの内側かを確定する
    read_params = f"{base._READ_AROUND_FILE_CAP_BYTES}:{base._READ_LINE_MAX_BYTES}:{text_encoding.DETECT_VERSION}"
    file_st = saved = None
    try:
        file_st = os.fstat(f.fileno())
        saved = search_cache.read_meta_get(world, file_st, read_params)
    except OSError:
        file_st = saved = None
    if saved is not None:
        text_encoding.seed_cache(file_st, tuple(saved["quality"]))
    quality = None
    with _reading(f, doc_id):
        reader, it, encoding_caution = doc_paths._stream_doc_lines(f)
        if file_st is not None and saved is None:
            quality = text_encoding.detect_fd_quality(f.fileno())
        for idx, t in enumerate(it):
            if deadline is not None and idx % base._READ_DEADLINE_CHECK_LINES == 0:
                base._raise_if_past(deadline)
            if start - 1 <= idx < target_end:
                window_lines.append(t)
            elif idx < start - 1:
                key_tracker.track(t)
            total += 1
            if saved is not None and idx + 1 >= target_end:
                break
        after_st = os.fstat(f.fileno()) if quality is not None else None
    window_lines = redact_keys.redact_window_lines(window_lines, base._redact_plain, key_tracker.in_key_block)
    if saved is not None:
        total = saved["total"]
        file_truncated = saved["file_truncated"]
    else:
        file_truncated = reader.truncated or reader.line_overflowed
        if quality is not None and search_cache.stat_key(after_st) == search_cache.stat_key(file_st):
            search_cache.read_meta_put(world, file_st, read_params,
                                       {"total": total, "file_truncated": bool(file_truncated),
                                        "quality": list(quality)})
    return window_lines, total, file_truncated, encoding_caution


def _read_doc_page(window_lines: list[str], start: int, start_char: int,
                   tr_max_bytes: int) -> tuple[list[str], int, bool, int | None]:
    """窓の行を 1 行ずつバイト予算に積み、返す行・実際の `end_line`・`text_truncated`・`next_char` を返す。"""
    # 1 行ずつバイト予算を累積し、超える直前の行で止めてそこを実際の `end_line` にする（一括クリップすると `end_line` と `text` が食い違う）。1 行目単独で予算を超える場合だけその行をクリップして `text_truncated` で明示する
    out_lines: list = []
    cum_bytes = 0
    actual_end = start - 1
    text_truncated = False
    next_char = None
    for offset, wline in enumerate(window_lines):
        i = start - 1 + offset
        ln = f"{i + 1}: {wline}"
        ln_bytes = len(ln.encode("utf-8"))
        sep_bytes = 1 if out_lines else 0  # 結合する "\n" の分
        if cum_bytes + sep_bytes + ln_bytes > tr_max_bytes:
            if not out_lines:
                prefix = f"{i + 1}: "
                clipped = base._clip_utf8_bytes(ln, tr_max_bytes)
                kept_chars = max(1, len(clipped) - len(prefix))  # 毎回 1 文字以上進める
                out_lines.append(prefix + wline[:kept_chars])
                actual_end = i + 1
                if kept_chars < len(wline):
                    next_char = start_char + kept_chars
            text_truncated = True
            break
        out_lines.append(ln)
        cum_bytes += sep_bytes + ln_bytes
        actual_end = i + 1
    return out_lines, actual_end, text_truncated, next_char


def _run_read_doc(args: dict, world: str, sp, layer, deadline: float | None, window_cap: int | None,
                  tr_max_bytes: int) -> tuple[dict, set, list, list]:
    """`read_doc`（指定した行から 1 ページ）を実行し、`run_tool` と同じ 4 つ組を返す。"""
    docs: set = set()
    cites: list = []
    cards: list = []
    doc_id = str(args.get("doc_id") or "")
    try:
        start = int(args.get("start_line") or 1)
    except (TypeError, ValueError):
        return ({"error": "start_line は整数で",
                "error_code": base._READ_INVALID_ARGS_ERROR_CODE}, docs, cites, cards)
    if start < 1:
        start = 1
    try:
        start_char = max(0, int(args.get("start_char") or 0))
    except (TypeError, ValueError):
        return ({"error": "start_char は整数で",
                "error_code": base._READ_INVALID_ARGS_ERROR_CODE}, docs, cites, cards)
    f, err = direct_text.open_text(world, doc_id, sp, layer, deadline)
    if err is not None:
        return (missing_doc.explain(err, world, doc_id, sp, layer, deadline=deadline), docs, cites, cards)
    # 1 回のページ幅は read_around と同じ「200 行フロア」（`max(200, window_cap or READ_WINDOW)`）
    page = max(200, window_cap or base.READ_WINDOW)
    # `total_lines` の申告には全行数のカウントが要るが、行の内容はページ窓（`[start-1, target_end)`）の外なら保持しない
    # ① 総行数が派生側のキャッシュ（ファイルの状態が一致するもの）にあれば、ページの終端までだけ読む ② 無ければ末尾まで読んで数え、結果を保存する
    target_end = start - 1 + page
    window_lines, total, file_truncated, encoding_caution = _read_doc_lines(f, doc_id, world, start, target_end, deadline)
    if total and start > total:
        return ({"error": f"range 外です（start_line={start}・全{total}行）",
                "error_code": base._READ_INVALID_ARGS_ERROR_CODE}, docs, cites, cards)
    if start_char and window_lines:
        if start_char >= len(window_lines[0]):
            return ({"error": f"start_char が行の長さを超えています（{start}行目は{len(window_lines[0])}文字）",
                    "error_code": base._READ_INVALID_ARGS_ERROR_CODE}, docs, cites, cards)
        window_lines[0] = window_lines[0][start_char:]  # 行の途中からの続き（番号は元の行のまま）
    out_lines, actual_end, text_truncated, next_char = _read_doc_page(window_lines, start, start_char, tr_max_bytes)
    docs.add(doc_paths._ocr_origin(doc_id) or doc_id)  # OCR の平文は原本を読んだ資料にする
    result = {"doc_id": doc_id, "start_line": start, "end_line": actual_end,
             "total_lines": total, "text": "\n".join(out_lines)}
    if start_char:
        result["start_char"] = start_char
    if text_truncated:
        result["text_truncated"] = True
    if next_char is not None:
        result["partial_line"] = True
        result["next_char"] = next_char  # end_line の行はここまでしか読んでいない（続きは start_line=end_line・start_char=next_char）
    if file_truncated:
        result["file_truncated"] = True
    if encoding_caution:  # 対象外にしないが符号化の読み取りが不確実な資料の印
        result["encoding_caution"] = encoding_caution
    if isinstance(f, io.BytesIO):
        result["read_source"] = "original"
    return (result, docs, cites, cards)


def _run_doc_outline(args: dict, world: str, sp, layer, deadline: float | None,
                     tr_max_bytes: int) -> tuple[dict, set, list, list]:
    """`doc_outline`（見出しの一覧）を実行し、`run_tool` と同じ 4 つ組を返す。"""
    docs: set = set()
    cites: list = []
    cards: list = []
    doc_id = str(args.get("doc_id") or "")
    f, err = direct_text.open_text(world, doc_id, sp, layer, deadline)
    if err is not None:
        return (missing_doc.explain(err, world, doc_id, sp, layer, deadline=deadline), docs, cites, cards)
    all_headings: list = []
    total = 0
    try:
        reader, it, _enc_caution = doc_paths._stream_doc_lines(f)  # doc_outline は見出しのみ返す＝注意文は付けない
        for idx, t in enumerate(it):
            if deadline is not None and idx % base._READ_DEADLINE_CHECK_LINES == 0:
                base._raise_if_past(deadline)
            m = _HEADING_RE.match(t.lstrip())
            if m:
                full_title = base._redact(m.group(2).strip())
                heading = {"line": idx + 1, "level": len(m.group(1)), "title": full_title[:_OUTLINE_TITLE_MAX_CHARS]}
                if len(full_title) > _OUTLINE_TITLE_MAX_CHARS:
                    heading["title_truncated"] = True  # 見出しが長く、途中で切って返している
                all_headings.append(heading)
            total += 1
    finally:
        f.close()
    file_truncated = reader.truncated or reader.line_overflowed
    docs.add(doc_paths._ocr_origin(doc_id) or doc_id)  # OCR の平文は原本を読んだ資料にする
    result = _fit_outline(doc_id, total, all_headings, file_truncated, tr_max_bytes)
    if isinstance(f, io.BytesIO):
        result["read_source"] = "original"
    return (result, docs, cites, cards)


def _outline_result(doc_id: str, total: int, all_headings: list, headings: list, truncated: bool,
                    file_truncated: bool, byte_clipped: bool) -> dict:
    """doc_outline の結果を組む。`count` は打ち切り前の総見出し数のまま。"""
    result = {"doc_id": doc_id, "total_lines": total, "count": len(all_headings),
             "headings": headings, "truncated": truncated}
    if any(h.get("title_truncated") for h in headings):
        result["titles_truncated"] = True
    if file_truncated:
        result["file_truncated"] = True
    if byte_clipped:
        result["byte_clipped"] = True
    return result


def _fit_outline(doc_id: str, total: int, all_headings: list, file_truncated: bool, tr_max_bytes: int) -> dict:
    """件数上限（`_OUTLINE_MAX_HEADINGS`）で切り、最終形の JSON が `tr_max_bytes` を超えるときは見出しを末尾から落として収める（`byte_clipped`）。"""
    capped = all_headings[:_OUTLINE_MAX_HEADINGS]
    truncated = len(all_headings) > _OUTLINE_MAX_HEADINGS
    result = _outline_result(doc_id, total, all_headings, capped, truncated, file_truncated, False)
    if base._result_byte_size(result) <= tr_max_bytes:
        return result
    lo, hi = 0, len(capped) - 1
    result = _outline_result(doc_id, total, all_headings, [], True, file_truncated, True)
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = _outline_result(doc_id, total, all_headings, capped[:mid], True, file_truncated, True)
        if base._result_byte_size(cand) <= tr_max_bytes:
            result = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return result
