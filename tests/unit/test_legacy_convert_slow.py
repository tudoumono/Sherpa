"""`test_legacy_convert.py` のうち、1 秒以上かかるテスト。"""
from __future__ import annotations

import io
import pathlib

import pytest

from sherpa.ingest.arms.legacy_convert import office_convert, libreoffice, convert, base, soffice

from test_legacy_convert import (  # noqa: F401
    EX_CASES,
    _assert_grandchild_killed,
    _free_port,
    _install_fake_powershell,
    _old_doc,
    _stale_xls,
    _use_office_com,
    worker,
)

pytestmark = pytest.mark.slow


@pytest.mark.parametrize("kw,client_token,timeout", [
    ({"token": "secret", "convert_body": b"x"}, "WRONG", None),     # 401
    ({"convert_status": 500}, None, None),                          # 5xx
    ({"convert_body": b"x", "delay": 1.0}, None, "0.3"),            # タイムアウト
], ids=["401", "500", "timeout"])
def test_convert_office_com_failures_return_none(worker, monkeypatch, kw, client_token, timeout):
    worker(client_token=client_token, **kw)
    if timeout:
        monkeypatch.setenv("SHERPA_LEGACY_TIMEOUT", timeout)
    assert convert.convert_to_ooxml(pathlib.Path("/mnt/c/旧資料.doc"), ".docx") is None


@pytest.mark.parametrize("kw,client_token,timeout,no_distro,src,has_data,fallback", EX_CASES.values(), ids=EX_CASES)
def test_convert_office_com_ex_fallback_worthy(worker, monkeypatch, kw, client_token, timeout, no_distro, src,
                                               has_data, fallback):
    srv = worker(client_token=client_token, **kw) if kw is not None else None
    if kw is None:
        _use_office_com(monkeypatch, f"http://127.0.0.1:{_free_port()}")
    if timeout:
        monkeypatch.setenv("SHERPA_LEGACY_TIMEOUT", timeout)
    if no_distro:
        monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    data, fallback_worthy = office_convert._convert_office_com_ex(pathlib.Path(src), ".docx")
    assert (data is not None and data[:2] == b"PK") if has_data else data is None
    assert fallback_worthy is fallback
    if timeout:
        assert base.take_conversion_failure_reason() == "timeout"     # http のタイムアウトも通知する
    if no_distro:
        assert srv.convert_calls == 0                                            # 送らずに判定できている


def test_convert_office_com_direct_timeout_kills_process_group(tmp_path, monkeypatch):
    """backstop タイムアウト（整数秒 + `_DIRECT_GRACE_SEC`）で偽 powershell とその孫が kill され、理由 `timeout` を通知する。"""
    _install_fake_powershell(tmp_path, monkeypatch)
    pid_file = tmp_path / "child_pid.txt"
    monkeypatch.setenv("FAKE_PS_CHILD_PID_FILE", str(pid_file))
    monkeypatch.setenv("FAKE_PS_SLEEP", "30")
    monkeypatch.setenv("SHERPA_LEGACY_TIMEOUT", "0.3")
    monkeypatch.setattr(office_convert, "_DIRECT_GRACE_SEC", 0.2)
    assert convert.convert_to_ooxml(_old_doc(tmp_path), ".docx") is None
    assert base.take_conversion_failure_reason() == "timeout"
    _assert_grandchild_killed(pid_file)


@pytest.mark.skipif(not soffice.soffice_available(), reason="soffice が無い")
def test_convert_xls_keeps_saved_formula_value_instead_of_recalculating(tmp_path):
    import io

    import openpyxl

    stale = _stale_xls(tmp_path, None)
    converted = libreoffice._convert_libreoffice(stale, ".xlsx")
    assert converted is not None
    sheet = openpyxl.load_workbook(io.BytesIO(converted), data_only=True)["s"]
    assert sheet["A2"].value == 99
    assert openpyxl.load_workbook(io.BytesIO(converted))["s"]["A2"].value == "=A1+1"
