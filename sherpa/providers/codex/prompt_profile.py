"""標準の資料調査で、モデルと利用できる根拠に合わせて依頼文を組み立てる。"""
from __future__ import annotations

import os
import re

from .sandbox import _openai_endpoint_kind

ENV_MODELS = "SHERPA_CODEX_GPT6_MODELS"
_NATIVE = re.compile(r"gpt-6(?:\.[0-9]+)?(?:-[a-z0-9]+)*")

_GUIDANCE = {
    "general": "質問に必要な資料を自分で調べ、根拠の箇所を示す。",
    "gpt6": (
        "利用者が各結論を原本から検証できるようにする。調査順と検索手段は任せる。"
        "結論を左右する例外や反証を確かめ、残る疑問に応じて調査を広げる。\n"
        "指定形式を優先。冒頭で問いに直接答え、判断を変える条件・例外も添える。"
        "理由は重要な順に原本の位置と結び、問いに応じて平易に説明する。"
        "仕様は条件ごとの動き、原因は症状に至る仕組みと確かめ方、影響は直接・間接の別と波及条件を示す。"
        "判断を求められたら推奨と次の行動を示す。比較は違いが分かる短い表にし、長い根拠は表の外へ。"
        "追加質問は前回からの差分を中心に、結論が変われば理由を添える。"
        "調査経過や同じ結論の反復、表と本文の重複は省き、求められた全項目と未確認点は残す。"
        "数値・単位・境界の等号を本文と表で照合する。"
    ),
    "local": (
        "まず AGENTS.md の標準手順一覧から依頼に必要なものを選ぶ。一覧は提示済み。複合調査・作成では検索前に"
        " exec_command の `cat .agents/skills/<名前>/SKILL.md` で必要な手順だけまとめて読む。"
        "単純な確認なら本文は不要。手順がなくても続ける。\n"
        "1. 資料の一覧は list_docs、識別子は ripgrep_search で絞る。\n"
        "2. 候補の本文を開き、根拠を控える。前後は read_around、表や図は専用の道具で。\n"
        "3. 論点ごとに不足を補い、結論と根拠を対応させる。"
    ),
}


def select_profile(model: str, *, ollama: bool, settings: dict | None) -> str:
    if ollama:
        return "local"
    if model in {name.strip() for name in os.getenv(ENV_MODELS, "").split(",") if name.strip()}:
        return "gpt6"
    if _NATIVE.fullmatch(model) and _openai_endpoint_kind(settings) == "openai":
        return "gpt6"
    return "general"


def investigation(profile: str, direct_read: bool, layer: str | None, focus: bool) -> str:
    lines = [_GUIDANCE[profile]]
    if not direct_read and layer == "docs":
        lines.append("資料のみ。設計書の記述から実装を断定しない。")
    elif not direct_read and layer == "code":
        lines.append("ソースのみ。実装から設計書の記述を推定しない。")
    else:
        if layer == "docs":
            lines.append("資料を優先して見る。")
        elif layer == "code":
            lines.append("ソースを優先して見る。")
        if focus:
            lines.append("設計書・資料を中心に説明する。ソースの確認は省かない。")
    if layer != "docs":
        lines.append("実装についてはソースを優先し、該当箇所を開いて確認する。資料と異なる点、探した範囲や読めなかった箇所も示す。")
    lines.append("確定した事実と推定は分けて書く。")
    return "\n".join(lines)


_IMPACT = (
    "影響を問う質問は graph_resolve で同名の起点を path で区別し、canonical_id を graph_impact に渡す。"
    "graph_neighbors は補助。接続の向きと条件を原本で確認し、言及と影響を区別する。症状語をそのまま検索語にしない。"
)


def task_guidance(lens: str) -> str:
    return _IMPACT if lens == "impact" else ""
