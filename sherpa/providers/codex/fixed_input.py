"""回答の Codex に毎回渡る固定の入力を小さく保つ Codex の設定（config.toml の行と、設定ファイルを書かない経路の `-c` 引数）。
Codex 標準の基本の指示を Sherpa 用の短い指示（`base_instructions.md`）に差し替え、環境の情報・同梱スキル・goal の道具を出さない。
守ること: 設定の中身は `_TOP`・`FEATURES_OFF` の 1 か所から作る。最上位の設定は表（`[...]`）より前に、機能の設定は `[features]` の中に書く。
"""
from __future__ import annotations

from pathlib import Path

from .mcp import _toml_str

BASE_INSTRUCTIONS_PATH = Path(__file__).resolve().with_name("base_instructions.md")

FEATURES_OFF = ("goals",)

# 最上位の設定（鍵, TOML の値）
_TOP = (
    ("model_instructions_file", _toml_str(str(BASE_INSTRUCTIONS_PATH))),
    ("include_environment_context", "false"),
    ("skills.bundled.enabled", "false"),
)


def apply_config(lines: list[str]) -> list[str]:
    """config.toml の行に固定の入力を減らす設定を足す（先頭に最上位の設定・`[features]` の直後に機能の設定）。"""
    out = [f"{k} = {v}" for k, v in _TOP] + list(lines)
    at = out.index("[features]")
    return out[:at + 1] + [f"{f} = false" for f in FEATURES_OFF] + out[at + 1:]


def c_args() -> list:
    """同じ設定を `-c 鍵=値` の引数にする（config.toml を書かない経路用）。"""
    pairs = list(_TOP) + [(f"features.{f}", "false") for f in FEATURES_OFF]
    return [a for k, v in pairs for a in ("-c", f"{k}={v}")]
