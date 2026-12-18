"""返す本文の組（本文・状態・途中で切れた印・出どころ・付属物）。候補を作る時点で決め、選んだ後は本文だけを書き換える。
設計: docs/design/codex.md「書く段の柵と返す本文の組」
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

# 出どころ: model＝形の読めた出力／late＝あとから形を付ける構成で控えた調べる実行の最後の回答／rejected＝差し戻した final／
# salvaged＝形の読めない出力から取り出した本文／plain＝形の指定の無いターンの本文／plan＝計画書の結論／
# none＝本文を取り出せなかったときの決まった文
ORIGINS = ("model", "late", "rejected", "salvaged", "plain", "plan", "none")


@dataclass(frozen=True)
class Body:
    """返す本文の組。`status` は本文を書いた出力の状態（final／in_progress／状態なし）。
    主張・照らし合わせ（と形式不正で除いた件数）は、本文と同じ出力のものだけを持つ。"""
    text: str
    status: str | None
    cut: bool = False
    origin: str = "model"
    claims: list = field(default_factory=list)
    claims_invalid: int = 0
    reconciliation: list = field(default_factory=list)
    reconciliation_invalid: int = 0


def retext(body: Body | None, text: str | None) -> Body | None:
    """組の本文だけを書き換える（状態・印・出どころは元のまま）。本文が無ければ組も無い。"""
    if body is None or not text:
        return None
    return replace(body, text=text)


def genuine(body: Body | None) -> bool:
    """利用者へ回答として返せる本文か（途中の回答・決まった文でない）。"""
    return (body is not None and bool(body.text.strip()) and body.origin != "none"
            and body.status != "in_progress")
