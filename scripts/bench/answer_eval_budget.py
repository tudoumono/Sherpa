"""OpenAI の有料の測定の単価の表と予算の引数: 単価の表を読み、1 つの要求の最悪の費用と、線・1 問の上限・出力の上限を確かめる。
費用を数えて要求を通すかを決めるのは中継（`answer_eval_relay.py`）。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

PRICES_PATH = Path(__file__).with_name("openai_prices.json")


@dataclass(frozen=True)
class Price:
    """1M トークンあたりのドル。`write` は公式に掲載が無ければ None。"""
    input: float
    cached: float
    output: float
    write: float | None
    long_over: int

    def worst(self, input_tokens: int, output_tokens: int) -> float:
        """入力を最も高い入力側の単価（入力と書き込みの高い方）・出力を出力の単価で数えた最悪の費用（ドル）。
        長い入力の割り増し（long_over を超える入力）は数えない＝中継がその要求を送らない。"""
        return (input_tokens * max(self.input, self.write or 0.0) + output_tokens * self.output) / 1e6

    def cost(self, input_tokens: int, cached: int, output_tokens: int) -> float:
        """使用量の費用（ドル）。キャッシュでない入力は書き込みかもしれないので入力と書き込みの高い方で数える。"""
        return ((input_tokens - cached) * max(self.input, self.write or 0.0) + cached * self.cached + output_tokens * self.output) / 1e6


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


def load_prices(path: Path = PRICES_PATH) -> tuple[dict, dict]:
    """単価の表を読んで (モデル名 → Price, 表の全体) を返す。別名（aliases）は元のモデルの単価を使う。欄が足りなければ止める。"""
    table = json.loads(Path(path).read_text(encoding="utf-8"))
    out = {}
    need = ("input", "cached_input", "output", "long_over", "long_in_x", "long_out_x")
    for name, m in (table.get("models") or {}).items():
        if any(not _num(m.get(k)) for k in need) or not (m.get("cache_write") is None or _num(m["cache_write"])) \
                or not str(m.get("source", "")).startswith("https://") or not m.get("checked"):
            raise SystemExit(f"[NG ] 単価の表の {name} の欄が足りないか数が正しくありません（{path}）")
        out[name] = Price(float(m["input"]), float(m["cached_input"]), float(m["output"]),
                          None if m.get("cache_write") is None else float(m["cache_write"]),
                          int(m["long_over"]))
    for alias, a in (table.get("aliases") or {}).items():
        if a.get("model") not in out or not str(a.get("source", "")).startswith("https://"):
            raise SystemExit(f"[NG ] 単価の表の別名 {alias} の元のモデルか出典がありません（{path}）")
        out[alias] = out[a["model"]]
    return out, table


def check_limits(model: str, prices: dict, table: dict, budget, question_max, output_cap) -> tuple[dict | None, str | None]:
    """引数の検証。だめなら (None, 理由)。線・1 問の上限は正の有限のドル、1 問の上限 ≤ 線、出力の上限は 1 以上の整数。"""
    if model not in prices:
        why = (table.get("unpriced") or {}).get(model, "単価の表に無い")
        return None, f"モデル {model} は単価不明なので実行しません（{why}）"
    if not (_num(budget) and budget > 0):
        return None, "--budget-usd は正の数にしてください"
    if not (_num(question_max) and 0 < question_max <= budget):
        return None, "--question-max-usd は 0 より大きく --budget-usd 以下の数にしてください"
    if not (isinstance(output_cap, int) and not isinstance(output_cap, bool) and output_cap >= 1):
        return None, "--max-output-tokens は 1 以上の整数にしてください"
    return {"budget": float(budget), "question_max": float(question_max), "output_cap": output_cap}, None


def cost_line(args) -> str:
    """測定の条件に書く費用の線の文（線・1 問の上限・出力の上限・単価の表）。"""
    return (f"${args.budget_usd:g}・1 問の上限 ${args.question_max_usd:g}・出力の上限 {args.max_output_tokens}・"
            f"単価の表 {Path(args.prices).name}（中継で数えた見積もりの上限。正確な額は管理画面で）")


def cost_note(c: dict) -> str:
    """結果の注記に書く費用の文（中継の `summary()` から）。"""
    return (f"費用: 中継で数えた見積もりの上限 ${c['spent_estimate_usd']:.3f}／線 ${c['budget_usd']:.2f}"
            f"（要求 {c['requests']}・送らなかった要求 {c['refused']}。usage が読めない応答は最悪額。正確な額は管理画面で確かめる）")
