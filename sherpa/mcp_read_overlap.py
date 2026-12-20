"""平文を読んだ呼び出しの行番号とハッシュを照合し、重なる部分の境界を残す。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

HISTORY_MAX = 16
_LINES_MAX = 512
_EDGE = 2


@dataclass(frozen=True)
class Window:
    call: int
    source: bytes
    start: int
    hashes: tuple[bytes, ...]

    @property
    def end(self) -> int:
        return self.start + len(self.hashes) - 1


def source_key(ctx, name, body: dict) -> bytes | None:
    if ctx is None or name not in ("read_doc", "read_around"):
        return None
    scope = (ctx.get("SHERPA_MCP_SCOPE_ALL"), ctx.get("SHERPA_MCP_SCOPE"), ctx.layer)
    identity = (ctx.turn_id, ctx.conversation_id, ctx.world, ctx.get("SHERPA_MCP_WORLD_ROOT"),
                scope, ctx.read_version, body.get("doc_id"))
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).digest()


def numbered_lines(ctx, name, source: bytes | None, body: dict) -> tuple[int, list[str]] | None:
    """途中で切れた行・注意付きの結果・版が不明の結果を照合から外す。"""
    if source is None or not ctx.turn_id.strip() or ctx.read_version is None or ctx.outer_clipped:
        return None
    fields = {"doc_id", "text"}
    if name == "read_doc":
        fields.update(("start_line", "end_line", "total_lines"))
        if "continue_with" in body:
            fields.add("continue_with")
    if body.keys() != fields:
        return None
    text = body["text"]
    if not isinstance(body["doc_id"], str) or not body["doc_id"] or not isinstance(text, str):
        return None
    first = text.partition(":")[0]
    if len(first) > 10 or not first.isascii() or not first.isdecimal():
        return None
    start = int(first)
    lines = text.split("\n")
    if start < 1 or any(not line.startswith(f"{n}: ") for n, line in enumerate(lines, start)):
        return None
    if name == "read_doc":
        end = start + len(lines) - 1
        total = body["total_lines"]
        if (body["start_line"] != start or body["end_line"] != end or type(total) is not int or end > total
                or (end < total) != ("continue_with" in body)):
            return None
    return start, lines


def window(source: bytes, call: int, start: int, lines: list[str]) -> Window | None:
    """行別の照合に使う履歴だけに行数の上限を設ける。"""
    if len(lines) > _LINES_MAX:
        return None
    return Window(call, source, start, tuple(hashlib.sha256(line.encode("utf-8")).digest() for line in lines))


def shorten(history, current: Window, body: dict, refetch: dict) -> dict | None:
    """過去の 1 回と共通する範囲が全行一致したときだけ、その内側を省く。短縮済みの結果は参照元にしない。"""
    best = None
    for previous in reversed(history):
        if previous.source != current.source:
            continue
        left = max(current.start, previous.start)
        right = min(current.end, previous.end)
        if right - left < 2 * _EDGE or (best and right - left <= best[1] - best[0]):
            continue
        if (current.hashes[left - current.start:right - current.start + 1]
                == previous.hashes[left - previous.start:right - previous.start + 1]):
            best = left, right, previous.call
    if best is None:
        return None
    start, end, call = best[0] + _EDGE, best[1] - _EDGE, best[2]
    lines = body["text"].split("\n")
    lines[start - current.start:end - current.start + 1] = [
        f"〔{start}〜{end}行は{call}回目と同じため省略。全文は refetch で再取得できます〕"]
    return {**body, "text": "\n".join(lines), "refetch": refetch,
            "reused_lines": {"call": call, "start_line": start, "end_line": end}}
