"""起動スクリプトのポート/ホスト解決（2026-08-17）。"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from _fake_bin import write_fake

pytestmark = pytest.mark.contract

ROOT = Path(__file__).resolve().parents[2]
COMMON = ROOT / "scripts" / "lib/run-common.sh"


def _resolve(env_file: Path, extra_env: dict[str, str] | None = None) -> tuple[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("SHERPA_PORT", "SHERPA_HOST")}
    env["SHERPA_ENV_FILE"] = str(env_file)
    env.update(extra_env or {})
    r = subprocess.run(
        ["bash", "-c", f'ROOT="{ROOT}"; . "{COMMON}"; printf "%s %s" "$SHERPA_PORT" "${{SHERPA_HOST:-<unset>}}"'],
        env=env, capture_output=True, text=True, timeout=30, check=True,
    )
    port, host = r.stdout.split(" ", 1)
    return port, host


def test_dotenv_port_and_host_resolution_and_start_chain(tmp_path: Path):
    f = tmp_path / ".env"
    f.write_text('SHERPA_PORT=9123\nSHERPA_HOST="0.0.0.0"\n', encoding="utf-8")
    assert _resolve(f) == ("9123", "0.0.0.0")
    assert _resolve(f, {"SHERPA_PORT": "7000"})[0] == "7000"   # 明示の環境変数が設定ファイルに勝つ
    g = tmp_path / "other.env"
    g.write_text("OPENAI_API_KEY=x\n", encoding="utf-8")
    assert _resolve(g) == ("8000", "<unset>")
    # start.sh が export した値を run-api.sh が「明示指定」と扱っても、設定ファイルの値が最終的に uvicorn へ渡る
    env = {k: v for k, v in os.environ.items() if k not in ("SHERPA_PORT", "SHERPA_HOST")}
    env["SHERPA_ENV_FILE"] = str(f)
    script = (
        f'ROOT="{ROOT}"; . "{COMMON}"; PORT="${{SHERPA_PORT:-8000}}"; export SHERPA_PORT="$PORT"; '
        '_PRE_PORT="${SHERPA_PORT:-}"; set -a; . "$SHERPA_ENV_FILE"; set +a; '
        '[ -n "$_PRE_PORT" ] && SHERPA_PORT="$_PRE_PORT"; printf "%s" "${SHERPA_PORT:-8000}"'
    )
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30, check=True)
    assert r.stdout == "9123"


SCRIPTS = ROOT / "scripts"


def test_dotenv_is_read_only_through_run_common_helpers():
    """`. .env` / `. "$ENV_FILE"` の直 source を run-common.sh 以外に残さない（優先順位が割れる根）。"""
    offenders = []
    for f in sorted(SCRIPTS.rglob("*.sh")):
        if f.name == "run-common.sh":
            continue
        for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if (". ./.env" in code or '. "$ENV_FILE"' in code or ". .env" in code or "source .env" in code
                    or ('. "$ROOT/.env"' in code)):
                offenders.append(f"{f.name}:{i}: {line.strip()}")
    assert not offenders, "\n".join(offenders)
    common = (SCRIPTS / "lib/run-common.sh").read_text(encoding="utf-8")
    assert "sherpa_env_default()" in common and "sherpa_source_dotenv()" in common
    for name in ("maintenance/nuke.sh", "ocr/ocr-up.sh", "run-api.sh", "install/bootstrap.sh"):
        assert 'run-common.sh"' in (SCRIPTS / name).read_text(encoding="utf-8"), f"{name} が run-common を読んでいない"


def test_source_dotenv_keeps_explicit_env_for_every_variable(tmp_path: Path):
    """sherpa_source_dotenv は全変数について「呼び出し前から環境にあった値」を守る（2変数限定ではない）。"""
    f = tmp_path / ".env"
    f.write_text('SHERPA_VERSION=v-from-dotenv\nSHERPA_UID=uid-from-dotenv\nexport SHERPA_KB_DIR="/kb/dotenv"\n', encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("SHERPA_")}
    env.update(SHERPA_ENV_FILE=str(f), SHERPA_VERSION="v-explicit")
    r = subprocess.run(
        ["bash", "-c", f'ROOT="{ROOT}"; . "{COMMON}"; sherpa_source_dotenv; printf "%s %s %s" "$SHERPA_VERSION" "$SHERPA_UID" "$SHERPA_KB_DIR"'],
        env=env, capture_output=True, text=True, timeout=30, check=True,
    )
    assert r.stdout == "v-explicit uid-from-dotenv /kb/dotenv", r.stdout


def _fake_codex(bin_dir: Path, log: Path) -> None:
    """偽 codex: `login --with-api-key` で stdin のキーを CODEX_HOME/auth.json に書く（本物と同じ形）。"""
    p = bin_dir / "codex"
    write_fake(p,
        "#!/usr/bin/env bash\n"
        f"echo \"$*\" >> {str(log)!r}\n"
        'if [ "$1 $2" = "login --with-api-key" ]; then read -r k; mkdir -p "$CODEX_HOME"; '
        'printf \'{"auth_mode":"apikey","OPENAI_API_KEY":"%s"}\' "$k" > "$CODEX_HOME/auth.json"; exit 0; fi\n'
        "exit 0\n")


def _ensure_auth(tmp_path: Path, env_key: str, home: Path, log: Path) -> tuple[int, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    _fake_codex(bin_dir, log)
    envf = tmp_path / ".env"
    envf.write_text(f"OPENAI_API_KEY={env_key}\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "CODEX_HOME")}
    env.update(PATH=f"{bin_dir}:{env['PATH']}", SHERPA_ENV_FILE=str(envf), CODEX_HOME=str(home))
    # source 後に偽 codex を先頭へ付け直す: run-common.sh は `make start` で入った `tools/codex/bin` を
    # PATH の先頭へ足すので、そのままだと本物の codex が偽より先に見つかる。
    r = subprocess.run(["bash", "-c", f'. "{COMMON}"; PATH="{bin_dir}:$PATH"; sherpa_codex_ensure_auth; echo rc=$?'],
                       env=env, capture_output=True, text=True, timeout=30)
    return int(r.stdout.strip().rsplit("rc=", 1)[1]), r.stdout + r.stderr


def test_codex_auth_is_done_from_dotenv_key_and_is_idempotent(tmp_path: Path):
    home, log = tmp_path / "home", tmp_path / "log"
    rc, out = _ensure_auth(tmp_path, "sk-real-1", home, log)
    assert rc == 0 and "認証しました" in out
    assert '"OPENAI_API_KEY":"sk-real-1"' in (home / "auth.json").read_text(encoding="utf-8")
    rc2, out2 = _ensure_auth(tmp_path, "sk-real-1", home, log)          # 同じキー → 何もしない
    assert rc2 == 0 and "認証しました" not in out2
    assert log.read_text(encoding="utf-8").count("login --with-api-key") == 1


def test_codex_auth_skips_placeholder_and_respects_subscription_login(tmp_path: Path):
    home, log = tmp_path / "home", tmp_path / "log"
    rc, _ = _ensure_auth(tmp_path, "sk-REPLACE_ME", home, log)         # プレースホルダ → 未実施
    assert rc == 1 and not (home / "auth.json").exists()
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text('{"auth_mode":"chatgpt","tokens":{}}', encoding="utf-8")
    rc2, out2 = _ensure_auth(tmp_path, "sk-real-2", home, log)         # サブスク認証済み → 触らない
    assert rc2 == 0 and "chatgpt" in (home / "auth.json").read_text(encoding="utf-8")
    assert "login --with-api-key" not in (log.read_text(encoding="utf-8") if log.exists() else "")


def test_lan_can_be_persisted_in_dotenv_and_explicit_flag_wins(tmp_path: Path):
    """.env の SHERPA_LAN=1 で make start が常に LAN 公開／コマンドラインの LAN= が優先。"""
    f = tmp_path / ".env"
    f.write_text("SHERPA_LAN=1\n", encoding="utf-8")
    base = {k: v for k, v in os.environ.items() if k not in ("LAN", "SHERPA_LAN")}
    base["SHERPA_ENV_FILE"] = str(f)
    snippet = f'ROOT="{ROOT}"; . "{COMMON}"; sherpa_env_default SHERPA_LAN; LAN="${{LAN:-${{SHERPA_LAN:-0}}}}"; printf "%s" "$LAN"'
    assert subprocess.run(["bash", "-c", snippet], env=base, capture_output=True, text=True, timeout=30).stdout == "1"
    assert subprocess.run(["bash", "-c", snippet], env=dict(base, LAN="0"), capture_output=True, text=True, timeout=30).stdout == "0"
    assert 'sherpa_env_default SHERPA_LAN' in (ROOT / "scripts" / "start.sh").read_text(encoding="utf-8")


def test_env_default_strips_inline_comments_like_compose(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "A=2         # 本数\nB=\"mobile\"  # c\nC=ab#cd\nD=\"x # y\"\nE='s q' # c\nF= v # c\nG= # 既定\nH=#abc\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in {"A", "B", "C", "D", "E", "F", "G", "H"}}
    env["SHERPA_ENV_FILE"] = str(env_file)
    r = subprocess.run(
        ["bash", "-c", f'ROOT="{ROOT}"; . "{COMMON}"; sherpa_env_default A B C D E F G H; '
                       'printf "[%s]" "$A" "$B" "$C" "$D" "$E" "$F" "${G-unset}" "$H"'],
        env=env, capture_output=True, text=True, timeout=30, check=True)
    assert r.stdout == "[2][mobile][ab#cd][x # y][s q][v][][#abc]"
