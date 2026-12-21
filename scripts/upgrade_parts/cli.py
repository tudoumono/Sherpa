"""`scripts/migration/upgrade_check.py` の命令の受け付けと振り分け。終了コードは 0＝合格・1＝不合格・2＝使い方や接続の誤り。
手順: docs/manual/42-データを残して版を上げる.md
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import common

USAGE = """使い方: upgrade_check.py <命令> [オプション]
  before --live --out <記録>                動いている間の 1 回目（旧の置き場で。--root <旧の置き場>）
  before --merge <1 回目の記録> --out <記録>  アプリとワーカーを止め、ストアを残した後の 2 回目
  after --facts <記録>                      新版の起動の後の突き合わせ
  external                                  経路ごとの当たる人数・今の状態を出すだけ
  external --facts <記録>                   旧の事実で当たらない経路を外す
  external --approve-cloud --by <管理者の ID> 外部への送信を承認する
  external --revoke --by <管理者の ID> 外部送信の承認を撤回する
  external --keep-local [--model <名>] --by <管理者の ID>  Ollama で続ける
  external --convert-simple --by <管理者の ID>  簡易回答の経路が当たらないとき、簡易回答の利用者を「自動」へ戻す
  ready --start / ready [--world <資料フォルダ>]  更新の前に控え、更新の後に次へ進んでよいかを見る
  code                                      これから起こす版の DB の定義を見る（DB につながない）
  embed-keep --status | --plan --dim N | --release --world <資料フォルダ>
"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise common.UsageError(f"{message}（--help を見てください）")


def parser() -> argparse.ArgumentParser:
    p = _Parser(prog="upgrade_check.py", description=USAGE, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", default=str(common.ROOT), help="Slouch の置き場所（before は旧の置き場）")
    p.add_argument("--env", help="設定ファイル（既定は SHERPA_ENV_FILE ＞ <root>/.env。/etc/sherpa/sherpa.env がある機械では必ず指定）")
    p.add_argument("--service-home", help="サービスを動かす利用者のホーム（別の利用者のときは必ず指定）")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("before")
    b.add_argument("--live", action="store_true")
    b.add_argument("--merge")
    b.add_argument("--out", required=True)
    a = sub.add_parser("after")
    a.add_argument("--facts", required=True)
    e = sub.add_parser("external")
    g = e.add_mutually_exclusive_group()
    g.add_argument("--facts")
    g.add_argument("--approve-cloud", action="store_true")
    g.add_argument("--revoke", action="store_true")
    g.add_argument("--keep-local", action="store_true")
    g.add_argument("--convert-simple", action="store_true")
    e.add_argument("--model")
    e.add_argument("--by")
    r = sub.add_parser("ready")
    r.add_argument("--start", action="store_true")
    r.add_argument("--state")
    r.add_argument("--world", help="判定する資料フォルダ（付けなければ全部）")
    sub.add_parser("code")
    k = sub.add_parser("embed-keep")
    kg = k.add_mutually_exclusive_group(required=True)
    kg.add_argument("--status", action="store_true")
    kg.add_argument("--plan", action="store_true")
    kg.add_argument("--release", action="store_true")
    k.add_argument("--dim", type=int)
    k.add_argument("--world")
    return p


def _env_file(args, root: Path) -> Path:
    return Path(args.env) if args.env else common.default_env_file(root)


def _finish(rep: common.Report, code: int) -> int:
    if rep.lines:
        print(rep.render())
    print(f"== 要対応 {rep.count(common.NG)} ・ 要確認 {rep.count(common.ASK)} ==")
    return code


def dispatch(args, rep: common.Report) -> int:
    from . import commands
    root = Path(args.root).resolve()
    if args.cmd == "code":
        return commands.code(rep)
    env_file = _env_file(args, root)
    if args.cmd == "before":
        from . import before, code_check
        if args.live and args.merge:
            raise common.UsageError("--live と --merge は一緒に使えません")
        return before.run(rep, root=root, env_file=env_file, out=Path(args.out), live=args.live,
                          merge=Path(args.merge) if args.merge else None, service_home=Path(args.service_home) if args.service_home else None,
                          classes=code_check.load_classes())
    if args.cmd == "after":
        return commands.after(rep, root=root, env_file=env_file, record_path=Path(args.facts))
    if args.cmd == "external":
        return commands.external(rep, args, root=root, env_file=env_file)
    if args.cmd == "ready":
        return commands.ready(rep, root=root, env_file=env_file, start=args.start, state=args.state,
                             world=args.world)
    return commands.embed_keep(rep, args, root=root, env_file=env_file)


def main(argv=None) -> int:
    rep = common.Report()
    try:
        args = parser().parse_args(argv)
        print(f"== upgrade-check {args.cmd} ==")
        return _finish(rep, dispatch(args, rep))
    except common.UsageError as e:
        print(f"止めました: {e}", file=sys.stderr)
        return common.EXIT_USAGE
    except SystemExit as e:
        return common.EXIT_OK if e.code in (0, None) else common.EXIT_USAGE
