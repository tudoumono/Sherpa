"""Codex の直読範囲・秘匿ファイルと個人ファイルの分離。"""
from __future__ import annotations

import inspect
import pathlib
from unittest.mock import patch

import pytest
from _codex_workspace_authoring import (
    _codex_cli_present,
    _unit_compat_env,
)

from sherpa import agents as A
from sherpa import scope_sel
from sherpa.providers import base as BASE
from sherpa.providers.codex import sandbox as SB

# ===== 範囲（scope）・直読 root・秘匿列挙 =====

def test_scope_deny_entries_denies_siblings_off_the_scope_path(tmp_path):
    """範囲は「経路上にない兄弟の deny」で表す（親の deny が子の read に勝つため）。親子で選んだ scope は親だけが効く。"""
    kb = tmp_path / "kb"
    (kb / "A" / "sub" / "deep").mkdir(parents=True)
    (kb / "A" / "other").mkdir()
    (kb / "B").mkdir()
    (kb / "top.txt").write_text("x")
    (kb / "A" / "sub" / "s.txt").write_text("x")
    deny = SB._scope_deny_entries([str(kb)], ["A/sub"])
    assert set(deny) == {str(kb.resolve() / "B"), str(kb.resolve() / "top.txt"), str(kb.resolve() / "A" / "other")}

    kb2 = tmp_path / "kb2"
    (kb2 / "A" / "sub").mkdir(parents=True)
    (kb2 / "A" / "other").mkdir()
    (kb2 / "B").mkdir()
    assert SB._scope_deny_entries([str(kb2)], ["A", "A/sub"]) == [str(kb2.resolve() / "B")]


def test_scope_deny_entries_denies_root_when_scope_absent_and_skips_symlinks(tmp_path):
    """root 配下に無い scope は root ごと deny。`..`／symlink 脱出は無視。兄弟が symlink なら deny に書かない。"""
    kb = tmp_path / "kb"
    (kb / "A").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (kb / "escape").symlink_to(outside)
    (kb / "link_sibling").symlink_to(kb / "A")
    assert SB._scope_deny_entries([str(kb)], ["escape"]) == [str(kb.resolve())]
    assert SB._scope_deny_entries([str(kb)], ["../outside"]) == [str(kb.resolve())]
    assert SB._scope_deny_entries([str(kb)], ["A"]) == []
    assert SB._scope_deny_entries([str(kb)], scope_sel.ALL) == []                  # 全体は deny なし
    assert SB._scope_deny_entries([str(kb)], None) == [str(kb.resolve())]          # 未選択は root ごと deny


def test_scope_deny_entries_max_entries_raises(tmp_path):
    kb = tmp_path / "kb"
    (kb / "A").mkdir(parents=True)
    for i in range(5):
        (kb / f"f{i}.txt").write_text("x")
    with pytest.raises(RuntimeError, match="scope_enum_failed:max_entries_exceeded"):
        SB._scope_deny_entries([str(kb)], ["A"], max_entries=3)


def test_direct_read_roots_returns_base_roots(monkeypatch, tmp_path):
    from sherpa import worlds as W
    kb = tmp_path / "kb"
    kb.mkdir()
    md = tmp_path / "derived" / "md"
    md.mkdir(parents=True)
    monkeypatch.setattr(W, "_fixtures", lambda: False)
    monkeypatch.setattr(W, "world_dir", lambda w: kb)
    monkeypatch.setattr(W, "derived_md_dir", lambda w: md)
    monkeypatch.setattr(W, "derived_rag_dir", lambda w: tmp_path / "no-rag")
    roots = SB._direct_read_roots("test")
    assert str(kb.resolve()) in roots and str(md.resolve()) in roots
    monkeypatch.setattr(W, "derived_md_dir", lambda w: tmp_path / "no-md")
    assert SB._direct_read_roots("test") == [str(kb.resolve())]


def test_enumerate_sensitive_detects_known_patterns(tmp_path):
    """秘匿名（環境ファイル・鍵・認証情報・証明書）を検出する（判定は `text_kind.is_sensitive` に一本化）。"""
    root = tmp_path / "root"
    root.mkdir()
    (root / ".env").write_text("SECRET=1")
    (root / "id_rsa").write_text("---")
    (root / "sub").mkdir()
    (root / "sub" / "credentials.json").write_text("{}")
    (root / "sub" / "x.pem").write_text("---")
    (root / "normal.txt").write_text("ok")
    names = {pathlib.Path(h).name for h in SB._enumerate_sensitive([str(root)])}
    assert names == {".env", "id_rsa", "credentials.json", "x.pem"}


