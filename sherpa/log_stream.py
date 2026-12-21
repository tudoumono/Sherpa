"""標準出力と標準エラーを同じパイプに集め、行ごとにログへ追記する。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from . import log_files


def _read(path: Path) -> None:
    """起動の確認後は、書き手が全て終了するまでパイプを読む。"""
    log_files.append(path, b"")
    sys.stdout.buffer.write(b"1")
    sys.stdout.buffer.close()
    for data in sys.stdin.buffer:
        try:
            log_files.append(path, data)
        except OSError:
            # 書き込み失敗は log_files が記録する。パイプを閉じるとサービス側が書けなくなる。
            continue
        except (ValueError, TypeError, OverflowError, RecursionError):
            log_files.notice(path.parent, "write")


def _launch(path: Path, command: list[str]) -> int:
    """サービスと同じ PID で exec する。読み手は停止シグナルの対象から外し、末尾まで書く。"""
    reader = subprocess.Popen(
        [sys.executable, "-m", "sherpa.log_stream", "--read", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    with reader.stdout as ready, reader.stdin as pipe:
        if ready.read(1) != b"1":
            print("ログの書き込みを開始できませんでした。保存場所と権限を確認してください。", file=sys.stderr)
            return 1
        os.dup2(pipe.fileno(), 1)
        os.dup2(pipe.fileno(), 2)
    os.execvp(command[0], command)


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--read":
        _read(Path(sys.argv[2]))
        return 0
    if len(sys.argv) < 3:
        return 2
    return _launch(Path(sys.argv[1]), sys.argv[2:])


if __name__ == "__main__":
    raise SystemExit(main())
