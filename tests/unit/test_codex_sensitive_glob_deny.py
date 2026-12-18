"""Codex の直読の設定が、設定を書いた後に資料フォルダへ置かれた秘匿ファイルも読ませないこと。

秘匿の判定（`text_kind.is_sensitive`）と同じデータから作った glob の deny を、読む root ごとに書く。
外部境界は本物の Codex のサンドボックスだけ（モデルは呼ばない）。
"""
from __future__ import annotations

import fnmatch
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from sherpa import path_rules
from sherpa.ingest import text_kind
from sherpa.providers.codex import sandbox as SB

_SENSITIVE = [".env", ".ENV", ".env.local", ".Env.Prod", ".netrc", ".npmrc", ".git-credentials", "id_rsa",
              "ID_RSA.pub", "credentials", "Credentials.xlsx", "CREDENTIALS-late.txt", "server.pem", "SERVER.PEM",
              "a.key", "b.ppk", "c.env"]
_PLAIN = ["doc.txt", "environment.md", "readme.md", "key.txt", "prog.cbl", "pem.md"]


def _profile(cfg: str) -> dict:
    return tomllib.loads(cfg)["permissions"]["sherpa-authoring"]["filesystem"]


def _globs_for(fs: dict, root: str) -> list[str]:
    head = root + "/**/"
    return [k[len(head):] for k, v in fs.items() if v == "deny" and k.startswith(head)]


