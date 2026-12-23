"""バックアップ・復元の契約試験で使う環境と控えを作る。"""
from __future__ import annotations

import hashlib
import subprocess
import tarfile
from pathlib import Path

from _backup_docker import _STORE_FILES, _fake_docker, _store_archive

ROOT = Path(__file__).resolve().parents[2]
BACKUP = ROOT / "scripts" / "backup.sh"
RESTORE = ROOT / "scripts" / "restore.sh"
RUN_COMMON = ROOT / "scripts" / "lib/run-common.sh"
COMMON = f'. "{RUN_COMMON}"; '
_NAME_KEYS = ("COMPOSE_PROJECT_NAME", "SHERPA_COMPOSE_PROJECT", "REPLACE", "YES")


def _run(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60, cwd=ROOT)


def _env_for(tmp_path: Path, env: dict[str, str], project: str = "sherpa-wftest") -> dict[str, str]:
    users = tmp_path / "users"
    users.mkdir(exist_ok=True)
    (users / "u1.txt").write_text("x", encoding="utf-8")
    dotenv = tmp_path / "env"
    dotenv.write_text("SHERPA_PORT=8000\nOPENAI_API_KEY=dummy\n", encoding="utf-8")
    env.pop("REPLACE", None)
    env.update(
        {
            "COMPOSE_PROJECT_NAME": project,
            "SHERPA_COMPOSE_PROJECT": project,
            "SHERPA_BACKUP_DIR": str(tmp_path / "bk"),
            "SHERPA_USERS_DIR": str(users),
            "SHERPA_CHAT_EXTENSIONS_DIR": str(tmp_path.resolve() / "plugins"),
            "SHERPA_ENV_FILE": str(dotenv),
            "RUN_DIR": str(tmp_path / "run"),
        }
    )
    return env


def _make_backup_dir(tmp_path: Path, tamper: bool, *, with_volume: bool = True, project: str = "sherpa-wftest",
                     host: str = "t", extra: tuple[str, ...] = ()) -> Path:
    bk = tmp_path / "bk" / "20260818-000000"
    (bk / "volumes").mkdir(parents=True)
    files = {}
    payload = tmp_path / "payload.txt"
    payload.write_text("restored", encoding="utf-8")
    names = ["users.tar.gz", "env"]
    if with_volume:
        names.extend(f"volumes/{project}_{store}.tar.gz" for store in _STORE_FILES)
    for name in names:
        p = bk / name
        if name.startswith("volumes/"):
            _store_archive(p, name.removeprefix(f"volumes/{project}_").removesuffix(".tar.gz"))
        elif name.endswith(".tar.gz"):
            with tarfile.open(p, "w:gz") as tf:
                tf.add(payload, arcname="payload.txt")
        else:
            p.write_text("OPENAI_API_KEY=backup-secret\nSHERPA_PORT=9000\n", encoding="utf-8")
        files[name] = hashlib.sha256(p.read_bytes()).hexdigest()
    if tamper:
        # 改ざんは「別内容の正しい tar.gz」にする（非 tar だと後段の tar tzf で止まり sha256 ゲートの欠落を検出できない）
        evil = tmp_path / "evil.txt"
        evil.write_text("evil", encoding="utf-8")
        with tarfile.open(bk / "users.tar.gz", "w:gz") as tf:
            tf.add(evil, arcname="u1.txt")
    lines = ["sherpa_backup=1", "version=0.1.0", "created=now", f"host={host}", f"project={project}",
             "work_image=postgres:16", *extra, "complete=1", "[sha256]"]
    lines += [f"{h}  {n}" for n, h in sorted(files.items())]
    (bk / "MANIFEST").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return bk




def _named_env(tmp_path: Path, env_body: str, **fake) -> tuple[dict[str, str], Path]:
    """名前の設定を設定ファイルにだけ書いた環境（シェルの環境変数には名前を置かない）。"""
    arglog = tmp_path / "args.log"
    env = _fake_docker(tmp_path / "bin", arglog, **fake)
    for k in (*_NAME_KEYS, "BASE", "SHERPA_DERIVED_DIR"):
        env.pop(k, None)
    env = _env_for(tmp_path, env)
    for k in ("COMPOSE_PROJECT_NAME", "SHERPA_COMPOSE_PROJECT"):
        env.pop(k)
    Path(env["SHERPA_ENV_FILE"]).write_text("SHERPA_PORT=8000\n" + env_body, encoding="utf-8")
    env["RUN_DIR"] = str(tmp_path / "run")
    return env, arglog


def _log(arglog: Path) -> str:
    return arglog.read_text(encoding="utf-8") if arglog.exists() else ""


def _marker(tmp_path: Path, project: str = "sherpa-wftest") -> Path:
    return tmp_path / "run" / f"restore-in-progress.{project}"


def _untouched(tmp_path: Path, arglog: Path) -> None:
    log = _log(arglog)
    assert "volume rm" not in log and "volume create" not in log and "xzf" not in log, log
    assert (tmp_path / "users" / "u1.txt").exists() and not list(tmp_path.glob("users.before-restore-*"))
    assert not _marker(tmp_path).exists()
