"""F1/F2（2026-07-07-フィードバック一括.md）: 影響質問のクエリ計画・ask_user 発動基準のプロンプト文言テスト。

F1: 影響を問う質問（lens=impact）では症状語（落ちる/止まる/エラー等）をそのまま検索語にしない指示が `_prompt_mcp` に含まれること。
F2: ①lens 別の具体基準（影響分析で候補が割れる/確実0件）②「確認してから進めて」で必ず ask_user から
    始める③S2 の確認ID ガードが上の指示より優先される旨が `_DESC_ASK`／AGENTS_MD に含まれること。
"""
from __future__ import annotations

import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
from sherpa import agents as A  # noqa: E402


# ---- F1: 影響質問の型・症状語禁止 ----

def test_prompt_mcp_impact_query_plan_and_no_symptom_words():
    p = A.CodexProvider()
    prompt = p._prompt_mcp("税率を変えたら夜間バッチが落ちる？", "impact", "v1")
    assert "影響を問う質問" in prompt
    assert "接続" in prompt and "graph_impact" in prompt               # 接続（経路）を最優先で調べる
    assert "症状語をそのまま検索語にしない" in prompt
    for lens in ("qa", "troubleshoot"):                                 # 影響の手順は影響の質問だけ
        assert "影響を問う質問" not in p._prompt_mcp("税率を変えたら夜間バッチが落ちる？", lens, "v1")




# ---- F2-1: lens 別の具体基準 ----

def test_agents_md_ask_user_has_lens_specific_criteria():
    from sherpa import codex_agents_md
    md = codex_agents_md.AGENTS_MD
    assert "影響分析" in md and "複数候補" in md
    assert "要確認だけ" in md


def test_desc_ask_has_lens_specific_criteria():
    from sherpa import agentic_search
    assert "影響分析" in agentic_search._DESC_ASK
    assert "確認してから進めて" in agentic_search._DESC_ASK


# ---- F2-2: ユーザー主導の確認＋S2 ガード優先 ----

def test_agents_md_user_driven_confirmation_and_guard_priority():
    from sherpa import codex_agents_md
    md = codex_agents_md.AGENTS_MD
    assert "確認してから進めて" in md
    assert "再質問禁止を優先" in md
    assert "確認ID" in md
