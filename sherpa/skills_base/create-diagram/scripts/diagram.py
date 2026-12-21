"""確認状態を付けた関係から DOT・Mermaid と PNG を作る。"""

import json
import secrets
import time
import re
import subprocess
from pathlib import Path

_STYLES = {"確認済み": "solid", "推定": "dashed", "未確認": "dotted"}


def _label(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w 、。・（）ー-]{1,48}", value) or not value.strip():
        raise ValueError("短い名称に置き換えてください")
    return value


def source(kind, nodes, edges):
    if kind not in ("dot", "sequence", "flow") or not 1 <= len(nodes) <= 60 or not 1 <= len(edges) <= 120:
        raise ValueError("図の種類・要素数を確認してください")
    labels = [_label(name) for name in nodes]
    if len(set(labels)) != len(labels):
        raise ValueError("同名の要素は区別できる名称にしてください")
    if kind == "dot":
        lines = ['digraph {', 'rankdir=LR; dpi=144;',
                 'node [fontname="Noto Sans CJK JP", shape=box, style="rounded,filled", fillcolor="#E2F4F3"];',
                 'edge [fontname="Noto Sans CJK JP", color="#275474"];']
        lines.extend(f'n{i} [label="{name}"];' for i, name in enumerate(labels))
    elif kind == "sequence":
        lines = ["sequenceDiagram", "autonumber"]
        lines.extend(f"participant n{i} as {name}" for i, name in enumerate(labels))
    else:
        lines = ["flowchart TD"]
        lines.extend(f'n{i}["{name}"]' for i, name in enumerate(labels))
    for start, end, action, status in edges:
        if not all(type(i) is int and 0 <= i < len(labels) for i in (start, end)) or status not in _STYLES:
            raise ValueError("接続先と確認状態を指定してください")
        text = f"{_label(action)}（{status}）"
        if kind == "dot":
            lines.append(f'n{start} -> n{end} [label="{text}", style={_STYLES[status]}];')
        elif kind == "sequence":
            arrow = "->>" if status == "確認済み" else "-->>"
            lines.append(f"n{start}{arrow}n{end}: {text}")
        else:
            arrow = "-->" if status == "確認済み" else "-.->"
            lines.append(f'n{start} {arrow}|"{text}"| n{end}')
    if kind == "dot":
        lines.append("}")
    return "\n".join(lines) + "\n"


def _mermaid(kind, nodes, edges):
    folder = Path(".tmp/mermaid")
    if not folder.is_dir():
        raise RuntimeError("Slouch の Mermaid 描画機能を利用できません。ツールの有効化と動作確認を確認してください")
    if (folder / "limit").exists():
        raise RuntimeError("今回の作成で描画できる図の上限に達しました")
    token = secrets.token_hex(16)
    result = folder / token
    lock = folder / "busy"
    lock.mkdir()
    try:
        draft = folder / (token + ".json")
        with draft.open("x", encoding="utf-8") as out:
            json.dump([token, kind, nodes, edges], out, ensure_ascii=False)
        draft.rename(folder / "request")
        until = time.monotonic() + 75
        while time.monotonic() < until:
            if result.is_file():
                data = result.read_bytes()
                result.unlink()
                if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise RuntimeError(data.decode("utf-8", errors="replace"))
                return data
            time.sleep(0.1)
        raise TimeoutError("Slouch の描画結果を時間内に受け取れませんでした")
    finally:
        lock.rmdir()


def render(kind, nodes, edges, path):
    target = Path(path)
    if target.parent != Path(".") or target.suffix != ".png":
        raise ValueError("直下の新しい PNG 名を指定してください")
    text = source(kind, nodes, edges)
    if kind == "dot":
        png = subprocess.run(["dot", "-Tpng"], input=text.encode(), capture_output=True,
                             check=True, timeout=30).stdout
    else:
        png = _mermaid(kind, nodes, edges)
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("PNG を生成できませんでした")
    with target.open("xb") as output:
        output.write(png)
