"""xlsx／docx／pptx（zip）の展開サイズの事前検査。"""
from __future__ import annotations

import contextlib
import contextvars
import os
import struct
import zipfile
import zlib

from . import base, failures


# ---- zip 展開サイズ上限（xlsx/docx/pptx は zip・zip bomb 対策・既定 200 MiB）----
# central directory の `file_size` だけで見積もる（展開はしない）

_MAX_UNZIP_BYTES_DEFAULT = 200 * 1024 * 1024
_MAX_ZIP_ENTRIES = 10_000
_MAX_SINGLE_ENTRY_BYTES = 100 * 1024 * 1024
_UNZIP_SIZE_ERROR = {"error": "大きすぎて開けません（展開サイズ）"}


def _max_unzip_bytes() -> int:
    return base._env_int("SHERPA_DOC_READ_MAX_UNZIP_BYTES", _MAX_UNZIP_BYTES_DEFAULT)


def _zip_bounds_error(f) -> dict | None:
    """`f` を zip として開き、central directory の `file_size`・件数だけで上限超過なら `_UNZIP_SIZE_ERROR` を返す（展開しない）。
    壊れた zip は None（実パーサの例外処理に任せる）。`f` の読み取り位置は `finally` で先頭へ戻す。
    """
    try:
        f.seek(0)
        with zipfile.ZipFile(f) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile:
        return None
    except OSError:
        return None
    finally:
        try:
            f.seek(0)
        except OSError:
            pass
    if len(infos) > _MAX_ZIP_ENTRIES:
        return dict(_UNZIP_SIZE_ERROR)
    total = 0
    for info in infos:
        if info.flag_bits & 1:
            return failures.result(failures.ReadFailure("document_protected"))
        if info.file_size > _MAX_SINGLE_ENTRY_BYTES:
            return dict(_UNZIP_SIZE_ERROR)
        total += info.file_size
        if total > _max_unzip_bytes():
            return dict(_UNZIP_SIZE_ERROR)
    return None


_ZIP_READ_CHUNK_BYTES = 1024 * 1024  # entry を実測する際の読み流しチャンク
_ZIP_SUPPORTED_METHODS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
_LOCAL_HEADER_FIXED_SIZE = 30  # local file header の固定部サイズ
_LOCAL_HEADER_SIG = b"PK\x03\x04"
_OFFICE_OPEN_ERROR = {"error": "Office ファイルを開けませんでした"}


def _zip_entry_data_start(f, info: "zipfile.ZipInfo") -> int | None:
    """`info.header_offset` の local file header を自分で読み、圧縮データの開始位置を返す（name_len／extra_len は local header 自身から読む）。
    読めない・シグネチャ不一致なら None（呼び出し元は拒否）。
    """
    try:
        f.seek(info.header_offset)
        header = f.read(_LOCAL_HEADER_FIXED_SIZE)
    except OSError:
        return None
    if len(header) != _LOCAL_HEADER_FIXED_SIZE or header[:4] != _LOCAL_HEADER_SIG:
        return None
    name_len, extra_len = struct.unpack_from("<HH", header, 26)
    return info.header_offset + _LOCAL_HEADER_FIXED_SIZE + name_len + extra_len


def _has_overlapping_ranges(bounds: list[tuple[int, int]]) -> bool:
    """圧縮データ区間 `[start, end)` の集合に重なり（同一 `header_offset` を含む）があるか。境界が接するだけなら許す。"""
    ordered = sorted(bounds)
    prev_end = -1
    for start, end in ordered:
        if start < prev_end:
            return True
        prev_end = max(prev_end, end)
    return False


