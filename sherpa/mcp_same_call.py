"""同じ呼び出し、または別の道具で確認済みの同じ原本の本文には、要点と全文を取り直す呼び出しを返す。
設計: docs/design/codex.md「MCP の道具」

- 記録は道具の文脈（鍵 × MCP のセッション）のメモリだけに持つ（引数の印・結果のハッシュ・何回目の呼び出しか。本文は持たない）。
- 短く返した直後の同じ呼び出しには全文を返す（前の結果を文脈から失っていても、取り直せば全文が届く）。
- 道具は毎回動かし、範囲・除外・秘匿の守りも毎回通す（短い返しは返す中身を減らすだけ）。
"""
from __future__ import annotations

import hashlib
import json
from collections import OrderedDict, deque

from . import mcp_read_overlap

# 短く返さない道具（質問・ページの画像・個人ファイル）。
_EXEMPT_TOOLS = frozenset({"ask_user", "pdf_page_image", "pdf_thumbnails", "personal_search", "personal_read"})
# 覚える呼び出しの組の数の上限（古いものから捨てる）。
RECORD_MAX = 512
# 要点に本文の値をそのまま残す 1 つの欄の大きさの上限（バイト）。
SUMMARY_VALUE_MAX_BYTES = 300
# 要点全体の大きさの上限（バイト）。超えた欄は大きいものから件数・大きさだけにする。
SUMMARY_MAX_BYTES = 2000
NOTICE = ("この回答の same_as_call 回目の呼び出しと同じ結果です（本文は省き、要点だけ返しました）。前の結果を使ってください。"
          "前の結果が手元に無いときは refetch の呼び出しをそのまますると全文を返します。")


class SameCalls:
    """道具の文脈ごとの呼び出しの記録（引数の印 → 最初の呼び出しの番号・結果のハッシュ・直前に短く返したか）。"""

    def __init__(self):
        self.count = 0
        self.entries: OrderedDict[str, dict] = OrderedDict()
        self.windows: deque[mcp_read_overlap.Window] = deque(maxlen=mcp_read_overlap.HISTORY_MAX)
        self.refetch_evicted = False


def _bytes(v) -> int:
    return len(json.dumps(v, ensure_ascii=False).encode("utf-8"))


def _summary(body: dict) -> dict:
    """結果の要点。小さい欄は値のまま、一覧は件数、長い文字列と大きい欄は大きさ（バイト）だけにする。"""
    kept: dict = {}
    counts: dict = {}
    sizes: dict = {}
    for k, v in body.items():
        size = _bytes(v)
        if size <= SUMMARY_VALUE_MAX_BYTES:
            kept[k] = v
        elif isinstance(v, list):
            counts[k] = len(v)
        else:
            sizes[k] = size
    while kept and _bytes(kept) > SUMMARY_MAX_BYTES:
        k = max(kept, key=lambda x: _bytes(kept[x]))
        sizes[k] = _bytes(kept.pop(k))
    out = dict(kept)
    if counts:
        out["list_counts"] = counts
    if sizes:
        out["omitted_bytes"] = sizes
    return out


def _shortenable(name, body, is_error: bool) -> bool:
    return (isinstance(name, str) and name not in _EXEMPT_TOOLS and not is_error and isinstance(body, dict)
            and not body.get("error") and not body.get("deadline_exceeded") and not body.get("partial"))


def _read_identity(window, name, body: dict) -> tuple[bytes, dict] | None:
    """同じ質問で平文の原本を先頭から末尾まで読んだときだけ、行番号付き本文を照合する。"""
    if window is None or window.start != 1 or "continue_with" in body:
        return None
    summary = {"doc_id": body["doc_id"], "start_line": 1, "end_line": window.end}
    if name == "read_doc":
        summary["total_lines"] = window.end
    return hashlib.sha256(window.source + b"".join(window.hashes)).digest(), summary


def _same_text(record: SameCalls, name, key: bytes, summary: dict, label: str, refetch: dict) -> dict | None:
    for entry in reversed(record.entries.values()):
        if entry.get("read_key") == key and entry["name"] != name:
            return {"same_as_call": entry["call"], "tool": label, "summary": summary,
                    "notice": "本文は same_as_call 回目に別の道具で読んだ内容と同じです。全文は refetch で取り直せます。",
                    "refetch": refetch}
    return None


def check(record: SameCalls, name, args, args_key: str | None, text, is_error: bool, tool_label: str, *, ctx=None) -> dict | None:
    """この呼び出しを記録し、短く返すときはその本文（dict）を、全文を返すときは None を返す。
    同じ引数での再取得・結果の変化を優先し、初めての引数だけ別の道具で返した本文と照合する。"""
    record.count += 1
    if args_key is None:
        return None
    body = None
    if isinstance(text, str):
        try:
            body = json.loads(text)
        except ValueError:
            body = None
    prev = record.entries.get(args_key)
    if not _shortenable(name, body, is_error):
        if prev is not None and not prev["short"]:  # 取り直しに失敗したら次の成功まで全文を返す約束を残す
            record.entries.pop(args_key)
        return None
    encoded = text.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    source = mcp_read_overlap.source_key(ctx, name, body)
    turn = ctx is not None and bool(ctx.turn_id.strip())
    window = None
    if source is not None and turn:
        numbered = mcp_read_overlap.numbered_lines(ctx, name, source, body)
        if numbered is None:
            return None
        window = mcp_read_overlap.window(source, record.count, *numbered)
    refetch = {"tool": tool_label, "arguments": args}
    if prev is not None and prev["hash"] == digest and prev["source"] == source and not prev["short"]:
        repeat = {"same_as_call": prev["call"], "tool": tool_label, "notice": NOTICE,
                  "summary": _summary(body), "refetch": refetch}
        if source is not None and "continue_with" in body:
            repeat["continue_with"] = body["continue_with"]
        compare_size = turn and (source is not None or name in ("es_search", "graph_impact"))
        if not compare_size or _bytes(repeat) < len(encoded):
            prev["short"] = True
            record.entries.move_to_end(args_key)
            return repeat
    identity = _read_identity(window, name, body)
    short = None
    if window is not None and prev is None and not record.refetch_evicted:
        if identity is not None:
            short = _same_text(record, name, *identity, tool_label, refetch)
        # 原本を初めて通して読むときは、部分省略で取り直しが必要になるのを避ける。
        if short is None and not (name == "read_doc" and identity is not None):
            short = mcp_read_overlap.shorten(record.windows, window, body, refetch)
        if short is not None and _bytes(short) >= len(encoded):
            short = None
    entry = {"call": record.count, "hash": digest, "short": short is not None, "source": source}
    if window is not None and short is None:
        record.windows.append(window)
    if identity is not None and short is None:
        entry.update(read_key=identity[0], name=name)
    record.entries[args_key] = entry
    record.entries.move_to_end(args_key)
    while len(record.entries) > RECORD_MAX:
        _, evicted = record.entries.popitem(last=False)
        if evicted["short"]:  # 記録にない引数が初回か取り直しか区別できなくなる
            record.refetch_evicted = True
    return short
