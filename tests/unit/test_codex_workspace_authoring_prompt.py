"""Codex の AGENTS.md・プロンプトと最終メッセージ。"""
from __future__ import annotations

import pytest
from _codex_workspace_authoring import (
    _agents_md,
    _codex_cli_present,
    _unit_compat_env,
)

from sherpa import agents as A
from sherpa import codex_agents_md
from sherpa.providers.codex import process as PROC


def test_agents_md_has_no_subagent_paragraphs(tmp_path):
    for name, kw in (("std", {}), ("plan", dict(output_schema=True, output_schema_v2=True, ledger_style="plan_main")),
                     ("docs", dict(direct_read=False, layer="docs"))):
        txt = _agents_md(tmp_path, name, **kw)
        for banned in ("spawn_agent", "worker", "evaluator", "サブエージェント", "下調べ役"):
            assert banned not in txt, (name, banned)


def test_agents_md_two_stage_coverage(tmp_path):
    txt = _agents_md(tmp_path, "cov")
    for kw in ("「ごと」", "「各」", "「それぞれ」", "「漏れなく」", "「全件」"):
        assert kw in txt
    assert "親子二段の網羅要求" in txt
    assert "まず親項目 X の集合を確定し、件数を明示する" in txt
    assert "欠けている親があれば具体的に明示する" in txt


def test_agents_md_source_confirmation_required(tmp_path):
    txt = _agents_md(tmp_path, "d")
    assert "グラフ" in txt and "ripgrep" in txt and "直接読" in txt
    assert "根拠の**件数**では判定しない" in txt
    flat = txt.replace("\n  ", "")
    assert "設計書と実装（ソース）の" in flat and "『食い違い』と書く" in flat
    assert "実装に関する主張は必ず自分でソース" not in txt


def test_source_verification_paragraph_switches_wording_by_direct_read():
    direct = codex_agents_md._source_verification_paragraph(True)
    mcp_only = codex_agents_md._source_verification_paragraph(False)
    assert "直接読んで確認する" in direct
    assert "MCP の読取ツール" in mcp_only and "直接" not in mcp_only
    for txt in (direct, mcp_only):
        assert "採らない" not in txt and "捨てる" not in txt
        assert "グラフ検索・全文検索（ES）が空・不調・未構築のときは、それを理由に回答を止めない" in txt


def test_agents_md_direct_read_false_avoids_direct_read_wording(tmp_path):
    txt = _agents_md(tmp_path, direct_read=False)
    for banned in ("直接開いて", "直接読んで確認する", "直接読む", "investigate-*"):
        assert banned not in txt
    assert "MCP の読取ツール" in txt


@pytest.mark.parametrize("direct_read,layer", [
    (True, None), (True, "docs"), (True, "code"), (False, None), (False, "code"), (False, "both")])
def test_agents_md_requires_source_except_docs_only(tmp_path, direct_read, layer):
    txt = _agents_md(tmp_path, direct_read=direct_read, layer=layer)
    assert "ソースを確認していないため確定できません" not in txt
    assert "根拠の**件数**では判定しない" in txt
    assert "グラフ検索・全文検索（ES）が空・不調・未構築のときは、それを理由に回答を止めない" in txt


def test_agents_md_docs_only_special_case(tmp_path):
    """直読不可かつ資料のみ（layer=docs）だけは、ソース確認を要求せず確定不可の告知＋部分回答を指示する。"""
    txt = _agents_md(tmp_path, "d2", direct_read=False, layer="docs")
    assert "ソースを確認していないため確定できません" in txt
    assert "今回の探す対象は資料のみ" in txt and "部分回答" in txt
    assert "根拠の**件数**では判定しない" in txt
    assert "必ず自分でソースを確認" not in txt


_COMBOS = [(dr, layer) for dr in (True, False) for layer in (None, "docs", "code", "both")]


@pytest.mark.parametrize("direct_read,layer", _COMBOS)
def test_agents_md_discard_wording_removed_and_classification_present(tmp_path, direct_read, layer):
    """全組合せで「採らない」「捨てる」「だけを採る」「採否」が出ず、4 分類の語が出る。"""
    txt = _agents_md(tmp_path, direct_read=direct_read, layer=layer)
    for banned in ("採らない", "捨てる", "だけを採る", "採否"):
        assert banned not in txt
    for term in ("ソース確認済み", "設計書のみ", "設計書とソースが不一致", "未確認"):
        assert term in txt


@pytest.mark.parametrize("output_schema,output_schema_v2", [(False, False), (False, True), (True, False), (True, True)])
def test_agents_md_has_no_investigation_ledger_paragraph(tmp_path, output_schema, output_schema_v2):
    txt = _agents_md(tmp_path, output_schema=output_schema, output_schema_v2=output_schema_v2)
    for banned in ("manifest.json", ".tmp/investigation/", "台帳に無い新しい主張", "割り当てられた item id",
                   "ledger_manifest_set", "ledger_item_put", "ledger_status", "ledger_review_put"):
        assert banned not in txt


# ===== -o 最終メッセージ・AGENTS.md の書込 =====

