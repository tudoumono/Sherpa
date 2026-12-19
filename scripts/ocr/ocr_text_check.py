"""資料フォルダの OCR の公開の記録と grep 用の平文（`ocr-text/{rel}.ocr.md`）を照らす診断と修復。
`python scripts/ocr/ocr_text_check.py --world <資料フォルダ> [--repair]`
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」

守ること:
- 既定は数えるだけ（書かない）。`--repair` のときだけ欠け・壊れを DB の結果から作り直し（公開中の派生の Evidence と原本の内容が合う文書だけ）、秘匿名の文書の平文と孤児を消す。
- 推論はやり直さない。原本は読まない（有無を確かめるだけ）。
- 終了コード: 問題なし（または直した）0・問題あり 1・実行できない 2。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sherpa import grep_tool, worlds  # noqa: E402
from sherpa.ingest import ocr_text_check  # noqa: E402

_PROBLEMS = ("missing", "broken", "withheld", "orphans")


def main(argv: list[str] | None = None, *, stdout=None) -> int:
    out = stdout if stdout is not None else sys.stdout
    parser = argparse.ArgumentParser(description="OCR の公開の記録と grep 用の平文を照らす")
    parser.add_argument("--world", required=True, help="資料フォルダ名")
    parser.add_argument("--repair", action="store_true", help="欠け・壊れを作り直し、秘匿名の文書の平文と孤児を消す")
    args = parser.parse_args(argv)
    if not grep_tool.valid_world(args.world):
        print("資料フォルダ名が正しくありません", file=sys.stderr)
        return 2
    try:
        root = worlds.observation_dir(args.world)
    except ValueError as exc:
        print(f"観測の置き場を解決できません: {exc}", file=sys.stderr)
        return 2
    result = ocr_text_check.check_world(args.world, observation_root=root, repair=args.repair)
    print(json.dumps(result, ensure_ascii=False, indent=1), file=out)
    problems = sum(result[key] for key in _PROBLEMS)
    return 0 if problems == 0 or (args.repair and result["repaired"] == problems) else 1


if __name__ == "__main__":
    raise SystemExit(main())
