"""配布版のファイル一覧を比較して、必要なときだけ更新待機と再起動を行う。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from pkg_compat import app_mismatches, check_docker, mismatches
from pkg_tool import PKG_INFO, PKG_MANIFEST, info_fingerprint, measure_expected, read_kv, record_fingerprint, run_text, sha256_file
from upgrade_archive import backup_app, unpack

RECORD = "data/.installed"
LIST = "data/.installed-manifest"
MARK = "data/.installing"


def select_file(root, filename):
    if filename:
        return Path(filename).absolute()
    files = [p for p in (root / "updates").glob("*") if p.name.endswith((".zip", ".tar.gz"))]
    if len(files) != 1:
        raise ValueError("updates/ に配布物を1つ置くか、make upgrade FILE=配布ファイル を指定してください。")
    return files[0]


def manifest(path):
    files = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        digest, _, rel = line.partition("  ")
        if (not re.fullmatch("[0-9a-f]{64}", digest) or rel in files
                or any(x in ("", ".", "..") for x in rel.split("/"))):
            raise ValueError("ファイル一覧の形式を確認してください。")
        files[rel] = digest
    return files


def version(value):
    if not re.fullmatch(r"0\.20\.\d+", value):
        raise ValueError("0.20 系の配布版専用です。他の版は移行手順を確認してください。")
    return int(value.split(".")[-1])


def check_target(root, rel):
    path = root / rel
    if path.is_symlink() or path.resolve() != path or (path.exists() and not path.is_file()):
        raise ValueError("更新先にリンクまたは通常ファイル以外の項目があります。")
    return path


def changes(root, new):
    for rel in (RECORD, LIST, MARK, PKG_MANIFEST, PKG_INFO, "data/.installed.tmp", "data/.installed.prev"):
        check_target(root, rel)
    if (root / MARK).exists() or (root / ".git").exists() or not (root / RECORD).is_file():
        raise ValueError("導入済みの配布版を指定してください。導入途中なら先に install.sh を完了してください。")
    if (root / LIST).read_bytes() != (root / PKG_MANIFEST).read_bytes():
        raise ValueError("前回の導入記録と現在のファイル一覧が一致しません。")
    old = manifest(root / LIST)
    for rel in old.keys() | new.keys():
        path = check_target(root, rel)
        if rel not in old and path.exists():
            raise ValueError(f"追加ファイルと同名のファイルが既にあります。退避してください。 {rel}")
        if rel in old and not rel.startswith("dist/offline-kit/"):
            if not path.is_file() or sha256_file(path) != old[rel]:
                raise ValueError(f"導入したファイルに変更があります。確認してください。 {rel}")
    return {k for k in old.keys() | new.keys() if old.get(k) != new.get(k)}


def measure_live(root, system, expected):
    images = "docker_engine" in expected or any(k.startswith("docker_image/") for k in expected)
    previous = os.getenv("SHERPA_DOCKER")
    command = shlex.split(previous or "docker") if images else []
    if images and not previous and shutil.which("docker") and run_text(["docker", "info"]) is None:
        command = ["sudo", "docker"]
    if not command or Path(command[0]).name != "sudo":
        return measure_expected(root, system, False, expected, app_update=True), None
    probe = [command[0], "-n", *command[1:], "info"]
    if run_text(probe) is None:
        raise ValueError("Docker を確認できません。起動状態と実行権限を確認し、sudo が必要なら sudo -v 後にやり直してください。")
    os.environ["SHERPA_DOCKER"] = shlex.join(probe[:-1])
    try:
        return measure_expected(root, system, False, expected, app_update=True), probe
    finally:
        if previous is None:
            del os.environ["SHERPA_DOCKER"]
        else:
            os.environ["SHERPA_DOCKER"] = previous


def check_release(root, info, install, *, stage, changed=True):
    target = version(info["version"])
    system = os.environ.get("SHERPA_INSTALL_PLATFORM") or f"{sys.platform}_{platform.machine()}"
    expected = info_fingerprint(info, system)
    if not expected:
        raise ValueError("配布物にこの実行環境の依存情報がありません。")
    if install:
        if root.exists() or info["kind"] != "full":
            raise ValueError("新規導入には未作成のフォルダとフルの配布物が必要です。")
        return
    record = read_kv(root / RECORD)
    current = read_kv(root / PKG_INFO)
    if any(current.get(k) != record.get(k) for k in ("version", "commit", "kind")):
        raise ValueError("現在の配布物と導入記録が一致しません。")
    if target < version(record.get("version", "")):
        raise ValueError("旧版への更新はできません。切り戻し手順を参照してください。")
    if info["kind"] == "app":
        if record.get("platform") != system:
            raise ValueError(f"導入先が異なります。前回={record.get('platform')} / 今回={system}。フルの配布物を確認してください。")
        if not changed:
            return
        measured, probe = measure_live(root, system, expected)
        bad = app_mismatches(expected, record_fingerprint(record), measured)
        if bad:
            bad.append("更新前の照合で中止しました。導入済みの部品と実行権限を確認し、依存が変わった場合はフルの配布物を指定してください。")
    elif changed and "docker_engine" in expected:
        # フル導入でも既存の Docker は入れ替えない。
        expected = {"docker_engine": expected["docker_engine"]}
        measured, probe = measure_live(root, system, expected)
        bad = mismatches(expected, measured, "今の環境")
        if bad:
            bad.append("更新前に Docker 関連パッケージの版を確認してください。")
    else:
        return
    bad = bad or check_docker(stage / "docker-compose.yml", expected, measured, run_text, probe)
    if bad:
        raise ValueError("\n".join(bad))
    return probe


def restart_args(root):
    script = """
    set -eo pipefail
    . scripts/lib/run-common.sh
    . scripts/lib/install_state.sh
    units=$(pkg_systemd_active_units)
    if [ -n "$units" ]; then echo systemd
    elif pid=$(live_matching_pid "$APP_PID_FILE" "$APP_PROC_NEEDLE"); then echo "$pid"
    elif [ "$?" = 1 ]; then echo stopped
    else exit 1; fi
    """
    try:
        state = subprocess.check_output(["bash", "-c", script], cwd=root, text=True).strip()
    except subprocess.CalledProcessError:
        raise ValueError("稼働状態を確認できません。make status で確認してください。") from None
    if state == "stopped":
        return []
    if not state.isdecimal():
        raise ValueError("systemd で稼働中、または状態を確認できません。手動の更新手順を使ってください。")
    command = subprocess.check_output(["ps", "-ww", "-p", state, "-o", "command="], text=True)
    match = re.search(r"(?:^|\s)--host (127\.0\.0\.1|0\.0\.0\.0) --port ([0-9]+)(?:\s|$)", command)
    if not match or command.count("--host") != 1 or command.count("--port") != 1:
        raise ValueError("待受先を引き継げません。手動で停止してから更新してください。")
    host, port = match.groups()
    return ["LAN=" + ("1" if host == "0.0.0.0" else "0"), f"SHERPA_HOST={host}", f"SHERPA_PORT={port}"]


def run(root, *cmd):
    env = {k: v for k, v in os.environ.items() if k not in (
        "MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "GNUMAKEFLAGS", "MAKELEVEL", "STOP_ONLY", "FORCE", "KEEP_STORES",
        "SLOUCH_DRAINED", "ARGS")}
    env["SHERPA_BACKUP_BEFORE_SWITCH"] = "0"
    subprocess.run(cmd, cwd=root, check=True, env=env)


def replace_files(root, stage, files, full):
    (root / MARK).touch(exist_ok=False)
    if full:
        kit = root / "dist/offline-kit"
        kit.parent.mkdir(exist_ok=True)
        if kit.exists():
            previous = kit.with_name(f"offline-kit.previous-{time.time_ns()}")
            kit.rename(previous)
            print(f"前回の資材は {previous.name} に残しました。")
        (stage / "dist/offline-kit").rename(kit)
        files = {p for p in files if not p.startswith("dist/offline-kit/")}
    for rel in sorted(files) + [PKG_MANIFEST]:
        dest = check_target(root, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        (stage / rel).replace(dest)


def apply(root, stage, args):
    info = read_kv(stage / PKG_INFO)
    if args.install:
        check_release(root, info, True, stage=stage)
        print(f"新規導入 {info['version']} → {root}")
        if not args.plan:
            stage.chmod(0o755)
            stage.rename(root)
            run(root, "bash", "install.sh")
        return
    if getattr(args, "scheduled", False) and info["kind"] != "app":
        raise ValueError("予約できるのはアプリ単体の配布物です。フル更新は手動で実行してください。")
    new = manifest(stage / PKG_MANIFEST)
    changed = changes(root, new)
    probe = check_release(root, info, False, stage=stage, changed=bool(changed))
    if not changed:
        print("同じ配布物です。更新も停止も不要です。")
        return
    # VERSION が変わると、稼働中の取り込みワーカーは次の処理を開始しない。
    docs = {"README.md", "CHANGELOG.md", "INSTALL.md", "NOTICE.md", "sbom.cdx.json", "THIRD-PARTY-LICENSES.txt"}
    docs_only = (info["kind"] == "app" and args.backup != "1" and changed <= new.keys()
                 and all(p in docs or p.startswith("docs/") for p in changed))
    restart = [] if docs_only else restart_args(root)
    action = "停止不要" if docs_only else ("更新待機後に停止・再起動" if restart else "停止状態を維持")
    print(f"{read_kv(root / RECORD)['version']} → {info['version']}（{info['kind']}） 変更 {len(changed)} 件")
    label = {"1": "データ", "app": "アプリ本体のみ", "0": "なし"}[args.backup]
    print(f"{action} ／ バックアップ {label}", flush=True)
    if args.plan:
        return not docs_only
    if args.backup == "app":
        save_app(root)
    stopped = False
    try:
        if not docs_only:
            run(root, "make", "stop")
            stopped = True
        if args.backup == "1":
            run(root, "make", "backup")
        if not docs_only and probe and run_text(probe) is None:
            raise ValueError("Docker の起動状態と権限を確認し、sudo が必要なら sudo -v 後にやり直してください。")
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"ファイルを差し替えずに中止します。{exc}", file=sys.stderr)
        if restart and (isinstance(exc, ValueError) or
                        (getattr(args, "scheduled", False) and (stopped or not restart_args(root)))):
            print("更新前の設定で旧版を起動します。", flush=True)
            run(root, "make", "start", *restart)
        raise
    replace_files(root, stage, changed & new.keys(), info["kind"] == "full")
    if docs_only:
        temp = stage / "list.tmp"
        temp.write_bytes((root / PKG_MANIFEST).read_bytes())
        temp.replace(root / LIST)
        (root / MARK).unlink()
    else:
        run(root, "bash", "install.sh")
    if restart:
        run(root, "make", "start", *restart)
    print("更新を完了しました。")


def save_app(root):
    directory = root / "data/backups"
    if directory.resolve() != directory:
        raise ValueError("控えの保存先にリンクは使えません。")
    directory.mkdir(mode=0o700, exist_ok=True)
    name = f"app-0.20.{version(read_kv(root / RECORD)['version'])}-{time.time_ns()}.tar.gz"
    with tempfile.TemporaryDirectory(dir=directory) as work:
        target = Path(work) / name
        backup_app(root, target, manifest(root / LIST))
        target.chmod(0o600)
        sidecar = Path(work) / (name + ".sha256")
        sidecar.write_text(f"{sha256_file(target)}  {name}\n")
        target.rename(directory / name)
        sidecar.rename(directory / sidecar.name)
    print(f"アプリの控えを保存しました。 {directory / name}", flush=True)


def backup_mode():
    value = os.getenv("UPGRADE_BACKUP") or "0"
    if value not in ("0", "1", "app"):
        raise ValueError("BACKUP は app（本体）、1（データ）、0（なし）のいずれかです。")
    return value


@contextmanager
def locked(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--root", type=Path)
    mode.add_argument("--install", type=Path)
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--backup", action="store_true")
    parser.add_argument("--backup-app", action="store_true")
    args = parser.parse_args()
    if args.backup and args.backup_app:
        parser.error("控えの種類は一つだけ指定してください。")
    try:
        args.backup = "1" if args.backup else "app" if args.backup_app else backup_mode()
    except ValueError as exc:
        parser.error(str(exc))
    root = (args.install or args.root or Path.cwd()).absolute()
    if root.is_symlink():
        parser.error("導入先の実フォルダを指定してください。")
    root = root.resolve()
    try:
        archive = select_file(root, args.file)
        parent = root.parent if args.install else root
        with locked(parent):
            print(f"配布物を照合しています。 {archive.name}", flush=True)
            with tempfile.TemporaryDirectory(dir=parent, prefix=".slouch-") as work:
                apply(root, unpack(archive, Path(work)), args)
    except KeyboardInterrupt:
        print("中断しました。更新状態を確認してください。", file=sys.stderr)
        return 130
    except BlockingIOError:
        parser.error("別の更新が進行中です。")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"処理を中止しました。{exc}", file=sys.stderr)
        if (root / MARK).exists():
            print("導入が未完了です。配布物を展開し直し、install.sh を実行してください。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
