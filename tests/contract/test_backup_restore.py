"""バックアップ/復元スクリプトの契約（2026-08-18・docs/18 §7「make backup 未整備」の穴埋め）。"""
from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

ROOT = Path(__file__).resolve().parents[2]
BACKUP = ROOT / "scripts" / "backup.sh"
RESTORE = ROOT / "scripts" / "restore.sh"
RUN_COMMON = ROOT / "scripts" / "run-common.sh"

FAKE_DOCKER = r"""#!/usr/bin/env bash
# 偽 docker: 引数を ARGLOG に追記し、サブコマンドごとに決め打ちの応答を返す。
echo "$*" >> "$ARGLOG"
case "$1 $2" in
  "info ") exit 0 ;;
  "ps --format"|"ps -a")
    # FAKE_PS_FAIL_FROM=N: N 回目以降の照会を失敗させる
    if [ -n "${FAKE_PS_FAIL_FROM:-}" ]; then
      n=$(( $(cat "$ARGLOG.ps" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$ARGLOG.ps"
      [ "$n" -ge "$FAKE_PS_FAIL_FROM" ] && exit 1
    fi
    filter=""; fmt=""
    for a in "$@"; do case "$a" in volume=*) filter="${a#volume=}" ;; "{{.Names}}"*) fmt="$a" ;; esac; done
    if [ -z "${FAKE_RUNNING_VOLUME:-}" ] || [ "$filter" = "$FAKE_RUNNING_VOLUME" ]; then
      for n in ${FAKE_RUNNING:-}; do
        case "$fmt" in *State*) printf '%s\trunning\n' "$n" ;; *) printf '%s\n' "$n" ;; esac
      done
    fi
    ;;
  "image ls") printf '%s\n' ${FAKE_IMAGES-postgres:16} ;;
  "image inspect") echo "sha256:deadbeef" ;;
  "volume inspect")
    last=""; fmt=0
    for a in "$@"; do last="$a"; [ "$a" = "--format" ] && fmt=1; done
    if [ "$fmt" = 1 ]; then   # 箱の印（作るときに付けた値）を返す
      [ -n "${FAKE_LABEL_READ_FAIL:-}" ] && exit 1
      cat "$ARGLOG.labels/$last" 2>/dev/null || echo "<no value>"
      exit 0
    fi
    for m in ${FAKE_MISSING_VOLUME:-}; do
      if [ "$m" = ALL ] || [ "$m" = "${3:-}" ]; then exit 1; fi
    done
    exit 0
    ;;
  "volume ls")
    # 一覧の失敗（1 回目だけ／毎回）と、確認のあとに箱が現れる形を作れる
    if [ -n "${FAKE_VOLUME_LS_FAIL_ONCE:-}" ] && [ ! -e "$FAKE_VOLUME_LS_FAIL_ONCE" ]; then
      : > "$FAKE_VOLUME_LS_FAIL_ONCE"; exit 1
    fi
    [ -n "${FAKE_VOLUME_LS_FAIL:-}" ] && exit 1
    if [ -n "${FAKE_APPEAR_LATER:-}" ] && [ ! -e "$FAKE_APPEAR_LATER" ]; then : > "$FAKE_APPEAR_LATER"; exit 0; fi
    for v in ${FAKE_VOLUMES-sherpa-wftest_pg sherpa-wftest_neo4j sherpa-wftest_es}; do
      skip=0
      for m in ${FAKE_MISSING_VOLUME:-}; do
        if [ "$m" = ALL ] || [ "$m" = "$v" ]; then skip=1; fi
      done
      [ "$skip" = 0 ] && echo "$v"
    done
    exit 0
    ;;
  "volume rm") exit 0 ;;
  "volume create")
    # 付けた印を覚える。FAKE_FOREIGN_VOLUME の箱は、別の操作が先に作った箱として別の印を持つ
    lbl=""; name=""; prev=""
    for a in "$@"; do [ "$prev" = "--label" ] && lbl="${a#sherpa.restore.id=}"; prev="$a"; name="$a"; done
    mkdir -p "$ARGLOG.labels"
    if [ -n "${FAKE_FOREIGN_VOLUME:-}" ] && [ "$name" = "$FAKE_FOREIGN_VOLUME" ]; then lbl="someone-else"; fi
    printf '%s' "$lbl" > "$ARGLOG.labels/$name"
    exit 0
    ;;
  "run --rm")
    # 空きと大きさ: FAKE_DF_AVAIL_KB があれば df の答えを、FAKE_DU_KB があれば du の答えを返す。FAKE_XZF_FAIL で展開を失敗させる
    for a in "$@"; do
      case "$a" in
        df) [ -n "${FAKE_DF_AVAIL_KB:-}" ] && printf 'Filesystem 1024-blocks Used Available Capacity Mounted\n/dev/fakevm 99999999 0 %s 0%% /sherpa-space\n' "$FAKE_DF_AVAIL_KB"; exit 0 ;;
        du) [ -n "${FAKE_DU_KB:-}" ] && printf '%s\t/v\n' "$FAKE_DU_KB"; exit 0 ;;
        xzf) [ -n "${FAKE_XZF_FAIL:-}" ] && exit 1 ;;
      esac
    done
    # tar czf /b/<vol>.tar.gz … の形なら、-v <dir>:/b の dir に空の tar.gz を置く（chown/xzf は何もしない）
    host_b=""; prev=""
    for a in "$@"; do
      if [ "$prev" = "-v" ]; then case "$a" in *:/b) host_b="${a%:/b}" ;; esac; fi
      prev="$a"
    done
    seen_czf=0
    for a in "$@"; do
      case "$a" in czf) seen_czf=1 ;; /b/*.tar.gz) if [ "$seen_czf" = 1 ] && [ -n "$host_b" ]; then : > "$host_b/${a#/b/}"; fi ;; esac
    done
    ;;
  "stop "*) exit 0 ;;
esac
exit 0
"""


def _fake_docker(
    bin_dir: Path,
    arglog: Path,
    running: str = "",
    images: str = "postgres:16",
    running_volume: str = "",
    missing_volume: str = "",
) -> dict[str, str]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    d = bin_dir / "docker"
    d.write_text(FAKE_DOCKER, encoding="utf-8")
    d.chmod(d.stat().st_mode | stat.S_IEXEC)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["ARGLOG"] = str(arglog)
    env["FAKE_RUNNING"] = running
    env["FAKE_RUNNING_VOLUME"] = running_volume
    env["FAKE_MISSING_VOLUME"] = missing_volume
    env["FAKE_IMAGES"] = images
    return env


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
            "SHERPA_ENV_FILE": str(dotenv),
            "RUN_DIR": str(tmp_path / "run"),
        }
    )
    return env


