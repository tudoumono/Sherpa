"""同じ呼び出しへの短い返し。道具の文脈の中で、同じ道具・同じ引数・同じ結果の呼び出しには本文を省いた要点と、全文を取り直す呼び出しを返す。
設計: docs/design/codex.md「MCP の道具」

- 記録は道具の文脈（鍵 × MCP のセッション）のメモリだけに持つ（引数の印・結果のハッシュ・何回目の呼び出しか。本文は持たない）。
- 短く返した直後の同じ呼び出しには全文を返す（前の結果を文脈から失っていても、取り直せば全文が届く）。
- 道具は毎回動かし、範囲・除外・秘匿の守りも毎回通す（短い返しは返す中身を減らすだけ）。
"""
from __future__ import annotations

import hashlib
import json
from collections import OrderedDict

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


def check(record: SameCalls, name, args, args_key: str | None, text, is_error: bool, tool_label: str) -> dict | None:
    """この呼び出しを記録し、短く返すときはその本文（dict）を、全文を返すときは None を返す。
    ① 呼び出しを数える ② 対象でなければ記録を消して全文 ③ 同じ印・同じ結果で、直前に短く返していなければ短く返す ④ それ以外は記録して全文。"""
    record.count += 1
    if args_key is None:
        return None
    body = None
    if isinstance(text, str):
        try:
            body = json.loads(text)
        except ValueError:
            body = None
    if not _shortenable(name, body, is_error):
        record.entries.pop(args_key, None)
        return None
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    prev = record.entries.get(args_key)
    if prev is not None and prev["hash"] == digest and not prev["short"]:
        prev["short"] = True
        record.entries.move_to_end(args_key)
        return {"same_as_call": prev["call"], "tool": tool_label, "notice": NOTICE, "summary": _summary(body),
                "refetch": {"tool": tool_label, "arguments": args}}
    record.entries[args_key] = {"call": record.count, "hash": digest, "short": False}
    record.entries.move_to_end(args_key)
    while len(record.entries) > RECORD_MAX:
        record.entries.popitem(last=False)
    return None
