"""偽の実行ファイル（`codex`・`docker` など）を置く共通の関数。

macOS は、中身が初めての実行ファイルを起動するたびに検査で約 0.2 秒待たせる。実行ファイルの中身は固定の短い
起動用の台本にし、試験ごとに違う本文は隣の隠しファイルから読ませる。置いた後に本文を変えるときも `write_fake` を呼ぶ（`path` を直接書き換えない）。
"""
from __future__ import annotations

import sys
from pathlib import Path

_PYTHON = '''#!{interpreter}
import os, sys
_body = os.path.join(os.path.dirname(sys.argv[0]), "." + os.path.basename(sys.argv[0]) + ".body")
with open(_body, encoding="utf-8") as _f:
    _code = compile(_f.read(), sys.argv[0], "exec")
exec(_code)
'''
_SHELL = '''#!{interpreter}
. "${{0%/*}}/.${{0##*/}}.body"
'''


def write_fake(path: Path, text: str) -> Path:
    """`text`（`#!` から始まる台本）と同じ動きの実行ファイルを `path` に置く。引数・標準入力・`$0`・終了コードはそのまま伝わる。"""
    first = text.split("\n", 1)[0]
    if first in ("#!/usr/bin/env python3", "#!/usr/bin/env python", f"#!{sys.executable}"):
        launcher = _PYTHON.format(interpreter=first[2:])
    elif first in ("#!/bin/sh", "#!/bin/bash", "#!/usr/bin/env bash"):
        launcher = _SHELL.format(interpreter=first[2:])
    else:
        raise ValueError(f"起動のしかたを知らない台本です: {first!r}")
    path.with_name(f".{path.name}.body").write_text(text, encoding="utf-8")
    path.write_text(launcher, encoding="utf-8")
    path.chmod(0o755)
    return path