def test_scripts_parse_help_and_makefile_wiring():
    for s in (BACKUP, RESTORE):
        assert subprocess.run(["bash", "-n", str(s)], capture_output=True).returncode == 0, s
        r = subprocess.run([str(s), "--help"], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0 and "使い方" in r.stdout, s
    r = subprocess.run([str(RESTORE), "/nonexistent-dir"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "ありません" in r.stderr   # MANIFEST が無いものは復元しない
    mk = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "\nbackup:" in mk and "scripts/backup.sh" in mk and "\nrestore:" in mk and "scripts/restore.sh" in mk
    phony = mk.split(".PHONY:", 1)[1].split("\n\n", 1)[0]
    assert "backup" in phony and "restore" in phony


def test_sha256_helper_falls_back_without_sha256sum(tmp_path: Path):
    """run-common.sh の sha256 ヘルパーは sha256sum が PATH に無くても shasum -a 256 へフォールバックする。"""
    payload = tmp_path / "f.txt"
    payload.write_bytes(b"hello sherpa\n")
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        d = Path(entry)
        if not d.is_dir():
            continue
        for exe in d.iterdir():
            if exe.name == "sha256sum" or (stub_bin / exe.name).exists():
                continue
            try:
                (stub_bin / exe.name).symlink_to(exe)
            except OSError:
                continue
    r = subprocess.run(["bash", "-c", f'. "{RUN_COMMON}"; sherpa_sha256_hex "{payload}"'],
                       env=dict(os.environ, PATH=str(stub_bin)), capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == hashlib.sha256(payload.read_bytes()).hexdigest()


def test_dry_run_prints_plan_and_writes_nothing(tmp_path: Path):
    env = _env_for(tmp_path, _fake_docker(tmp_path / "bin", tmp_path / "args.log"))
    r = _run([str(BACKUP), "--dry-run"], env)
    assert r.returncode == 0, r.stderr
    for needle in ("sherpa-wftest_pg sherpa-wftest_neo4j sherpa-wftest_es", str(tmp_path / "users"),
                   str(tmp_path / "env"), "ワークイメージ: postgres:16", "含めない（--with-derived",
                   "--dry-run のため何も書きませんでした"):
        assert needle in r.stdout, (needle, r.stdout)
    assert not (tmp_path / "bk").exists()
    assert "run --rm" not in (tmp_path / "args.log").read_text(encoding="utf-8")   # tar 用の docker run を呼ばない
    env["SHERPA_DERIVED_DIR"] = str(tmp_path / "derived")
    r = _run([str(BACKUP), "--dry-run", "--with-derived"], env)
    assert r.returncode == 0 and f"派生物:        {tmp_path / 'derived'}" in r.stdout


def test_backup_refuses_while_store_running(tmp_path: Path):
    arglog = tmp_path / "args.log"
    env = _env_for(tmp_path, _fake_docker(tmp_path / "bin", arglog, running="sherpa-wftest-postgres-1",
                                          running_volume="sherpa-wftest_pg"))
    r = _run([str(BACKUP)], env)
    assert r.returncode == 3   # 3=稼働中（install 13a が「警告して続行」と区別できる）
    assert "稼働中" in r.stderr and "make stop" in r.stderr and "--stop" in r.stderr
    assert not (tmp_path / "bk").exists() and "run --rm" not in arglog.read_text(encoding="utf-8")
    # --stop は起動と同じ名前の箱のコンテナを compose で外す（偽 docker は ps が同じ答えを返すので最終的には 3）
    r = _run([str(BACKUP), "--stop"], env)
    log = arglog.read_text(encoding="utf-8")
    assert "--profile ocr down" in log and "down -v" not in log and r.returncode == 3
    # 接頭辞が違う別プロジェクトのコンテナは稼働中と数えない
    other = _env_for(tmp_path, _fake_docker(tmp_path / "bin", arglog, running="sherpa-mvp-postgres-1",
                                            running_volume="sherpa-mvp_pg"))
    r = _run([str(BACKUP), "--dry-run"], other)
    assert r.returncode == 0 and "稼働中" not in r.stderr


@pytest.mark.parametrize("kw,env_missing,needles", [
    (dict(images=""), False, ["既知の docker イメージがありません"]),
    (dict(missing_volume="sherpa-wftest_es"), False, ["必要な3 volume", "sherpa-wftest_es"]),
    (dict(), True, ["不完全なバックアップ"]),
])
def test_backup_refuses_incomplete_environment(tmp_path: Path, kw, env_missing, needles):
    env = _env_for(tmp_path, _fake_docker(tmp_path / "bin", tmp_path / "args.log", **kw))
    if env_missing:
        env["SHERPA_ENV_FILE"] = str(tmp_path / "missing.env")
        needles = [*needles, "missing.env"]
    r = _run([str(BACKUP), *(["--dry-run"] if kw.get("images") == "" or env_missing else [])], env)
    assert r.returncode == 1 and all(n in r.stderr for n in needles)
    assert not (tmp_path / "bk").exists()


def _make_backup_dir(tmp_path: Path, tamper: bool, *, with_volume: bool = True, project: str = "sherpa-wftest",
                     host: str = "t", extra: tuple[str, ...] = ()) -> Path:
    bk = tmp_path / "bk" / "20260818-000000"
    (bk / "volumes").mkdir(parents=True)
    files = {}
    payload = tmp_path / "payload.txt"
    payload.write_text("restored", encoding="utf-8")
    names = ["users.tar.gz", "env"]
    if with_volume:
        names.insert(0, f"volumes/{project}_pg.tar.gz")
    for name in names:
        p = bk / name
        if name.endswith(".tar.gz"):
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


def _unlisted(bk):
    (bk / "volumes" / "victim_volume.tar.gz").write_bytes(b"not-listed")


def _listed_unexpected(bk):
    extra = bk / "volumes" / "victim_volume.tar.gz"
    extra.write_bytes(b"listed-but-not-allowed")
    with (bk / "MANIFEST").open("a", encoding="utf-8") as fh:
        fh.write(f"{hashlib.sha256(extra.read_bytes()).hexdigest()}  volumes/{extra.name}\n")


@pytest.mark.parametrize("scenario,tamper,with_volume,running,message", [
    ("sha256 mismatch", True, True, "", ["sha256 が一致しない", "何も変更していません"]),
    ("unlisted payload", False, True, "", ["MANIFEST にないファイル"]),
    ("listed unexpected volume", False, False, "", ["許可されていない復元対象"]),
    ("store running", False, True, "sherpa-wftest-neo4j-1", ["参照しているコンテナ", "make stop"]),
])
def test_restore_refuses_without_touching_anything(tmp_path: Path, scenario, tamper, with_volume, running, message):
    arglog = tmp_path / "args.log"
    env = _env_for(tmp_path, _fake_docker(tmp_path / "bin", arglog, running=running))
    env["YES"] = "1"
    bk = _make_backup_dir(tmp_path, tamper=tamper, with_volume=with_volume)
    if scenario == "unlisted payload":
        _unlisted(bk)
    elif scenario == "listed unexpected volume":
        _listed_unexpected(bk)
    r = _run([str(RESTORE), str(bk)], env)
    assert r.returncode == 1 and all(m in r.stderr for m in message)
    log = arglog.read_text(encoding="utf-8") if arglog.exists() else ""
    assert "volume rm" not in log and "run --rm" not in log   # 任意名の volume を消さない・何も復元しない
    assert (tmp_path / "users" / "u1.txt").exists()   # 個人領域も無傷


def test_restore_redacts_env_values_when_showing_difference(tmp_path: Path):
    env = _env_for(tmp_path, dict(os.environ))
    Path(env["SHERPA_ENV_FILE"]).write_text("OPENAI_API_KEY=current-secret\nSHERPA_PORT=8000\n", encoding="utf-8")
    env["YES"] = "1"
    bk = _make_backup_dir(tmp_path, tamper=False, with_volume=False)
    r = _run([str(RESTORE), str(bk)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    combined = r.stdout + r.stderr
    assert "OPENAI_API_KEY" in combined and "SHERPA_PORT" in combined
    assert "current-secret" not in combined and "backup-secret" not in combined
    assert not (tmp_path / "users" / "u1.txt").exists()
    assert (tmp_path / "users" / "payload.txt").read_text(encoding="utf-8") == "restored"
    before = list(tmp_path.glob("users.before-restore-*"))
    assert len(before) == 1 and (before[0] / "u1.txt").exists()


def test_installer_backs_up_before_touching_dependencies_and_docs_describe_it():
    s = (ROOT / "install.sh").read_text(encoding="utf-8")
    fn = s.index("backup_before_install() {")
    body = s[fn:s.index("\n}\n", fn)]
    assert "scripts/backup.sh" in body and "SHERPA_BACKUP_BEFORE_SWITCH" in body
    assert "バックアップを取れませんでした（ストアが動いています）" in body and "make stop のあと make backup" in body
    assert "3)" in body and "exit 1" in body   # 稼働中=exit 3 は警告して続行・それ以外の失敗は中止
    assert "docker ps" not in body   # project 名の解決は backup.sh に委ねる
    assert 'SHERPA_ENV_FILE="$bk_env"' in body   # 空白入り path を分割しない
    # 依存の入れ替え（退避・準備）より前に呼ぶ
    assert s.index("\nbackup_before_install\n") < s.index("park_sets\n  prep_rc=0")
    d18 = (ROOT / "docs" / "18-オフライン構築.md").read_text(encoding="utf-8")
    assert "未整備（既知の穴）" not in d18 and "make backup" in d18 and "make restore" in d18
    m40 = (ROOT / "docs" / "manual" / "40-運用.md").read_text(encoding="utf-8")
    assert "バックアップと復元" in m40 and "SHERPA_BACKUP_BEFORE_SWITCH" in m40
    assert "SHERPA_BACKUP_DIR" in (ROOT / "docs" / "manual" / "90-リファレンス.md").read_text(encoding="utf-8")


# ---- 箱の名前の食い違い・既にある箱・複製の置き場（控え・復元・起動で箱を取り違えない） ----

COMMON = f'. "{RUN_COMMON}"; '
_NAME_KEYS = ("COMPOSE_PROJECT_NAME", "SHERPA_COMPOSE_PROJECT", "REPLACE", "YES")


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


_MISMATCH = pytest.mark.parametrize("body", [
    "COMPOSE_PROJECT_NAME=sherpa-new\nSHERPA_COMPOSE_PROJECT=sherpa-mvp\n",   # 起動の名前だけ新しくした
    "SHERPA_COMPOSE_PROJECT=sherpa-new\n",                                    # 控えと復元の名前だけ新しくした
], ids=["compose-only-new", "sherpa-only-new"])


@_MISMATCH
def test_name_mismatch_stops_backup_restore_and_start(tmp_path: Path, body: str):
    env, arglog = _named_env(tmp_path, body)
    # 控え: 何も書かずに 2
    r = _run([str(BACKUP)], env)
    assert r.returncode == 2 and "食い違っています" in r.stderr and not (tmp_path / "bk").exists()
    # 復元: YES=1 でも何も消さずに 2
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-new"})
    assert r.returncode == 2 and "食い違っています" in r.stderr and "何も変更していません" in r.stderr
    assert (tmp_path / "users" / "u1.txt").exists() and not list(tmp_path.glob("users.before-restore-*"))
    # 起動（make up と start.sh の up）・箱を消す down -v: compose を呼ばずに 2
    for args in ("up -d", "--profile ocr down -v --remove-orphans"):
        r = _run(["bash", "-c", COMMON + f"sherpa_compose {args}"], env)
        assert r.returncode == 2 and "何も変更せずに止めました" in r.stderr, args
    log = _log(arglog)
    assert "volume rm" not in log and "run --rm" not in log and "compose" not in log, log
    # 起動の前の検査（start.sh が up の前に呼ぶ）も NG
    r = _run([str(SCRIPTS_CHECK_PORTS)], {**env, "SHERPA_SKIP_PORT_CHECK": "1"})
    assert r.returncode == 1 and "箱の名前が食い違っています" in r.stderr


@_MISMATCH
def test_name_mismatch_still_lets_stop_status_and_logs_through(tmp_path: Path, body: str):
    env, arglog = _named_env(tmp_path, body)
    # 停止・状態・ログ: 警告を出して compose を呼ぶ
    for args in ("--profile ocr down", "ps -q postgres", "logs --tail=5 postgres"):
        r = _run(["bash", "-c", COMMON + f"sherpa_compose {args}"], env)
        assert r.returncode == 0 and "食い違っています" in r.stderr and "対象に続けます" in r.stderr, args
        assert f" {args}" in _log(arglog).splitlines()[-1], args


SCRIPTS_CHECK_PORTS = ROOT / "scripts" / "check-ports.sh"


@pytest.mark.parametrize("body,project", [
    ("COMPOSE_PROJECT_NAME=sherpa-x\nSHERPA_COMPOSE_PROJECT=sherpa-x\n", "sherpa-x"),
    ("SHERPA_COMPOSE_PROJECT=sherpa-mvp\n", "sherpa-mvp"),   # 例の設定と同じ（既定の名前と一致）
    ("", "sherpa-mvp"),
], ids=["both-same", "sherpa-only-default", "none"])
def test_consistent_names_keep_working(tmp_path: Path, body: str, project: str):
    env, arglog = _named_env(tmp_path, body)
    r = _run(["bash", "-c", COMMON + "sherpa_compose up -d; echo \"name=$SHERPA_PROJECT\""], env)
    assert r.returncode == 0 and f"name={project}" in r.stdout and "食い違" not in r.stderr, r.stderr
    assert _log(arglog).splitlines()[-1].endswith("up -d")
    r = _run([str(BACKUP), "--dry-run"], env)
    assert r.returncode == 0 and f"{project}_pg {project}_neo4j {project}_es" in r.stdout, r.stderr


@pytest.mark.parametrize("extra,stdin,rc,needle", [
    ({"YES": "1"}, None, 1, "REPLACE=sherpa-wftest"),                          # YES=1 だけでは消さない
    ({"YES": "1", "REPLACE": "sherpa-mvp"}, None, 1, "REPLACE=sherpa-mvp は復元先"),
    ({}, "yes\n", 0, "名前が一致しません"),                                     # 対話は yes ではなく箱の名前
], ids=["yes-only", "replace-other-name", "typed-yes"])
def test_restore_over_existing_volumes_refuses_without_the_name(tmp_path: Path, extra, stdin, rc, needle):
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = subprocess.run([str(RESTORE), str(bk)], check=False, env={**env, **extra}, input=stdin, capture_output=True, text=True,
                       timeout=60, cwd=ROOT)
    assert r.returncode == rc and needle in r.stdout + r.stderr, r.stdout + r.stderr
    if "REPLACE" not in extra:   # 名前の違う REPLACE は表示の前に止まる
        assert "消す箱:            sherpa-wftest_pg（消して作り直す）" in r.stdout
    log = _log(arglog)
    assert "volume rm" not in log and "xzf" not in log
    assert (tmp_path / "users" / "u1.txt").exists() and not list(tmp_path.glob("users.before-restore-*"))


def test_restore_over_existing_volumes_with_matching_replace(tmp_path: Path):
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    bk = _make_backup_dir(tmp_path, tamper=False)
    # 今の順（読めるかの確かめ → 消す → 作る → 展開）で進む
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest"})
    assert r.returncode == 0, r.stderr
    log = _log(arglog)
    assert log.index("tzf /b/sherpa-wftest_pg.tar.gz") < log.index("volume rm sherpa-wftest_pg") \
        < log.index("volume create --label sherpa.restore.id=") < log.index("xzf /b/sherpa-wftest_pg.tar.gz")


def test_restore_typed_name_proceeds(tmp_path: Path):
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = subprocess.run([str(RESTORE), str(bk)], check=False, env=env, input="sherpa-wftest\n", capture_output=True, text=True,
                       timeout=60, cwd=ROOT)
    assert r.returncode == 0 and "volume rm sherpa-wftest_pg" in _log(arglog), r.stderr


def test_restore_into_new_volumes_needs_only_yes(tmp_path: Path):
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n", missing_volume="ALL")
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 0 and "消す箱:            なし（新しく作る）" in r.stdout, r.stderr
    log = _log(arglog)
    assert "volume rm" not in log and "volume create --label sherpa.restore.id=" in log and "sherpa-wftest_pg\n" in log


def _host() -> str:
    return subprocess.run(["hostname"], check=False, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize("how", ["same", "symlink", "relative-dotdot", "trailing-slash", "manifest-via-link"])
def test_clone_on_same_machine_refuses_the_original_place(tmp_path: Path, how: str):
    """同じ機械・別の名前（複製）では、控えを取った元の個人領域へ展開しない（書き方が違っても同じ実体なら止める）。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    users = tmp_path / "users"
    recorded = str(users)
    if how == "symlink":
        (tmp_path / "link").symlink_to(users, target_is_directory=True)
        env["SHERPA_USERS_DIR"] = str(tmp_path / "link")
    elif how == "relative-dotdot":
        (tmp_path / "sub").mkdir()
        env["SHERPA_USERS_DIR"] = "./" + os.path.relpath(tmp_path, ROOT) + "/sub/../users"
    elif how == "trailing-slash":
        env["SHERPA_USERS_DIR"] = str(users) + "/"
    elif how == "manifest-via-link":
        (tmp_path / "old-link").symlink_to(users, target_is_directory=True)
        recorded = str(tmp_path / "old-link")
    bk = _make_backup_dir(tmp_path, tamper=False, with_volume=False, project="sherpa-old", host=_host(),
                          extra=(f"users_dir={recorded}",))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 1 and "控えを取った元の環境（sherpa-old）" in r.stderr, r.stdout + r.stderr
    assert "make start しない" in r.stderr
    assert (users / "u1.txt").exists() and not list(tmp_path.glob("*.before-restore-*"))
    assert "volume rm" not in _log(arglog) and "run --rm" not in _log(arglog)


def test_clone_check_uses_same_file_identity(tmp_path: Path):
    """大文字小文字を区別しないディスクなど、文字は違っても同じ実体なら止める（区別するディスクでは飛ばす）。"""
    env, _ = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    users = tmp_path / "users"
    other = tmp_path / "USERS"
    if not other.exists() or not os.path.samefile(users, other):
        pytest.skip("大文字小文字を区別するディスク")
    env["SHERPA_USERS_DIR"] = str(other)
    bk = _make_backup_dir(tmp_path, tamper=False, with_volume=False, project="sherpa-old", host=_host(),
                          extra=(f"users_dir={users}",))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 1 and "控えを取った元の環境" in r.stderr, r.stdout + r.stderr


def _other_host_clone(tmp_path: Path):
    """別の機械（控えの host が違う）からの複製で、今の個人領域が控えの元の個人領域と同じ実体の形。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    bk = _make_backup_dir(tmp_path, tamper=False, with_volume=False, project="sherpa-old", host="another-machine",
                          extra=(f"users_dir={tmp_path / 'users'}", f"derived_dir={tmp_path / 'old-derived'}"))
    return env, arglog, bk


@pytest.mark.parametrize("extra", [
    {},                                                      # 明示なし
    {"ALLOW_SAME_PLACE": "/somewhere/else"},                 # 違う置き場の明示
    {"REPLACE": "sherpa-wftest"},                            # YES=1・REPLACE= は代わりにならない
], ids=["no-confirmation", "wrong-place", "yes-and-replace-only"])
def test_clone_from_other_host_into_same_entity_refuses_without_explicit_place(tmp_path: Path, extra):
    """host が違っても、名前を変えた同じ機械や同じ共有のストレージを見分けられないので、既定では止める。"""
    env, _, bk = _other_host_clone(tmp_path)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", **extra})
    assert r.returncode == 1 and "名前を変えた同じ機械や、同じ共有のストレージ" in r.stderr, r.stdout + r.stderr
    assert f"ALLOW_SAME_PLACE={tmp_path / 'users'}" in r.stderr and "df -P" in r.stderr and "make start しない" in r.stderr
    assert (tmp_path / "users" / "u1.txt").exists() and not list(tmp_path.glob("users.before-restore-*"))


def test_clone_from_other_host_continues_with_the_exact_place_confirmed(tmp_path: Path):
    env, _, bk = _other_host_clone(tmp_path)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "ALLOW_SAME_PLACE": f"/other\n{tmp_path / 'users'}"})
    assert r.returncode == 0 and "ALLOW_SAME_PLACE で確かめ済みのため続けます" in r.stderr, r.stdout + r.stderr
    before = list(tmp_path.glob("users.before-restore-*"))
    assert len(before) == 1 and (before[0] / "u1.txt").exists()   # 今の個人領域は退避されて残る


@pytest.mark.parametrize("host,project,warned", [("another-machine", "sherpa-wftest", False), (None, "sherpa-wftest", False)],
                         ids=["other-machine-same-name", "same-name-recovery"])
def test_original_place_is_fine_for_same_name_recovery(tmp_path: Path, host, project, warned):
    env, _ = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n", missing_volume="ALL")
    bk = _make_backup_dir(tmp_path, tamper=False, with_volume=False, project=project, host=host or _host(),
                          extra=(f"users_dir={tmp_path / 'users'}",))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert ("控えの元（another-machine の sherpa-old）の個人領域と同じ場所です" in r.stderr) is warned, r.stderr
    assert (tmp_path / "users" / "payload.txt").read_text(encoding="utf-8") == "restored"


# ---- 1 巡目のレビューの是正: 箱の照会の失敗・派生物の置き場の記録・: を含むパス・読めない設定ファイル ----

def test_restore_stops_when_volume_list_fails(tmp_path: Path):
    """既にある箱の照会が失敗したら、「無い」と見なさずに止める（名前の確認を飛ばして消さない）。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    env["FAKE_VOLUME_LS_FAIL_ONCE"] = str(tmp_path / "ls-failed")
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 1 and "既にある箱を確かめられない" in r.stderr, r.stdout + r.stderr
    log = _log(arglog)
    assert "volume rm" not in log and "xzf" not in log and (tmp_path / "users" / "u1.txt").exists()


def test_restore_does_not_remove_a_volume_that_appeared_after_the_check(tmp_path: Path):
    """確認のときに無かった箱が、消す直前に見つかったら、消さずに止める（消すのは承認した箱だけ）。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    env["FAKE_APPEAR_LATER"] = str(tmp_path / "appeared")
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 1 and "確認のあとに箱 sherpa-wftest_pg が現れました" in r.stderr, r.stdout + r.stderr
    assert "消す箱:            なし（新しく作る）" in r.stdout
    log = _log(arglog)
    assert "volume rm" not in log and "volume create" not in log and "xzf" not in log
    assert (tmp_path / "users" / "u1.txt").exists()


def test_backup_always_records_both_places(tmp_path: Path):
    """--with-derived なしでも、控えには個人領域と派生物の両方の置き場を書く（複製の検査に使う）。"""
    env, _ = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    env["SHERPA_DERIVED_DIR"] = str(tmp_path / "derived")
    r = _run([str(BACKUP)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    manifest = next((tmp_path / "bk").glob("*/MANIFEST")).read_text(encoding="utf-8")
    assert f"users_dir={tmp_path / 'users'}" in manifest and f"derived_dir={tmp_path / 'derived'}" in manifest
    assert not list((tmp_path / "bk").glob("*/derived.tar.gz"))


def test_clone_refuses_shared_derived_place_even_without_derived_archive(tmp_path: Path):
    """派生物を控えに含めていなくても、複製の派生物の置き場が元と同じなら止める。"""
    env, _ = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    (tmp_path / "derived").mkdir()
    env["SHERPA_DERIVED_DIR"] = str(tmp_path / "derived")
    bk = _make_backup_dir(tmp_path, tamper=False, with_volume=False, project="sherpa-old", host=_host(),
                          extra=(f"users_dir={tmp_path / 'old-users'}", f"derived_dir={tmp_path / 'derived'}"))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 1 and "派生物 の置き場が、控えを取った元の環境（sherpa-old）の派生物" in r.stderr, r.stderr
    assert "make start しない" in r.stderr and (tmp_path / "users" / "u1.txt").exists()


@pytest.mark.parametrize("host,rc,needle", [
    ("same", 1, "置き場の記録がありません（古い版で取った控え）"),
    ("another-machine", 1, "置き場の記録がありません（古い版で取った控え）"),
], ids=["same-machine-refuses", "other-machine-refuses"])
def test_clone_from_old_backup_without_derived_record(tmp_path: Path, host, rc, needle):
    """派生物の置き場の記録が無い古い控えの複製は、host を問わず止め、取り直しを案内する。"""
    env, _ = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    bk = _make_backup_dir(tmp_path, tamper=False, with_volume=False, project="sherpa-old",
                          host=_host() if host == "same" else host, extra=(f"users_dir={tmp_path / 'old-users'}",))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == rc and needle in r.stderr, r.stdout + r.stderr


def test_clone_check_handles_colon_in_paths(tmp_path: Path):
    """置き場のパスに : があっても、検査を飛ばさずに元の個人領域と比べて止める。"""
    env, _ = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    users = tmp_path / "a:b" / "users"
    users.mkdir(parents=True)
    (users / "u1.txt").write_text("x", encoding="utf-8")
    env["SHERPA_USERS_DIR"] = str(users)
    bk = _make_backup_dir(tmp_path, tamper=False, with_volume=False, project="sherpa-old", host=_host(),
                          extra=(f"users_dir={users}", f"derived_dir={tmp_path / 'old-derived'}"))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 1 and "控えを取った元の環境（sherpa-old）の個人領域" in r.stderr, r.stdout + r.stderr
    assert (users / "u1.txt").exists() and not list((tmp_path / "a:b").glob("users.before-restore-*"))


@pytest.mark.parametrize("script", ["backup", "restore"])
def test_missing_explicit_env_file_stops_backup_and_restore(tmp_path: Path, script):
    """明示した SHERPA_ENV_FILE が無ければ、既定の名前へ落とさずに止める。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    env["SHERPA_ENV_FILE"] = str(tmp_path / "missing.env")
    cmd = [str(BACKUP)] if script == "backup" else [str(RESTORE), str(_make_backup_dir(tmp_path, tamper=False))]
    r = _run(cmd, {**env, "YES": "1", "REPLACE": "sherpa-mvp"})
    rc, needle = (1, "SHERPA_ENV_FILE がありません") if script == "backup" else (2, "無いか読めません")
    assert r.returncode == rc and needle in r.stderr and "missing.env" in r.stderr, r.stdout + r.stderr
    assert not _log(arglog) and (tmp_path / "users" / "u1.txt").exists()
    r = _run([str(SCRIPTS_CHECK_PORTS)], {**env, "SHERPA_SKIP_PORT_CHECK": "1"})
    assert r.returncode == 1 and "無いか読めません" in r.stderr


# ---- 2 巡目のレビューの是正: 箱の印・設定ファイルの変数の展開・コンテナの照会の失敗 ----

def test_restore_stops_before_extracting_into_a_volume_it_did_not_create(tmp_path: Path):
    """作った箱の印がこの復元の値と違えば（別の操作が作った箱を使い回した）、展開せずに止め、ここまでにしたことを出す。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    env["FAKE_FOREIGN_VOLUME"] = "sherpa-wftest_pg"
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest"})
    assert r.returncode == 1 and "この復元が作った箱ではありません" in r.stderr, r.stdout + r.stderr
    assert "消した箱=sherpa-wftest_pg ／ 作った箱=なし ／ 展開を終えた箱=なし" in r.stderr
    assert "xzf" not in _log(arglog) and (tmp_path / "users" / "u1.txt").exists()


def test_restore_stops_when_the_volume_label_cannot_be_read(tmp_path: Path):
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n", missing_volume="ALL")
    env["FAKE_LABEL_READ_FAIL"] = "1"
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 1 and "印を読めません" in r.stderr and "消した箱=なし" in r.stderr, r.stderr
    assert "xzf" not in _log(arglog)


@pytest.mark.parametrize("script", ["backup", "restore"])
def test_places_follow_the_same_expansion_as_startup(tmp_path: Path, script):
    """設定ファイルの ${BASE}/... は、起動と同じ読み方で展開した置き場で比べ・控える。"""
    env, _ = _named_env(tmp_path, f"COMPOSE_PROJECT_NAME=sherpa-wftest\nBASE={tmp_path}\n"
                                  "SHERPA_DERIVED_DIR=${BASE}/derived\n")
    (tmp_path / "derived").mkdir()
    if script == "backup":
        r = _run([str(BACKUP), "--dry-run", "--with-derived"], env)
        assert r.returncode == 0 and f"派生物:        {tmp_path / 'derived'}" in r.stdout, r.stdout + r.stderr
        return
    bk = _make_backup_dir(tmp_path, tamper=False, with_volume=False, project="sherpa-old", host=_host(),
                          extra=(f"users_dir={tmp_path / 'old-users'}", f"derived_dir={tmp_path / 'derived'}"))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 1 and "派生物 の置き場が、控えを取った元の環境（sherpa-old）の派生物" in r.stderr, r.stderr


@pytest.mark.parametrize("script", ["backup", "restore"])
def test_undefined_variable_in_place_setting_stops_before_writing(tmp_path: Path, script):
    """起動と同じ読み方で置き場を決められない設定（未定義の変数の参照）は、何も書かずに止める。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\nSHERPA_DERIVED_DIR=${NO_SUCH_BASE}/derived\n")
    cmd = [str(BACKUP)] if script == "backup" else [str(RESTORE), str(_make_backup_dir(tmp_path, tamper=False))]
    r = _run(cmd, {**env, "YES": "1", "REPLACE": "sherpa-wftest"})
    assert r.returncode == 1 and "実効の値を決められません" in r.stderr, r.stdout + r.stderr
    log = _log(arglog)
    assert "volume rm" not in log and "run --rm" not in log and (tmp_path / "users" / "u1.txt").exists()
    if script == "backup":
        assert not (tmp_path / "bk").exists()


@pytest.mark.parametrize("fail_from,needle", [(1, "照会できません"), (2, "照会できません")],
                         ids=["first-check", "recheck-before-removing"])
def test_restore_stops_when_container_lookup_fails(tmp_path: Path, fail_from, needle):
    """コンテナの参照の照会に失敗したら（最初の確かめでも、消す直前の確かめ直しでも）何も消さずに止める。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    env["FAKE_PS_FAIL_FROM"] = str(fail_from)
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest"})
    assert r.returncode == 1 and needle in r.stderr and "何も変更していません" in r.stderr, r.stdout + r.stderr
    log = _log(arglog)
    assert "volume rm" not in log and "volume create" not in log and "xzf" not in log


def test_effective_env_reports_undefined_reference_even_without_set_u(tmp_path: Path):
    """呼び出し側が set -u でなくても、未定義の変数を参照する設定ファイルからは実効の値を決めない（非 0）。"""
    good, bad = tmp_path / "good.env", tmp_path / "bad.env"
    good.write_text(f"BASE={tmp_path}\nPLACE_DIR=${{BASE}}/ok\n", encoding="utf-8")
    bad.write_text("PLACE_DIR=${NO_SUCH_BASE}/bad\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("PLACE_DIR", "BASE", "NO_SUCH_BASE")}
    script = COMMON + 'sherpa_effective_env PLACE_DIR; echo " rc=$?"'
    r = _run(["bash", "-c", script], {**env, "SHERPA_ENV_FILE": str(good)})
    assert r.stdout.strip() == f"{tmp_path}/ok rc=0", r.stdout + r.stderr
    r = _run(["bash", "-c", script], {**env, "SHERPA_ENV_FILE": str(bad)})
    assert r.stdout.strip().startswith("rc=") and r.stdout.strip() != "rc=0", r.stdout + r.stderr


def test_effective_env_ignores_the_callers_unexported_variables(tmp_path: Path):
    """実効の値は、呼び出し側の台本の中の（書き出していない）変数を混ぜずに、起動と同じ環境で決める。"""
    f = tmp_path / "proj.env"
    f.write_text(f"PLACE_DIR={tmp_path}/${{PROJECT:-prod}}/derived\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("PLACE_DIR", "PROJECT")}
    script = COMMON + 'PROJECT=clone; sherpa_effective_env PLACE_DIR'
    r = _run(["bash", "-c", script], {**env, "SHERPA_ENV_FILE": str(f)})
    assert r.stdout.strip() == f"{tmp_path}/prod/derived", r.stdout + r.stderr


def test_clone_with_unknown_backup_host_is_treated_as_same_machine(tmp_path: Path):
    """控えの host が空なら同じ機械として扱い、ALLOW_SAME_PLACE があっても元の個人領域へは複製しない。"""
    env, _ = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    users = tmp_path / "users"
    users.mkdir(exist_ok=True)
    (users / "u1.txt").write_text("x", encoding="utf-8")
    env["SHERPA_USERS_DIR"] = str(users)
    bk = _make_backup_dir(tmp_path, tamper=False, with_volume=False, project="sherpa-old", host="",
                          extra=(f"users_dir={users}", f"derived_dir={tmp_path / 'old-derived'}"))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "ALLOW_SAME_PLACE": str(users)})
    assert r.returncode == 1, r.stdout + r.stderr
    assert (users / "u1.txt").exists() and not list(tmp_path.glob("users.before-restore-*"))


def test_effective_env_sees_root_like_startup(tmp_path: Path):
    """子の bash でも、起動時と同じ ROOT で設定ファイルを読む。"""
    f = tmp_path / "root.env"
    f.write_text("PLACE_DIR=${ROOT:-/nowhere}/data/derived\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("PLACE_DIR", "ROOT")}
    r = _run(["bash", "-c", COMMON + 'sherpa_effective_env PLACE_DIR'], {**env, "SHERPA_ENV_FILE": str(f)})
    assert r.stdout.strip().endswith("/data/derived") and not r.stdout.startswith("/nowhere"), r.stdout + r.stderr


@pytest.mark.parametrize("script", [BACKUP, RESTORE], ids=["backup", "restore"])
def test_places_are_resolved_before_internal_variables_are_assigned(script):
    """置き場の実効の値は、台本が PROJECT などの変数を代入する前に決める（書き出された同名の変数が混ざらない）。"""
    text = script.read_text(encoding="utf-8")
    first_place = text.index('USERS="$(effective_dir SHERPA_USERS_DIR')
    assert first_place < text.index('PROJECT="$SHERPA_PROJECT"')
    assert "SRC_PROJECT=" not in text[:first_place]


# ---- 復元の守り（段 B）: 空きの確かめ・途中の印と起動の拒否・中身の無い控えを作らない ----

ENTRY_SCRIPTS = ("run-api.sh", "run-answer-worker.sh", "run-ingest-worker.sh", "run-mcp.sh")


def _marker(tmp_path: Path, project: str = "sherpa-wftest") -> Path:
    return tmp_path / "run" / f"restore-in-progress.{project}"


def _fake_python(tmp_path: Path) -> str:
    """起動の入口が最後に exec する python の代わり（守りが効かなければ STARTED と出る）。"""
    p = tmp_path / "bin" / "fake-python"
    p.write_text("#!/bin/sh\necho STARTED\n", encoding="utf-8")
    p.chmod(0o755)
    return str(p)


def _host_df(tmp_path: Path, avail_kb: int) -> None:
    """この機械の df の代わり（個人領域・派生物の置き場の空き）。"""
    p = tmp_path / "bin" / "df"
    p.write_text("#!/bin/sh\nprintf 'Filesystem 1024-blocks Used Available Capacity Mounted\\n"
                 f"/dev/fakehost 99999999 0 {avail_kb} 0%% /\\n'\n", encoding="utf-8")
    p.chmod(0o755)


def _untouched(tmp_path: Path, arglog: Path) -> None:
    log = _log(arglog)
    assert "volume rm" not in log and "volume create" not in log and "xzf" not in log, log
    assert (tmp_path / "users" / "u1.txt").exists() and not list(tmp_path.glob("users.before-restore-*"))
    assert not _marker(tmp_path).exists()


def test_restore_stops_before_removing_when_docker_space_is_short(tmp_path: Path):
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    bk = _make_backup_dir(tmp_path, tamper=False, extra=("unpacked_kb_pg=4000000",))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest", "FAKE_DF_AVAIL_KB": "1000000"})
    assert r.returncode == 1 and "空きが足りません" in r.stderr and "何も変更していません" in r.stderr, r.stdout + r.stderr
    assert "Docker の箱の置き場（/dev/fakevm）" in r.stdout and "足りません" in r.stdout
    _untouched(tmp_path, arglog)
    # 今ある箱を消した分は空くので、消す箱の大きさが分かれば足りる
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest", "FAKE_DF_AVAIL_KB": "1000000",
                                       "FAKE_DU_KB": "3800000"})
    assert r.returncode == 0, r.stdout + r.stderr


def test_restore_stops_when_the_host_place_is_short(tmp_path: Path):
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    _host_df(tmp_path, 1000)
    bk = _make_backup_dir(tmp_path, tamper=False, with_volume=False, extra=("unpacked_kb_users=2000000",))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 1 and "空きが足りません" in r.stderr, r.stdout + r.stderr
    assert "個人領域（/dev/fakehost）" in r.stdout
    _untouched(tmp_path, arglog)


def test_restore_continues_when_docker_space_is_unknown_and_counts_old_backups(tmp_path: Path):
    """箱の置き場の空きが分からなければ、分からないと出して今の確かめで進む。大きさの記録の無い旧の控えは中身を数える。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n", missing_volume="ALL")
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "空きは分かりません" in r.stdout and "確かめずに進みます" in r.stderr
    assert "大きさの記録が無いため、中身を数えています" in r.stdout
    assert (tmp_path / "users" / "payload.txt").read_text(encoding="utf-8") == "restored"
    assert not _marker(tmp_path).exists()


def _launch(script: str, tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run([str(ROOT / "scripts" / script), "serve"], {**env, "PYTHON_BIN": _fake_python(tmp_path)})


def _interrupted_restore(tmp_path: Path):
    """箱を消した後の展開で止まった復元（印が残る）。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest", "FAKE_XZF_FAIL": "1"})
    assert r.returncode == 1 and "展開に失敗しました" in r.stderr and "起動は断られます" in r.stderr, r.stdout + r.stderr
    assert "volume rm sherpa-wftest_pg" in _log(arglog)
    assert f"backup={bk}" in _marker(tmp_path).read_text(encoding="utf-8")
    return env, arglog, bk


def test_interrupted_restore_refuses_every_startup_path(tmp_path: Path):
    env, arglog, bk = _interrupted_restore(tmp_path)
    for script in ENTRY_SCRIPTS:
        r = _launch(script, tmp_path, env)
        assert r.returncode == 78 and "復元が途中で止まっています" in r.stderr, (script, r.stdout, r.stderr)
        assert "STARTED" not in r.stdout and f"make restore FROM={bk}" in r.stderr, script
    r = _launch("start.sh", tmp_path, env)
    assert r.returncode == 1 and "復元が途中で止まっています" in r.stderr and "STARTED" not in r.stdout, r.stdout + r.stderr
    n = len(_log(arglog).splitlines())
    r = _run(["bash", "-c", COMMON + "sherpa_compose up -d"], env)
    assert r.returncode == 2 and "復元が途中で止まっています" in r.stderr
    assert len(_log(arglog).splitlines()) == n   # compose を呼ばない
    # 止める・表示は通す。別の名前の箱は断らない
    r = _run(["bash", "-c", COMMON + "sherpa_compose --profile ocr down"], env)
    assert r.returncode == 0, r.stderr
    r = _launch("run-api.sh", tmp_path, {**env, "COMPOSE_PROJECT_NAME": "sherpa-other"})
    assert r.returncode == 0 and "STARTED" in r.stdout, r.stderr


def test_rerun_with_the_same_backup_finishes_and_allows_startup(tmp_path: Path):
    env, arglog, bk = _interrupted_restore(tmp_path)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest"})
    assert r.returncode == 0 and "同じ控えなので、最初からやり直します" in r.stderr, r.stdout + r.stderr
    assert not _marker(tmp_path).exists()
    r = _launch("run-api.sh", tmp_path, env)
    assert r.returncode == 0 and "STARTED" in r.stdout, r.stderr


def test_rerun_with_another_backup_needs_the_typed_name(tmp_path: Path):
    env, arglog, bk = _interrupted_restore(tmp_path)
    with (bk / "MANIFEST").open("a", encoding="utf-8") as fh:   # 中身の違う控え
        fh.write("note=other\n")
    removed = _log(arglog).count("volume rm")
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest"})
    assert r.returncode == 1 and "YES=1 では進めません" in r.stderr, r.stdout + r.stderr
    assert _log(arglog).count("volume rm") == removed and _marker(tmp_path).exists()
    r = subprocess.run([str(RESTORE), str(bk)], check=False, env={**env, "REPLACE": "sherpa-wftest"},
                       input="sherpa-wftest\n", capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert r.returncode == 0 and "違う控えで復元するなら" in r.stdout, r.stdout + r.stderr
    assert not _marker(tmp_path).exists()


def test_entry_scripts_and_systemd_units_go_through_the_guard():
    """アプリとワーカーを起こす入口（systemd のユニットが実行するものも）は、全部が復元の途中の印を見る。"""
    for script in (*ENTRY_SCRIPTS, "start.sh"):
        assert "if ! restore_guard; then" in (ROOT / "scripts" / script).read_text(encoding="utf-8"), script
    for unit in sorted((ROOT / "deploy" / "systemd").glob("*.service")):
        text = unit.read_text(encoding="utf-8")
        exec_start = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")]
        assert exec_start and all(any(f"/scripts/{s} " in ln for s in ENTRY_SCRIPTS) for ln in exec_start), unit
        assert "RestartPreventExitStatus=78" in text, unit


def _copied_root(tmp_path: Path) -> Path:
    """設定ファイルの無いリポジトリの写し（既定の .env と既定の置き場を持たない）。"""
    import shutil
    root = tmp_path / "app"
    shutil.copytree(ROOT / "scripts", root / "scripts")
    shutil.copy2(ROOT / "docker-compose.yml", root / "docker-compose.yml")
    return root


@pytest.mark.parametrize("case", ["no-env-file", "configured-users-missing", "configured-derived-missing"])
def test_backup_refuses_to_make_an_empty_backup(tmp_path: Path, case: str):
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    cmd = [str(BACKUP)]
    if case == "no-env-file":
        root = _copied_root(tmp_path)
        env.pop("SHERPA_ENV_FILE")
        env["COMPOSE_PROJECT_NAME"] = "sherpa-wftest"
        cmd = [str(root / "scripts" / "backup.sh")]
        needle = "設定ファイルがありません"
    elif case == "configured-users-missing":
        env["SHERPA_USERS_DIR"] = str(tmp_path / "no-such-users")
        needle = "設定に書かれた個人領域の置き場がありません"
    else:
        env["SHERPA_DERIVED_DIR"] = str(tmp_path / "no-such-derived")
        cmd.append("--with-derived")
        needle = "設定に書かれた派生物の置き場がありません"
    r = _run(cmd, env)
    assert r.returncode == 1 and needle in r.stderr and "作りません" in r.stderr, r.stdout + r.stderr
    assert not (tmp_path / "bk").exists() and "run --rm" not in _log(arglog)
    r = _run([*cmd, "--dry-run"], env)
    assert r.returncode == 0 and needle in r.stderr and "実行時は失敗します" in r.stderr


def test_backup_takes_unused_default_places_and_records_unpacked_sizes(tmp_path: Path):
    """書かれていない既定の置き場が無いだけ（まだ使っていない）なら空で取り、展開した後の大きさを目録へ書く。"""
    env, _ = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    root = _copied_root(tmp_path)
    env.pop("SHERPA_USERS_DIR")
    env["FAKE_DU_KB"] = "1234"
    r = _run([str(root / "scripts" / "backup.sh"), "--with-derived"], env)
    assert r.returncode == 0, r.stdout + r.stderr
    manifest = next((tmp_path / "bk").glob("*/MANIFEST")).read_text(encoding="utf-8")
    for key in ("unpacked_kb_pg=1234", "unpacked_kb_neo4j=1234", "unpacked_kb_es=1234"):
        assert key in manifest, manifest
    assert manifest.rstrip().endswith("complete=1")
    names = {p.name for p in next((tmp_path / "bk").glob("*")).iterdir()}
    assert {"users.tar.gz", "derived.tar.gz", "env"} <= names
