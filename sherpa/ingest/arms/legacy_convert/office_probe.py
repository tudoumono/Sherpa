"""Office COM の動作形態（http／direct）の検出と、ワーカーの疎通（healthz）・使えるアプリと拡張子の判定。

設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path


# 拡張子 → office_com ワーカーが使うアプリ名（healthz の versions dict のキーと一致・`deploy/office-com-worker.ps1` の `$script:ExtMap` と対応）。アプリ単位でゲートするために使う（Word のみ導入の環境へ .xls を投入しないため）。
_EXT_APP: dict[str, str] = {".doc": "word", ".xls": "excel", ".ppt": "powerpoint"}

_OFFICE_COM_HEALTH_TIMEOUT = 2.0  # office_com(http) /healthz の短タイムアウト（到達判定）
_OFFICE_COM_HEALTH_TTL = 30.0  # http /healthz の結果をプロセス内でキャッシュする秒数（到達可否・versions）

# direct モード: ps1 の one-shot は起動コスト（~1-3s）があるため長め TTL でキャッシュする。
_OFFICE_COM_DIRECT_HEALTH_TTL = 300.0  # direct `-Healthz` one-shot の結果をキャッシュする秒数
_DIRECT_HEALTH_TIMEOUT = 15.0  # direct `-Healthz` one-shot 自体のタイムアウト（powershell 起動＋レジストリ参照）


# direct モードの powershell.exe 既定パス（WSL interop・env SHERPA_POWERSHELL_BIN で上書き可）。
_DEFAULT_POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"


# office_com(http) ワーカー /healthz の結果を URL 毎に短TTLキャッシュする。値は (monotonic 取得時刻, healthz dict | None)。失敗（None）も同じ TTL でキャッシュする（叩き過ぎ防止）。
_healthz_cache: dict[str, tuple[float, dict | None]] = {}

# office_com(direct) `-Healthz` one-shot の結果を powershell.exe パス毎に長め TTL でキャッシュする。
_direct_healthz_cache: dict[str, tuple[float, dict | None]] = {}

# /mnt/<drive>/rest → <DRIVE>:\rest 変換用（単一ドライブ文字＋任意の残り。/mnt/c と /mnt/c/ も許容）。
_MNT_DRIVE = re.compile(r"^/mnt/([a-zA-Z])(?:/(.*))?$")


# direct モード検出（WSL interop の powershell.exe）

def _powershell_bin() -> str | None:
    """direct モードで使う powershell.exe の絶対パス。env `SHERPA_POWERSHELL_BIN`（絶対パス化＋実行可検査）＞ 既定 `/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe`。未検出は None（direct 無効）。

    env を明示設定したら override のみを見る（既定パスへフォールバックしない）。テストで direct を無効化できる。
    """
    override = os.environ.get("SHERPA_POWERSHELL_BIN")
    if override is not None:
        try:
            p = Path(override).expanduser().resolve()
        except OSError:
            return None
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        return None
    p = Path(_DEFAULT_POWERSHELL)
    if p.is_file() and os.access(p, os.X_OK):
        return str(p)
    return None


def powershell_available() -> bool:
    """direct モードの powershell.exe が検出できるか（設定画面の「direct 検出状態」表示用）。"""
    return _powershell_bin() is not None


def _ps1_path() -> Path:
    """direct モードで one-shot 実行する office-com-worker.ps1 の WSL パス（repo の deploy/ 配下）。"""
    return Path(__file__).resolve().parents[4] / "deploy" / "office-com-worker.ps1"


def _ps1_win_path() -> str | None:
    """`_ps1_path()` を powershell.exe が -File で読める Windows パス（`\\\\wsl.localhost\\{distro}\\...`）へ変換する。ファイル欠落／distro 不明で変換不能は None。"""
    p = _ps1_path()
    if not p.is_file():
        return None
    return wsl_to_windows_path(str(p))


def office_com_mode() -> str:
    """office_com の動作形態を返す: "http"（URL 設定済み＝別ホストのワーカー）｜"direct"（URL 未設定かつ powershell.exe 検出＝同一マシンの interop one-shot・既定）｜"unavailable"（どちらも無し＝未対応表示）。"""
    if _office_com_url() is not None:
        return "http"
    if _powershell_bin() is not None:
        return "direct"
    return "unavailable"


# office_com（http: Windows 側ワーカーへの HTTP）

def _office_com_url() -> str | None:
    """office_com ワーカーの base URL（env `SHERPA_OFFICE_COM_URL`・末尾 `/` は落とす）。未設定は None（到達不可扱い）。"""
    raw = os.environ.get("SHERPA_OFFICE_COM_URL")
    if not raw or not raw.strip():
        return None
    return raw.strip().rstrip("/")


def _office_com_token() -> str | None:
    """ワーカーへ送る共有シークレット（env `SHERPA_OFFICE_COM_TOKEN`）。未設定は None（ワーカーが必須なら 401→到達不可）。"""
    tok = os.environ.get("SHERPA_OFFICE_COM_TOKEN")
    return tok if tok else None


def _office_com_headers(extra: dict | None = None) -> dict:
    """共有シークレットヘッダ（設定時のみ）＋追加ヘッダ。"""
    headers = dict(extra or {})
    tok = _office_com_token()
    if tok:
        headers["X-Sherpa-Token"] = tok
    return headers


def office_com_configured() -> bool:
    """office_com ワーカーの URL が設定されているか（「未設定」と「設定済みだが不達」を UI で区別するため）。"""
    return _office_com_url() is not None


def office_com_configured_url() -> str | None:
    """設定画面の接続テスト（`POST /system/office-worker/probe`）が body 省略時に使う「保存済み」URL。現状は env `SHERPA_OFFICE_COM_URL` のみ（system_settings には url/token を持たない）。未設定は None。"""
    return _office_com_url()


def _fetch_healthz(url: str) -> dict | None:
    """`GET {url}/healthz` を短タイムアウトで叩き、{ok:true,...} なら dict、それ以外/失敗は None（fail-safe）。"""
    req = urllib.request.Request(url + "/healthz", method="GET", headers=_office_com_headers())
    try:
        with urllib.request.urlopen(req, timeout=_OFFICE_COM_HEALTH_TIMEOUT) as r:
            raw = r.read()
        data = json.loads(raw) if raw else {}
    except Exception:
        return None
    if isinstance(data, dict) and data.get("ok"):
        return data
    return None


def _cached_healthz(cache: dict[str, tuple[float, dict | None]], key: str, ttl: float, fetch) -> dict | None:
    """`cache[key]` が `ttl` 秒以内ならそれを返し、さもなくば `fetch(key)` を呼んで覚える（失敗の None も覚える）。"""
    now = time.monotonic()
    cached = cache.get(key)
    if cached is not None and (now - cached[0]) < ttl:
        return cached[1]
    data = fetch(key)
    cache[key] = (now, data)
    return data


def _healthz_http() -> dict | None:
    """http モードの healthz（到達可なら {ok,versions,worker} dict・不達/未設定は None）。

    URL 毎に短TTL（`_OFFICE_COM_HEALTH_TTL` 秒）でプロセス内キャッシュする。失敗（None）も同じ TTL でキャッシュする。
    """
    url = _office_com_url()
    if not url:
        return None
    return _cached_healthz(_healthz_cache, url, _OFFICE_COM_HEALTH_TTL, _fetch_healthz)


def _run_healthz_direct(ps_bin: str) -> dict | None:
    """direct モードの healthz＝ps1 を `-Healthz` で one-shot 実行し stdout の JSON を読む（COM は起動せず、レジストリ参照の軽量判定）。非0終了/タイムアウト/JSON 不正/ok でないは None。"""
    ps1_win = _ps1_win_path()
    if ps1_win is None:
        return None
    cmd = [ps_bin, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-File", ps1_win, "-Healthz"]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=_DIRECT_HEALTH_TIMEOUT,
                              start_new_session=True)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or b"").decode("utf-8", "replace").strip().lstrip("\ufeff")
    try:
        data = json.loads(out) if out else None
    except ValueError:
        return None
    if isinstance(data, dict) and data.get("ok"):
        return data
    return None


def _healthz_direct() -> dict | None:
    """direct モードの healthz（powershell.exe パス毎に長め TTL `_OFFICE_COM_DIRECT_HEALTH_TTL` でキャッシュ）。失敗（None）も同じ TTL でキャッシュする。"""
    ps_bin = _powershell_bin()
    if not ps_bin:
        return None
    return _cached_healthz(_direct_healthz_cache, ps_bin, _OFFICE_COM_DIRECT_HEALTH_TTL, _run_healthz_direct)


def office_com_healthz() -> dict | None:
    """office_com の healthz 応答（モードに応じて http/direct を使い分け・到達可なら {ok,versions,worker} dict）。未設定・powershell 未検出（unavailable）は None。"""
    mode = office_com_mode()
    if mode == "http":
        return _healthz_http()
    if mode == "direct":
        return _healthz_direct()
    return None


def office_com_available() -> bool:
    """office_com ワーカーが到達可か（URL 設定済み かつ /healthz が 200 で {ok:true}）。未設定/不達は False（fail-safe）。"""
    return office_com_healthz() is not None


def probe_office_com(url: str, token: str | None = None, timeout: float | None = None) -> dict:
    """任意の url/token で office_com ワーカーの到達性を検査する（設定画面の接続テスト用）。

    保存済み設定（env 由来）は使わず、呼び出し元が渡した値だけで `/healthz` を1回叩く（保存前に確認できる・保存はしない）。戻り値 `{ok, detail, versions}`。到達不可/認証失敗/応答不正はすべて `ok=False`。
    """
    u = (url or "").strip().rstrip("/")
    if not u:
        return {"ok": False, "detail": "URL が未入力です", "versions": None}
    headers = {}
    if token:
        headers["X-Sherpa-Token"] = token
    req = urllib.request.Request(u + "/healthz", method="GET", headers=headers)
    t = timeout if timeout and timeout > 0 else _OFFICE_COM_HEALTH_TIMEOUT
    try:
        with urllib.request.urlopen(req, timeout=t) as r:
            raw = r.read()
        data = json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = "認証に失敗しました（トークン不一致）" if e.code == 401 else f"HTTP {e.code}"
        return {"ok": False, "detail": detail, "versions": None}
    except Exception as e:
        return {"ok": False, "detail": f"接続できません（{e.__class__.__name__}）", "versions": None}
    if isinstance(data, dict) and data.get("ok"):
        return {"ok": True, "detail": "接続OK", "versions": data.get("versions")}
    return {"ok": False, "detail": "応答が不正です", "versions": None}


def _office_com_versions_summary() -> str | None:
    """provenance 用に healthz の versions を短い文字列へ要約する（例 `word=16.0,excel=16.0`）。取得不可は None。"""
    hz = office_com_healthz()
    if not hz:
        return None
    versions = hz.get("versions")
    if not isinstance(versions, dict):
        return None
    parts = []
    for app in ("word", "excel", "powerpoint"):
        v = versions.get(app)
        if v and not isinstance(v, bool):  # False（未導入）は載せない
            parts.append(f"{app}={v}")
    return ",".join(parts) if parts else None


def _office_com_available_apps() -> set[str]:
    """healthz の versions で検出できたアプリ名集合（word/excel/powerpoint）。不達/取得不可は空集合。

    値は False（未登録）｜True（登録はあるが版不明）｜バージョン文字列のいずれか。False 以外は「使える」扱い。
    """
    hz = office_com_healthz()
    if not hz:
        return set()
    versions = hz.get("versions")
    if not isinstance(versions, dict):
        return set()
    return {app for app in ("word", "excel", "powerpoint") if versions.get(app)}


def office_com_available_exts() -> set[str]:
    """office_com で今変換できる拡張子集合（healthz の versions で検出できたアプリ対応分のみ）。アプリ単位でゲートする（Word のみ導入の環境で .xls を毎回失敗させない）。"""
    apps = _office_com_available_apps()
    return {ext for ext, app in _EXT_APP.items() if app in apps}


def wsl_to_windows_path(p: str) -> str | None:
    """WSL パス → Windows パス（office_com ワーカーへ渡す・純関数）。

    - `/mnt/<drive>/rest` → `<DRIVE>:\\rest`（大文字ドライブ・バックスラッシュ）。
    - `/mnt` 配下でない WSL ネイティブパスは `\\\\wsl.localhost\\{distro}\\...`（distro は env `WSL_DISTRO_NAME`）。distro 不明なら None。
    - 絶対パスでない/変換不能は None（呼び出し側は未対応表示）。
    """
    if not p or not isinstance(p, str) or not p.startswith("/"):
        return None
    m = _MNT_DRIVE.match(p)
    if m:
        drive = m.group(1).upper()
        rest = (m.group(2) or "").replace("/", "\\")
        return f"{drive}:\\{rest}"
    distro = os.environ.get("WSL_DISTRO_NAME")
    if not distro:
        return None
    rest = p.lstrip("/").replace("/", "\\")
    return f"\\\\wsl.localhost\\{distro}\\{rest}"
