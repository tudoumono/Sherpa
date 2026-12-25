"""Excel の数式があり得るかの判定（`excel.formulas` が、不要な読み込みと走査を省くために使う）。

XML は解釈せず、目印の有無だけを見る。判定は広めにとり、False は「確実に無い」ときだけ返す。
設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import re

_BLOCK = 1 << 20
_MAX_TAIL = 1 << 16

# 目印: 数式の要素（`<f>`）、「=」で始まり得る文字列の値、DTD（実体の中身を追わない）。
# 定義済み以外の実体参照・CDATA・コメント・処理命令は、中身を見ずに「あり得る」とする。
_FORMULA_HINT_RE = re.compile(
    rb"""<(?:!DOCTYPE|(?:[^\s<>/:="'!?]+:)?(?:f[\s>/]|[vt](?:\s(?:[^<>"']|"[^<"]*"|'[^<']*')*)?>\s*"""
    rb"""(?:=|&\#0*61;|&\#x0*3[dD];|&(?!\#|(?:amp|lt|gt|quot|apos);)|<[!?])))""")


def has_formula_hint(source) -> bool:
    """XML のバイト列に数式の目印があるか。目印を探せない符号化（UTF-16 等の NUL を含むもの）は True。"""
    tail = b""
    while block := source.read(_BLOCK):
        data = tail + block
        if b"\x00" in block or _FORMULA_HINT_RE.search(data) is not None:
            return True
        # 目印が含む「<」は 2 つまで。最後から 2 つ目の「<」以降を残せば、読み取りの境界をまたぐ目印も見つかる。
        last = data.rfind(b"<")
        start = data.rfind(b"<", 0, last) if last > 0 else last
        tail = data[max(start, 0):]
        if len(tail) > _MAX_TAIL:
            return True
    return False