def test_glob_deny_lines_cover_every_sensitive_name_for_each_source_root(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setattr(SB, "_venv_root", lambda: Path("/fake/venv"))
    kb, md, rag, archives = (str(tmp_path / "kb"), str(tmp_path / "derived/test/md"),
                             str(tmp_path / "derived/test/rag"), str(tmp_path / "derived/test/archives"))
    SB._write_codex_authoring_config(tmp_path / "ch", [kb], "low", False, "test", None,   # どれも存在しない（glob の行は実在を見ずに書く）
                                     direct_read_roots=[kb, md, rag, archives], sensitive_deny=[], link_auth=False)
    fs = _profile((tmp_path / "ch" / "config.toml").read_text())
    for root in (kb, archives):
        assert fs[root] == "read"
        globs = _globs_for(fs, root)
        for name in _SENSITIVE:
            assert text_kind.is_sensitive(name, Path(name).suffix.lower()), name
            assert any(fnmatch.fnmatchcase(name, g) for g in globs), (root, name)
        for name in _PLAIN:
            assert not text_kind.is_sensitive(name, Path(name).suffix.lower()), name
            assert not any(fnmatch.fnmatchcase(name, g) for g in globs), (root, name)
    for root in (md, rag, "/fake/venv"):   # 派生の置き場と Python の実行環境は、コマンドごとに走査させない
        assert fs[root] == "read"
        assert not [k for k in fs if k.startswith(root + "/")], root


def test_glob_deny_lines_cover_the_whole_root_even_when_a_scope_is_selected(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setattr(SB, "_venv_root", lambda: None)
    kb = (tmp_path / "kb").resolve()
    for d in ("A/B/deep", "A/C", "D/E"):
        (kb / d).mkdir(parents=True)
    archives = (tmp_path / "derived/test/archives").resolve()
    (archives / "D/E").mkdir(parents=True)
    roots = [str(kb), str(archives)]
    scope = ["A/B", "A/B/deep", "D/E"]
    deny = SB._scope_deny_entries(roots, path_rules.EMPTY.extend_scope(scope))
    assert str(kb / "A/C") in deny and str(archives) not in deny   # 範囲外の兄弟は 1 件ずつ deny
    SB._write_codex_authoring_config(tmp_path / "ch", [str(kb)], "low", False, "test", scope,
                                     direct_read_roots=roots, sensitive_deny=deny, rules=path_rules.EMPTY,
                                     link_auth=False)
    fs = _profile((tmp_path / "ch" / "config.toml").read_text())
    bases = {k.split("/**/")[0] for k, v in fs.items() if v == "deny" and "/**/" in k}
    assert bases == {str(kb), str(archives)}
    assert len(_globs_for(fs, str(kb))) == len(SB._sensitive_name_globs())


def test_root_outside_the_scope_gets_no_glob_deny_lines(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setattr(SB, "_venv_root", lambda: None)
    kb = (tmp_path / "kb").resolve()
    (kb / "A").mkdir(parents=True)
    archives = (tmp_path / "derived/test/archives").resolve()
    archives.mkdir(parents=True)
    roots = [str(kb), str(archives)]
    deny = SB._scope_deny_entries(roots, ["A"])
    assert str(archives) in deny                                   # 範囲が無い root は root ごと deny
    SB._write_codex_authoring_config(tmp_path / "ch", [str(kb)], "low", False, "test", ["A"],
                                     direct_read_roots=roots, sensitive_deny=deny, rules=path_rules.EMPTY,
                                     link_auth=False)
    fs = _profile((tmp_path / "ch" / "config.toml").read_text())
    assert fs[str(archives)] == "deny"
    assert {k.split("/**/")[0] for k, v in fs.items() if "/**/" in k} == {str(kb)}


def test_no_glob_deny_lines_when_direct_read_is_not_allowed(tmp_path):
    SB._write_codex_authoring_config(tmp_path / "ch", [str(tmp_path)], "low", False, "test", None,
                                     direct_read_roots=[], deny_roots=[], link_auth=False)
    fs = _profile((tmp_path / "ch" / "config.toml").read_text())
    assert not any("*" in k for k in fs)


@pytest.mark.parametrize("bad", ["kb[1]", "kb{a,b}", "kb*", "kb?", "kb\\x"])
def test_source_root_that_cannot_be_written_as_a_glob_stops_direct_read(tmp_path, bad):
    root = tmp_path / bad
    root.mkdir()
    with pytest.raises(RuntimeError, match="sensitive_enum_failed:glob_unsafe_root"):
        SB._sensitive_glob_bases([str(root)], [str(root)], "test")


@pytest.mark.parametrize("scope", [["A/B[1]"], ["A/B{a,b}"], ["A", "B/設計書[確定].docx"]])
def test_glob_signs_in_the_selected_scope_do_not_stop_direct_read(tmp_path, scope):
    root = (tmp_path / "kb").resolve()
    (root / "A" / "B[1]").mkdir(parents=True)
    (root / "A" / "B{a,b}").mkdir()
    (root / "B").mkdir()
    (root / "B" / "設計書[確定].docx").write_text("x")
    assert SB._sensitive_glob_bases([str(root)], [str(root)], "test") == [str(root)]


@pytest.mark.parametrize("name", ["v{1}", "v\\1"])
def test_glob_signs_in_the_python_env_path_do_not_stop_direct_read(tmp_path, name):
    root, venv = tmp_path / "kb", tmp_path / name / ".venv"
    root.mkdir()
    venv.mkdir(parents=True)
    (venv / ".env").write_text("x")
    assert SB._enumerate_sensitive([str(root), str(venv)]) == [str((venv / ".env").resolve())]


@pytest.mark.parametrize("name", ["v[1]", "v*", "v?"])
def test_read_root_that_codex_cannot_take_as_a_read_line_stops_direct_read(tmp_path, name):
    venv = tmp_path / name / ".venv"
    venv.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="sensitive_enum_failed:read_unsafe_root"):
        SB._enumerate_sensitive([str(venv)])


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("codex") is None, reason="codex CLI が無い")
def test_codex_sandbox_denies_sensitive_files_placed_after_the_config(tmp_path):
    root = (tmp_path / "kb").resolve()
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "doc.txt").write_text("PLAIN-BODY\n")
    cwd = (tmp_path / "run").resolve()
    (cwd / ".tmp").mkdir(parents=True)
    codex_home = (tmp_path / "ch").resolve()
    SB._write_codex_authoring_config(codex_home, [str(root)], "low", False, "test", None,
                                     direct_read_roots=[str(root)],
                                     sensitive_deny=SB._enumerate_sensitive([str(root)]), link_auth=False)
    late = {root / "sub" / "credentials.txt": "SECRET-CRED\n", root / "new" / ".env": "SECRET-ENV\n",
            root / "sub" / "Server.PEM": "SECRET-PEM\n"}
    for p, body in late.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    env = SB._codex_clean_env(codex_home, cwd / ".tmp")

    def cat(p: Path) -> subprocess.CompletedProcess:
        return subprocess.run(["codex", "sandbox", "-P", "sherpa-authoring", "-C", str(cwd), "--", "cat", str(p)],
                              env=env, cwd=cwd, capture_output=True, text=True, timeout=60)

    control = cat(root / "sub" / "doc.txt")
    assert control.returncode == 0 and "PLAIN-BODY" in control.stdout, control.stderr
    for p in late:
        r = cat(p)
        assert r.returncode != 0 and "SECRET" not in r.stdout, (p.name, r.returncode, r.stdout)


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("codex") is None, reason="codex CLI が無い")
def test_codex_sandbox_denies_late_sensitive_files_inside_and_outside_the_selected_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    root = (tmp_path / "kb").resolve()
    (root / "A" / "B").mkdir(parents=True)
    (root / "C").mkdir()
    (root / "A" / "B" / "doc.txt").write_text("PLAIN-BODY\n")
    (root / "C" / "other.txt").write_text("OUT-OF-SCOPE\n")
    cwd = (tmp_path / "run").resolve()
    (cwd / ".tmp").mkdir(parents=True)
    codex_home = (tmp_path / "ch").resolve()
    deny = SB._scope_deny_entries([str(root)], ["A/B"]) + SB._enumerate_sensitive([str(root)])
    SB._write_codex_authoring_config(codex_home, [str(root)], "low", False, "test", ["A/B"],
                                     direct_read_roots=[str(root)], sensitive_deny=deny, rules=path_rules.EMPTY,
                                     link_auth=False)
    late = {root / "A" / "B" / "credentials.txt": "SECRET-CRED\n", root / "A" / "B" / "new" / ".env": "SECRET-ENV\n",
            root / "A" / ".env": "SECRET-CHAIN\n", root / "server.pem": "SECRET-ROOT\n",
            root / "D" / "credentials.txt": "SECRET-NEWDIR\n"}
    for p, body in late.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    env = SB._codex_clean_env(codex_home, cwd / ".tmp")

    def cat(p: Path) -> subprocess.CompletedProcess:
        return subprocess.run(["codex", "sandbox", "-P", "sherpa-authoring", "-C", str(cwd), "--", "cat", str(p)],
                              env=env, cwd=cwd, capture_output=True, text=True, timeout=60)

    control = cat(root / "A" / "B" / "doc.txt")
    assert control.returncode == 0 and "PLAIN-BODY" in control.stdout, control.stderr
    outside = cat(root / "C" / "other.txt")
    assert outside.returncode != 0 and "OUT-OF-SCOPE" not in outside.stdout
    for p in late:
        r = cat(p)
        assert r.returncode != 0 and "SECRET" not in r.stdout, (p.name, r.returncode, r.stdout)