def test_enumerate_sensitive_symlink_denies_target_inside_roots_only(tmp_path):
    """秘匿名の symlink は symlink 自体を deny せず、実体が root 配下の通常ファイルなら実体を deny・root 外や dangling は書かない。"""
    root = tmp_path / "root"
    root.mkdir()
    inside = root / "notes.txt"
    inside.write_text("secret")
    (root / ".env").symlink_to(inside)
    outside = tmp_path / "real_secret.txt"
    outside.write_text("x")
    (root / "id_rsa").symlink_to(outside)
    (root / "credentials.json").symlink_to(tmp_path / "missing")
    assert SB._enumerate_sensitive([str(root)]) == [str(inside.resolve())]


def test_enumerate_sensitive_dedupes_overlapping_roots_and_recurses_venv_like(tmp_path):
    root = tmp_path / "A"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / ".env").write_text("x")
    assert SB._enumerate_sensitive([str(root), str(root / "sub")]) == [str((root / "sub" / ".env").resolve())]
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / ".env").write_text("SECRET")
    (venv / "bin" / ".env").write_text("SECRET-deep")
    assert set(SB._enumerate_sensitive([str(venv)])) == {
        str((venv / ".env").resolve()), str((venv / "bin" / ".env").resolve())}


def test_enumerate_sensitive_does_not_follow_symlinked_dirs(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".env").write_text("SECRET")
    (root / "link").symlink_to(outside)
    assert SB._enumerate_sensitive([str(root)]) == []


@pytest.mark.parametrize("limit,names", [("max_hits", [f"{i}.pem" for i in range(5)]),
                                        ("max_files", [f"file{i}.txt" for i in range(5)])])
def test_enumerate_sensitive_limit_exceeded_raises(tmp_path, limit, names):
    """秘匿件数・走査ファイル数の上限超過は RuntimeError（fail-closed）。"""
    root = tmp_path / "root"
    root.mkdir()
    for n in names:
        (root / n).write_text("x")
    with pytest.raises(RuntimeError):
        SB._enumerate_sensitive([str(root)], **{limit: 2})


