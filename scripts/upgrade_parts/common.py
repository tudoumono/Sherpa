"""移行の道具の共通部品（終了コード・1 行の出力・記録のファイル・設定ファイル・箱の名前・DB への直接の接続）。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

EXIT_OK, EXIT_NG, EXIT_USAGE = 0, 1, 2
OK, NG, ASK, INFO = "OK", "要対応", "要確認", "情報"
RECORD_KIND = "upgrade_check.before"
RECORD_VERSION = 1

ROOT = Path(__file__).resolve().parents[2]


class UsageError(Exception):
    """使い方・接続・記録の誤り（終了コード 2）。"""


@dataclass
class Report:
    """1 行＝番号・判定・項目・値。判定は OK / 要対応 / 要確認 / 情報。"""
    lines: list = field(default_factory=list)

    def put(self, code: str, judge: str, label: str, value) -> None:
        self.lines.append((code, judge, label, str(value)))

    def count(self, judge: str) -> int:
        return sum(1 for ln in self.lines if ln[1] == judge)

    def failed(self) -> bool:
        return self.count(NG) > 0

    def render(self) -> str:
        return "\n".join(f"{c:<5} {j:<4} {label}: {v}" for c, j, label, v in self.lines)

    def as_list(self) -> list:
        return [list(ln) for ln in self.lines]


def now_utc() -> datetime:
    return datetime.now(UTC)


def hid(value) -> str:
    """利用者 ID・モデル名などを記録に残すときの印（元の値は戻せない）。"""
    return hashlib.sha256(f"upgrade-check:{value}".encode()).hexdigest()[:20]


def hsize(n) -> str:
    """バイト数を人の読む大きさにする。"""
    if n is None:
        return "不明"
    v, units = float(n), ("B", "KB", "MB", "GB", "TB")
    i = 0
    while v >= 1024 and i < len(units) - 1:
        v /= 1024
        i += 1
    return f"{int(v)}{units[i]}" if i == 0 else f"{v:.1f}{units[i]}"


def write_record(path: str | Path, data: dict) -> Path:
    """記録を権限 0600 で書く（一時ファイルから置き換える）。"""
    p = Path(path)
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True, default=str)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    return p


def read_record(path: str | Path) -> dict:
    """`before` の記録を読む。形が違えば `UsageError`。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise UsageError(f"記録を読めません（{type(e).__name__}）") from e
    if not isinstance(data, dict) or data.get("kind") != RECORD_KIND or data.get("version") != RECORD_VERSION:
        raise UsageError("この道具の記録ではありません")
    return data


SYSTEM_ENV_FILE = Path("/etc/sherpa/sherpa.env")


def default_env_file(root: Path) -> Path:
    """設定ファイルの既定（起動の台本と同じ）: SHERPA_ENV_FILE ＞ <root>/.env。
    守ること: どちらも無い指定で常駐の設定ファイルがある機械では、どちらを読むかを決めずに `UsageError`。"""
    if os.environ.get("SHERPA_ENV_FILE"):
        return Path(os.environ["SHERPA_ENV_FILE"])
    if SYSTEM_ENV_FILE.is_file():
        raise UsageError(f"{SYSTEM_ENV_FILE} があります。--env で設定ファイルを指定してください")
    return root / ".env"


_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def parse_env(path: Path) -> dict:
    """設定ファイルを読む（値は出さない）。後に書いた行が勝つ。"""
    out: dict = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        m = _ENV_LINE.match(line)
        if not m:
            continue
        v = m.group(2).strip()
        if v[:1] in ("'", '"') and v[-1:] == v[:1] and len(v) >= 2:
            v = v[1:-1]
        else:
            v = re.sub(r"\s+#.*$", "", v).strip()
        out[m.group(1)] = v
    return out


def load_env(path: Path) -> dict:
    """設定ファイルの値を、この道具の中だけで環境変数に載せる（ファイルの値が勝つ）。"""
    env = parse_env(path)
    os.environ.update(env)
    return env


def box_name(root: Path, env: dict) -> str:
    """つなぐ箱（Compose の名前）。2 つの設定が食い違えば `UsageError`。"""
    a, b = env.get("COMPOSE_PROJECT_NAME", ""), env.get("SHERPA_COMPOSE_PROJECT", "")
    name = a
    if not name:
        try:
            for line in (root / "docker-compose.yml").read_text(encoding="utf-8").splitlines():
                if line.startswith("name:"):
                    name = line.split(":", 1)[1].strip().strip("'\"")
                    break
        except OSError:
            pass
    if b and name and b != name:
        raise UsageError("箱の名前の 2 つの設定（COMPOSE_PROJECT_NAME と SHERPA_COMPOSE_PROJECT）が食い違っています")
    name = name or b
    if not name:
        raise UsageError("箱の名前が決められません（設定ファイルと docker-compose.yml を確かめてください）")
    return name


_SESSION = "-c timezone=UTC -c DateStyle=ISO,YMD -c IntervalStyle=postgres -c extra_float_digits=1 -c statement_timeout=600000"


def connect(*, write: bool = False):
    """DB へ直接つなぐ（定義の変更を走らせない）。`write=False` は読み取り専用のセッション。"""
    import psycopg
    from psycopg.rows import dict_row

    from sherpa.store.db import _dsn
    options = _SESSION + ("" if write else " -c default_transaction_read_only=on")
    try:
        return psycopg.connect(_dsn(), row_factory=dict_row, connect_timeout=5, options=options)
    except Exception as e:
        raise UsageError(f"DB につながりません（{type(e).__name__}）") from e


def db_identity(conn) -> str:
    """DB の固有の番号の印（控えから戻した複製でも同じ値になる）。"""
    try:
        row = conn.execute("SELECT system_identifier::text AS s FROM pg_control_system()").fetchone()
        return hid(row["s"])
    except Exception:  # noqa: BLE001
        conn.rollback()
    row = conn.execute("SELECT oid::text || ':' || datname AS s FROM pg_database WHERE datname = current_database()").fetchone()
    return hid("db:" + row["s"])


def run(cmd: list, timeout: float = 20) -> str | None:
    """外の命令を流して標準出力を返す。失敗・時間切れは None。"""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def compose_container(project: str, service: str, *, all_states: bool = False) -> str | None:
    """箱の名前とサービスから、コンテナの名前を引く。"""
    cmd = ["docker", "ps", "--filter", f"label=com.docker.compose.project={project}",
           "--filter", f"label=com.docker.compose.service={service}", "--format", "{{.Names}}"]
    if all_states:
        cmd.insert(2, "-a")
    out = run(cmd, 15)
    names = [n for n in (out or "").split() if n]
    return names[0] if names else None