def test_read_last_message_fallback(tmp_path):
    """無し/空は None、中身は前後空白を除いて返す。symlink は追従せず、メモリ保護の上限超過は読まない。"""
    assert PROC._read_last_message_fallback(tmp_path / "no-such-file.txt") is None
    empty = tmp_path / "empty.txt"
    empty.write_text("   \n\n  ", encoding="utf-8")
    assert PROC._read_last_message_fallback(empty) is None
    ok = tmp_path / "ok.txt"
    ok.write_text("  最終回答のテキストです。\n", encoding="utf-8")
    assert PROC._read_last_message_fallback(ok) == "最終回答のテキストです。"
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET DATA SHOULD NOT LEAK", encoding="utf-8")
    link = tmp_path / "last-message.txt"
    link.symlink_to(secret)
    assert PROC._read_last_message_fallback(link) is None
    big = tmp_path / "big.txt"
    big.write_text("x" * (PROC._LAST_MESSAGE_MAX_BYTES + 1), encoding="utf-8")
    assert PROC._read_last_message_fallback(big) is None


def test_agents_md_written_with_required_phrases_idempotent_and_replaces_symlink(tmp_path):
    d = tmp_path / "a"
    d.mkdir()
    codex_agents_md.write_agents_md(d)
    txt = (d / "AGENTS.md").read_text(encoding="utf-8")
    for phrase in ("KB", "authoring 直下", "推定", "全件", "省略しない", "list_docs", "path_prefix",
                   "どのフォルダを数えたか", "参照した資料"):
        assert phrase in txt, phrase
    for removed in ("推測しない", "出典の列挙は不要", "簡潔に回答", "憶測で回答"):
        assert removed not in txt, removed
    codex_agents_md.write_agents_md(d)
    assert (d / "AGENTS.md").read_text(encoding="utf-8") == txt   # 冪等

    # 既存 AGENTS.md が symlink: 指す先には書かず、AGENTS.md 自体を通常ファイルへ置き換える
    d2 = tmp_path / "b"
    d2.mkdir()
    outside = tmp_path / "outside-target.txt"
    outside.write_text("SHOULD NOT BE OVERWRITTEN", encoding="utf-8")
    (d2 / "AGENTS.md").symlink_to(outside)
    codex_agents_md.write_agents_md(d2)
    assert outside.read_text(encoding="utf-8") == "SHOULD NOT BE OVERWRITTEN"
    assert not (d2 / "AGENTS.md").is_symlink() and "KB" in (d2 / "AGENTS.md").read_text(encoding="utf-8")
    assert not [p.name for p in d2.iterdir() if p.name.startswith(".AGENTS.md.tmp-")]


def test_agents_md_routes_questions_without_requiring_direct_read(tmp_path):
    for direct in (True, False):
        txt = _agents_md(tmp_path, str(direct), direct_read=direct)
        assert ".agents/skills/" in txt and "/SKILL.md" in txt
        assert ".agents/skill-index.md" in txt and "組み合わせ" in txt
        assert "見直し" in txt and "別の手順" in txt and "根拠は再利用" in txt
        assert ".tmp/capabilities.json" in txt
        assert "CP932" in txt and "EUC-JP" in txt and "動的参照" in txt
        if not direct:
            assert "シェルやスクリプトで原本・派生ファイルを開かない" in txt
            assert "iconv" not in txt and "Python" not in txt


# ===== プロンプト（_prompt_mcp） =====

def test_prompts_slimmed_and_retain_defense_in_depth_and_wording_contract(tmp_path):
    """スタイル系・一覧の規則・調査スキルの案内は AGENTS.md のみ。containment／grounding は AGENTS.md が fail-open のため
    プロンプトにも短縮形を残す。「簡潔に回答」等は撤去し、AGENTS.md は「推定」「全件」「省略しない」を含む。"""
    from sherpa.providers import prompts as S
    p = A.CodexProvider()
    q = "消費税率を変えたい"
    mcp = p._prompt_mcp(q, "impact", "v1")
    mcp_no_direct = p._prompt_mcp(q, "impact", "v1", direct_read=False)
    for removed in ("出典の列挙は不要", "簡潔（2〜4文）"):
        assert removed not in mcp
    assert q in mcp
    assert "graph_neighbors" in mcp

    assert "原本は直接読んでよい" in mcp and "秘匿名のファイル" in mcp
    assert "確定した事実と推定は分けて書く" in mcp
    assert "一覧を求められたら該当する全件を各項目のパス付きで列挙する" not in mcp
    assert "今回は原本の直接読み取りは使えない" in mcp_no_direct
    assert "資料の本文は MCP のツールで読む" in mcp_no_direct
    assert "確定した事実と推定は分けて書く" in mcp_no_direct

    assert "investigate-" not in mcp and "investigate-" not in mcp_no_direct

    agents_md_txt = _agents_md(tmp_path)
    assert "一覧を求められたら該当する全件を各項目の" in agents_md_txt and "investigate-" in agents_md_txt
    for text, name in ((agents_md_txt, "AGENTS.md"), (mcp, "_prompt_mcp"),
                       (S.ANSWER_POLICY, "ANSWER_POLICY")):
        for phrase in ("簡潔に回答", "出典の列挙は不要", "推測しない", "結論・理由・補足", "不明は不明と"):
            assert phrase not in text, (name, phrase)
    for phrase in ("推定", "全件", "省略しない"):
        assert phrase in agents_md_txt, phrase
    assert "推定" in S.ANSWER_POLICY


def test_prompt_mcp_layer_guidance_only_when_restricted():
    """層は Codex に強制しない: 限定されたターンだけ「優先して見る」案内を足す（禁止ではない）。"""
    p = A.CodexProvider()
    docs, code = p._prompt_mcp("q", "qa", "v1", layer="docs"), p._prompt_mcp("q", "qa", "v1", layer="code")
    assert "資料を優先して見る" in docs and "ソースを優先して見る" in code
    assert "根拠に使わない" not in docs and "根拠に使わない" not in code
    assert "優先して見る" not in p._prompt_mcp("q", "qa", "v1")
