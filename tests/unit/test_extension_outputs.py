"""チャット拡張が指示した出力だけを作成ファイルとして受け付ける。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sherpa import extension_outputs as outputs
from sherpa.providers.codex.turn_files import register_extension_output


@pytest.fixture
def specs(tmp_path):
    (tmp_path / "schema.json").write_text(json.dumps({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object", "required": ["count"], "properties": {"count": {"type": "integer"}},
    }))
    (tmp_path / "columns.json").write_text('["要点","出典"]', encoding="utf-8")
    folder = tmp_path / "run"
    folder.mkdir()
    return folder, outputs.load_spec(tmp_path, ["json", "csv", "md"])


@pytest.mark.parametrize(("fmt", "text"), [
    ("json", '{"count":2}'), ("csv", '要点,出典\r\n"一,二",資料\r\n'), ("md", "# 要点\n本文"),
])
def test_output_returns_checked_bytes(specs, fmt, text):
    folder, defs = specs
    (folder / ".tmp").mkdir()
    (folder / "AGENTS.md").write_text("指示")
    path = folder / ("result." + fmt)
    path.write_bytes(text.encode())
    name, data = outputs.validated_file(folder, set(), defs[fmt], 512)
    path.write_text("差し替え")
    assert (name, data) == (path, text.encode())


@pytest.mark.parametrize(("fmt", "text"), [
    ("json", "{"), ("json", '{"count":NaN}'), ("json", '{"count":1,"count":2}'),
    ("json", '{"count":"2"}'), ("json", "{}"), ("md", "  \n"), ("md", "abc\x00def"),
    ("csv", "出典,要点\na,b"), ("csv", "要点,出典"), ("csv", "要点,出典\na,b,c"),
    ("csv", "要点,出典\na"), ("csv", "要点,出典\na, =1"), ("csv", "要点,出典\n＋1,a"),
    ("csv", "要点,出典\na,\t2"), ("csv", "要点,出典\n@A,b"), ("csv", "要点,出典\n-2,b"),
])
def test_invalid_payload_is_rejected(specs, fmt, text):
    folder, defs = specs
    (folder / ("test." + fmt)).write_bytes(text.encode())
    with pytest.raises(ValueError):
        outputs.validated_file(folder, set(), defs[fmt], 512)


@pytest.mark.parametrize(("fmt", "filename", "raw"), [
    ("json", "schema.json", '{"type":"unknown"}'),
    ("json", "schema.json", '{"properties":{"x":{"$ref":"https://example.invalid/test"}}}'),
    ("json", "schema.json", '{"$dynamicRef":"#abc"}'),
    ("csv", "columns.json", "[]"), ("csv", "columns.json", '["a","a"]'),
    ("csv", "columns.json", '["=a"]'), ("csv", "columns.json", '["a",1]'),
])
def test_invalid_definition(tmp_path, fmt, filename, raw):
    (tmp_path / filename).write_text(raw)
    with pytest.raises(ValueError):
        outputs.load_spec(tmp_path, [fmt])


def test_links_and_limits(specs, tmp_path):
    folder, defs = specs
    (tmp_path / "columns.json").unlink()
    (tmp_path / "columns.json").symlink_to(tmp_path / "schema.json")
    with pytest.raises(ValueError):
        outputs.load_spec(tmp_path, ["csv"])
    file = folder / "large.md"
    file.write_bytes(b"A" * 300)
    with pytest.raises(ValueError):
        outputs.validated_file(folder, set(), defs["md"], 128)
    with pytest.raises(ValueError):
        outputs.validated_file(folder, set(), defs["csv"], 512)
    (folder / "second.md").write_text("B")
    with pytest.raises(ValueError):
        outputs.validated_file(folder, set(), defs["md"], 512)
    (folder / "second.md").unlink()
    file.unlink()
    file.symlink_to(tmp_path / "schema.json")
    with pytest.raises(ValueError):
        outputs.validated_file(folder, set(), defs["md"], 512)


def test_interrupted_file_is_not_registered(specs):
    folder, defs = specs
    (folder / "result.json").write_text('{"count":1}')
    st = SimpleNamespace(run_dir=folder, answer="完了", _turn_failed=False, _stream_error=False,
                         _codex_stopped_early=False, attempt_returncode=1, _answer_notices=[], codex_created_files=[])
    register_extension_output(SimpleNamespace(stop_event=None), st, {"lens": "author"}, defs["json"])
    assert not st.codex_created_files and st._answer_notices[0][0] == "created_files_failed"


@pytest.mark.parametrize(("fmt", "text"), [
    ("json", '[{"要点":"確認","出典":"example.txt"}]'),
    ("csv", "要点,出典\n確認,example.txt\n"),
    ("md", "# 確認\nexample.txt"),
    ("json", '[{"不足":"未完成"}]'),
])
def test_author_registers_only_valid_files(tmp_path, monkeypatch, fmt, text):
    from pathlib import Path

    from _codex_workspace_authoring import _msg, _PY, _run_fake

    from sherpa import agents, store

    from uuid import uuid4
    uid = "test-output-" + uuid4().hex[:12]
    store.upsert_user(uid, display_name="出力試験", password_hash="x")
    folder = Path(__file__).resolve().parents[2] / "examples/chat-extensions/export-notes"
    provider = agents.CodexProvider()
    provider._extension_output = outputs.load_spec(folder, [fmt])[fmt]
    body = _PY + f"import pathlib\npathlib.Path('export.{fmt}').write_text({text!r}, encoding='utf-8')\n" + _msg("出力済み")
    _, result = _run_fake(tmp_path, monkeypatch, body, uid, lens="author", prov=provider)
    files = list((tmp_path / f"users/{uid}/workspace/files").glob("*"))
    if "不足" in text:
        assert not files and not result.get("created_files")
        assert result["completion"] == "failed"
        assert "配列の1件目" in result["headline"] and "必須項目" in result["headline"]
        assert "出力済み" not in result["headline"] and "不足" not in result["headline"]
    else:
        assert len(files) == 1 and files[0].read_bytes() == text.encode()
        assert result["created_files"][0]["name"] == files[0].name


@pytest.mark.parametrize("number", ["1.00000000000000001", "1e-400"])
def test_invalid_numbers_do_not_round_to_integers(specs, number):
    folder, definitions = specs
    (folder / "data.json").write_text('{"count":' + number + '}')
    with pytest.raises(ValueError):
        outputs.validated_file(folder, set(), definitions["json"], 512)


def test_failed_attempt_file_is_not_registered_on_retry(specs):
    folder, definitions = specs
    file = folder / "result.md"
    file.write_text("下書き")
    outputs.isolate_failed_attempt(folder, set())
    with pytest.raises(ValueError):
        outputs.validated_file(folder, set(), definitions["md"], 512)
    file.write_text("完成")
    assert outputs.validated_file(folder, set(), definitions["md"], 512)[1] == "完成".encode()


def test_exponent_retains_integer_precision():
    schema = {"type": "integer", "maximum": 10**23 - 1}
    with pytest.raises(outputs.OutputError, match="数値が上限"):
        outputs._validate(b"1e23", {"format": "json", "schema": schema})
    schema["maximum"] = 10**23
    outputs._validate(b"1e23", {"format": "json", "schema": schema})


@pytest.mark.parametrize(("files", "reason"), [
    ({}, "作成されませんでした"),
    ({"a.json": b"{}", "b.json": b"{}"}, "複数"),
    ({"private.txt": b"{}"}, "拡張子"),
    ({"a.json": b'{"x":"a\x00b"}'}, "1行目の8列目"),
    ({"a.json": b" " * 129}, "容量"),
    ({"a.json": b""}, "空"),
    ({"a.json": b"\xff"}, "UTF-8"),
    ({"a.json": b'{\n"private":}'}, "2行目の11列目"),
    ({"a.json": b'{"private":1,"private":2}'}, "重複"),
    ({"a.json": b'{"count":"private"}'}, "値の種類"),
    ({"a.json": b'{"private":"value"}'}, "必須項目"),
])
def test_output_errors_do_not_expose_data(specs, files, reason):
    folder, defs = specs
    for name, data in files.items():
        (folder / name).write_bytes(data)
    with pytest.raises(outputs.OutputError, match=reason) as caught:
        outputs.validated_file(folder, set(), defs["json"], 128)
    assert "private" not in str(caught.value)
