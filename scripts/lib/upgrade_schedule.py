"""配布版のアプリ更新を at に一度だけ予約する。"""
from __future__ import annotations

from argparse import Namespace
from datetime import datetime
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from upgrade import LIST, apply, backup_mode, locked, select_file, sha256_file, unpack

ROOT = Path.cwd()
STATE = ROOT / "data/run/upgrade-schedule.json"
LOG = "data/run/upgrade.log"
FORMAT = "%Y-%m-%d %H:%M"


def save(job):
    with tempfile.NamedTemporaryFile("w", dir=STATE.parent, delete=False) as stream:
        json.dump(job, stream)
    Path(stream.name).replace(STATE)


def when_requested():
    try:
        value = datetime.strptime(os.getenv("UPGRADE_TIME", ""), FORMAT)
    except ValueError:
        raise ValueError('TIME="年-月-日 時:分" でサーバーの日時を指定してください。') from None
    if datetime.fromtimestamp(value.timestamp()) != value or value.timestamp() <= time.time():
        raise ValueError("これからの有効な日時を指定してください。")
    return value


def check_unattended():
    if not all(shutil.which(c) for c in ("at", "atrm", "atq")) or not shutil.which("pgrep"):
        raise ValueError("Linux の at と procps が必要です。")
    if subprocess.run(["pgrep", "-x", "atd"], stdout=subprocess.DEVNULL).returncode:
        raise ValueError("予約を実行する atd が動いていません。")
    if subprocess.run(["docker", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                      timeout=20).returncode:
        raise ValueError("無人更新には sudo なしで Docker を利用できる実行ユーザーが必要です。")
    config = os.getenv("SHERPA_ENV_FILE")
    if config and not Path(config).is_file():
        raise ValueError("指定の設定ファイルを確認してください。")


def reserve():
    date = when_requested()
    check_unattended()
    archive = select_file(ROOT, os.getenv("UPGRADE_FILE"))
    with archive.with_name(archive.name + ".sha256").open("rb") as stream:
        digest = stream.read(64).decode("ascii").lower()
    args = Namespace(install=None, plan=True, scheduled=True, backup=backup_mode())
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".slouch-") as work:
        stage = unpack(archive, Path(work), expected=digest)
        restart = apply(ROOT, stage, args)
    if restart is None:
        return
    if date.timestamp() <= time.time():
        raise ValueError("照合中に指定時刻を過ぎました。予約し直してください。")
    token = secrets.token_hex(16)
    # at は呼び出した環境を保存する。鍵や一時的な認証情報は渡さない。
    env = {k: os.environ[k] for k in ("HOME", "PATH", "USER", "LOGNAME", "SHERPA_ENV_FILE") if k in os.environ}
    env["LC_ALL"] = "C"
    command = shlex.join([sys.executable, "scripts/lib/upgrade_schedule.py", "run", token, digest])
    script = f"umask 077\ncd {shlex.quote(str(ROOT))} && exec {command} >> {LOG} 2>&1\n"
    result = subprocess.run(["at", "-t", date.strftime("%Y%m%d%H%M")], input=script, text=True,
                            env=env, capture_output=True, timeout=15)
    match = re.search(r"^job (\d+) at ", result.stderr, re.M)
    if result.returncode or not match:
        raise ValueError("at に登録できません。実行権限と予約サービスを確認してください。")
    job = dict(state="pending", when=int(date.timestamp()), restart=restart, token=token,
               number=match[1], archive=str(archive), backup=args.backup, installed=sha256_file(ROOT / LIST))
    save(job)
    show(job)


def queued(job):
    result = subprocess.run(["atq"], capture_output=True, text=True, timeout=10, check=True)
    return any(line.split()[:1] == [job["number"]] for line in result.stdout.splitlines())


def show(job):
    if not job:
        print("更新の予約はありません。")
        return
    label = {"pending": "予約中", "running": "実行中", "failed": "失敗", "done": "完了", "cancelled": "取り消し済み"}
    state = job["state"]
    print(label[state], datetime.fromtimestamp(job["when"]).strftime(FORMAT), Path(job["archive"]).name,
          "BACKUP=" + job["backup"])
    if state == "pending":
        if not queued(job):
            raise ValueError("at の予約を確認できません。予約を取り消してから再設定してください。")
    elif state != "cancelled":
        print("実行ログ:", LOG)


def cancel(job):
    if job.get("state") != "pending":
        raise ValueError("取り消せる予約はありません。")
    # 実行直前でも古いジョブは一致しないよう、先に予約を無効にする。
    job["state"] = "cancelled"
    save(job)
    if queued(job):
        content = subprocess.run(["at", "-c", job["number"]], capture_output=True, timeout=10)
        if job["token"].encode() in content.stdout:
            subprocess.run(["atrm", job["number"]], check=True, timeout=10)
    print("更新予約を取り消しました。")


def execute(job, token, digest):
    if job.get("state") != "pending" or job["token"] != token:
        return
    print(datetime.now().isoformat(timespec="seconds"), "予約更新", flush=True)
    job["state"] = "running"
    save(job)
    try:
        if not 0 <= time.time() - job["when"] < 300:
            raise ValueError("予約時刻から5分以内に開始できなかったため、更新を見送りました。")
        with locked(ROOT):
            if sha256_file(ROOT / LIST) != job["installed"]:
                raise ValueError("予約後に導入済みの版が変更されました。")
            check_unattended()
            args = Namespace(install=None, plan=False, scheduled=True, backup=job["backup"])
            with tempfile.TemporaryDirectory(dir=ROOT, prefix=".slouch-") as work:
                stage = unpack(Path(job["archive"]), Path(work), expected=digest)
                apply(ROOT, stage, args)
        job["state"] = "done"
    finally:
        if job["state"] == "running":
            job["state"] = "failed"
        save(job)


def main():
    action = sys.argv[1]
    if STATE.resolve() != STATE:
        raise ValueError("予約の保存先にリンクは使えません。")
    if action == "status":
        show(json.loads(STATE.read_text()) if STATE.exists() else {})
        return
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with locked(STATE.parent):
        job = json.loads(STATE.read_text()) if STATE.exists() else {}
        if action == "schedule":
            if job.get("state") == "pending":
                raise ValueError("予約済みです。変更するには make upgrade-cancel で取り消してください。")
            with locked(ROOT):
                reserve()
        elif action == "cancel":
            cancel(job)
        elif action == "run":
            execute(job, *sys.argv[2:])


if __name__ == "__main__":
    try:
        main()
    except BlockingIOError:
        sys.exit("別の更新処理が進行中です。")
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"予約更新を中止しました。{exc}")
