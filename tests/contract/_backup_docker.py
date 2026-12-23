"""バックアップ試験用の Docker と3ストアの架空ファイル。"""
from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path

from _fake_bin import write_fake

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
    if [ -n "${FAKE_PG_RESTORE:-}" ] && [[ "$*" == *" xzf /b/"*"_pg.tar.gz "* ]]; then
      for arg in "$@"; do
        case "$arg" in
          *:/b:ro) src="${arg%:/b:ro}" ;;
          /b/*_pg.tar.gz) tar xOf "$src/${arg#/b/}" ./base/1/123 > "$FAKE_PG_RESTORE" || exit 1 ;;
        esac
      done
    fi
    # 空きと大きさ: FAKE_DF_AVAIL_KB があれば df の答えを、FAKE_DU_KB があれば du の答えを返す。FAKE_XZF_FAIL で展開を失敗させる
    for a in "$@"; do
      case "$a" in
        df) [ -n "${FAKE_DF_AVAIL_KB:-}" ] && printf 'Filesystem 1024-blocks Used Available Capacity Mounted\n/dev/fakevm 99999999 0 %s 0%% /sherpa-space\n' "$FAKE_DF_AVAIL_KB"; exit 0 ;;
        du) [ -n "${FAKE_DU_KB:-}" ] && printf '%s\t/v\n' "$FAKE_DU_KB"; exit 0 ;;
        dzf) [ -n "${FAKE_COMPARE_FAIL:-}" ] && exit 1 ;;
        xzf) [ -n "${FAKE_XZF_FAIL:-}" ] && exit 1 ;;
      esac
    done
    # tar czf /b/<vol>.tar.gz … の形なら、-v <dir>:/b の dir にストア別の tar.gz を置く（chown/xzf は何もしない）
    host_b=""; prev=""
    for a in "$@"; do
      if [ "$prev" = "-v" ]; then case "$a" in *:/b) host_b="${a%:/b}" ;; esac; fi
      prev="$a"
    done
    seen_czf=0
    for a in "$@"; do
      case "$a" in
        czf) seen_czf=1 ;;
        /b/*.tar.gz)
          if [ "$seen_czf" = 1 ] && [ -n "$host_b" ]; then
            name="${a%.tar.gz}"
            cp "$ARGLOG.${name##*_}.tar.gz" "$host_b/${a#/b/}" || exit 1
          fi ;;
      esac
    done
    ;;
  "stop "*) exit 0 ;;
esac
exit 0
"""


_STORE_FILES = {
    "pg": {"PG_VERSION": b"16\n", "global/pg_control": b"control", "base/1/123": b"db"},
    "neo4j": {"databases/system/neostore": b"system", "databases/neo4j/neostore": b"graph"},
    "es": {"_state/node-0.st": b"node"},
}


def _store_archive(path: Path, store: str):
    with tarfile.open(path, "w:gz") as tf:
        for name, data in _STORE_FILES[store].items():
            entry = tarfile.TarInfo("./" + name)
            entry.size = len(data)
            tf.addfile(entry, io.BytesIO(data))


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
    write_fake(d, FAKE_DOCKER)
    for store in _STORE_FILES:
        _store_archive(Path(f"{arglog}.{store}.tar.gz"), store)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["ARGLOG"] = str(arglog)
    env["FAKE_RUNNING"] = running
    env["FAKE_RUNNING_VOLUME"] = running_volume
    env["FAKE_MISSING_VOLUME"] = missing_volume
    env["FAKE_IMAGES"] = images
    return env
