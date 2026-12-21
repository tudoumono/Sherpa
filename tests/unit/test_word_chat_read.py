"""Word の変換済み本文が欠けた場合の原本確認と範囲制限。"""
from sherpa import scope_sel, tool_dispatch as TD, worlds as worlds_mod


def test_word_original_available_when_derived_text_is_missing(monkeypatch, tmp_path):
    import docx

    world = "sample-document"
    wd = tmp_path / "documents"
    wd.mkdir()
    monkeypatch.setattr(worlds_mod, "world_dir", lambda w: wd)
    monkeypatch.setattr(worlds_mod, "archives_dir", lambda w: None)
    rel = "資料/例.docx"
    (wd / "資料").mkdir()
    original = docx.Document()
    original.add_paragraph("架空の文書")
    original.save(wd / rel)
    monkeypatch.setattr(worlds_mod, "derived_rag_dir", lambda w: tmp_path / "rag")
    monkeypatch.setattr(worlds_mod, "derived_md_dir", lambda w: tmp_path / "md")
    for tool in ("read_doc", "doc_outline"):
        result, docs, *_ = TD.run_tool(tool, {"doc_id": rel}, world, ["資料"])
        assert docs == {rel} and result["read_source"] == "original"
        if tool == "read_doc":
            assert "架空の文書" in result["text"]
        for scope, layer in (([], None), (["他"], None), (scope_sel.ALL, "code")):
            denied, *_ = TD.run_tool(tool, {"doc_id": rel}, world, scope, layer=layer)
            assert "error" in denied and "notice" not in denied
    result, docs, *_ = TD.run_tool("docx_paragraphs", {"doc_id": rel}, world, ["資料"])
    assert docs == {rel} and result["paragraphs"][0]["text"] == "架空の文書"
