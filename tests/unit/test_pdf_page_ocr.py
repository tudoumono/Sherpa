"""`pdf_page_ocr`（回答のときに PDF の 1 ページを OCR して文字で返す道具）。本物の DB と、文字を決めて書く偽の推論で確かめる。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
import uuid
from sherpa import scope_sel

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import pytest  # noqa: E402

from sherpa import path_rules, store, tool_dispatch, worlds  # noqa: E402
from sherpa.ingest import ai_observation, evidence_ir, ocr_engine  # noqa: E402
from sherpa.ingest.derived import publish  # noqa: E402
from sherpa.parts.read.kb_tools import base, page_ocr  # noqa: E402
from sherpa.store import ocr_jobs  # noqa: E402
from tests._replace_row import offline_row  # noqa: E402
from tests._scan_pdf import three_page_pdf  # noqa: E402

PROFILE = "sha256:" + uuid.uuid4().hex + uuid.uuid4().hex
PDFS = ("scan.pdf", "two.pdf", "noroute.pdf", "excluded.pdf", "credentials.pdf", "out/scan.pdf")


@pytest.fixture(scope="module")
def corpus(tmp_path_factory):
    """PDF を置いた原本フォルダと、変換した派生領域。`noroute.pdf` は振り分けの一覧を消してある。"""
    tmp = tmp_path_factory.mktemp("page-ocr")
    src = tmp / "src"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("SHERPA_MCP_ARMS", "ooxml,pdf_text")
        patch.setenv("SHERPA_MD_WORKERS", "1")
        patch.delenv("SHERPA_OCR_ENABLED", raising=False)
        patch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": True})
        for rel in PDFS:
            three_page_pdf(src / rel, two_images=rel == "two.pdf")
        (src / "notes.txt").write_text("本文\n", encoding="utf-8")
        publish.build_derived(src, tmp / "out" / "md", row=offline_row("w"))
    (tmp / "out" / "ir" / "noroute.pdf.ocr_route.json").unlink()
    return src, tmp / "out"


@pytest.fixture
def world(corpus, monkeypatch):
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")
    name = "test-page-ocr-" + uuid.uuid4().hex
    src, derived = corpus
    monkeypatch.setattr(worlds, "world_dir", lambda world_id: str(src) if world_id == name else None)
    monkeypatch.setattr(worlds, "derived_dir", lambda world_id: derived)
    monkeypatch.setattr(ocr_engine, "profile_hash", lambda *_a: PROFILE)
    monkeypatch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": True})
    monkeypatch.delenv("SHERPA_OCR_ENABLED", raising=False)
    monkeypatch.setattr(page_ocr, "POLL_SEC", 0.05)
    monkeypatch.setattr(page_ocr, "RETURN_MARGIN_SEC", 0.2)
    workers: list[str] = []
    yield name, workers
    with ocr_jobs._connect() as connection:
        connection.execute("DELETE FROM ocr_worker_heartbeats WHERE worker_id = ANY(%s)", (workers,))
    ocr_jobs.purge_world(name, row=offline_row(name, kind="delete"))


def _heartbeat(world, *, memory_wait: bool = False, status: str = "idle") -> None:
    worker_id = "test-page-ocr-" + uuid.uuid4().hex
    world[1].append(worker_id)
    ocr_jobs.record_worker_heartbeat(worker_id, engine_profile_hash=PROFILE, available=True, unavailable_reason=None,
                                     model_hashes_valid=True, status=status, metadata={"memory_wait": memory_wait})


def _call(world, doc_id: str, page=1, *, seconds: float = 5.0, max_bytes: int = base.TOOL_RESULT_MAX_BYTES,
          should_stop=None, scope=scope_sel.ALL) -> dict:
    return tool_dispatch.run_tool("pdf_page_ocr", {"doc_id": doc_id, "page": page}, world[0], scope,
                                  deadline=time.monotonic() + seconds, tool_result_max_bytes=max_bytes,
                                  should_stop=should_stop)[0]


def _complete(leased, ir, lines) -> None:
    route_id, route = leased["route_input_id"], leased["route_input"]
    observation_set = ai_observation.build(
        ir=ir, provider="paddleocr", model="m", execution_mode="local", prompt_schema_version="v1",
        preprocessing_profile="p", raw_response=route_id,
        inputs=[{"input_id": route_id, "target_evidence_id": route["target_evidence_id"],
                 "asset_sha256": route.get("asset_sha256") or "sha256:" + "d" * 64, "media_type": "image/png",
                 "input_kind": route["input_kind"], "render_profile": route.get("page_render")}],
        observations=[{"input_id": route_id, "kind": "ocr_text", "text": text, "confidence": confidence,
                       "searchable": True, "use_for_answer": confidence >= ai_observation.MIN_ANSWER_CONFIDENCE}
                      for text, confidence in lines],
    )
    assert ocr_jobs.complete_job(
        leased["id"], leased["lease_token"], observation_set_hash=observation_set.observation_set_hash,
        result_payload=json.loads(ai_observation.to_json_str(observation_set))) is not None


class _FakeWorker:
    """別のスレッドで、その資料フォルダの仕事を取り、`act` で終える（偽の推論）。`limit` 件で止まる。"""

    def __init__(self, world, corpus, act, limit: int = 100):
        self.world, self.act, self.limit, self.done = world[0], act, limit, 0
        self.irs = {rel: evidence_ir.read_json_file(corpus[1] / "ir" / f"{rel}.evidence.json")
                    for rel in ("scan.pdf", "two.pdf")}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self.stop.is_set() and self.done < self.limit:
            leased = ocr_jobs.lease_next("fake", lease_seconds=60, world=self.world, engine_profile_hash=PROFILE)
            if leased is None:
                time.sleep(0.02)
                continue
            self.act(leased, self.irs[leased["source_rel_path"]])
            self.done += 1

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.stop.set()
        self.thread.join(5)


def _rows(world) -> list[dict]:
    with ocr_jobs._connect() as connection:
        return connection.execute("SELECT * FROM ocr_jobs WHERE world=%s", (world[0],)).fetchall()


def _read(leased, ir):
    _complete(leased, ir, [("読めた 1 行目", 0.95), ("読めた 2 行目 token=abc123", 0.9), ("かすれた行", 0.3)])


def test_complete_page_returns_the_confident_lines_with_the_observation_mark(world, corpus):
    _heartbeat(world)
    with _FakeWorker(world, corpus, _read):
        result = _call(world, "scan.pdf")
    assert result["text"] == "読めた 1 行目\n読めた 2 行目 token=[REDACTED]"
    assert (result["line_count"], result["low_confidence_lines"]) == (2, 1)
    assert result["inputs"] == {"total": 1, "done": 1}
    assert result["observation_kind"] == page_ocr.OBSERVATION_KIND
    assert "truncated" not in result and "notice" not in result


def test_succeeded_page_returns_at_once_without_waiting(world, corpus):
    _heartbeat(world)
    with _FakeWorker(world, corpus, _read):
        _call(world, "scan.pdf")
    started = time.monotonic()
    result = _call(world, "scan.pdf", seconds=30)
    assert result["line_count"] == 2 and time.monotonic() - started < 1.0


def test_page_with_two_inputs_returns_partial_when_only_one_is_read(world, corpus):
    _heartbeat(world)
    with _FakeWorker(world, corpus, _read, limit=1):
        result = _call(world, "two.pdf", seconds=0.9)
    assert result["inputs"] == {"total": 2, "done": 1}
    assert result["truncated"] is True and result["notice"] == page_ocr._PARTIAL_NOTICE


def test_page_not_read_in_time_is_busy_and_the_row_stays_queued(world):
    _heartbeat(world)
    result = _call(world, "scan.pdf", seconds=1.0)
    assert result["error"] == "tool_busy" and "pdf_page_image" in result["notice"]
    rows = _rows(world)
    assert [row["status"] for row in rows] == ["queued"] and rows[0]["rush_until"] is not None


@pytest.mark.parametrize("case", ["off", "no_worker", "stopping", "memory_wait", "no_route"])
def test_unverifiable_before_enqueue(world, monkeypatch, case):
    if case == "off":
        monkeypatch.setenv("SHERPA_OCR_ENABLED", "0")
    if case in ("memory_wait", "no_route", "off", "stopping"):
        _heartbeat(world, memory_wait=case == "memory_wait", status="stopping" if case == "stopping" else "idle")
    result = _call(world, "noroute.pdf" if case == "no_route" else "scan.pdf")
    expected = {"off": "ocr_off", "no_worker": "ocr_worker_unavailable", "stopping": "ocr_worker_unavailable",
                "memory_wait": "ocr_memory_wait",
                "no_route": "ocr_route_missing"}[case]
    assert result["error_code"] == expected and result["notice"]
    assert _rows(world) == []


def test_row_removed_while_waiting_is_source_changed(world, corpus):
    _heartbeat(world)

    def remove(leased, _ir):
        with ocr_jobs._connect() as connection:
            connection.execute("DELETE FROM ocr_jobs WHERE id=%s", (leased["id"],))
    with _FakeWorker(world, corpus, remove):
        assert _call(world, "scan.pdf")["error_code"] == "ocr_source_changed"


def test_non_retryable_failure_is_read_failed_with_the_job_code(world, corpus):
    _heartbeat(world)

    def fail(leased, _ir):
        ocr_jobs.fail_job(leased["id"], leased["lease_token"], error_code="engine_resource_exhausted", retryable=False)
    with _FakeWorker(world, corpus, fail):
        result = _call(world, "scan.pdf")
    assert (result["error_code"], result["job_error_code"]) == ("ocr_read_failed", "engine_resource_exhausted")


def test_page_without_a_selected_input_is_no_target(world):
    _heartbeat(world)
    result = _call(world, "scan.pdf", page=3)
    assert result["error_code"] == "ocr_no_target" and "pdf_pages" in result["error"]
    assert _rows(world) == []


def test_refused_documents_enqueue_nothing_and_return_no_text(world, monkeypatch):
    _heartbeat(world)
    monkeypatch.setattr(path_rules, "_load_all", lambda: {world[0]: [path_rules.Rule("excluded.pdf", "exclude", target_type="file")]})
    for doc_id, scope in (("credentials.pdf", None), ("excluded.pdf", None), ("out/scan.pdf", ["scan.pdf"]),
                          ("notes.txt", None), ("../scan.pdf", None)):
        result = _call(world, doc_id, scope=scope)
        assert result.get("error") and "text" not in result, doc_id
    assert _rows(world) == []


def test_large_result_fits_the_budget_in_its_final_form(world, corpus):
    _heartbeat(world)

    def many(leased, ir):
        _complete(leased, ir, [(f"{index} 行目 " + "長い文字" * 20, 0.9) for index in range(200)])
    with _FakeWorker(world, corpus, many):
        result = _call(world, "scan.pdf", max_bytes=2000)
    assert base._result_byte_size(result) <= 2000
    assert result["truncated"] is True and result["byte_clipped"] is True and result["text"].startswith("0 行目")
    assert result["line_count"] == len(result["text"].split("\n")) < 200


def test_stop_signal_ends_the_wait_before_the_deadline(world):
    _heartbeat(world)
    started = time.monotonic()
    stop_at = started + 0.3
    result = _call(world, "scan.pdf", seconds=20, should_stop=lambda: time.monotonic() > stop_at)
    assert result["error"] == "tool_busy" and time.monotonic() - started < 2.0


def test_key_block_split_over_ocr_lines_is_redacted_before_the_confidence_filter():
    body = [base64.b64encode(hashlib.sha512(bytes([index])).digest()).decode()[:64] for index in range(4)]
    observed = ([("-----BEGIN PRIVATE KEY-----", 0.3)] + [(text[:30] + " " + text[30:], 0.9) for text in body]
                + [("-----END PRIVATE KEY-----", 0.9)])
    results = [{"route_input_id": "r1", "status": "succeeded", "error_code": None, "rushing": False,
                "lines": [{"text": text, "confidence": confidence,
                           "use_for_answer": confidence >= ai_observation.MIN_ANSWER_CONFIDENCE}
                          for text, confidence in observed]}]
    result = page_ocr._finish("scan.pdf", 1, results, base.TOOL_RESULT_MAX_BYTES)
    assert result["text"] == "\n".join(["[REDACTED]"] * 5)
    assert (result["line_count"], result["low_confidence_lines"]) == (5, 1)


def test_saved_page_without_worker_requires_current_source_profile_and_enabled_ocr(world, corpus, monkeypatch, tmp_path):
    _heartbeat(world, status="stopping")
    from sherpa.ingest import ocr_page_target
    from sherpa.store import ocr_rush

    target = ocr_page_target.page_target(world[0], "scan.pdf", 1)
    ids = [item.route_input_id for item in target.decisions]
    ocr_rush.request_rush(world[0], target.manifest, ids, engine_profile_hash=PROFILE, rush_seconds=60)
    leased = ocr_jobs.lease_next("fake", lease_seconds=60, world=world[0], engine_profile_hash=PROFILE)
    _read(leased, evidence_ir.read_json_file(corpus[1] / "ir" / "scan.pdf.evidence.json"))
    before = _rows(world)
    result = _call(world, "scan.pdf")
    assert result["text"] == "読めた 1 行目\n読めた 2 行目 token=[REDACTED]"
    assert result["low_confidence_lines"] == 1

    with monkeypatch.context() as patch:
        patch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": False})
        assert _call(world, "scan.pdf")["error_code"] == "ocr_off"
    with monkeypatch.context() as patch:
        patch.setattr(ocr_engine, "profile_hash", lambda: "sha256:" + "f" * 64)
        assert _call(world, "scan.pdf")["error_code"] == "ocr_worker_unavailable"
    with monkeypatch.context() as patch:
        patch.setattr(worlds, "world_dir", lambda _world: str(tmp_path))
        three_page_pdf(tmp_path / "scan.pdf", two_images=True)
        assert _call(world, "scan.pdf")["error_code"] == "ocr_source_changed"
    assert _rows(world) == before


def test_replaced_text_page_is_not_reported_as_no_ocr_target(world, monkeypatch, tmp_path):
    from tests._scan_pdf import book_pdf

    assert _call(world, "scan.pdf", page=3)["error_code"] == "ocr_no_target"
    book_pdf(tmp_path / "scan.pdf", 3, image=(300, 200))
    monkeypatch.setattr(worlds, "world_dir", lambda _world: str(tmp_path))
    result = _call(world, "scan.pdf", page=3)
    assert result["error_code"] == "ocr_source_changed" and "text" not in result
    assert _rows(world) == []
