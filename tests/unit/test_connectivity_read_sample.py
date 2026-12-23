"""資料の読み取り確認は、資料固有の失敗だけ別の1件で切り分ける。"""

import json

import pytest

from sherpa.parts.read.kb_tools.missing_doc import INVALID_DOC_MESSAGE
from test_connectivity_tools import SECRET_BODY, SECRET_FILE, fake  # noqa: F401


def _samples(fake):
    paths = [f"{SECRET_FILE}{i}.txt" for i in (1, 1, 2, 3)]
    fake.cfg["results"]["list_docs"] = {"body": {"docs": [{"rel_path": p} for p in paths]}}
    return paths


@pytest.mark.parametrize("error", [{"error": INVALID_DOC_MESSAGE},
                                   {"error": SECRET_BODY, "error_code": "read_io_failed"}])
def test_other_document_is_partial_and_recovery_uses_only_one(fake, error):
    paths = _samples(fake)
    results = fake.cfg["results"]
    read = results["read_doc"]
    results["read_doc"] = lambda env, args: {"body": error} if args["doc_id"] == paths[0] else read(env, args)
    row = fake.run(ids=["tools_read"])["tools_read"]
    assert row["status"] == "incomplete" and "1件目" in row["reason"] and "別の1件" in row["reason"]
    assert [c["args"]["doc_id"] for c in fake.cfg["calls"] if c["tool"] == "read_doc"] == paths[::2]
    assert [s["status"] for s in row["stages"] if "read_doc" in s["label"]] == ["ng", "ok"]
    assert fake.calls().count("list_docs") == 1
    assert all(secret not in json.dumps(row, ensure_ascii=False) for secret in (SECRET_FILE, SECRET_BODY))
    results["read_doc"] = read
    assert fake.run(ids=["tools_read"])["tools_read"]["status"] == "ok"
    assert fake.calls().count("read_doc") == 1


def test_two_failed_reads_do_not_try_a_third_document(fake):
    _samples(fake)
    fake.cfg["results"]["read_doc"] = {"body": {"error": INVALID_DOC_MESSAGE}}
    assert fake.run(ids=["tools_read"])["tools_read"]["status"] == "ng"
    assert fake.calls().count("read_doc") == 2


@pytest.mark.parametrize("body", [{"error": "tool_busy"}, {"doc_id": "other", "text": SECRET_BODY}])
def test_non_document_failure_prevents_retry_even_with_document_error(fake, body):
    _samples(fake)
    fake.cfg["results"]["doc_outline"] = {"body": {"error": INVALID_DOC_MESSAGE}}
    fake.cfg["results"]["read_doc"] = {"body": body}
    assert fake.run(ids=["tools_read"])["tools_read"]["status"] == "ng"
    assert fake.calls().count("read_doc") == 1


def test_stale_page_checks_new_original_separately(fake):
    results = fake.cfg["results"]
    results["list_docs"] = {"body": {"docs": [{"rel_path": p, "original_unconfirmed": True}
                                              for p in ("old.txt", "older.txt")],
                                     "after_ingest": [{"rel_path": "current.txt"}]}}
    read = results["read_doc"]
    results["read_doc"] = lambda env, args: (read(env, args) if args["doc_id"] == "current.txt"
                                            else {"body": {"error": INVALID_DOC_MESSAGE}})
    row = fake.run(ids=["tools_read"])["tools_read"]
    assert row["status"] == "incomplete"
    assert [c["args"]["doc_id"] for c in fake.cfg["calls"] if c["tool"] == "read_doc"] == ["old.txt", "current.txt"]


@pytest.mark.parametrize("code, detail, calls", [
    ("tool_deadline_exceeded", "制限時間", 1), ("reader_missing", "ライブラリ", 1),
    ("reader_failed", "実行できません", 1), ("read_unknown", "原因かは未確認", 1),
    ("document_format", "形式", 2), ("document_protected", "暗号化", 2),
])
def test_probe_shows_only_known_reason_and_retries_only_document_errors(fake, code, detail, calls):
    _samples(fake)
    fake.cfg["results"]["read_doc"] = {"body": {"error": SECRET_BODY, "error_code": code}}
    row = fake.run(ids=["tools_read"])["tools_read"]
    assert fake.calls().count("read_doc") == calls
    assert any(detail in s["detail"] for s in row["stages"])
    assert SECRET_BODY not in json.dumps(row, ensure_ascii=False)
