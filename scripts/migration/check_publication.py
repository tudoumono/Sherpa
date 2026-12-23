"""make migration-check の入口。専用プロセスでスキーマ初期化を止める。"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

from scripts.upgrade_parts import common


def _comparable(key, value):
    if not isinstance(value, list) or not value:
        return value
    if key == "原本の内容と状態" and value[0] == "要再照合" and len(value) == 3:
        return ["一致", value[1]]
    if value[0] == "一致":
        if key == "公開先" and len(value) == 3 and value[2]:
            return value[:2]
        if key in ("原本識別情報", "読み取り条件") and len(value) == 2 and value[1]:
            return value[:1]
    return value


def compare(current, before):
    return sorted((w, key) for w in current.keys() | before.keys()
                  for key in current.get(w, {}).keys() | before.get(w, {}).keys()
                  if _comparable(key, current.get(w, {}).get(key)) != _comparable(key, before.get(w, {}).get(key)))


def inspect():
    import psycopg
    from sherpa.store import db
    from sherpa.migration_check import inspect_all

    db._inited = True
    os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on -c statement_timeout=30000"
    os.environ["SHERPA_PG_DSN"] = psycopg.conninfo.make_conninfo(
        db._dsn(), options=os.environ["PGOPTIONS"],
        connect_timeout=5)
    with db._connect(connect_timeout=5) as c:
        if c.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] != "on":
            raise RuntimeError
    return inspect_all()


def main():
    logging.disable(logging.CRITICAL)
    before = os.getenv("BEFORE")
    machine = os.getenv("JSON") == "1"
    try:
        previous = json.loads(Path(before).read_text(encoding="utf-8")) if before else None
        if before and (not isinstance(previous, dict) or not previous or
                       not all(isinstance(v, dict) and v for v in previous.values())):
            raise ValueError
    except (OSError, ValueError):
        print("移行前の JSON 記録を読み取れません。", file=sys.stderr)
        return 2
    try:
        env = common.parse_env(common.default_env_file(common.ROOT))
        if not env:
            raise common.UsageError
        for name, value in env.items():
            os.environ.setdefault(name, value)
        reports = inspect()
    except Exception as exc:
        print(f"未確認　設定ファイルまたは PostgreSQL の接続を確認してください（{type(exc).__name__}）。", file=sys.stderr)
        return 2
    if not reports:
        print("未確認　登録フォルダがありません。移行元と接続先を確認してください。", file=sys.stderr)
        return 1
    if machine:
        print(json.dumps(reports, ensure_ascii=False, sort_keys=True))
    ok = True
    for world, stages in reports.items():
        print(f"【{world}】", file=sys.stderr)
        for label, (status, *items) in stages.items():
            ok &= status == "一致"
            detail = items[-1] if status == "要再照合" else items[0]
            print(f"  {status}　{label}　{detail}", file=sys.stderr)
    if previous is not None:
        changes = compare(reports, previous)
        if changes:
            print(f"移行前の記録と異なる項目が {len(changes)} 件あります。", file=sys.stderr)
            for world, key in changes:
                print(f"  {world!r} {key!r}", file=sys.stderr)
            ok = False
        else:
            print("移行前の記録との差はありません。", file=sys.stderr)
    print("検査項目は正常です。" if ok else "未確認・要再照合・要対応の項目または移行前との差があります。", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
