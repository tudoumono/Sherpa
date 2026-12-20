"""資料の比較（`compare_documents`）の差分に、秘密の中身が出ないこと。"""
from __future__ import annotations

import os
from sherpa import scope_sel

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from sherpa import compare_docs, worlds  # noqa: E402

_WORLD = "compare-redact-test"
_BODY = ["MIIEowIBAAKCAQEA" + f"{i:02d}" + "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUV0123456789" for i in range(20)]


def _key(changed_line: int | None) -> str:
    body = list(_BODY)
    if changed_line is not None:
        body[changed_line] = body[changed_line][:-6] + "ZZZZZZ"
    return "\n".join(["-----BEGIN RSA PRIVATE KEY-----", *body, "-----END RSA PRIVATE KEY-----"])


def _put(monkeypatch, tmp_path, left: str, right: str) -> None:
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    root = worlds.derived_rag_dir(_WORLD)
    for gen, text in (("4期", left), ("5期", right)):
        p = root / gen / "鍵メモ.docx.rag.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def test_a_diff_inside_a_key_block_does_not_show_the_key_body(monkeypatch, tmp_path):
    head = "# 接続の設定\n\n本文の 1 行目\n"
    _put(monkeypatch, tmp_path, head + _key(None) + "\n末尾\n", head + _key(10) + "\n末尾\n")
    result = compare_docs.compare(_WORLD, {"left_doc_id": "4期/鍵メモ.docx", "right_doc_id": "5期/鍵メモ.docx"}, scope_paths=scope_sel.ALL)
    assert result["status"] == "comparable"
    assert "MIIEowIBAAKCAQEA" not in result["diff"] and "ZZZZZZ" not in result["diff"]
    assert result["notices"] == [compare_docs._REDACTED_ONLY_NOTICE]


def test_a_diff_without_secrets_keeps_line_numbers_and_text(monkeypatch, tmp_path):
    left = "".join(f"行{i}\n" for i in range(30))
    right = left.replace("行15\n", "行15 を変えた\n")
    _put(monkeypatch, tmp_path, left, right)
    result = compare_docs.compare(_WORLD, {"left_doc_id": "4期/鍵メモ.docx", "right_doc_id": "5期/鍵メモ.docx"}, scope_paths=scope_sel.ALL)
    assert "@@ -13,7 +13,7 @@" in result["diff"] and "-行15\n+行15 を変えた" in result["diff"]
    assert result["notices"] == []


def test_the_same_documents_with_a_key_get_no_notice(monkeypatch, tmp_path):
    text = "# 接続の設定\n" + _key(None) + "\n"
    _put(monkeypatch, tmp_path, text, text)
    result = compare_docs.compare(_WORLD, {"left_doc_id": "4期/鍵メモ.docx", "right_doc_id": "5期/鍵メモ.docx"}, scope_paths=scope_sel.ALL)
    assert result["diff"] == "" and result["notices"] == []


def test_identical_prefix_can_hide_a_change_and_the_skill_checks_notices(monkeypatch, tmp_path):
    from sherpa import codex_skills

    head = "共通の冒頭\n"
    monkeypatch.setenv("SHERPA_MCP_PATH_RULES", "{}")
    monkeypatch.setattr(compare_docs, "_RAG_MD_READ_CAP_BYTES", len(head.encode()))
    _put(monkeypatch, tmp_path, head + "上限は10件", head + "上限は20件")
    result = compare_docs.compare(_WORLD, {"left_doc_id": "4期/鍵メモ.docx", "right_doc_id": "5期/鍵メモ.docx"}, scope_paths=scope_sel.ALL)
    assert result["status"] == "comparable" and result["diff"] == ""
    assert sum("冒頭のみ" in note for note in result["notices"]) == 2
    guide = (codex_skills.BASE_SKILLS_DIR / "investigate-compare" / "SKILL.md").read_text(encoding="utf-8")
    assert all(field in guide for field in ("notices", "冒頭", "伏せ字"))
