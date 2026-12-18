"""LibreOffice（soffice）での変換。保存値を保つ .xls の変換・WMF/EMF の描画・起動した soffice の後始末を持つ。

設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import threading
from pathlib import Path

from sherpa.ingest import child_registry, mem_guard

from . import base, soffice


def _build_convert_cmd(bin_path: str, fmt: str, outdir, profile, src: Path) -> list[str]:
    """soffice の変換コマンド列を組み立てる（実行しない）。

    soffice は `-env:UserInstallation` を URL としてパースするため、パスは `Path.as_uri()` で percent-encode して渡す（空白等を含む場合の誤解釈を防ぐ）。
    """
    return [bin_path, "--headless", "--convert-to", fmt, "--outdir", str(outdir),
            f"-env:UserInstallation={Path(profile).as_uri()}", str(Path(src).resolve())]


# .xls の保存値を残す変換用の Basic マクロ。LibreOffice は .xls の読み込み後に数式セルを再計算する設定を持たず、自動計算が有効なまま保存すると保存値が再計算値に置き換わる。自動計算を切ってから保存する。読み込みでは外部リンクを更新せず（UpdateDocMode=NO_UPDATE）、資料内のマクロも実行しない（MacroExecutionMode=NEVER_EXECUTE）。保存値のまま、届かない共有先を待たない。
_KEEP_VALUES_MODULE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE script:module PUBLIC "-//OpenOffice.org//DTD OfficeDocument 1.0//EN" "module.dtd">
<script:module xmlns:script="http://openoffice.org/2000/script" script:name="Module1" script:language="StarBasic">
Sub ConvertXlsx(sIn As String, sOut As String)
  Dim a(2) As New com.sun.star.beans.PropertyValue
  Dim b(0) As New com.sun.star.beans.PropertyValue
  a(0).Name = "Hidden" : a(0).Value = True
  a(1).Name = "UpdateDocMode" : a(1).Value = 0
  a(2).Name = "MacroExecutionMode" : a(2).Value = 0
  doc = StarDesktop.loadComponentFromURL(ConvertToURL(sIn), "_blank", 0, a())
  doc.enableAutomaticCalculation(False)
  b(0).Name = "FilterName" : b(0).Value = "Calc MS Excel 2007 XML"
  doc.storeToURL(ConvertToURL(sOut), b())
  doc.close(True)
End Sub

Function ConvertOne(sIn As String, sOut As String) As Boolean
  Dim a(2) As New com.sun.star.beans.PropertyValue
  Dim b(0) As New com.sun.star.beans.PropertyValue
  Dim doc As Object
  On Error GoTo Failed
  a(0).Name = "Hidden" : a(0).Value = True
  a(1).Name = "UpdateDocMode" : a(1).Value = 0
  a(2).Name = "MacroExecutionMode" : a(2).Value = 0
  doc = StarDesktop.loadComponentFromURL(ConvertToURL(sIn), "_blank", 0, a())
  doc.enableAutomaticCalculation(False)
  b(0).Name = "FilterName" : b(0).Value = "Calc MS Excel 2007 XML"
  doc.storeToURL(ConvertToURL(sOut), b())
  doc.close(True)
  ConvertOne = True
  Exit Function
Failed:
  On Error Resume Next
  If Not IsEmpty(doc) Then
    If Not IsNull(doc) Then doc.close(True)
  End If
  ConvertOne = False
End Function

Sub ConvertXlsxBatch(sDir As String, sOutDir As String)
  Dim i As Long
  i = 0
  Do While FileExists(sDir &amp; "/" &amp; i &amp; ".xls")
    Open sOutDir &amp; "/" &amp; i &amp; ".start" For Output As #1
    Close #1
    If ConvertOne(sDir &amp; "/" &amp; i &amp; ".xls", sOutDir &amp; "/" &amp; i &amp; ".xlsx") Then
      Open sOutDir &amp; "/" &amp; i &amp; ".ok" For Output As #1
      Close #1
    End If
    i = i + 1
  Loop
End Sub
</script:module>
"""


