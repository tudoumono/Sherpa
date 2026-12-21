"""`tests/_fake_bin.py`: 置き換えた偽の実行ファイルが、台本をそのまま実行ファイルにしたときと同じに動くこと。"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from _fake_bin import write_fake

_SH = 'echo "$0|$#|$1|$(cat)"\necho err >&2\n[ "$1" = "a b" ] && exit 7\n'
_PY = ('import os, sys\nprint(sys.argv[0], len(sys.argv), sys.argv[1], sys.stdin.read(), __name__, sep="|")\n'
       'def helper():\n    return os.sep\nassert [helper() for _ in range(2)]\nsys.exit(7)\n')


@pytest.mark.parametrize("shebang,body", [("#!/bin/sh", _SH), ("#!/bin/bash", _SH), ("#!/usr/bin/env bash", _SH),
                                          ("#!/usr/bin/env python3", _PY),
                                          pytest.param(f"#!{sys.executable}", _PY, id="current-python")])
def test_the_fake_behaves_like_the_script_itself(tmp_path, shebang, body):
    results = []
    for kind in ("plain", "fake"):
        path = tmp_path / kind / "tool"
        path.parent.mkdir()
        if kind == "fake":
            write_fake(path, f"{shebang}\n{body}")
        else:
            path.write_text(f"{shebang}\n{body}", encoding="utf-8")
            path.chmod(0o755)
        for command, cwd in (([str(path)], None), (["tool"], path.parent)):     # 絶対パスと、PATH から探す形
            env = {**os.environ, "PATH": f"{path.parent}{os.pathsep}{os.environ['PATH']}"}
            r = subprocess.run([*command, "a b", "c"], input="in", cwd=cwd, env=env, capture_output=True, text=True)
            results.append((r.returncode, r.stdout.replace(str(path.parent), "D"), r.stderr))
    assert results[:2] == results[2:] and results[0][0] == 7 and "|a b|" in results[0][1]


def test_an_unknown_interpreter_is_refused(tmp_path):
    with pytest.raises(ValueError):
        write_fake(tmp_path / "tool", "#!/usr/bin/perl\n")