def _zip_actual_size_error(f) -> dict | None:
    """展開サイズの実測検査。central directory の宣言値（`file_size`／CRC）に依存せず、各 entry の圧縮データを local file header から特定し、
    `zlib.decompressobj(-15)` で `max_length` 付きに伸長して実出力バイト数を累計する（stored は読んだ分が出力）。
    累計が展開上限を超えたら拒否。加えて (a) 圧縮データを使い切っても終端に達しない、(b) 実出力が宣言 `file_size` と食い違う、
    (c) 圧縮方式が stored／deflate 以外、のいずれも拒否する。
    伸長の前に全 entry の圧縮データ区間の重なりを見て拒否する（同じ実データを entry 数だけ伸長させる増幅を防ぐ）。
    """
    total = 0
    budget = _max_unzip_bytes()
    try:
        f.seek(0)
        with zipfile.ZipFile(f) as zf:
            infos = [info for info in zf.infolist() if not info.is_dir()]
            data_starts: list[int] = []
            for info in infos:
                data_start = _zip_entry_data_start(f, info)
                if data_start is None:
                    return dict(_UNZIP_SIZE_ERROR)
                data_starts.append(data_start)
            if _has_overlapping_ranges([(ds, ds + info.compress_size)
                                       for ds, info in zip(data_starts, infos)]):
                return dict(_UNZIP_SIZE_ERROR)
            for info, data_start in zip(infos, data_starts):
                if info.compress_type not in _ZIP_SUPPORTED_METHODS:
                    return dict(_UNZIP_SIZE_ERROR)
                try:
                    f.seek(data_start)
                except OSError:
                    return dict(_UNZIP_SIZE_ERROR)
                remaining = info.compress_size
                actual = 0
                decompressor = (zlib.decompressobj(-15)
                                if info.compress_type == zipfile.ZIP_DEFLATED else None)
                while remaining > 0:
                    chunk = f.read(min(_ZIP_READ_CHUNK_BYTES, remaining))
                    if not chunk:
                        return dict(_UNZIP_SIZE_ERROR)  # compress_size ぶん読み切れない＝壊れている
                    remaining -= len(chunk)
                    if decompressor is None:
                        out_len = len(chunk)  # stored: 読んだ分がそのまま出力
                    else:
                        try:
                            out_len = len(decompressor.decompress(chunk, max(1, budget - total + 1)))
                        except zlib.error:
                            return dict(_UNZIP_SIZE_ERROR)
                    actual += out_len
                    total += out_len
                    if total > budget:
                        return dict(_UNZIP_SIZE_ERROR)
                if decompressor is not None and not decompressor.eof:
                    return dict(_UNZIP_SIZE_ERROR)
                if actual != info.file_size:
                    return dict(_UNZIP_SIZE_ERROR)
    except zipfile.BadZipFile:
        return None
    except OSError:
        return None
    finally:
        try:
            f.seek(0)
        except OSError:
            pass
    return None


_PRECHECKED: "contextvars.ContextVar[set | None]" = contextvars.ContextVar("office_prechecked", default=None)


@contextlib.contextmanager
def precheck_once():
    """このブロックの間、同じ実体（dev・ino・mtime・ctime・size が同じ）への zip の確かめを、通った 1 回だけにする（サイズの確かめは毎回）。"""
    token = _PRECHECKED.set(set())
    try:
        yield
    finally:
        _PRECHECKED.reset(token)


def _fd_key(f) -> tuple | None:
    try:
        st = os.fstat(f.fileno())
    except (OSError, AttributeError, ValueError):
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _precheck_office(f) -> dict | None:
    """xlsx／docx／pptx 共通の事前検査（サイズ→zip 展開上限の見積もり→展開上限の実測）。reject する場合は `f` を close してエラー dict を返す。問題なければ None。
    検査が想定外の例外（zip 内のファイル名を含みうる）を送出しても、固定文言に丸めて member 名を外部へ漏らさない。
    """
    if base._too_big_fd(f):
        base._close_quiet(f)
        return dict(base._SIZE_ERROR)
    done = _PRECHECKED.get()
    key = _fd_key(f) if done is not None else None
    if key is not None and key in done:
        return None
    try:
        err = _zip_bounds_error(f)
        if err is not None:
            base._close_quiet(f)
            return err
        err = _zip_actual_size_error(f)
        if err is not None:
            base._close_quiet(f)
            return err
    except Exception:
        base._close_quiet(f)
        return dict(_OFFICE_OPEN_ERROR)
    if key is not None:
        done.add(key)
    return None