def _convert_xls_keep_values(bin_path: str, src: Path, profile: str, outdir: str) -> bool:
    """.xls を、保存値を再計算せずに outdir/out.xlsx へ変換する。成否を返す。

    ① プロファイルを初期化（Basic ライブラリが作られる） ② マクロを差し込む ③ マクロで読み込み→自動計算を切る→保存。
    """
    uri = Path(profile).as_uri()
    if not _run_soffice([bin_path, "--headless", "--terminate_after_init", f"-env:UserInstallation={uri}"], src):
        return False
    module = Path(profile) / "user" / "basic" / "Standard" / "Module1.xba"
    link = Path(outdir) / "src.xls"
    try:
        module.write_text(_KEEP_VALUES_MODULE, encoding="utf-8")
        shutil.copyfile(src, link)
    except OSError:
        return False
    target = Path(outdir) / "out.xlsx"
    cmd = [bin_path, "--headless", "--norestore", f"-env:UserInstallation={uri}",
           f'macro:///Standard.Module1.ConvertXlsx("{link}","{target}")']
    return _run_soffice(cmd, src) and target.is_file()


def _convert_xls_keep_values_batch(bin_path: str, work: str, profile: str, outdir: str, label: str,
                                   timeout: float, tracker: "SofficeTracker") -> None:
    """`work/{i}.xls`（i=0,1,…）を、保存値を再計算せず `outdir/{i}.xlsx` へまとめて変換する。1 件ごとに、読み込みの直前に開始の印 `outdir/{i}.start` を、成功したものだけ `outdir/{i}.ok` を残す。

    ① プロファイルを 1 回初期化 ② マクロを差し込む ③ マクロ 1 回の起動で全件を順に変換する。呼び出し側は `.ok` のあるものだけを採る（途中で止まっても済んだ分は使える）。`.start` の更新時刻が、その資料の変換の開始時刻。
    """
    uri = Path(profile).as_uri()
    if not _run_soffice([bin_path, "--headless", "--terminate_after_init", f"-env:UserInstallation={uri}"],
                        label, timeout=timeout, quiet=True, tracker=tracker):
        return
    module = Path(profile) / "user" / "basic" / "Standard" / "Module1.xba"
    try:
        module.write_text(_KEEP_VALUES_MODULE, encoding="utf-8")
    except OSError:
        return
    cmd = [bin_path, "--headless", "--norestore", f"-env:UserInstallation={uri}",
           f'macro:///Standard.Module1.ConvertXlsxBatch("{work}","{outdir}")']
    _run_soffice(cmd, label, timeout=timeout, quiet=True, tracker=tracker)


def _convert_libreoffice(src: Path, target_ext: str) -> bytes | None:
    bin_path = soffice._soffice_bin()
    if not bin_path:
        return None
    fmt = target_ext.lstrip(".")  # "docx"/"xlsx"/"pptx"
    profile = tempfile.mkdtemp(prefix="sherpa-lo-profile-")  # プロファイル分離（一時 dir・毎回破棄）
    outdir = tempfile.mkdtemp(prefix="sherpa-lo-out-")
    try:
        if fmt == "xlsx" and Path(src).suffix.lower() == ".xls":
            with base._convert_lock:
                kept = _convert_xls_keep_values(bin_path, src, profile, outdir)
            if kept:
                return (Path(outdir) / "out.xlsx").read_bytes()
            failure = base.take_conversion_failure_reason()
            if failure in ("timeout", "memory"):
                base._note_conversion_failure_reason(failure)
                return None
            base._log.warning("保存値を残す変換に失敗したため通常の変換へ切り替えます（数式の値は再計算される）: %s", src)
        cmd = _build_convert_cmd(bin_path, fmt, outdir, profile, src)
        with base._convert_lock:  # 直列実行（LibreOffice の並列不安定を避ける）
            if not _run_soffice(cmd, src):
                return None
        # soffice は <outdir>/<stem>.<fmt> に出力する。名前ゆらぎに備え target_ext のファイルも拾う。
        expected = Path(outdir) / (src.stem + target_ext)
        out = expected if expected.is_file() else next(
            (p for p in sorted(Path(outdir).glob("*" + target_ext)) if p.is_file()), None)
        if out is None:
            base._log.warning("legacy 変換の出力が見つかりません: %s", src)
            return None
        return out.read_bytes()
    finally:
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(outdir, ignore_errors=True)


