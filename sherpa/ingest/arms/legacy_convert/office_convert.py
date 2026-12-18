"""Office COM での旧形式 → OOXML の変換と、Office 原本の PDF 化（http の path／upload／auto・direct の one-shot）。

設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from sherpa.ingest import child_registry

from . import base, office_probe, settings


# WSL 側の変換/レンダ backstop タイムアウト。ps1 内部（-JobTimeoutSec）が先に発火して Windows 側の Office 残骸を掃除し、WSL は「内部タイムアウト＋余裕」だけ待つ二重の保険（異常時のみ WSL 側 killpg が効く）。unit テストは本定数を monkeypatch で短縮する。
_DIRECT_GRACE_SEC = 30.0


# path 方式の依頼のログ（変換・レンダで文言が違う）。
_CONVERT_PATH_LOGS = {
    "no_path": "office_com: Windows パスに変換できません: %s",
    "not_found": "office_com: path 方式で対象が見つかりません（HTTP 404・upload へ縮退可）: %s",
    "http_error": "office_com 変換が失敗しました（HTTP %s・fallback しません）: %s",
    "unreachable": "office_com 変換を実行できませんでした（%s・upload へ縮退可）: %s",
    "unexpected": "office_com 変換で想定外エラー（%s・fallback しません）: %s",
}
_RENDER_PATH_LOGS = {
    "no_path": "office_com render: Windows パスに変換できません: %s",
    "not_found": "office_com render: path 方式で対象が見つかりません（HTTP 404・upload へ縮退可）: %s",
    "http_error": "office_com render が失敗しました（HTTP %s・fallback しません）: %s",
    "unreachable": "office_com render を実行できませんでした（%s・upload へ縮退可）: %s",
    "unexpected": "office_com render で想定外エラー（%s・fallback しません）: %s",
}


def _path_request_ex(src: Path, endpoint: str, fields: dict, logs: dict[str, str], *,
                     note_timeout: bool) -> tuple[bytes | None, bool]:
    """http モードのワーカーへ Windows パスを JSON で渡す依頼（`/convert`・`/render` 共通）。戻り値 `(data, fallback_worthy)`。

    `note_timeout` のときだけ、タイムアウトを `_note_conversion_failure_reason("timeout")` に残す。
    """
    url = office_probe._office_com_url()
    if not url:
        return None, False
    win_path = office_probe.wsl_to_windows_path(str(Path(src)))
    if win_path is None:
        base._log.warning(logs["no_path"], src)
        return None, True  # (i) パスへのマッピング自体が不能＝fallback 対象
    body = json.dumps({"path": win_path, **fields}).encode("utf-8")
    headers = office_probe._office_com_headers({"Content-Type": "application/json"})
    req = urllib.request.Request(url + endpoint, data=body, method="POST", headers=headers)
    with base._convert_lock:
        try:
            with urllib.request.urlopen(req, timeout=base._timeout_sec()) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                base._log.warning(logs["not_found"], src)
                return None, True  # (iii) worker が「パスが見つからない」と判別可能に返した
            base._log.warning(logs["http_error"], e.code, src)
            return None, False  # 500 等の真の失敗は fallback しない
        except (urllib.error.URLError, OSError) as e:
            base._log.warning(logs["unreachable"], e.__class__.__name__, src)
            if note_timeout and base._is_timeout_error(e):
                base._note_conversion_failure_reason("timeout")
            return None, True  # (ii) ネットワーク到達不能
        except Exception as e:
            base._log.warning(logs["unexpected"], e.__class__.__name__, src)
            return None, False
    return (data or None), False


def _via_transfer_mode(args: tuple, path, path_ex, upload, *, clear_failure_on_upload: bool) -> bytes | None:
    """http モードの転送方式（`transfer_mode_name()`）で振り分ける（変換・レンダ共通）。

    "auto" は path を試し、`path_ex` が `fallback_worthy=True` と判別した場合のみ upload へ縮退する。
    """
    mode = settings.transfer_mode_name()
    if mode == "upload":
        return upload(*args)
    if mode == "auto":
        data, fallback_worthy = path_ex(*args)
        if data is not None:
            return data
        if not fallback_worthy:
            return None  # 真の失敗（500 等）はそのまま伝播・upload へ縮退しない
        data = upload(*args)
        if data is not None and clear_failure_on_upload:
            # path 試行で残った失敗理由（timeout 等）は、upload 縮退が成功したなら消す（変換できているのに前段の失敗理由を報告しない）。
            base.take_conversion_failure_reason()
        return data
    return path(*args)  # "path"（既定）


def _convert_office_com_ex(src: Path, target_ext: str) -> tuple[bytes | None, bool]:
    """`_convert_office_com` の内部実装。戻り値 `(data, fallback_worthy)`。

    `fallback_worthy=True` は「path 方式そのものが使えない」と判別できた場合のみ: (i) Windows パスへのマッピング不能（HTTP を送る前に判明）、(ii) ネットワーク到達不能（`URLError`/`OSError`）、(iii) worker が「file not found」（HTTP 404）を返した。それ以外（500 等の COM 変換失敗・400・401・想定外の例外）は `False`＝auto モードでも upload へ縮退せず失敗をそのまま伝播する（COM の真の失敗を upload の成功で覆い隠さない）。
    """
    return _path_request_ex(src, "/convert", {"target": target_ext.lstrip(".")}, _CONVERT_PATH_LOGS, note_timeout=True)


def _convert_office_com(src: Path, target_ext: str) -> bytes | None:
    """旧形式 `src` を Windows 側ワーカーへ HTTP で送って変換したバイト列。到達不可/失敗/タイムアウトは None。

    直列実行（`_convert_lock` で二重に直列化する）。タイムアウトは libreoffice と同じ `SHERPA_LEGACY_TIMEOUT`（既定60s）。`fallback_worthy` は無視して data だけ返す。
    """
    return _convert_office_com_ex(src, target_ext)[0]


# office_com（http: upload 転送・共有ストレージ無しの独立 Linux サーバー向け）

_MAX_UPLOAD_RETRIES = 1  # 失敗時の再送回数（初回＋1回・source_hash が同じ＝冪等なリトライ）


def _build_multipart(fields: dict[str, str], file_field: str, filename: str, file_bytes: bytes) -> tuple[bytes, str]:
    """multipart/form-data のボディを標準ライブラリのみで組み立てる。

    フィールドは全て UTF-8 テキスト（target/source_hash に加え、Excel 表示補完の日本語 sheet 名を含む `cells_json`）＋1個のファイルパート。ファイル名はワーカー側で拡張子判定にしか使わない。戻り値は `(body, content_type)`（`content_type` に boundary を含む）。
    """
    boundary = "----SherpaBoundary" + uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8"))
    parts.append(
        (f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
         f'Content-Type: application/octet-stream\r\n\r\n').encode("utf-8")
        + file_bytes + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _post_multipart(url: str, body: bytes, content_type: str, timeout: float) -> bytes | None:
    """multipart POST を最大 `_MAX_UPLOAD_RETRIES + 1` 回（初回＋冪等リトライ）実行し応答バイトを返す。

    リトライは同じ body（同じ source_hash）を再送するだけ（ワーカーは毎回ゼロから変換するので二重実行の副作用が無い）。失敗（HTTPError／接続不可／タイムアウト等）はすべて None。
    """
    headers = office_probe._office_com_headers({"Content-Type": content_type})
    for attempt in range(_MAX_UPLOAD_RETRIES + 1):
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            base._log.warning("office_com upload が失敗しました（HTTP %s・試行 %s/%s）: %s",
                         e.code, attempt + 1, _MAX_UPLOAD_RETRIES + 1, url)
        except Exception as e:
            base._log.warning("office_com upload を実行できませんでした（%s・試行 %s/%s）: %s",
                         e.__class__.__name__, attempt + 1, _MAX_UPLOAD_RETRIES + 1, url)
            if base._is_timeout_error(e):
                base._note_conversion_failure_reason("timeout")
    return None


def _convert_office_com_upload(src: Path, target_ext: str) -> bytes | None:
    """旧形式 `src` をファイル本体ごと multipart 送信して変換する（共有ストレージ無しの別ホスト向け）。

    原本 sha256 を `source_hash` として添付する（ワーカー側で検証・不一致は 400）。直列実行は path 方式と同じ `_convert_lock`。
    """
    url = office_probe._office_com_url()
    if not url:
        return None
    try:
        file_bytes = Path(src).read_bytes()
    except OSError:
        base._log.warning("office_com upload: 原本を読めません: %s", src)
        return None
    source_hash = hashlib.sha256(file_bytes).hexdigest()
    body, ctype = _build_multipart(
        {"target": target_ext.lstrip("."), "source_hash": source_hash}, "file", Path(src).name, file_bytes)
    with base._convert_lock:
        return _post_multipart(url + "/convert-upload", body, ctype, base._timeout_sec())


def _convert_office_com_via_transfer_mode(src: Path, target_ext: str) -> bytes | None:
    """http モードの転送方式（`transfer_mode_name()`）を解決して変換する。

    "path"（既定）は `_convert_office_com` と同じ。"auto" は path を試し、`_convert_office_com_ex` が `fallback_worthy=True` と判別した場合のみ upload へ縮退する。500 等の真の COM 失敗はそのまま None を返す。
    """
    return _via_transfer_mode((src, target_ext), _convert_office_com, _convert_office_com_ex, _convert_office_com_upload,
                              clear_failure_on_upload=True)


# office_com（direct: WSL interop で ps1 を one-shot）

# render_pdf が受け付ける Office 原本の拡張子（旧/新両方・ps1 の $script:RenderExtMap と対応）。
_RENDER_EXTS: frozenset[str] = frozenset(
    {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"})


def _run_direct_process(cmd: list[str], src: Path, timeout: float) -> bool:
    """direct モードの ps1（-DirectJob）を実行し成否を返す。非0終了/タイムアウト/起動失敗は False。

    ps1 内部（-JobTimeoutSec）が先に発火して Office 残骸を Windows 側で掃除するので、ここ（WSL）の `timeout` は「内部タイムアウト＋余裕」の backstop。異常時（interop の wedge 等）は `start_new_session=True` のプロセスグループを丸ごと SIGKILL する（`_kill_process_group` と同じ手法）。
    """
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
    except OSError as e:
        base._log.warning("office_com(direct) を実行できませんでした（%s）: %s", e.__class__.__name__, src)
        return False
    child_registry.register(proc.pid, mode="group")
    try:
        proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        base._log.warning("office_com(direct) がタイムアウトしました（%ss backstop）: %s", timeout, src)
        base._kill_process_group(proc)
        base._note_conversion_failure_reason("timeout")
        return False
    finally:
        child_registry.unregister(proc.pid)
    if proc.returncode != 0:
        base._log.warning("office_com(direct) が異常終了しました（rc=%s）: %s", proc.returncode, src)
        return False
    return True


def _run_direct_job(
    src: Path,
    job: str,
    out_ext: str,
    target_ext: str | None,
    *,
    options: dict | None = None,
) -> bytes | None:
    """direct モードで ps1 を `-DirectJob` one-shot 実行し、結果バイト列を返す（変換/レンダ共通）。到達不可/失敗は None。

    - `job`＝"convert"（旧→新 OOXML）｜"render"（PDF）。`out_ext`＝出力拡張子（.docx/.xlsx/.pptx/.pdf）。
    - 入出力は env でなく ps1 引数で渡す。入力/スクリプト/出力パスは `wsl_to_windows_path` で Windows 形式へ変換する（出力は WSL の一時ファイルを `\\\\wsl.localhost` の UNC で渡し、ps1 が書いてこちらが読み返す）。
    - 直列実行（`_convert_lock`）・backstop タイムアウト（ps1 へ渡した整数秒 ＋ `_DIRECT_GRACE_SEC`）。
    `-JobTimeoutSec` は ps1 側で `$tsec -le 0` のとき既定120秒へフォールバックするため、`SHERPA_LEGACY_TIMEOUT` が1秒未満でも 0 を渡さないよう、direct 専用に最低1秒へ切り上げる（0 を渡すと ps1 内部は120秒待つのに WSL 側 backstop が先に kill し、Office プロセスが孤児化しうる）。backstop の起点も、実際に渡した整数秒に揃える。
    """
    ps_bin = office_probe._powershell_bin()
    if not ps_bin:
        return None
    ps1_win = office_probe._ps1_win_path()
    if ps1_win is None:
        base._log.warning("office_com(direct): ps1 の Windows パスに変換できません: %s", office_probe._ps1_path())
        return None
    win_in = office_probe.wsl_to_windows_path(str(Path(src)))
    if win_in is None:
        base._log.warning("office_com(direct): 入力を Windows パスに変換できません: %s", src)
        return None
    tmpdir = tempfile.mkdtemp(prefix="sherpa-oc-direct-")
    try:
        out_path = Path(tmpdir) / ("out" + out_ext)
        err_path = Path(tmpdir) / "err.txt"
        options_path = Path(tmpdir) / "options.json"
        win_out = office_probe.wsl_to_windows_path(str(out_path))
        win_err = office_probe.wsl_to_windows_path(str(err_path))
        if win_out is None or win_err is None:
            base._log.warning("office_com(direct): 一時出力を Windows パスに変換できません（WSL_DISTRO_NAME 未設定?）")
            return None
        inner_arg = max(1, math.ceil(base._timeout_sec()))  # 0 を作らない（ps1 の 120s フォールバック誤爆を防ぐ）
        cmd = [ps_bin, "-NoProfile", "-NonInteractive", "-STA", "-ExecutionPolicy", "Bypass",
               "-File", ps1_win, "-DirectJob",
               "-InPath", win_in, "-OutPath", win_out, "-ErrPath", win_err,
               "-Job", job, "-Target", (target_ext.lstrip(".") if target_ext else "pdf"),
               "-JobTimeoutSec", str(inner_arg)]
        if options is not None:
            options_path.write_text(
                json.dumps(options, ensure_ascii=False, sort_keys=True, separators=(",", ":")), encoding="utf-8")
            win_options = office_probe.wsl_to_windows_path(str(options_path))
            if win_options is None:
                base._log.warning("office_com(direct): optionsを Windows パスに変換できません")
                return None
            cmd.extend(["-OptionsPath", win_options])
        with base._convert_lock:
            if not _run_direct_process(cmd, src, inner_arg + _DIRECT_GRACE_SEC):
                try:
                    detail = err_path.read_text(encoding="utf-8-sig").strip() if err_path.is_file() else ""
                except OSError:
                    detail = ""
                if detail:
                    base._log.warning("office_com(direct) 詳細: %s", detail)
                return None
            try:
                if out_path.is_file():
                    return out_path.read_bytes() or None
            except OSError:
                return None
            return None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _convert_office_com_direct(src: Path, target_ext: str) -> bytes | None:
    """旧形式 `src` を direct モード（WSL interop の ps1 one-shot）で新形式へ変換したバイト列。失敗は None。"""
    return _run_direct_job(Path(src), "convert", target_ext, target_ext)


# 忠実 PDF レンダ

def _render_office_com_http_ex(src: Path) -> tuple[bytes | None, bool]:
    """`_render_office_com_http` の内部実装。戻り値 `(data, fallback_worthy)`。判別条件は `_convert_office_com_ex` と同じ（パス変換不能／ネットワーク到達不能／worker の 404 のみ fallback 対象）。"""
    return _path_request_ex(src, "/render", {}, _RENDER_PATH_LOGS, note_timeout=False)


def _render_office_com_http(src: Path) -> bytes | None:
    """http モードのワーカー `POST /render` で Office 原本を PDF（as-displayed）へレンダしたバイト列。失敗は None。`fallback_worthy` は無視して data だけ返す。"""
    return _render_office_com_http_ex(src)[0]


def _render_office_com_upload(src: Path) -> bytes | None:
    """Office 原本をファイル本体ごと multipart 送信して PDF レンダを依頼する（upload 転送の render 版）。"""
    url = office_probe._office_com_url()
    if not url:
        return None
    try:
        file_bytes = Path(src).read_bytes()
    except OSError:
        base._log.warning("office_com upload(render): 原本を読めません: %s", src)
        return None
    source_hash = hashlib.sha256(file_bytes).hexdigest()
    body, ctype = _build_multipart({"source_hash": source_hash}, "file", Path(src).name, file_bytes)
    with base._convert_lock:
        return _post_multipart(url + "/render-upload", body, ctype, base._timeout_sec())


def _render_office_com_via_transfer_mode(src: Path) -> bytes | None:
    """render 版の transfer_mode 解決（`_convert_office_com_via_transfer_mode` と対称）。"""
    return _via_transfer_mode((src,), _render_office_com_http, _render_office_com_http_ex, _render_office_com_upload,
                              clear_failure_on_upload=False)


def render_pdf(src) -> bytes | None:
    """Office 原本（.doc/.docx/.xls/.xlsx/.ppt/.pptx）を PDF（見た目どおりの忠実レンダ）へ変換したバイト列。到達不可/失敗は None。

    office_com の動作形態に応じて direct（ps1 `-RenderPdf` one-shot・既定）／http（ワーカー・`transfer_mode` で path/upload/auto）を使い分ける。legacy_backend の選択とは独立（office_com の到達性だけで決まる）。対象外拡張子は None。
    """
    src = Path(src)
    if src.suffix.lower() not in _RENDER_EXTS:
        return None
    mode = office_probe.office_com_mode()
    if mode == "http":
        return _render_office_com_via_transfer_mode(src)
    if mode == "direct":
        return _run_direct_job(src, "render", ".pdf", None)
    return None
