"""調べる深さ（quick / standard / deep / max）に応じた探索量・Codex 推論レベルを決める。
設計: docs/design/codex.md「調査台帳と回答前の関門」

- 探索量: grep/ES のヒット上限・読み取り窓に倍率を掛ける（`scaled_ratio`）。
- Codex 推論レベル: `codex_reasoning_for`（クイックだけ 1 段下げる）。

基準値は system_settings（管理画面）が正で、未設定・不正・DB 不達は呼び出し側が渡すコード既定へ倒す（`effective_base`）。
他の sherpa モジュールを import しない葉ノード。
"""
from __future__ import annotations

DEPTH_PROFILES = ("quick", "standard", "deep", "max")

# Codex `-c model_reasoning_effort=...` が受理する語彙。
CODEX_REASONING_LEVELS = ("minimal", "low", "medium", "high", "xhigh")
# 管理画面が未設定のときの Codex 推論レベル。
CODEX_REASONING_DEFAULT = "medium"

# 管理画面の基準値編集が読み書きする system_settings のキー名（`routers/extras/settings.py` と揃える）。
BASE_SETTINGS_KEYS = {
    "grep_max_hits": "depth_base_grep_max_hits",
    "read_window": "depth_base_read_window",
    "codex_reasoning": "depth_base_codex_reasoning",
}

# grep/ES ヒット上限・読み取り窓に掛ける倍率。
_RATIO_MULT = {"quick": 0.5, "standard": 1.0, "deep": 1.5, "max": 2.0}


def normalize_depth_profile(v) -> str:
    """深さを正規化する。欠落（`None`）は `"standard"`、不正値は `ValueError`。"""
    if v is None:
        return "standard"
    if isinstance(v, str) and v in DEPTH_PROFILES:
        return v
    raise ValueError(f"invalid depth_profile value: {v!r}")


def effective_base(system_settings: dict | None, name: str, default):
    """system_settings の基準値の実効値。`default` はコード既定。未設定・無効値は `default` に戻す。"""
    key = BASE_SETTINGS_KEYS[name]
    v = (system_settings or {}).get(key)
    if v is None:
        return default
    if name == "codex_reasoning":
        return v if isinstance(v, str) and v.strip() else default
    try:
        iv = int(v)
    except (TypeError, ValueError):
        return default
    return iv if iv > 0 else default


def scaled_ratio(base: int, profile, abs_max: int | None = None) -> int:
    """ヒット上限・読み取り窓に深さの倍率を掛ける（クイック ×0.5・標準 ×1・深く ×1.5・最大 ×2・最低 1）。
    `abs_max` は倍率適用後に一度だけ掛ける絶対上限。
    """
    v = max(int(base * _RATIO_MULT[normalize_depth_profile(profile)]), 1)
    return min(v, abs_max) if abs_max is not None else v


def codex_reasoning_for(base_reasoning: str, profile) -> str:
    """Codex 推論レベル。クイックだけ `CODEX_REASONING_LEVELS` で 1 段下げ、標準以上は基準値のまま。
    未知の語彙はそのまま通す。深さの検証は常に通す。
    """
    p = normalize_depth_profile(profile)
    if p != "quick" or not isinstance(base_reasoning, str) or base_reasoning not in CODEX_REASONING_LEVELS:
        return base_reasoning
    i = CODEX_REASONING_LEVELS.index(base_reasoning)
    return CODEX_REASONING_LEVELS[max(i - 1, 0)]


def usage_reasoning_extras(profile, base_reasoning: str, effective_reasoning: str) -> dict:
    """usage メタへ足す depth 由来のキー（Codex 経路）。基準値と実際に渡した値が違うときだけ `reasoning_base` も足す。"""
    out = {"depth_profile": normalize_depth_profile(profile), "reasoning": effective_reasoning}
    if base_reasoning != effective_reasoning:
        out["reasoning_base"] = base_reasoning
    return out
