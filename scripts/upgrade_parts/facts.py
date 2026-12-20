"""旧の環境の、DB に残らない事実（系統・サービスから Codex CLI が見えるか・Codex のログイン情報・サンドボックス・動いているプロセス）。
守ること: ファイルは有無だけを見る。中身・宛先・パスを返さない。
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from . import common

# 旧の版のアプリとワーカーの起動の形（どれか 1 つでも動いていれば「止めた後」にしない）。
# API は ASGI の起動役（uvicorn・gunicorn・hypercorn）に sherpa の名前か SHERPA_ASGI_APP を渡した形、
# ワーカーと道具のサーバーは `-m sherpa.…`、見張りの台本は run-*.sh。
_ASGI = re.compile(r"\b(uvicorn|gunicorn|hypercorn)\b")
_SHERPA_APP = re.compile(r"\bsherpa\.[A-Za-z_.]+:[A-Za-z_]+")
_MODULE = re.compile(r"(^|\s)-m\s+sherpa(\.|\s|$)")
_RUNNER = re.compile(r"\brun-(api|ingest-worker|answer-worker|mcp)\.sh\b")
# ストアのコンテナ（残してよいもの）。ほかの同じ箱のコンテナ（OCR のワーカーなど）は止める。
STORE_SERVICES = ("postgres", "elasticsearch", "neo4j")
_OFF = ("0", "false", "no", "off", "")


def family(root: Path) -> str | None:
    """旧の系統。個人ファイルだけの質問を Codex で答える作りがあれば "oct"、無ければ "v0198"。読めなければ None。"""
    try:
        text = (root / "sherpa" / "providers" / "__init__.py").read_text(encoding="utf-8")
    except OSError:
        return None
    return "oct" if "def personal_only_provider_for" in text else "v0198"


def systemd_env() -> dict:
    """systemd の常駐に直接書いた環境変数（無ければ空）。"""
    if not shutil.which("systemctl"):
        return {}
    out = common.run(["systemctl", "show", "-p", "Environment", "--value", "sherpa-api"], 10) or ""
    env = {}
    for word in out.split():
        if "=" in word:
            k, v = word.split("=", 1)
            env[k] = v
    return env


def service_value(env: dict, sd_env: dict, key: str) -> str | None:
    """設定ファイル ＞ systemd の常駐の順で値を引く（無ければ None）。"""
    if key in env:
        return env[key]
    return sd_env.get(key)


def sandbox(env: dict, sd_env: dict, env_readable: bool) -> bool | None:
    """Codex のサンドボックスの実効値。設定ファイルが読めず、値も無ければ None。"""
    v = service_value(env, sd_env, "SHERPA_CODEX_SANDBOX")
    if v is None:
        return True if env_readable else None
    return v.strip().lower() not in _OFF


def codex_home(env: dict, sd_env: dict, service_home: Path) -> Path:
    v = service_value(env, sd_env, "CODEX_HOME")
    return Path(v) if v else service_home / ".codex"


def auth_json(home: Path, service_home: Path) -> bool | None:
    """サービスを動かす利用者の Codex のログイン情報の有無。読めなければ None。"""
    if not os.access(service_home, os.X_OK) or (home.is_dir() and not os.access(home, os.X_OK)):
        return None
    return (home / "auth.json").exists()


def config_provider(home: Path) -> bool | None:
    """Codex の設定ファイルで接続先を指定しているか。"""
    try:
        return bool(re.search(r"(?m)^\s*model_provider", (home / "config.toml").read_text(encoding="utf-8")))
    except FileNotFoundError:
        return False
    except OSError:
        return None


def _bundled_cli(root: Path) -> bool:
    t = root / "tools" / "codex"
    need = [t / "bin" / "codex", t / "bin" / "codex-code-mode-host", t / "codex-path" / "rg"]
    layouts = (t / "bin" / "codex-exec-server", t / "codex-resources" / "zsh" / "bin" / "zsh")
    if os.uname().sysname == "Linux":
        need.append(t / "codex-resources" / "bwrap")
    return all(os.access(p, os.X_OK) for p in need) and any(os.access(p, os.X_OK) for p in layouts)


def is_app_command(cmd: str, asgi_app: str | None = None) -> bool:
    """旧の版のアプリ・ワーカー・道具のサーバー・見張りの台本のコマンド行か。"""
    if _MODULE.search(cmd) or _RUNNER.search(cmd):
        return True
    if _ASGI.search(cmd):
        return bool(_SHERPA_APP.search(cmd) or (asgi_app and asgi_app in cmd.split()))
    return False


def app_processes(asgi_app: str | None = None) -> list[tuple[int, int]] | None:
    """動いている旧の版のアプリとワーカーの（番号, 利用者の番号）。`ps` が失敗した・空なら None（確かめられない）。"""
    out = common.run(["ps", "-e", "-o", "pid=,uid=,args="], 10)
    if not out or not out.strip():
        return None
    found = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit() and int(parts[0]) != os.getpid() \
                and is_app_command(parts[2], asgi_app):
            found.append((int(parts[0]), int(parts[1])))
    return found


def app_containers(project: str) -> list[str] | None:
    """同じ箱で動いている、ストア以外のコンテナ（OCR のワーカーなど）の名前。Docker を読めなければ None。"""
    out = common.run(["docker", "ps", "--filter", f"label=com.docker.compose.project={project}",
                      "--format", '{{.Names}} {{.Label "com.docker.compose.service"}}'], 15)
    if out is None:
        return None
    names = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] not in STORE_SERVICES:
            names.append(parts[0])
    return names


def active_units() -> int | None:
    """動いている sherpa- の systemd の常駐の数。systemd が無ければ 0、読めなければ None。"""
    if not shutil.which("systemctl"):
        return 0
    out = common.run(["systemctl", "list-units", "--type=service", "--state=active", "--no-legend"], 10)
    if out is None:
        return None
    return sum(1 for line in out.splitlines() if "sherpa-" in line)


def unit_user() -> str | None:
    """systemd の常駐（sherpa-api）を動かす利用者。常駐が無ければ None、User の無い常駐は root。"""
    if not shutil.which("systemctl"):
        return None
    state = (common.run(["systemctl", "show", "-p", "LoadState", "--value", "sherpa-api"], 10) or "").strip()
    if state != "loaded":
        return None
    return (common.run(["systemctl", "show", "-p", "User", "--value", "sherpa-api"], 10) or "").strip() or "root"


def other_service_user(procs, unit: str | None) -> bool:
    """サービスを、流している人と別の利用者が動かしているか。"""
    import getpass
    if unit is not None and unit != getpass.getuser():
        return True
    return any(uid != os.getuid() for _, uid in procs or [])


def cli_visible(root: Path, pids: list[int]) -> bool | None:
    """サービスから Codex CLI が見えるか。同梱の一式がそろうか、動いているサービスの PATH にあれば真。決められなければ None。"""
    if _bundled_cli(root):
        return True
    for pid in pids:
        try:
            raw = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            continue
        path = next((x[5:] for x in raw.decode("utf-8", "replace").split("\0") if x.startswith("PATH=")), None)
        if path is not None:
            return shutil.which("codex", path=path) is not None
    return None


def collect(root: Path, env: dict, env_readable: bool, service_home: Path | None, *, live: bool, project: str) -> dict:
    """事実をまとめる。`live` のときだけ、サービスから Codex CLI が見えるかを調べる。
    `service_home` を付けずに、サービスを別の利用者が動かしていれば、ログイン情報は決められない（None）。"""
    sd = systemd_env()
    procs = app_processes(service_value(env, sd, "SHERPA_ASGI_APP"))
    other = other_service_user(procs, unit_user())
    home_base = service_home or Path(os.path.expanduser("~"))
    home = codex_home(env, sd, home_base)
    auth = None if service_home is None and other else auth_json(home, home_base)
    return {"family": family(root), "sandbox": sandbox(env, sd, env_readable),
            "auth_json": auth, "codex_config_provider": config_provider(home),
            "service_home_needed": service_home is None and other,
            "cli": cli_visible(root, [p for p, _ in procs or []]) if live else None,
            "processes": None if procs is None else len(procs), "units": active_units(),
            "containers": None if (ct := app_containers(project)) is None else len(ct), "container_names": ct or []}
