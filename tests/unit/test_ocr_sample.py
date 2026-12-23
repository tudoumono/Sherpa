"""配布見本の実画像化と、推論境界から返った結果の扱い。"""
from unittest.mock import Mock

import pypdfium2
import pytest

from sherpa.ingest import ocr_sample
from sherpa.ingest.ocr_engine import EngineLine, OCRPrediction


def _engine(text):
    engine = Mock(spec=["predict_monitored"])
    lines = [EngineLine(text, 0.98, [0, 0, 50, 20], "sample")] if text else []
    engine.predict_monitored.return_value = OCRPrediction(lines)
    return engine


def test_pdf_is_one_scan_and_is_rendered_each_time():
    with pypdfium2.PdfDocument(ocr_sample._SAMPLES / "scan.pdf") as document:
        assert len(document) == 1
        page = document[0]
        assert page.get_textpage().count_chars() == 0
    engine = _engine("み ど り green３５７")
    for _ in range(2):
        result = ocr_sample.run_sample("pdf", engine, lambda: None, 17)
        assert result["status"] == "ok"
        assert "み ど り green３５７" in result["stages"][1]["detail"]
    assert engine.predict_monitored.call_count == 2
    for call in engine.predict_monitored.call_args_list:
        assert call.args[0].startswith(b"\x89PNG")
        assert call.args[0] != (ocr_sample._SAMPLES / "image.png").read_bytes()
        assert call.kwargs["timeout_seconds"] == 17


def test_image():
    engine = _engine("りんご APPLE 246")
    assert ocr_sample.run_sample("image", engine, lambda: None, 30)["status"] == "ok"
    assert engine.predict_monitored.call_args.args[0] == (ocr_sample._SAMPLES / "image.png").read_bytes()


@pytest.mark.parametrize("kind,text", [
    ("image", "APPLE 246"),
    ("image", "りんこ APPLE 246"),
    ("pdf", "GREEN 357"),
    ("pdf", "みとり GREEN 357"),
])
def test_missing_or_incorrect_japanese_fails_only_matching(kind, text):
    result = ocr_sample.run_sample(kind, _engine(text), lambda: None, 30)
    assert result["status"] == "ng"
    assert [s["status"] for s in result["stages"]] == ["ok", "ok", "ng"]
    assert text in result["stages"][1]["detail"]


@pytest.mark.parametrize("text", ["", "みどり GREEN 357", "x" * 1000])
def test_wrong_or_empty_text(text):
    result = ocr_sample.run_sample("image", _engine(text), lambda: None, 30)
    assert result["status"] == "ng"
    assert [s["status"] for s in result["stages"]] == ["ok", "ok", "ng"]
    assert len(result["stages"][1]["detail"]) < 160


def test_missing_pdf(monkeypatch, tmp_path):
    monkeypatch.setattr(ocr_sample, "_SAMPLES", tmp_path)
    engine = _engine("みどり GREEN 357")
    result = ocr_sample.run_sample("pdf", engine, lambda: None, 30)
    assert [s["status"] for s in result["stages"]] == ["ng", "skipped", "skipped"]
    assert str(tmp_path) not in str(result)
    engine.predict_monitored.assert_not_called()


@pytest.mark.parametrize("error,status", [(TimeoutError, "incomplete"), (RuntimeError, "ng")])
def test_inference_failure(error, status):
    engine = _engine("")
    engine.predict_monitored.side_effect = error("/private/error")
    result = ocr_sample.run_sample("image", engine, lambda: None, 30)
    assert result["status"] == status
    assert [s["status"] for s in result["stages"]] == ["ok", status, "skipped"]
    assert "/private/error" not in str(result)


def test_worker_stop_propagates():
    def tick():
        if engine.predict_monitored.called:
            raise RuntimeError("stopping")

    engine = _engine("")
    engine.predict_monitored.side_effect = lambda image, **kwargs: kwargs["on_tick"]()
    with pytest.raises(RuntimeError, match="stopping"):
        ocr_sample.run_sample("image", engine, tick, 30)


def test_read_only_startup_failure_stops_before_recognition(tmp_path, monkeypatch):
    import errno
    from sherpa.ingest import ocr_engine

    def fail(_cache):
        raise OSError(errno.EROFS, "read only", "/private/models/temp")

    monkeypatch.setattr(ocr_engine, "PaddleOCREngine", fail)
    supervisor = ocr_engine.PaddleProcessSupervisor(tmp_path, start_method="fork", work_root=tmp_path / "work")
    result = ocr_sample.run_sample("pdf", supervisor, lambda: None, 5)
    assert [s["status"] for s in result["stages"]] == ["ok", "ng", "skipped"]
    assert "初期化" in result["reason"] and "読み取り専用" in result["reason"]
    assert "/private" not in str(result)