def test_enumerate_sensitive_permission_error_raises(monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()

    def _boom_walk(top, *a, **k):
        onerror = k.get("onerror")
        if onerror:
            onerror(PermissionError("no access (test)"))
        return iter(())

    monkeypatch.setattr(SB.os, "walk", _boom_walk)
    with pytest.raises(RuntimeError):
        SB._enumerate_sensitive([str(root)])


def test_prune_deny_paths_drops_symlink_missing_nested_and_outside(tmp_path):
    """deny 行の整形: symlink・不在・deny 済み配下・read root 外は落とし、重複は 1 つ、read root 自体の deny は残す。"""
    root = tmp_path / "kb"
    (root / "other").mkdir(parents=True)
    (root / "other" / "o.txt").write_text("x")
    (root / "a.txt").write_text("x")
    (root / "ln").symlink_to(root / "a.txt")
    outside = tmp_path / "outside"
    outside.mkdir()
    deny = [str(root / "other" / "o.txt"), str(root / "other"), str(root / "a.txt"), str(root / "a.txt"),
            str(root / "ln"), str(root / "missing"), str(outside), str(root)]
    assert SB._prune_deny_paths(deny, [str(root)]) == [str(root.resolve())]
    assert SB._prune_deny_paths(deny[:-1], [str(root)]) == [
        str((root / "a.txt").resolve()), str((root / "other").resolve())]


# ===== 個人ファイル（workspace）の grep・事実化・フラグ =====

def _personal_files(tmp_path, uid: str, files: dict) -> None:
    d = tmp_path / uid / "workspace" / "files"
    d.mkdir(parents=True)
    for name, text in files.items():
        (d / name).write_text(text, encoding="utf-8")


def test_personal_grep_hits_own_file_sensitive_skipped_and_code_extension(tmp_path):
    """本人の workspace/files/ のヒットを返す。秘匿名は検索可能な拡張子でも出さず、コード拡張子も層と無関係にヒットする。"""
    from sherpa.chat_service import _personal_grep_hits
    _personal_files(tmp_path, "u_own", {"mytax.txt": "TAX_RATE=0.10\nshohizei\n"})
    with patch("sherpa.store.live_workspace_rel_paths", return_value={"mytax.txt"}):
        hits = _personal_grep_hits("u_own", "TAX_RATE", str(tmp_path))
    assert hits and hits[0]["rel_path"] == "mytax.txt"
    assert "TAX_RATE" in hits[0]["text"] and hits[0]["source"] == "個人ファイル内ヒット"

    _personal_files(tmp_path, "u_sens", {"credentials.csv": "API_TOKEN,abc\n", "memo.csv": "API_TOKEN,memo\n"})
    with patch("sherpa.store.live_workspace_rel_paths", return_value={"credentials.csv", "memo.csv"}):
        hits = _personal_grep_hits("u_sens", "API_TOKEN", str(tmp_path))
    assert [h["rel_path"] for h in hits] == ["memo.csv"]

    _personal_files(tmp_path, "u_code", {"MYPROG.cbl": "TAX_RATE=0.10\n"})
    with patch("sherpa.store.live_workspace_rel_paths", return_value={"MYPROG.cbl"}):
        hits = _personal_grep_hits("u_code", "TAX_RATE", str(tmp_path))
    assert hits and hits[0]["rel_path"] == "MYPROG.cbl"


def test_personal_grep_hits_cross_user_isolation(tmp_path):
    """user_a のファイルは user_b の grep に出ない（越境不可）。"""
    from sherpa.chat_service import _personal_grep_hits
    _personal_files(tmp_path, "user_a_iso", {"secret_a.txt": "SUPER_SECRET_A"})
    (tmp_path / "user_b_iso" / "workspace" / "files").mkdir(parents=True)
    with patch("sherpa.store.live_workspace_rel_paths", return_value=set()):
        assert _personal_grep_hits("user_b_iso", "SUPER_SECRET_A", str(tmp_path)) == []


def test_personal_facts_and_citations_composition():
    from sherpa.chat_service import _personal_citations, _personal_facts
    hit = {"rel_path": "myfile.txt", "line": 3, "text": "TAX=10", "match": "TAX", "source": "個人ファイル内ヒット"}
    facts = _personal_facts([hit], "TAX")
    assert "個人ファイル内ヒット" in facts and "myfile.txt" in facts

    cites = _personal_citations([
        {"rel_path": "a.txt", "line": 1, "text": "foo", "match": "foo", "source": "個人ファイル内ヒット"},
        {"rel_path": "a.txt", "line": 5, "text": "foo2", "match": "foo", "source": "個人ファイル内ヒット"},
        {"rel_path": "b.md", "line": 2, "text": "bar", "match": "bar", "source": "個人ファイル内ヒット"}])
    assert len(cites) == 2
    assert all(c["source"] == "個人ファイル内ヒット" for c in cites)
    assert {c["doc_id"] for c in cites} == {"a.txt", "b.md"}


def test_personal_scope_invariants_by_source():
    """個人ヒットは ES/グラフに入れず（台帳基準）、層フィルタを受け取らず、personal=OFF では呼ばれない。"""
    from sherpa import chat_service
    grep_src = inspect.getsource(chat_service._personal_grep_hits)
    assert "es_index" not in grep_src and "world_graph" not in grep_src
    assert "live_workspace_rel_paths" in grep_src
    assert "layer" not in inspect.signature(chat_service._personal_grep_hits).parameters
    assert "layer" not in grep_src
    stream_src = inspect.getsource(chat_service.stream_message)
    ctx_src = inspect.getsource(chat_service._build_turn_ctx)
    assert "if personal:" in stream_src and "if personal and not personal_only and presearch:" in ctx_src
    assert "personal_hits: list[dict] = []" in ctx_src


def test_personal_workspace_flag_wiring_by_source():
    """個人由来フラグ: stream_message が codex_wrote_files で _used_personal を立て、
    フラグはアシスタント保存（2 回目の add_message）より先に立てる。"""
    from sherpa import chat_service, store
    store_src = inspect.getsource(store.set_contains_personal_workspace)
    assert "contains_personal_workspace=TRUE" in store_src
    from sherpa import chat_finish
    assert "codex_wrote_files" in inspect.getsource(chat_finish.resolve_used_personal)
    src = inspect.getsource(chat_service._persist_result)
    assert "resolve_used_personal" in src and "set_contains_personal_workspace" in src
    assert 0 <= src.find("set_contains_personal_workspace") < src.find("add_message")
    # Codex を起動せず定型文で終えるターンでも、個人ファイルの事実は回答 env の個人由来の印（`_personal_facts`）として運ばれる。
    class _Plain:
        label = "test"

    ctx = A.Ctx(message="こんにちは", world="w", route=lambda m: {"lens": "chat"},
                personal_facts="個人ヒット")
    res = [e for e in BASE._refuse_run(_Plain(), ctx, "本文") if e.get("type") == "_result"][0]
    assert res["env"]["_personal_facts"] == "個人ヒット" and res["env"]["headline"] == "本文"
