"""`make doctor` の実行の入口（`scripts/doctor.sh` がパスで実行する）。検査本体は部品 `scripts.doctor_parts`。"""
from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
_ROOT = _SCRIPTS_DIR.parent
for _p in (str(_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from scripts.doctor_parts import runner

if __name__ == "__main__":
    sys.exit(runner.main())
