"""Codex への指示: 続きが取れる打ち切りと取れない打ち切りの書き分け。"""
from __future__ import annotations

import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
from sherpa import agents, codex_agents_md   # noqa: E402

_PAGED = ("graph_neighbors", "folders_truncated")


def test_paged_tools_are_not_listed_as_having_no_way_to_continue(tmp_path):
    d = tmp_path / "authoring"
    d.mkdir()
    codex_agents_md.write_agents_md(d)
    md = (d / "AGENTS.md").read_text(encoding="utf-8")
    for text in (md,):
        head, _, tail = text.partition("取得する手段が無い打ち切り")
        no_continue = tail.split("。")[0]
        assert not any(name in no_continue for name in _PAGED)
        assert "es_search" in no_continue
        assert "next_offset" in text and all(name in text for name in _PAGED)


def test_text_only_model_is_not_told_to_check_page_images(tmp_path):
    """画像を読めない構成では「ページ画像を開いて確かめる」と指示せず、画像にしか無い根拠は確かめられないと回答に書かせる。読める構成は従来どおり。"""
    from sherpa import codex_agents_md as M, image_input
    M.write_agents_md(tmp_path, image_input=False)
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "view_image" not in text and "pdf_page_image" not in text and "確かめられなかったと回答に書く" in text
    M.write_agents_md(tmp_path)
    assert "tools.view_image(" in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert image_input.codex_image_input({}, ollama=True) is False and image_input.codex_image_input({}, ollama=False) is True
    assert image_input.codex_image_input({"codex_image_input": {"ollama": True}}, ollama=True) is True
    assert image_input.codex_image_input({"codex_image_input": {"ollama": "yes"}}, ollama=True) is False


def test_ollama_plan_path_is_relative_to_run_dir(tmp_path):
    """Codex(Ollama) の AGENTS.md は計画書の場所を作業フォルダの中と分かる形で書き、既定は従来の書き方のまま。"""
    def agents_md(name, **kw):
        d = tmp_path / name
        d.mkdir()
        codex_agents_md.write_agents_md(d, output_schema=True, output_schema_v2=True,
                                        ledger_style="plan_main", **kw)
        return (d / "AGENTS.md").read_text(encoding="utf-8")
    ollama = agents_md("ollama", ollama=True)
    assert "`./.tmp/investigation/plan.md`" in ollama and "`/tmp` ではない" in ollama
    default = agents_md("default")
    assert default == agents_md("openai", ollama=False)
    assert "`.tmp/investigation/plan.md` を apply_patch" in default


def test_restricted_read_rules_cover_claims_and_plan(tmp_path):
    for layer in ("docs", "code"):
        codex_agents_md.write_agents_md(tmp_path, direct_read=False, layer=layer, output_schema=True,
                                        output_schema_v2=True, ledger_style="plan_main", late_schema=True)
        text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
        assert "原本は直接読んでよい" not in text and "Python" not in text
        assert "設計書とソースの両方から" not in text and "設計書も可能な限り" not in text
        assert "`reconciliation` は空配列" in text and "## 見直し" in text
        if layer == "docs":
            assert "要: spec_doc" in text and "要: source" not in text
            assert "`source` を含めない" in text and "ソースの該当行を開いて" not in text
        else:
            assert "要: source" in text and "spec_doc" not in text
            assert "ソースの該当行を開いて" in text


def test_review_uses_only_tools_for_the_selected_layer(tmp_path):
    for layer in ("docs", "code", "both"):
        codex_agents_md.write_agents_md(tmp_path, direct_read=False, layer=layer)
        text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
        assert "反証" in text and "原本" in text
        assert ("graph_neighbors" in text) == (layer == "both")
        assert "graph_impact" not in text and "graph_resolve" not in text
        assert ("依存関係が結論を左右" in text) == (layer != "docs")
        for term in ("es_search", "障害報告", "pptx_slides", "pdf_pages", "識別子で見つかっても",
                     "業務上の動作と症状", "同名候補で埋まれば対象の path_prefix", "mode_used"):
            assert (term in text) == (layer != "code")


def test_investigation_reuses_only_verified_passages(tmp_path):
    for local in (True, False):
        codex_agents_md.write_agents_md(tmp_path, ollama=local, output_schema=True, output_schema_v2=True,
                                        ledger_style="plan_main")
        text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
        for term in ("同名・類似資料・旧版", "適用日", "共通の識別子", "双方の原本", "検索ヒットだけでは済にしない",
                     "同じ原本・位置の根拠は再利用", "不足・変更・矛盾がある箇所だけ再取得"):
            assert term in text


def test_plan_separates_source_and_document_refs(tmp_path):
    for layer in ("docs", "code", "both"):
        codex_agents_md.write_agents_md(tmp_path, direct_read=False, layer=layer,
                                        output_schema=True, output_schema_v2=True, ledger_style="plan_main")
        rules = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
        assert "原本ごとに1行" in rules
        assert ("要: source,spec_doc" in rules) == (layer == "both")
