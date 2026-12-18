"""`scripts/check-production.sh` の認証の形（`SHERPA_AUTH_MODE`）の検査。サーバ起動側の `_check_auth_mode` と同じ判定をする。"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.contract, pytest.mark.slow]

ROOT = Path(__file__).resolve().parents[2]
CHECK_PRODUCTION = ROOT / "scripts" / "check-production.sh"
_SECRET = "front-secret-" + "x" * 24


def _closed_local_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _lines(tmp_path: Path, **overrides) -> tuple[list[str], str]:
    """認証の変数だけを差し替えて流し、(NG の行, 出力の全体) を返す。"""
    env = dict(os.environ)
    env["SHERPA_ENV_FILE"] = str(tmp_path / "does-not-exist.env")
    env["PYTHON_BIN"] = sys.executable
    for name in ("SHERPA_AUTH_MODE", "SHERPA_AUTH_FRONT_SECRET", "SHERPA_AUTH_DISABLED", "SHERPA_ADMIN_PASSWORD",
                 "SHERPA_PG_DSN", "DATABASE_URL", "OPENAI_BASE_URL"):
        env.pop(name, None)
    env["PGHOST"], env["PGPORT"] = "127.0.0.1", str(_closed_local_port())
    argv = overrides.pop("_argv", (str(CHECK_PRODUCTION),))
    env.update(overrides)
    r = subprocess.run(list(argv), cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    out = r.stdout + r.stderr
    return [ln for ln in out.splitlines() if ln.startswith("NG:")], out


def _mentions(ng: list[str], word: str) -> bool:
    return any(word in ln for ln in ng)


def test_front_header_does_not_require_admin_password_but_requires_secret(tmp_path: Path):
    ng, out = _lines(tmp_path, SHERPA_AUTH_MODE=" Front_Header ", SHERPA_AUTH_FRONT_SECRET=_SECRET)
    assert not _mentions(ng, "SHERPA_ADMIN_PASSWORD") and not _mentions(ng, "SHERPA_AUTH_")
    assert _SECRET not in out

    ng, out = _lines(tmp_path, SHERPA_AUTH_MODE="front_header", SHERPA_AUTH_FRONT_SECRET="short-secret")
    assert _mentions(ng, "SHERPA_AUTH_FRONT_SECRET") and "short-secret" not in out
    ng, _ = _lines(tmp_path, SHERPA_AUTH_MODE="front_header")
    assert _mentions(ng, "SHERPA_AUTH_FRONT_SECRET") and not _mentions(ng, "SHERPA_ADMIN_PASSWORD")


@pytest.mark.parametrize("pad", ["\n", "\t", "\u3000"])
def test_front_header_secret_length_ignores_surrounding_whitespace_like_the_app(tmp_path: Path, pad: str):
    """前後の空白（改行・タブ・全角の空白）を除いて 15 文字の秘密は、アプリの起動の確かめと同じく断る。"""
    ng, _ = _lines(tmp_path, SHERPA_AUTH_MODE="front_header", SHERPA_AUTH_FRONT_SECRET=pad + "k" * 15 + pad)
    assert _mentions(ng, "SHERPA_AUTH_FRONT_SECRET")
    ng, _ = _lines(tmp_path, SHERPA_AUTH_MODE=pad + "front_header" + pad, SHERPA_AUTH_FRONT_SECRET=pad + "k" * 16 + pad)
    assert not _mentions(ng, "SHERPA_AUTH_")


def test_default_and_cookie_still_require_admin_password(tmp_path: Path):
    for extra in ({}, {"SHERPA_AUTH_MODE": "cookie"}):
        ng, _ = _lines(tmp_path, **extra)
        assert _mentions(ng, "SHERPA_ADMIN_PASSWORD") and not _mentions(ng, "SHERPA_AUTH_MODE")


def test_disabled_and_unknown_mode_are_ng(tmp_path: Path):
    ng, _ = _lines(tmp_path, SHERPA_AUTH_MODE="disabled")
    assert _mentions(ng, "SHERPA_AUTH_MODE=disabled")
    ng, _ = _lines(tmp_path, SHERPA_AUTH_MODE="front-header")
    assert _mentions(ng, "SHERPA_AUTH_MODE の値")
    ng, _ = _lines(tmp_path, SHERPA_AUTH_MODE="front_header", SHERPA_AUTH_FRONT_SECRET=_SECRET,
                   SHERPA_AUTH_DISABLED="1")
    assert _mentions(ng, "SHERPA_AUTH_DISABLED=1")


def test_reads_the_settings_the_same_way_as_the_app(tmp_path: Path):
    """値の内側の空白は除かない（アプリは打ち間違いとして起動を断る）。`SHERPA_AUTH_DISABLED` は大文字小文字を問わず食い違いとして止める。"""
    ng, _ = _lines(tmp_path, SHERPA_AUTH_MODE="front_ header", SHERPA_AUTH_FRONT_SECRET=_SECRET)
    assert _mentions(ng, "SHERPA_AUTH_MODE の値")
    for mode in ("front_header", "cookie"):
        ng, _ = _lines(tmp_path, SHERPA_AUTH_MODE=mode, SHERPA_AUTH_FRONT_SECRET=_SECRET, SHERPA_AUTH_DISABLED="True")
        assert _mentions(ng, "SHERPA_AUTH_DISABLED が有効")
    ng, _ = _lines(tmp_path, SHERPA_AUTH_DISABLED="0", SHERPA_AUTH_MODE="cookie")
    assert not _mentions(ng, "SHERPA_AUTH_DISABLED")


def test_front_header_skips_the_admin_password_check_in_db(tmp_path: Path):
    """DB の接続の設定があっても、前段のヘッダーの形では DB の admin のパスワードを確かめない（既定の形は確かめに行く）。"""
    db_check = ("admin password in DB", "admin user is not present", "admin is still using", "must_change_password=true",
                "admin password check returned", "admin password has been changed")
    _, out = _lines(tmp_path, SHERPA_AUTH_MODE="front_header", SHERPA_AUTH_FRONT_SECRET=_SECRET, PGPASSWORD="x")
    assert not any(word in out for word in db_check)
    _, out = _lines(tmp_path, PGPASSWORD="x")
    assert any(word in out for word in db_check)


def test_auth_mode_reading_does_not_depend_on_output_encoding(tmp_path: Path):
    """Python の出力の文字コードの設定で、形の読み方が変わらない。"""
    ng, _ = _lines(tmp_path, SHERPA_AUTH_MODE="クッキー", SHERPA_ADMIN_PASSWORD="Changed-pass-1!", PYTHONIOENCODING="ascii")
    assert _mentions(ng, "SHERPA_AUTH_MODE")
    ng, _ = _lines(tmp_path, SHERPA_AUTH_MODE="front_header", SHERPA_AUTH_FRONT_SECRET=_SECRET,
                   PYTHONIOENCODING="utf-8-sig")
    assert not _mentions(ng, "SHERPA_AUTH_")


def test_shell_trace_does_not_show_front_secret(tmp_path: Path):
    """環境変数で渡した前段の秘密を、台本が自分でシェルに展開しない（トレースの出力先を標準エラーと分けて流し、値が出ないことで確かめる）。"""
    ver = subprocess.run(["bash", "-c", "echo $((BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1]))"],
                         capture_output=True, text=True).stdout.strip()
    if int(ver or 0) < 401:
        pytest.skip("トレースの出力先を分ける機能（BASH_XTRACEFD）が無い bash")
    trace = tmp_path / "trace.txt"
    wrapper = ("bash", "-c", 'exec 9>"$1"; BASH_XTRACEFD=9; set -x; . "$0"', str(CHECK_PRODUCTION), str(trace))
    for mode in ("cookie", "front_header"):
        _lines(tmp_path, _argv=wrapper, SHERPA_AUTH_MODE=mode, SHERPA_AUTH_FRONT_SECRET=_SECRET)
        traced = trace.read_text(errors="replace")
        assert "SHERPA_AUTH_MODE" in traced and _SECRET not in traced
