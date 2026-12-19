#!/usr/bin/env python3
"""検索の比べ（`search_eval.py`）に使う資料フォルダを、取り込みの負荷の測定（`scripts/bench/ingest_load_check.py`）と同じ経路で取り込む・片付ける。

`ingest`: 評価セット（eval/search-v1）の資料一式を作業場所に組み、専用の DB（既定 `sherpa_search_eval`）・資料フォルダ
`search-eval-<id>` として API から登録して取り込み（取り込みワーカー・`--ocr` なら OCR のワーカーも）、残したまま
作業場所に `search_eval_state.json` を書く。`cleanup`: 資料フォルダ・索引・グラフ・専用の DB・作業場所を消す。
埋め込み: `fake`＝外へ出ない偽物（既定）・`none`＝なし（BM25 だけ）・`system`＝`--system-settings` の全体設定
（埋め込みの接続先・モデル）を登録の前に DB へ書き、製品の埋め込みのまま流す（本物のモデルを呼ぶ）。
実行: `python scripts/bench/search_eval_ingest.py ingest --workdir <作業場所>`（docker の共有の PostgreSQL・ES・Neo4j を使う）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/bench"))
import ingest_load_check as ilc  # noqa: E402

DB = "sherpa_search_eval"
WORLD_PREFIX = "search-eval-"
BUILD = ROOT / "eval" / "search-v1" / "build_corpus.py"
STATE_NAME = "search_eval_state.json"


def _use_own_names(db: str) -> None:
    """取り込みの測定の DB 名・資料フォルダ名を、検索の比べ専用のものに替える（ほかの測定の残りに触れない）。
    守ること: DB 名は `sherpa_search_eval` で始まるものだけ（作り直し・片付けで DROP する）。"""
    if not re.fullmatch(r"sherpa_search_eval[a-z0-9_]*", db):
        raise SystemExit(f"[NG ] DB の名前は sherpa_search_eval で始まる英小文字・数字・_ にしてください: {db}")
    ilc.LOAD_DB = db
    ilc.WORLD_PREFIX = WORLD_PREFIX


def _system_embed(settings: dict) -> None:
    """埋め込みを製品のまま使い（子の偽物の差し替えを外す）、登録の前に全体設定を専用の DB へ書く。要約の「埋め込み」の行も製品の設定にする。"""
    parse, start, meta = ilc._args, ilc._start, ilc._meta

    def _args(argv=None):
        a = parse(argv)
        a.embed = "system"
        return a

    def _start_then_settings(ctx: dict, env: dict, args) -> str | None:
        why = start(ctx, env, args)
        if why:
            return why
        code = ("import json, sys; sys.path.insert(0, sys.argv[1]); from sherpa import store; "
                "store.set_system_settings(None, json.load(sys.stdin))")
        done = subprocess.run([args.python, "-c", code, ctx["repo"]], input=json.dumps(settings), env=env,
                              cwd=ctx["repo"], capture_output=True, text=True)
        return f"埋め込みの全体設定を書けませんでした: {(done.stderr or done.stdout)[-400:]}" if done.returncode else None

    def _meta(args, *a, **kw) -> dict:
        return {**meta(args, *a, **kw), "埋め込み": "製品の設定（system・--system-settings で書いた全体設定の接続先とモデル）"}

    ilc._args, ilc._start, ilc._meta = _args, _start_then_settings, _meta


def cmd_ingest(args) -> int:
    workdir = Path(os.path.realpath(args.workdir))
    if workdir.exists() and any(workdir.iterdir()):
        print(f"[NG ] 作業場所 {workdir} が空ではありません")
        return 2
    src = workdir / "src"
    done = subprocess.run([args.python, str(BUILD), "--out", str(src)], capture_output=True, text=True)
    if done.returncode:
        print(f"[NG ] 資料一式を組めませんでした: {(done.stdout + done.stderr)[-600:]}")
        return 1
    manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
    _use_own_names(args.db)
    embed = args.embed
    if embed == "system":
        if not args.system_settings:
            print("[NG ] --embed system には --system-settings（JSON のファイルか - で標準入力）が要ります")
            return 2
        raw = sys.stdin.read() if args.system_settings == "-" else Path(args.system_settings).read_text(encoding="utf-8")
        _system_embed(json.loads(raw))
    argv = ["--corpus", str(src), "--scenario", "full", "--keep", "--workdir", str(workdir), "--repo", args.repo,
            "--python", args.python, "--embed", "fake" if embed == "system" else embed, "--embed-dim", str(args.embed_dim),
            "--legacy-backend", "none", "--timeout", str(args.timeout),
            "--out", args.out or str(workdir.parent / f"{workdir.name}-ingest")]
    if args.ocr:
        argv += ["--ocr", "--ocr-timeout", str(args.timeout)] + (["--ocr-models", args.ocr_models] if args.ocr_models else [])
    rc = ilc.main(argv, own_corpus=str(src))
    state_path = workdir / "state.json"
    if not state_path.exists():
        print("[NG ] 取り込みの状態が残っていません（測定の出力を見てください）")
        return rc or 1
    st = json.loads(state_path.read_text(encoding="utf-8"))
    repo = os.path.realpath(args.repo)
    state = {"world": st["world"], "db": st["db"], "corpus": str(workdir / "corpus"), "derived": str(workdir / "derived"),
             "observations": str(workdir / "observations"),
             "repo": repo, "commit": ilc._git(repo, "rev-parse", "HEAD"), "embed": embed, "embed_dim": args.embed_dim,
             "ocr": bool(args.ocr), "files": manifest["total"]["files"], "corpus_digest": manifest["digest"],
             "ingest_rc": rc, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    (workdir / STATE_NAME).write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"取り込みの状態: {workdir / STATE_NAME}（終了コード {rc}）")
    return rc


def cmd_cleanup(args) -> int:
    workdir = os.path.realpath(args.workdir)
    _use_own_names(json.loads((Path(workdir) / "state.json").read_text(encoding="utf-8"))["db"])
    return ilc.main(["--cleanup", workdir])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="検索の比べの資料フォルダを取り込む・片付ける")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("ingest", help="資料一式を組んで取り込み、残す")
    i.add_argument("--workdir", required=True, help="作業場所（空か無いフォルダ）")
    i.add_argument("--repo", default=str(ROOT), help="使うコードの作業場所（改修の前後の比べ用）")
    i.add_argument("--python", default=sys.executable)
    i.add_argument("--db", default=DB, help="専用の DB の名前（sherpa_search_eval で始まる。前と後を並べて残すときは分ける）")
    i.add_argument("--embed", choices=("fake", "none", "system"), default="fake")
    i.add_argument("--embed-dim", type=int, default=1536, help="偽の埋め込みの次元")
    i.add_argument("--system-settings", help="--embed system で DB へ書く全体設定（JSON のファイル・- は標準入力）")
    i.add_argument("--ocr", action="store_true", help="OCR のワーカー（docker）も動かし、OCR が落ち着くまで待つ")
    i.add_argument("--ocr-models", help="OCR のモデルの置き場（既定は <repo>/data/ocr-models）")
    i.add_argument("--timeout", type=float, default=7200.0, help="取り込み・OCR の上限の秒")
    i.add_argument("--out", help="取り込みの測定の出力（既定は <作業場所>-ingest）")
    c = sub.add_parser("cleanup", help="資料フォルダ・専用の DB・作業場所を消す")
    c.add_argument("--workdir", required=True)
    args = ap.parse_args(argv)
    return cmd_ingest(args) if args.cmd == "ingest" else cmd_cleanup(args)


if __name__ == "__main__":
    sys.exit(main())