def render_metafile_png(data: bytes, kind: str) -> tuple[bytes | None, str | None]:
    """WMF/EMF の bytes を LibreOffice で PNG に描画する（原本は触らず一時 dir のコピーだけを渡す）。

    戻りは `(png, None)` か `(None, 理由)`。理由は `unavailable`（soffice 未検出）／`timeout`／`convert_failed`。直列実行・プロファイル分離・タイムアウト時のプロセスグループ停止は `_convert_libreoffice` と同じ。
    """
    if not soffice.soffice_available():
        return None, "unavailable"
    work = tempfile.mkdtemp(prefix="sherpa-lo-meta-")
    try:
        src = Path(work) / f"figure.{kind}"
        src.write_bytes(data)
        base.take_conversion_failure_reason()
        png = _convert_libreoffice(src, ".png")
        if png is None:
            return None, "timeout" if base.take_conversion_failure_reason() == "timeout" else "convert_failed"
        return png, None
    except OSError:
        return None, "convert_failed"
    finally:
        shutil.rmtree(work, ignore_errors=True)


class SofficeTracker:
    """先変換が起動した soffice を覚えておき、`kill_all()` で（プロセスグループごと）止める。止めた後に起動しようとしたものは起動しない。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen] = set()
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def add(self, proc: subprocess.Popen) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._procs.add(proc)
            return True

    def discard(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.discard(proc)

    def kill_all(self) -> None:
        with self._lock:
            self._closed = True
            procs = list(self._procs)
        for proc in procs:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def _run_soffice(cmd: list[str], src, *, timeout: float | None = None, quiet: bool = False,
                 tracker: SofficeTracker | None = None) -> bool:
    """soffice を実行し成功/失敗を返す。タイムアウト/非0終了/起動失敗はすべて False。

    `subprocess.run(timeout=)` は直接の子しか kill せず、soffice は wrapper→`soffice.bin` の多段起動のため孫が残る。`start_new_session=True`（独立プロセスグループ）＋タイムアウト時 `os.killpg(...,SIGKILL)` でグループ全体を停止する。
    Linux では子に 1 本あたりのメモリの上限を付ける（`mem_guard.soffice_preexec`）。上限を超えて落ちたら理由を `"memory"` にする。
    `quiet`（先変換）は失敗を警告にも失敗理由（`take_conversion_failure_reason`）にも残さない＝本体ループの 1 件変換が同じ失敗を改めて報告する（先変換の失敗の理由は `take_soffice_failure` で読む）。`timeout` 省略は 1 件分（`_timeout_sec()`）。
    """
    limit = base._timeout_sec() if timeout is None else timeout
    note = base._log.debug if quiet else base._log.warning
    base._soffice_failure_ctx.reason = None
    preexec = mem_guard.soffice_preexec()
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, preexec_fn=preexec)
    except OSError as e:
        note("legacy 変換を実行できませんでした（%s）: %s", e.__class__.__name__, src)
        base._soffice_failure_ctx.reason = "error"
        return False
    if tracker is not None and not tracker.add(proc):
        base._kill_process_group(proc)
        return False
    child_registry.register(proc.pid, mode="group")
    try:
        _out, err = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        note("legacy 変換がタイムアウトしました（%ss）: %s", limit, src)
        base._kill_process_group(proc)
        base._soffice_failure_ctx.reason = "timeout"
        if not quiet:
            base._note_conversion_failure_reason("timeout")
        return False
    finally:
        child_registry.unregister(proc.pid)
        if tracker is not None:
            tracker.discard(proc)
    if proc.returncode != 0:
        if tracker is not None and tracker.closed:
            return False                                  # 先変換の後始末で止めたもの（失敗として数えない）
        if preexec is not None and mem_guard.looks_memory_exceeded(proc.returncode, err):
            base._log.debug("legacy 変換がメモリの上限を超えて落ちました（rc=%s）: %s", proc.returncode, src)
            base._soffice_failure_ctx.reason = "memory"
            if not quiet:
                base._note_conversion_failure_reason("memory")
            return False
        note("legacy 変換が異常終了しました（rc=%s）: %s", proc.returncode, src)
        base._soffice_failure_ctx.reason = "error"
        return False
    return True
