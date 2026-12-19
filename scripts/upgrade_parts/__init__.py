"""旧の環境を 0.20.0 へ上げるときの確かめの道具（`make upgrade-check`）の部品。入口は `scripts/migration/upgrade_check.py`（`cli.main` を呼ぶだけ）。
使う側は下位モジュールを import して属性で読む（`from scripts.upgrade_parts import cli`）。
手順: docs/manual/42-データを残して版を上げる.md

守ること:
  - DB の定義の変更を走らせない。`sherpa.store` の `_ensure` を呼ぶ関数を使わず、`common.connect` で直接つなぐ。
    書く命令（`external` の決定）のほかは、読み取り専用のセッションで開く。
  - 出すのは件数・大きさ・有無・分類・ハッシュ値だけ。本文・題名・ファイル名・利用者名・キー・宛先・デプロイ名を、画面にも記録にも出さない。
  - 外部の AI を呼ばない。Ollama へはモデルの一覧だけを聞く。
"""
import sys
from pathlib import Path

# 守ること: 読み込んだときに、リポジトリのルートと scripts を import の探し先に載せる。
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_ROOT = _SCRIPTS_DIR.parent
for _p in (str(_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

__all__ = ["cli"]
