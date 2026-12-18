"""長い本文を状態の括りを保ったまま、文字の位置つきで欠落なく分ける。"""
from __future__ import annotations

from . import base


# 全片の注記を差し引いた後でも本文の分割幅がこれを下回らないようにする（注記は上限内なので通常は効かない）
_MIN_SPLIT_BUDGET = base.MAX_TEXT_SPAN_CHARS // 4


def _stated_brackets(text: str) -> list[tuple[int, int, str]]:
    """本文中の状態つきの括り（`【取り消し線：…】` 等）の `(開始, 終了, ラベル)`。閉じが無ければ末尾まで。"""
    if "【" not in text:
        return []
    out: list[tuple[int, int, str]] = []
    pos = 0
    while (m := base._STATED_OPEN_RE.search(text, pos)) is not None:
        close = text.find("】", m.end())
        end = len(text) if close < 0 else close + 1
        out.append((m.start(), end, m.group(1)))
        pos = end
    return out


def _split_budget(note: str) -> int:
    """全片へ付ける状態行 `note`（片の末尾へ足す文字列）の字数を引いた、本文1片の分割幅。状態行が無ければ `MAX_TEXT_SPAN_CHARS` のまま。
    本文がこの幅に収まるときは分割しない（本文＋注記が `MAX_TEXT_SPAN_CHARS` を超えるときだけ分割する）。

    設計: docs/design/rag.md「チャンク化の考え方」
    """
    return max(base.MAX_TEXT_SPAN_CHARS - len(note), _MIN_SPLIT_BUDGET)


def _split_exact(text: str, budget: int = base.MAX_TEXT_SPAN_CHARS) -> list[tuple[int, int, str]]:
    """長大な1セル/1object本文を文字offsetつきで欠落なく分割する。

    `budget`（既定は `MAX_TEXT_SPAN_CHARS`、全片へ付ける状態行がある本文は `_split_budget`）以下は分割しない。分割するときの1片の幅も `budget`。
    状態つきの括りの途中では切らない（括りの手前か後ろで切る）。括りが1片の上限より長いときだけ括りの中で切る（`_continued_part` が閉じ・開き直しを付ける）。
    括りの中で切る片は、`_continued_part` が足す閉じ・開き直しの字数の分だけ短く切る（表示する片も `budget` 以下にする）。括りの中で切らない片の位置は変えない。
    """
    if len(text) <= budget:
        return [(0, len(text), text)]
    brackets = _stated_brackets(text)

    def marks(start: int, end: int) -> int:
        """`_continued_part(text, start, end)` が足す字数（頭の `【ラベル（続き）：` と末尾の `】`）。"""
        added = 0
        for bracket_start, bracket_end, label in brackets:
            if bracket_start < start < bracket_end:
                added += len(f"【{label}（続き）：")
            if bracket_start < end < bracket_end:
                added += 1
        return added

    spans: list[tuple[int, int, str]] = []
    start = 0
    while start < len(text):
        hard_end = min(len(text), start + budget)
        end = hard_end
        if hard_end < len(text):
            floor = start + (budget * 3 // 5)
            for pos in range(hard_end - 1, floor - 1, -1):
                if text[pos] in base._BREAK_CHARS:
                    end = pos + 1
                    break
            for bracket_start, bracket_end, _label in brackets:
                if bracket_start < end < bracket_end:
                    if bracket_end <= hard_end:
                        end = bracket_end
                    elif bracket_start > start:
                        end = bracket_start
                    break
        while end - start + marks(start, end) > budget and end - 1 > start:   # 括りの中で切った片は記号の分だけ短くする
            end -= end - start + marks(start, end) - budget
            for bracket_start, bracket_end, _label in brackets:
                if start < bracket_start < end < bracket_end:   # 短くした先がこの片で始まる括りの中なら、括りの手前で切る
                    end = bracket_start
                    break
        spans.append((start, end, text[start:end]))
        start = end
    return spans


def _continued_part(text: str, start: int, end: int) -> str:
    """`text[start:end]` の表示用。括りの途中で切れた片は、終わりで括りを閉じ、次の片の頭で `【ラベル（続き）：` と開き直す。

    括りの外で切れた片は `text[start:end]` のまま（`exact` は常に素の切り出し＝offset と一致）。
    """
    part = text[start:end]
    for bracket_start, bracket_end, label in _stated_brackets(text):
        if bracket_start < start < bracket_end:
            part = f"【{label}（続き）：" + part
        if bracket_start < end < bracket_end:
            part += "】"
    return part
