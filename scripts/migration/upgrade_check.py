"""旧の環境を 0.20.0 へ上げるときの確かめの道具（`make upgrade-check ARGS="…"`）の入口。本体は部品 `scripts.upgrade_parts`。"""
from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
_ROOT = _SCRIPTS_DIR.parent
for _p in (str(_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from scripts.upgrade_parts import cli

if __name__ == "__main__":
    sys.exit(cli.main())
