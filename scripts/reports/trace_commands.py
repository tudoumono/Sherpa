"""会話トレースに記録されたコマンドの入出力を読み取る。"""

import json
import re

_EXEC_CMD_RE = re.compile(r'"cmd"\s*:\s*("(?:[^"\\]|\\.)*")')


def _exec_command(payload: dict) -> str | None:
    raw = payload.get("input")
    if isinstance(raw, str):
        m = _EXEC_CMD_RE.search(raw)
        if m:
            try:
                return json.loads(m.group(1))
            except ValueError:
                return None
        return None
    args = payload.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    if isinstance(args, dict):
        cmd = args.get("cmd") or args.get("command")
        if isinstance(cmd, list):
            return " ".join(str(c) for c in cmd)
        if isinstance(cmd, str):
            return cmd
    return None


def _output_blocks(output) -> list[str]:
    if isinstance(output, str):
        return [output]
    if isinstance(output, list):
        return [b.get("text") for b in output if isinstance(b, dict) and isinstance(b.get("text"), str)]
    return []


def _result_fields(block: str) -> tuple[int | None, str | None]:
    if block.lstrip().startswith("{"):
        try:
            parsed = json.loads(block)
        except (ValueError, RecursionError):
            return None, None
        if isinstance(parsed, dict):
            code, body = parsed.get("exit_code"), parsed.get("output")
            return code if type(code) is int else None, body if isinstance(body, str) else None
    return None, None


def command_text(output) -> str:
    """本文が JSON の output に入る実行と平文の実行を同じ形で返す。"""
    blocks = []
    for block in _output_blocks(output):
        _, body = _result_fields(block)
        blocks.append(block if body is None else body)
    return "\n".join(blocks)


def _exec_result(output) -> tuple[int | None, int | None, int]:
    """シェルの出力から (終了コード, 出力の行数, 大きさ) を読む（本文はここでだけ読む）。"""
    blocks = _output_blocks(output)
    size = sum(len(b.encode("utf-8", errors="replace")) for b in blocks)
    exit_code, body = None, None
    for b in blocks:
        ec, text = _result_fields(b)
        if ec is not None:
            exit_code = ec
        if text is not None:
            body = text
        if exit_code is None:
            m = re.search(r"(?im)^\s*exit code:\s*(-?\d+)\s*$", b)
            if m:
                exit_code = int(m.group(1))
                tail = b.split("Output:", 1)
                body = tail[1] if len(tail) == 2 else None
    lines = len([ln for ln in body.splitlines() if ln.strip()]) if isinstance(body, str) else None
    return exit_code, lines, size
