#!/usr/bin/env python3
"""質問から回答までの測定: 架空の資料を専用の DB・資料フォルダへ取り込み、本物のモデルで問いを流して、1 ターンの時刻・時間の内訳・
道具とシェルの使い方・正解の資料の当たりを集める。合否は付けない（表だけ）。

`ingest`: 資料（既定 eval/search-v1。`--corpus` で組み済みの一式〔corpus/・manifest.json〕・`build_corpus.py` のある評価セット・
素のフォルダを重ねて指定できる）を作業場所に組み、取り込みの負荷の測定（`scripts/ingest_load_check.py`）と同じ経路で
専用の DB（既定 `sherpa_answer_eval`）・資料フォルダ `answer-eval-<id>` に取り込んで残す。
`run`: API・回答のワーカー・道具の窓口を別のプロセスで起こし、HTTP で ログイン → `POST /chat/turns` → 購読 を、
問い × 範囲（narrow＝正解のあるフォルダ・wide＝資料フォルダ全体）× 深さ × 回数 だけ順に流す。
`cleanup`: 資料フォルダ・索引・グラフ・専用の DB・作業場所を消す。
確かめ（`answer_eval_integrity.py`）: 取り込みと測定の前に資料の一覧・全体のハッシュを取り、採点用のファイルが 1 つでもあれば止める。
測定の後に集計を記録から数え直した値と突き合わせる。前後の比べは `answer_eval_compare.py`。
回答の構成: `codex_ollama`（Codex・モデルは Ollama）・`codex_openai`（Codex・モデルは OpenAI・鍵は環境変数の名前で渡す）。
守ること: 出力（JSON・表）に本文・資料名・検索語・問いの文を書かない（問い ID と数だけ）。鍵の値をファイル・引数・ログに出さない。
実行: `python scripts/bench/answer_eval.py ingest --workdir <作業場所>` → `run --state <作業場所> ...` → `cleanup --workdir <作業場所>`
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts" / "bench"), str(ROOT)]
import answer_eval_budget as aeb  # noqa: E402
import answer_eval_capture as cap  # noqa: E402
import answer_eval_integrity as integ  # noqa: E402
import answer_eval_metrics as aem  # noqa: E402
import answer_load_check as alc  # noqa: E402
import ingest_load_check as ilc  # noqa: E402

DB = "sherpa_answer_eval"
WORLD_PREFIX = "answer-eval-"
STATE_NAME = "answer_eval_state.json"
SEARCH_V1 = ROOT / "eval" / "search-v1"
BUILT_EVAL_SETS = ("search-v1",)   # build_corpus.py を実行してよい、リポジトリの中の評価セットの名前
DEPTHS = ("quick", "standard", "deep", "max")
SCOPES = ("narrow", "wide")
CONSTRUCTS = ("codex_ollama", "codex_openai")
USER_PREFIX = "answer-eval-"
PASSWORD = "answer-eval-check-pass"   # 専用の DB の測定用の利用者だけに使う
TERMINAL = ("answer", "error", "stopped", "question")
STOP_GRACE_SEC = 300.0    # 上限の時間を過ぎてから止める依頼を送るまで
AFTER_STOP_SEC = 180.0    # 止める依頼を送ってから終わりの出来事を待つ上限
CODEX_INSTALL_HINT = ("`make codex-install`（か scripts/codex_install.sh）で tools/codex に固定版を用意するか、"
                      "--codex-bin で置き場を渡してください（PATH の codex を使うときだけ --codex-bin path）")
_KIND_BY_EXT = {".docx": "docx", ".xlsx": "xlsx", ".pptx": "pptx", ".pdf": "pdf", ".png": "png", ".jpg": "jpeg"}


# ---------------------------------------------------------------------------
# 純粋な部分（資料の重ね合わせ・問いの選び方・設定）
# ---------------------------------------------------------------------------

def merge_corpora(parts: list[dict], out: Path) -> dict:
    """許可リストで確かめた元（`tree`・`allow`・`meta`）を `out/corpus` に重ね、`files.tsv`・`manifest.json`・
    `corpus.manifest`（許可リストの和）を書いて明細を返す。
    守ること: 元の木が許可リストと完全に一致しなければ何も重ねずに止める。同じ相対パスが 2 つの元にあれば止める。
    重ねた後の木も許可リストの和と完全に一致しなければ止める。"""
    corpus = out / "corpus"
    rows, images, seen, ocr_mark, allow_all, problems = [], {}, set(), None, [], []
    listed = []
    for part in parts:
        try:
            allow = integ.read_allowlist(part["allow"])
        except integ.CorpusError as e:
            problems.append(str(e))
            continue
        tree_rows, why = integ.verify_tree(part["tree"], allow)
        problems += [f"{part['name']}: {w}" for w in why]
        listed.append((part, tree_rows))
        allow_all += allow
    if problems:
        raise SystemExit("[NG ] 資料の確かめで止めました（取り込みません）:\n  " + "\n  ".join(problems))
    for part, tree_rows in listed:
        man = json.loads(part["meta"].read_text(encoding="utf-8")) if part.get("meta") and part["meta"].exists() else {}
        if man.get("ocr_mark") and ocr_mark in (None, man["ocr_mark"]):
            ocr_mark = man["ocr_mark"]
            images.update(man.get("ocr_images_by_file") or {})
        for rel, _size, _sha in tree_rows:
            if rel in seen:
                raise SystemExit(f"[NG ] 同じ相対パスの資料が 2 つの元にあります（{part['name']}）")
            seen.add(rel)
            src, dst = part["tree"] / rel, corpus / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(src, dst)
            except OSError:
                shutil.copy2(src, dst)
            data = dst.read_bytes()
            rows.append((rel, _KIND_BY_EXT.get(dst.suffix.lower(), "text"), len(rows), len(data),
                         hashlib.sha256(data).hexdigest()))
    _merged, why = integ.verify_tree(corpus, sorted(allow_all))
    if why:
        raise SystemExit("[NG ] 重ねた資料が許可リストと合いません:\n  " + "\n  ".join(why))
    integ.write_allowlist(allow_all, out / "corpus.manifest")
    with open(out / "files.tsv", "w", encoding="utf-8") as f:
        f.write("rel\tkind\tidx\tbytes\tsha256\n")
        f.writelines("\t".join(map(str, r)) + "\n" for r in rows)
    kinds: dict = {}
    for _rel, kind, _i, size, _sha in rows:
        slot = kinds.setdefault(kind, {"files": 0, "bytes": 0})
        slot["files"] += 1
        slot["bytes"] += size
    digest = hashlib.sha256("\n".join(f"{r[0]}\t{r[4]}" for r in sorted(rows)).encode("utf-8")).hexdigest()
    manifest = {"generator": "scripts/bench/answer_eval.py", "seed": 0, "kinds": dict(sorted(kinds.items())),
                "total": {"files": len(rows), "bytes": sum(r[3] for r in rows)},
                "mark": "answerevalmark", "diff_mark": "answerevaldiff", "searchable_expected": 0,
                "ocr_mark": ocr_mark, "ocr_expected": len(images), "ocr_images": sum(images.values()),
                "ocr_images_by_file": dict(sorted(images.items())), "digest": digest, "parts": len(parts)}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return manifest


def load_questions(path: Path, ids: str = "", kinds: str = "", limit: int = 0) -> list[dict]:
    """問いの一覧（JSON Lines: id・kind・question・gold[{path, at}]）を読み、ID・種類・数で絞る（ID の指定は書いた順）。"""
    qs = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if ids:
        by_id = {q["id"]: q for q in qs}
        want = [i.strip() for i in ids.split(",") if i.strip()]
        missing = [i for i in want if i not in by_id]
        if missing:
            raise SystemExit(f"[NG ] 問いの一覧に無い ID: {', '.join(missing)}")
        qs = [by_id[i] for i in want]
    if kinds:
        allow = {k.strip() for k in kinds.split(",") if k.strip()}
        qs = [q for q in qs if q.get("kind") in allow]
    return qs[:limit] if limit > 0 else qs


def narrow_scope(gold_paths: list[str], top: bool = False) -> str:
    """狭い範囲＝正解の資料の共通の親フォルダ（共通が無ければ最初の正解のトップフォルダ）。`top` は最初の正解のトップフォルダ。"""
    if top:
        return PurePosixPath(gold_paths[0].strip("/")).parts[0]
    parents = [PurePosixPath(g.strip("/")).parent.parts for g in gold_paths]
    common = []
    for level in zip(*parents):
        if len(set(level)) != 1:
            break
        common.append(level[0])
    return "/".join(common) or PurePosixPath(gold_paths[0].strip("/")).parts[0]


def plan(questions: list[dict], scopes: list[str], depths: list[str], repeats: int) -> list[tuple]:
    """流す順（問い → 範囲 → 深さ → 回）。"""
    return [(q, s, d, r) for q in questions for s in scopes for d in depths for r in range(1, repeats + 1)]


def construct_settings(construct: str, model: str, ollama_url: str | None, current: dict | None = None) -> tuple[dict, dict]:
    """回答の構成ごとの (全体設定, 利用者の設定)。`model_catalog` は今の全体設定（`current`）に提供元・用途ごとに重ねる
    （取り込みで書いた埋め込みの設定を消さない）。鍵は入れない（Codex(OpenAI) の鍵は `codex login` でこの回だけの CODEX_HOME へ）。"""
    cell = {"allowed": [model], "default": model}
    if construct == "codex_ollama":
        sys_s, user = ({"ollama_url": ollama_url, "codex_default_model_provider": "ollama"},
                       {"agent": "codex", "codex_model_provider": "ollama"})
        cells = {"codex": {"codex": cell}, "ollama": {"chat": cell, "codex": cell}}
    elif construct == "codex_openai":
        sys_s, user = {"codex_default_model_provider": "openai"}, {"agent": "codex", "codex_model_provider": "openai"}
        cells = {"codex": {"codex": cell}}
    else:
        raise ValueError(f"未知の回答の構成です: {construct}")
    base = (current or {}).get("model_catalog")
    catalog = {p: dict(u) for p, u in base.items() if isinstance(u, dict)} if isinstance(base, dict) else {}
    for provider, usages in cells.items():
        catalog.setdefault(provider, {}).update(usages)
    return {**sys_s, "model_catalog": catalog}, user


def codex_bin_dir(arg: str | None, root: Path = ROOT) -> tuple[Path | None, str | None]:
    """子の PATH の先頭に置く固定版の Codex の置き場（既定 `<root>/tools/codex/bin`）と、使えない理由。
    `path` は PATH の codex をそのまま使う（置き場なし）。一式（本体・rg・zsh・Linux は bwrap）がそろわなければ止める。"""
    if arg == "path":
        return None, None
    d = Path(os.path.realpath(arg)) if arg else root / "tools" / "codex" / "bin"
    pkg = d.parent
    need = [d / "codex", d / "codex-code-mode-host", pkg / "codex-path" / "rg", pkg / "codex-resources" / "zsh" / "bin" / "zsh"]
    if sys.platform.startswith("linux"):
        need.append(pkg / "codex-resources" / "bwrap")
    missing = [p.relative_to(pkg).as_posix() for p in need if not os.access(p, os.X_OK)]
    if missing:
        return None, f"固定版の Codex 一式が {d} にそろっていません（無いもの: {', '.join(missing)}）。{CODEX_INSTALL_HINT}"
    return d, None


def _take_key(name: str | None) -> str:
    """鍵の環境変数を読み、このプロセスの環境から消す。守ること: 読んだあとに起こす子（版の確認を含む）へ鍵を渡さない。"""
    return os.environ.pop(name, "") if name else ""


def codex_version(path_env: str, pinned: bool) -> str | None:
    """子の PATH で見つかる codex の `--version` と、どこのものか（固定版の置き場か PATH か）。見つからない・終了コードが 0 でない・
    出力が空なら None。"""
    exe = shutil.which("codex", path=path_env)
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--version"], check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode or not out.stdout.strip():
        return None
    return f"{out.stdout.strip()}（{'--codex-bin の固定版' if pinned else 'PATH の codex'}）"


# ---------------------------------------------------------------------------
# 取り込み・片付け
# ---------------------------------------------------------------------------

def _use_own_names(db: str) -> None:
    """取り込みの測定の DB 名・資料フォルダ名を、この測定専用のものに替える。
    守ること: DB 名は `sherpa_answer_eval` で始まるものだけ（作り直し・片付けで DROP する）。"""
    if not re.fullmatch(r"sherpa_answer_eval[a-z0-9_]*", db):
        raise SystemExit(f"[NG ] DB の名前は sherpa_answer_eval で始まる英小文字・数字・_ にしてください: {db}")
    ilc.LOAD_DB = db
    ilc.WORLD_PREFIX = WORLD_PREFIX


def _known_built_set(src: Path) -> bool:
    """`build_corpus.py` を実行してよい評価セットか（リポジトリの `eval/` の中で、名前を `BUILT_EVAL_SETS` に載せたものだけ）。"""
    return src in {(ROOT / "eval" / n).resolve() for n in BUILT_EVAL_SETS} and (src / "build_corpus.py").is_file()


def _built_parts(sources: list[str], workdir: Path, python: str) -> list[dict]:
    """`--corpus` の元ごとに、取り込む木（`tree`）と許可リスト（`allow`）を決める。
    守ること: `build_corpus.py` を実行するのは `_known_built_set` の評価セットだけ（ほかの資料の台本は実行しない）。
    ① 既知の評価セット: 組んだ `corpus/` と評価セットの `corpus.manifest`
    ② `corpus/` と `corpus.manifest` を持つ評価セット ③ 生成器の出力（`corpus/` と `files.tsv`）
    ④ フォルダ `X` の隣に `X.manifest` があるもの。どれでもなければ止める。"""
    parts = []
    for i, s in enumerate(sources):
        src = _source_root(s)
        if _known_built_set(src):
            built = workdir / "parts" / f"{i}-{src.name}"
            done = subprocess.run([python, str(src / "build_corpus.py"), "--out", str(built)], capture_output=True, text=True)
            if done.returncode:
                raise SystemExit(f"[NG ] 評価セットの資料を組めませんでした: {(done.stdout + done.stderr)[-600:]}")
            part = {"tree": built / "corpus", "allow": src / "corpus.manifest", "meta": built / "manifest.json"}
        elif (src / "corpus").is_dir() and (src / "corpus.manifest").is_file():
            part = {"tree": src / "corpus", "allow": src / "corpus.manifest", "meta": src / "manifest.json"}
        elif (src / "corpus").is_dir() and (src / "files.tsv").is_file():
            part = {"tree": src / "corpus", "allow": src / "files.tsv", "meta": src / "manifest.json"}
        elif src.is_dir() and (src.parent / f"{src.name}.manifest").is_file():
            part = {"tree": src, "allow": src.parent / f"{src.name}.manifest", "meta": None}
        else:
            raise SystemExit(f"[NG ] 許可リスト（資料の一覧）の無い資料の元は取り込みません: {s}"
                             "（`answer_eval.py manifest` で作り、評価セットの corpus.manifest かフォルダの隣の <名前>.manifest に置く）")
        parts.append({**part, "name": src.name})
    return parts


def _source_root(given: str) -> Path:
    """`--corpus` の元のフォルダ。守ること: 指定したものがシンボリックリンクなら解決する前に止める。"""
    if Path(given.rstrip("/") or "/").is_symlink():
        raise SystemExit(f"[NG ] 資料の元がシンボリックリンクです: {given}")
    return Path(os.path.realpath(given))


def cmd_manifest(args) -> int:
    """許可リストを作る: 既知の評価セットは組んだ結果、ほかは資料の木（`corpus/` があればそこ）の一覧を書く。木が一覧にできなければ止める。
    守ること: `build_corpus.py` を実行するのは `_known_built_set` の評価セットだけ。組んだ結果は今回作った一時の場所にだけ置く。"""
    src = _source_root(args.corpus)
    with tempfile.TemporaryDirectory(prefix="answer-eval-manifest-") as tmp_dir:
        tmp = Path(tmp_dir) / "built"
        if _known_built_set(src):
            done = subprocess.run([args.python, str(src / "build_corpus.py"), "--out", str(tmp)], check=False, capture_output=True, text=True)
            if done.returncode:
                print(f"[NG ] 評価セットの資料を組めませんでした: {(done.stdout + done.stderr)[-600:]}")
                return 2
            tree = tmp / "corpus"
        else:
            tree = src / "corpus" if (src / "corpus").is_dir() else src
        rows, problems = integ.corpus_listing(tree)
        if problems:
            print("[NG ] 資料の木を一覧にできません:\n  " + "\n  ".join(problems))
            return 2
        integ.write_allowlist(rows, Path(args.out))
    print(f"許可リスト: {args.out}（{len(rows)} 件・sha256 {integ.corpus_summary(rows)['digest'][:16]}）")
    return 0


def cmd_ingest(args) -> int:
    workdir = Path(os.path.realpath(args.workdir))
    if workdir.exists() and any(workdir.iterdir()):
        print(f"[NG ] 作業場所 {workdir} が空ではありません")
        return 2
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        manifest = merge_corpora(_built_parts(args.corpus or [str(SEARCH_V1)], workdir, args.python), workdir / "src")
    except SystemExit as e:
        shutil.rmtree(workdir / "src", ignore_errors=True)
        print(e.code)
        return 2
    finally:
        shutil.rmtree(workdir / "parts", ignore_errors=True)
    _use_own_names(args.db)
    if args.embed == "system":
        if not args.system_settings:
            print("[NG ] --embed system には --system-settings（JSON のファイルか - で標準入力）が要ります")
            return 2
        import search_eval_ingest as sei
        raw = sys.stdin.read() if args.system_settings == "-" else Path(args.system_settings).read_text(encoding="utf-8")
        sei._system_embed(json.loads(raw))
    argv = ["--corpus", str(workdir / "src"), "--scenario", "full", "--keep", "--workdir", str(workdir),
            "--python", args.python, "--embed", "fake" if args.embed == "system" else args.embed,
            "--legacy-backend", "none", "--timeout", str(args.timeout), "--out", str(workdir.parent / f"{workdir.name}-ingest")]
    if args.ocr:
        argv += ["--ocr", "--ocr-timeout", str(args.timeout)] + (["--ocr-models", args.ocr_models] if args.ocr_models else [])
    rc = ilc.main(argv, own_corpus=str(workdir / "src"))
    if not (workdir / "state.json").exists():
        print("[NG ] 取り込みの状態が残っていません（取り込みの測定の出力を見てください）")
        return rc or 1
    st = json.loads((workdir / "state.json").read_text(encoding="utf-8"))
    state = {"world": st["world"], "db": st["db"], "workdir": str(workdir), "embed": args.embed, "ocr": bool(args.ocr),
             "commit": _commit()[0], "files": manifest["total"]["files"],
             "corpus_digest": manifest["digest"], "ingest_rc": rc, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    (workdir / STATE_NAME).write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"取り込みの状態: {workdir / STATE_NAME}（終了コード {rc}）")
    return rc


def cmd_cleanup(args) -> int:
    """作業場所の資料フォルダ・索引・グラフ・専用の DB・作業場所を消す。
    守ること: 資料フォルダの名前が `answer-eval-` で始まらなければ何も消さずに止める（共有の ES・Neo4j のほかの資料フォルダを消さない）。"""
    workdir = os.path.realpath(args.workdir)
    st = json.loads((Path(workdir) / "state.json").read_text(encoding="utf-8"))
    if not re.fullmatch(re.escape(WORLD_PREFIX) + r"[a-z0-9_-]+", str(st.get("world") or "")):
        print(f"[NG ] 資料フォルダの名前が {WORLD_PREFIX} で始まらないので片付けません: {st.get('world')}")
        return 2
    _use_own_names(st["db"])
    return ilc.main(["--cleanup", workdir])


# ---------------------------------------------------------------------------
# 回答の側のプロセス
# ---------------------------------------------------------------------------

def _child_main(argv: list[str]) -> None:
    """`--child api|worker <embed> [port]`: 孤児の派生物の掃除を止めてから API（uvicorn）か回答のワーカーを起こす。
    守ること: 専用の DB には測る資料フォルダしか無いので、掃除を止めないと共有の ES・Neo4j のほかの資料フォルダの分を消す。"""
    role, embed = argv[0], argv[1]
    os.chdir(ROOT)
    ilc._guard(embed, 0)
    import runpy
    if role == "api":
        sys.argv = ["uvicorn", "sherpa.api:app", "--host", "127.0.0.1", "--port", argv[2], "--workers", "1",
                    "--timeout-graceful-shutdown", "10"]
        runpy.run_module("uvicorn", run_name="__main__", alter_sys=True)
    else:
        sys.argv = [alc.WORKER_MODULE]
        runpy.run_module(alc.WORKER_MODULE, run_name="__main__", alter_sys=True)


@contextlib.contextmanager
def run_codex_home(run_dir: Path):
    """この回だけの CODEX_HOME（0700・空）を作り、終わったら（失敗しても）消す。
    守ること: `codex login` の auth.json（鍵）はここにだけ書き、作業場所の共有の codex-home には置かない。"""
    home = run_dir / "codex-home"
    home.mkdir(mode=0o700)
    home.chmod(0o700)
    try:
        yield home
    finally:
        shutil.rmtree(home, ignore_errors=True)


ISOLATED_ENV = frozenset({"SHERPA_PG_DSN", "CODEX_HOME", "SHERPA_USERS_DIR", "SHERPA_KB_DIR", "SHERPA_DERIVED_DIR",
                          "SHERPA_OBSERVATION_DIR", "RUN_DIR", "SHERPA_MCP_HTTP_PORT"})


def parse_env_pairs(items: list[str] | None) -> dict:
    """`--env KEY=VALUE` の並びを辞書にする。形が違う・鍵や接続情報の類の名前・隔離用の環境変数（`ISOLATED_ENV`）は止める。
    守ること: 鍵の類は `--env` で渡さない（値を出力の meta に書くため）。隔離用の変数は上書きさせない。"""
    out = {}
    for item in items or []:
        name, sep, value = item.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise SystemExit(f"[NG ] --env は KEY=VALUE の形で渡してください: {name or item}")
        if re.search(r"KEY|TOKEN|SECRET|PASS|AUTH|CREDENTIAL|DSN", name, re.I):
            raise SystemExit(f"[NG ] --env では鍵・接続情報の類の名前（KEY・TOKEN・SECRET・PASS・AUTH・CREDENTIAL・DSN を含む）を渡せません: {name}")
        if name in ISOLATED_ENV:
            raise SystemExit(f"[NG ] --env では隔離用の環境変数を渡せません: {name}")
        out[name] = value
    return out


def _run_env(state: dict, args, run_dir: Path, mcp_port: int, codex_dir: Path | None, codex_home: Path) -> dict:
    """子へ渡す環境（取り込みと同じ DB・置き場・この回のログの置き場・窓口・1 ターンの上限・PATH の先頭に固定版の Codex）。
    鍵の環境変数は渡さない。"""
    env, _ = ilc._child_env(Path(state["workdir"]), SimpleNamespace(env=[], embed=state["embed"], legacy_backend="none"))
    env.update(parse_env_pairs(getattr(args, "env", None)))
    env.update({"RUN_DIR": str(run_dir), "SHERPA_MCP_HTTP_PORT": str(mcp_port), "CODEX_HOME": str(codex_home),
                "SHERPA_CODEX_WALL_CLOCK_LIMIT_S": str(int(args.turn_limit))})
    if codex_dir is not None:
        env["PATH"] = f"{codex_dir}{os.pathsep}{env.get('PATH', '')}"
    if args.openai_key_env:
        env.pop(args.openai_key_env, None)
    return env


def _check_ollama(url: str, model: str) -> str | None:
    """Ollama の `/api/tags` にモデルがあるか。無い・届かないなら理由を返す。"""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/tags", timeout=10) as r:
            names = [m.get("name") for m in json.loads(r.read()).get("models", [])]
    except Exception as e:
        return f"Ollama に届きません: {type(e).__name__}"
    return None if model in names or f"{model}:latest" in names else f"Ollama にモデル {model} がありません（あるもの: {names}）"


def _openai_login(key: str, env: dict) -> str | None:
    """この回だけの CODEX_HOME（`env`）に `codex login --with-api-key`（鍵は標準入力だけで渡す）。失敗なら理由を返す（出力は載せない）。"""
    done = subprocess.run(["codex", "login", "--with-api-key"], input=key, env=env, capture_output=True, text=True)
    return None if done.returncode == 0 else f"codex login が終了コード {done.returncode} で終わりました"


def _prepare_db(args, uid: str) -> None:
    """全体設定（回答の構成）と、測定用の利用者を専用の DB に書く。"""
    from sherpa import auth, store
    from sherpa.store import users as store_users
    sys_settings, user_settings = construct_settings(args.construct, args.model, args.ollama_url,
                                                     store._read_system_settings_fresh())
    store.set_system_settings(None, sys_settings)
    store_users.create_user(uid, display_name=uid, password_hash=auth.hash_password(PASSWORD), must_change_password=False)
    store.update_settings(uid, **user_settings)


SETTINGS_LOCK = 0x53454544   # 製品の全体設定の書き込みと同じ advisory lock の鍵


def _relay_values(relay) -> dict:
    """中継に向けるときにこの回が書く接続先の欄の値（None は欄を消す）。"""
    return {"openai_endpoint_kind": "custom", "openai_base_url": relay.base_url, "openai_api_version": None,
            "openai_auth_header": None}


def _point_to_relay(relay, saved: dict) -> str | None:
    """測定の DB の OpenAI の接続先を中継に向け（版の指定・認証ヘッダの形は消す）、中央キーにこの回だけの合言葉を書く。だめなら理由を返す。
    守ること: 書き換える前に元の値を `saved` に控える。本物の鍵は DB に書かない。"""
    from sherpa import store
    cur = store._read_system_settings_fresh()
    if cur.get("openai_api_key"):
        return "測定の DB に OpenAI の中央キーがあるので中継に向けません"
    saved["before"] = {k: cur.get(k) for k in _relay_values(relay)}
    store.set_system_settings(None, {**_relay_values(relay), "openai_api_key": relay.token},
                              secret_keys=frozenset({"openai_api_key"}))
    changed = _not_ours(relay, store._read_system_settings_fresh())
    return f"前提が破れた（接続先を中継に向けた直後に {', '.join(changed)} がこの回の値でない）ので流しません" if changed else None


def _not_ours(relay, cur: dict) -> list[str]:
    """接続先の欄と中央キーのうち、この回が書いた値でないものの名前。"""
    ours = {**_relay_values(relay), "openai_api_key": relay.token}
    return [k for k, v in ours.items() if cur.get(k) != v]


def _restore_endpoint(relay, saved: dict, problems: list) -> None:
    """この回が書いた値のままの欄だけを控えた値に戻し、合言葉が残っていればその印と一緒に消す（1 つのトランザクションで照らし合わせる）。
    守ること: この回が書いた値と違う欄（ほかで保存された値）には触らない。"""
    if "before" not in saved:
        return
    import psycopg
    from psycopg.types.json import Json
    ours = _relay_values(relay)
    try:
        with psycopg.connect(os.environ["SHERPA_PG_DSN"], connect_timeout=10) as c:
            c.execute("SELECT pg_advisory_xact_lock(%s)", (SETTINGS_LOCK,))
            now = dict(c.execute("SELECT key, value FROM system_settings WHERE key = ANY(%s) FOR UPDATE",
                                 ([*ours, "openai_api_key"],)).fetchall())
            if changed := _not_ours(relay, now):
                problems.append(f"前提が破れた（測定の間に {', '.join(changed)} がこの回の値から変わった）。変わった欄には触らない")
            for key, value in ours.items():
                if now.get(key) != value:
                    continue
                if saved["before"].get(key) is None:
                    c.execute("DELETE FROM system_settings WHERE key = %s", (key,))
                else:
                    c.execute("INSERT INTO system_settings (key, value, updated_by) VALUES (%s, %s, %s) ON CONFLICT (key) "
                              "DO UPDATE SET value = EXCLUDED.value, updated_at = now(), updated_by = EXCLUDED.updated_by",
                              (key, Json(saved["before"][key]), "answer-eval"))
            if now.get("openai_api_key") == relay.token:
                c.execute("DELETE FROM system_settings WHERE key IN ('openai_api_key', 'openai_api_key_target')")
    except Exception as e:
        problems.append(f"測定の DB の接続先を戻せませんでした（{type(e).__name__}）")


def _start(ctx: dict, env: dict, run_dir: Path) -> str | None:
    """窓口 → API → 回答のワーカーの順に起こしてログインする。起こせなければ理由を返す。"""
    why = ctx["window"].start()
    if why:
        return f"道具の窓口を起こせませんでした: {why}"
    me = [sys.executable, str(Path(__file__).resolve()), "--child"]
    ctx["api"] = alc.Child("API", me + ["api", ctx["embed"], str(ctx["port"])], env, run_dir / "api.log")
    ctx["api"].start()
    why = alc._wait_http(ctx["port"], ctx["api"])
    if why:
        return why
    ctx["worker"] = alc.Child("回答のワーカー", me + ["worker", ctx["embed"]], env, run_dir / "worker.log")
    ctx["worker"].start()
    why = alc._wait_worker(ctx["worker"])
    if why:
        return why
    status, headers, data = alc._request(ctx["port"], "POST", "/auth/login", {"username": ctx["uid"], "password": PASSWORD})
    if status != 200:
        return f"ログインできませんでした（{status}）"
    ctx["cookie"] = headers.get("set-cookie", "").split(";", 1)[0]
    return None


def _stop(ctx: dict, problems: list) -> None:
    """ワーカー → API → 窓口の順に止める。止める・確かめるのに失敗しても例外にせず問題に書く（結果の書き出しを続ける）。"""
    for key, label in (("worker", "回答のワーカー"), ("api", "API")):
        if ctx.get(key) is not None and not alc.stop_group(ctx[key].proc, ctx[key].pgid):
            problems.append(f"{label} のプロセスグループを止めきれませんでした")
    if ctx.get("window") is None:
        return
    try:
        stopped = ctx["window"].stop()
    except OSError as e:
        problems.append(f"道具の窓口のプロセスグループの確かめが断られました（{type(e).__name__}）")
        return
    if not stopped:
        problems.append("道具の窓口のプロセスグループを止めきれませんでした")


# ---------------------------------------------------------------------------
# 1 ターン（送信 → 購読 → 記録を集める）
# ---------------------------------------------------------------------------

def _follow(ctx: dict, turn_id: str, t_post: float) -> dict:
    """終わりの出来事まで購読し、最初の出来事・最初の本文・確定の時刻（epoch）と終わりの出来事を返す。
    上限（1 ターンの上限＋猶予）を過ぎたら止める依頼を送り、それでも終わらなければ打ち切る。切れたら最初から読み直して続きを拾う。"""
    out = {"first_event": None, "first_text": None, "final": None, "event": None, "stop_sent": False, "events": 0}
    stop_at = t_post + ctx["turn_limit"] + STOP_GRACE_SEC
    give_up = stop_at + AFTER_STOP_SEC
    while out["event"] is None and time.time() < give_up:
        seen = 0
        c = http.client.HTTPConnection("127.0.0.1", ctx["port"], timeout=60)
        try:
            c.request("GET", f"/chat/turns/{turn_id}/stream?cursor=0", headers={"Cookie": ctx["cookie"]})
            r = c.getresponse()
            for raw in iter(r.readline, b""):
                now = time.time()
                if now > stop_at and not out["stop_sent"]:
                    alc._request(ctx["port"], "POST", f"/chat/turns/{turn_id}/stop", {}, ctx["cookie"])
                    out["stop_sent"] = True
                if now > give_up:
                    break
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line.startswith("data:"):
                    continue
                seen += 1
                if seen <= out["events"]:
                    continue
                out["events"] = seen
                event = json.loads(line[5:].strip())
                out["first_event"] = out["first_event"] or now
                if event.get("type") == "answer_delta" and out["first_text"] is None:
                    out["first_text"] = now
                if event.get("type") in TERMINAL:
                    out["final"], out["event"] = now, event
                    break
        except (OSError, http.client.HTTPException, ValueError):
            time.sleep(2)
        finally:
            c.close()
    return out


def _turn_metrics(cid: int) -> dict | None:
    """会話の turn_metrics の行（書かれるまで 15 秒待つ）。"""
    cols = ", ".join(aem.METRIC_KEYS)
    for _ in range(30):
        rows = ilc._pg(ilc.LOAD_DB, f"SELECT {cols} FROM turn_metrics WHERE conversation_id = %s ORDER BY message_id DESC LIMIT 1",
                       (cid,))
        if rows:
            return aem.metrics_row(dict(zip(aem.METRIC_KEYS, rows[0])))
        time.sleep(0.5)
    return None


def _collect(ctx: dict, q: dict, cid: int, t_post: float, fol: dict) -> dict:
    """1 ターンの記録を集める（会話の記録・turn_metrics・codex.log・窓口の記録・回答の出典）。"""
    conv_dir = ctx["users_dir"] / ctx["uid"] / "workspace" / ".codex-sessions" / str(cid)
    threads = aem.ct.read_threads(conv_dir)[0] if conv_dir.is_dir() else []
    calls = aem.ct.collect_calls(threads, 0, float("inf"))
    tools, shell = aem.call_stats(calls)
    parent_iv, child_iv = aem.call_intervals(calls, child=False), aem.call_intervals(calls, child=True)
    marks = aem.rollout_marks(threads)
    tl = aem.timeline(threads) if threads else None
    gold = [g["path"] for g in q.get("gold") or []]
    event = fol["event"] or {}
    answer = ((event.get("message") or {}).get("answer")) or {}
    try:
        log_text, log_missing = (ctx["run_dir"] / "codex.log").read_text(encoding="utf-8", errors="replace"), False
    except OSError:
        log_text, log_missing = "", True
    tool_log = {**aem.parse_tool_log(log_text, cid), "missing": log_missing}
    end = fol["final"] or time.time()
    window = aem.window_stats(ctx["window"].call_rows(), t_post, end)
    window["over_tool_ms"] = max(0, window["ms_sum"] - sum(v["ms_sum"] for v in tool_log["by_tool"].values()))
    out = {"times": {"start": aem.since(t_post, marks["task_started"]), "first_event": aem.since(t_post, fol["first_event"]),
                      "first_tool": aem.since(t_post, marks["first_call"]),
                      "first_evidence": aem.since(t_post, aem.first_evidence(threads, aem.needles(gold))),
                      "first_agent_message": aem.since(t_post, marks["first_agent_message"]),
                      "first_text": aem.since(t_post, fol["first_text"]), "final": aem.since(t_post, fol["final"])},
            "timeline": tl, "breakdown": aem.breakdown((tl or {}).get("wall_ms"), aem.model_intervals(threads), *parent_iv),
            "children_busy": {"tools_ms": round(aem.union_ms(child_iv[0])), "shell_ms": round(aem.union_ms(child_iv[1]))},
            "tools": tools,
            "tool_total": sum(v["calls"] for v in tools.values()), "shell": shell, "code": aem.code_stats(calls), "tool_log": tool_log, "window": window,
            "metrics": _turn_metrics(cid),
            "gold": aem.cited_gold(_source_doc_ids(answer), gold,
                                   [d["path"] for d in q.get("distractors") or [] if d.get("path")]),
            "items": aem.item_recall(_answer_text(event), q.get("items")),
            "completion": answer.get("completion"), "agentic_failure": answer.get("agentic_failure"),
            "events": fol["events"], "stop_sent": fol["stop_sent"], "first_input": _first_input(ctx, q, t_post, threads)}
    out["reconcile"] = integ.reconcile(out, conv_dir)
    return out


def _source_doc_ids(answer: dict) -> list[str]:
    """回答の出典（`sources`）の資料名だけ。`data` の中の文字列は数えない。"""
    out = []
    for x in answer.get("sources") or []:
        v = x.get("doc_id") if isinstance(x, dict) else x
        if isinstance(v, str) and v:
            out.append(v)
    return out


def _first_input(ctx: dict, q: dict, t_post: float, threads) -> dict | None:
    """中継を通したときだけ、このターンの最初のモデルへの要求の部品ごとの文字数とトークンの目安。"""
    rec = ctx["proxy"].first_after(t_post) if ctx.get("proxy") else None
    return {"qid": q["id"], **cap.with_tokens(rec["parts"], aem.first_round_input_tokens(threads))} if rec else None


def _answer_text(event: dict) -> str:
    """終わりの出来事の回答の文（本文と見出し）。記録には入れず、網羅の項目の照合にだけ使う。"""
    msg = event.get("message") or {}
    answer = msg.get("answer") if isinstance(msg.get("answer"), dict) else {}
    return "\n".join(str(v) for v in (msg.get("content"), answer.get("headline"), answer.get("answer")) if v)


def run_turn(ctx: dict, q: dict, scope: str, depth: str, rep: int) -> dict:
    """1 ターンを送信して終わりまで購読し、記録を返す（問いの文・本文は記録に入れない）。"""
    gold = [g["path"] for g in q.get("gold") or []]
    rec = {"qid": q["id"], "kind": q.get("kind"), "scope": scope, "depth": depth, "repeat": rep}
    body = {"message": q["question"], "world": ctx["world"], "depth_profile": depth,
            "scope_paths": [narrow_scope(gold, ctx.get("narrow_top", False))] if scope == "narrow" and gold else [],
            "scope_all": not (scope == "narrow" and gold)}
    t_post = time.time()
    status, _, data = alc._request(ctx["port"], "POST", "/chat/turns", body, ctx["cookie"], timeout=120)
    if status != 200:
        return {**rec, "status": "refused", "http": status}
    started = json.loads(data)
    fol = _follow(ctx, started["turn_id"], t_post)
    kind = (fol["event"] or {}).get("type") or "timeout"
    cid = int(started["conversation_id"])
    return {**rec, "status": kind, "conversation_id": cid, **_collect(ctx, q, cid, t_post, fol)}


# ---------------------------------------------------------------------------
# 本体
# ---------------------------------------------------------------------------

def _notes(args, turns: list[dict]) -> list[str]:
    notes = ["道具の窓口の待ち: 窓口の記録は受けてから返すまで（待ち＋実行）の合計だけで、待ちだけは取れない。"
             "`window.over_tool_ms`（窓口の合計 − 道具の呼び出しの記録の ms の合計）を目安にする",
             "最初の本文: Codex は回答の本文を最後にまとめて流す（answer_delta）＝確定の直前。モデルの途中の文の時刻は `first_agent_message`"
             "（会話の記録に agent_message が無いときは取れない）",
             "最初の根拠: 成功した道具の出力に正解の資料の相対パスが出た時刻（一覧の道具と ls・find だけのコマンドの出力・失敗の応答・引数は数えない）",
             "期限切れ: 道具の呼び出しの記録の行は止めた（stopped）だけを持ち、途中まで返した（partial）は数えられない",
             "内訳の割合: モデル待ち（開始か道具の出力から、次の道具の呼び出しかモデルの文までの隙間・`turn_timeline` の数え方は "
             "`model_wait_ms_tt`）・道具とシェルの時間（会話の記録の呼び出しから出力まで）を、本体のスレッドだけ・重なりは 1 回だけ数えて"
             "（シェル → 道具 → モデル待ちの順に割り当て）Codex の区間の壁時計で割った値。下調べ役の道具とシェルは `children_busy`"]
    no_log = sum(1 for t in turns if t.get("status") != "refused" and not (t.get("tool_log") or {}).get("rows"))
    if no_log:
        notes.append(f"codex.log に道具の呼び出しの行が無いターン: {no_log} 件")
    return notes


def _git_out(*argv: str) -> str | None:
    """git の標準出力。終了コードが 0 でなければ None。"""
    try:
        done = subprocess.run(["git", "-C", str(ROOT), *argv], check=False, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _commit() -> tuple[str | None, int | None, str | None]:
    """測る checkout の (HEAD の全桁, 追跡しているファイルの未コミットの変更の数, 枝)。git が失敗したものは None。
    枝を取れて空なら「(detached)」。"""
    head, dirty, branch = (_git_out("rev-parse", "HEAD"), _git_out("status", "--porcelain", "--untracked-files=no"),
                           _git_out("branch", "--show-current"))
    return (head.strip() or None if head is not None else None,
            len([ln for ln in dirty.splitlines() if ln.strip()]) if dirty is not None else None,
            (branch.strip() or "(detached)") if branch is not None else None)


def _embed_condition(state: dict) -> dict:
    """測定で使う埋め込みの方式・接続先の種類・モデル・次元（接続先と鍵は入れない）。分からない値は None。"""
    if state.get("embed") == "none":
        return {"method": "none"}
    if state.get("embed") != "system":
        return {"method": None, "provider": None, "model": None, "dim": None}
    try:
        from sherpa import embeddings
        c = embeddings.cfg() or {}
    except Exception as e:
        return {"method": "system", "provider": None, "model": None, "dim": None, "error": type(e).__name__}
    return {"method": "system", "provider": c.get("provider"), "model": c.get("model"), "dim": c.get("dim")}


def _conditions(args, state: dict, questions_path: Path, questions: list[dict], codex: str, corpus: dict, env: dict,
                run_dir: Path) -> dict:
    head, dirty, branch = _commit()
    cap = args.max_output_tokens if args.construct == "codex_openai" else integ.NO_OUTPUT_CAP
    return integ.conditions(commit=head, dirty=dirty, branch=branch, codex=codex, construct=args.construct, model=args.model,
                            depths=args.depths, scopes=args.scopes, narrow_top=args.narrow_top, repeats=args.repeats,
                            turn_limit=args.turn_limit, output_cap=cap, questions_file=questions_path, questions=questions,
                            corpus=corpus["summary"], state=state, embed=_embed_condition(state), env=env,
                            env_added=parse_env_pairs(args.env),
                            places={str(ROOT): "<checkout>", os.path.realpath(state["workdir"]): "<作業場所>",
                                    os.path.realpath(run_dir): "<この回の置き場>"})


def _write(out: Path, result: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "answer_eval.json").write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


def _run_all(ctx: dict, env: dict, args, key: str, questions: list[dict], out: Path, result: dict, describe) -> None:
    """① 鍵があれば使い捨ての CODEX_HOME に login（中継のときは鍵を中継だけが持つ）② DB の準備（全体の設定を書く）
    ③ 測定の条件を取る（`describe`）④ 中継のときは接続先を中継へ ⑤ 起こす ⑥ 問いを順に流す（中継のときは 残り ≥ 1 問の上限 のときだけ）
    ⑦ 必ず止め、接続先を戻す。守ること: 条件は全体の設定を書いた後・接続先を中継へ向ける前に取る。"""
    problems, turns = result["problems"], result["turns"]
    relay, saved = ctx.get("relay"), {}
    try:
        why = _openai_login(key, env) if key and relay is None else None
        if not why:
            _prepare_db(args, ctx["uid"])
            result.update(describe())
            why = _point_to_relay(relay, saved) if relay is not None else None
            why = why or _start(ctx, env, ctx["run_dir"])
        if why:
            problems.append(why)
            return
        for q, scope, depth, rep in plan(questions, args.scopes, args.depths, args.repeats):
            why = relay.can_start() if relay is not None else None
            if why:
                problems.append(why)
                break
            if relay is not None:
                relay.begin_question()
            turns.append(run_turn(ctx, q, scope, depth, rep))
            why = _question_settled(relay, turns[-1]) if relay is not None else None
            print(f"[{len(turns)}] {q['id']} {scope} {depth} #{rep}: {turns[-1]['status']} "
                  f"{(turns[-1].get('times') or {}).get('final')} 秒", flush=True)
            _write(out, result)
            if why:
                problems.append(why)
                break
            time.sleep(args.settle)
    except Exception as e:
        problems.append(f"測定が例外で止まりました: {type(e).__name__}: {str(e)[:300]}")
    finally:
        try:
            _stop(ctx, problems)
        finally:
            if relay is not None:
                _restore_endpoint(relay, saved, problems)


def _question_settled(relay, turn: dict) -> str | None:
    """問いの費用を turn に書き、終わりの出来事が無い・通している最中の要求が残るなら中継を止めて理由を返す
    （止まったと確かめられない Codex の要求を次の問いの枠で通さない）。"""
    turn["cost"] = relay.end_question()
    if turn.get("status") in TERMINAL and not turn["cost"]["inflight"]:
        return None
    why = f"問いの停止を確かめられない（{turn.get('status')}・最中の要求 {turn['cost']['inflight']}）ので run を終えます"
    relay.halt(why)
    return why


def _budget_limits(args) -> tuple:
    """codex_openai の単価・予算・本文のトークンの数え器（それ以外の構成は (None, None)）。単価の表・線・1 問の上限・出力の上限を確かめる。"""
    if args.construct != "codex_openai":
        return None, None
    if args.budget_usd is None or args.question_max_usd is None:
        return None, "codex_openai には --budget-usd（線）と --question-max-usd（1 問の上限）が要ります（ドル）"
    if "SSL_CERT_FILE" in parse_env_pairs(args.env):
        return None, "codex_openai では SSL_CERT_FILE を --env で渡せません（中継の証明書を使います）"
    from sherpa import model_catalog
    if args.model == model_catalog.hardcoded_fallback("codex", "codex"):
        return None, (f"中継（接続先の差し替え）では製品が {args.model} の名前のままでは送りません。"
                      "単価の表の別名（例 gpt-5.5-2026-04-23）を --model に渡してください")
    prices, table = aeb.load_prices(Path(args.prices))
    limits, why = aeb.check_limits(args.model, prices, table, args.budget_usd, args.question_max_usd, args.max_output_tokens)
    if why:
        return None, why
    import answer_eval_relay as aer   # 守ること: tiktoken は中継を使う構成だけが要る（ほかの構成は読み込まない）
    entry = (table.get("models") or {}).get(args.model) or (table.get("aliases") or {}).get(args.model) or {}
    note = {"price_source": entry.get("source"), "price_checked": entry.get("checked")}
    return (prices, limits, aer.o200k_counter(), note), None


RUN_LOCK_KEY = 0x41455631   # 測定の run の advisory lock の鍵（製品の lock の鍵と重ねない）


@contextlib.contextmanager
def _db_lock(db: str):
    """同じ測定の DB の run を 1 つにする（その DB のセッション単位の advisory lock を run の終わりまで持つ。取れなければ止める）。"""
    import psycopg
    with psycopg.connect(ilc._dsn(db), autocommit=True, connect_timeout=5) as c:
        if not c.execute("SELECT pg_try_advisory_lock(%s)", (RUN_LOCK_KEY,)).fetchone()[0]:
            raise SystemExit(f"[NG ] 同じ測定の DB（{db}）の run がほかで動いています")
        yield


def cmd_run(args) -> int:
    import mcp_http_live_check as live
    state = json.loads((Path(os.path.realpath(args.state)) / STATE_NAME).read_text(encoding="utf-8"))
    if state.get("ingest_rc"):
        print(f"[NG ] 取り込みが終了コード {state['ingest_rc']} で終わった作業場所では流しません")
        return 2
    _use_own_names(state["db"])
    parse_env_pairs(args.env)
    codex_dir, why = codex_bin_dir(args.codex_bin)
    if why:
        print(f"[NG ] {why}")
        return 2
    if args.construct != "codex_openai":
        why = None if args.ollama_url else "--ollama-url が要ります"
        why = why or _check_ollama(args.ollama_url, args.model)
        if why:
            print(f"[NG ] {why}")
            return 1
    key = _take_key(args.openai_key_env) if args.construct == "codex_openai" else ""
    if args.construct == "codex_openai" and not key:
        print("[NG ] codex_openai には --openai-key-env（鍵の入った環境変数の名前）が要ります")
        return 2
    budget, why = _budget_limits(args)
    if why:
        print(f"[NG ] {why}")
        return 2
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))   # 守ること: 止められても finally で鍵の置き場と接続先を戻す
    questions_path = Path(args.questions)
    questions = load_questions(questions_path, args.ids, args.kinds, args.limit)
    dup = [name for name, items in (("問いの ID", [q["id"] for q in questions]), ("範囲", args.scopes), ("深さ", args.depths))
           if len(items) != len(set(items))]
    if dup:
        print(f"[NG ] {'・'.join(dup)}に重複があるので流しません")
        return 2
    allow = Path(args.manifest) if args.manifest else Path(state["workdir"]) / "src" / "corpus.manifest"
    check = integ.check_corpus(Path(state["workdir"]) / "corpus", allow, state.get("corpus_digest"))
    if check["problems"]:
        print("[NG ] 資料の確かめで止めました（測定を始めません）:\n  " + "\n  ".join(check["problems"]))
        return 2
    corpus = {k: check[k] for k in ("summary", "allowlist", "digest_match")}
    rid = uuid.uuid4().hex[:8]
    run_dir = Path(state["workdir"]) / "answer-run" / rid
    run_dir.mkdir(parents=True)
    out = Path(args.out or ROOT / "tmp" / "answer-eval" / f"{time.strftime('%Y%m%d-%H%M%S')}-{rid}")
    problems: list[str] = []
    turns: list[dict] = []
    with _db_lock(state["db"]), run_codex_home(run_dir) as codex_home, contextlib.ExitStack() as stack:
        relay = None
        if budget is not None:
            import answer_eval_relay as aer
            relay, key = aer.open_relay(stack, budget, key, run_dir), ""   # 守ること: 本物の鍵は中継だけが持つ（子・DB・CODEX_HOME へ渡さない）
        if args.capture_input and args.construct != "codex_openai":
            ctx_proxy = stack.enter_context(cap.InputProxy(args.ollama_url))
            args.ollama_url = ctx_proxy.base_url   # モデルへの要求は中継を通して Ollama へ届く
        else:
            ctx_proxy = None
        env = _run_env(state, args, run_dir, live._free_port(), codex_dir, codex_home)
        if relay is not None:
            for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
                env.pop(name, None)
            env["SSL_CERT_FILE"] = str(relay.ca_bundle)   # 子（Sherpa・Codex）が中継の証明書を信じる
        codex = codex_version(env["PATH"], codex_dir is not None)
        os.environ.clear()
        os.environ.update(env)   # 守ること: このプロセスと窓口の DB の接続も専用の DB・作業場所の置き場へ向ける
        if not live.WINDOW_PYTHON.exists():
            live.WINDOW_PYTHON = Path(sys.executable)
        ctx = {"port": live._free_port(), "world": state["world"], "uid": f"{USER_PREFIX}{rid}", "embed": state["embed"],
               "turn_limit": args.turn_limit, "narrow_top": args.narrow_top, "run_dir": run_dir, "users_dir": Path(env["SHERPA_USERS_DIR"]),
               "window": live.Window(int(env["SHERPA_MCP_HTTP_PORT"]), run_dir), "api": None, "worker": None,
               "proxy": ctx_proxy, "relay": relay}
        def describe() -> dict:
            cond = _conditions(args, state, questions_path, questions, codex, corpus, env, run_dir)
            meta = integ.meta(cond, corpus, state)
            if args.construct == "codex_openai":
                meta["費用の線"] = aeb.cost_line(args)
            return {"meta": meta, "conditions": cond}
        result = {"meta": {"条件": "全体の設定を書く前に止まったので取っていない"}, "corpus": corpus, "turns": turns,
                  "problems": problems}
        _run_all(ctx, env, args, key, questions, out, result, describe)
        if relay is not None:
            result["cost"] = relay.summary()
    problems += [f"{t['qid']} {t['scope']} {t['depth']} #{t['repeat']}: {t['status']}" for t in turns
                 if t.get("status") not in ("answer", "question")]
    problems += integ.mismatch_problems(turns)
    result.update(summary=aem.summarize(turns), totals=aem.totals(turns), notes=_notes(args, turns))
    if result.get("cost"):
        result["notes"].append(aeb.cost_note(result["cost"]))
        problems += [f"中継が止まった: {result['cost']['halted']}"] if result["cost"]["halted"] else []
    _write(out, result)
    result["first_input"] = next((t["first_input"] for t in turns if t.get("first_input")), None)
    _write(out, result)
    md = aem.render_md(result["meta"], turns, result["summary"], result["totals"], result["notes"])
    md += "\n".join(cap.render(result["first_input"])) + ("\n" if result["first_input"] else "")
    md += "\n".join(integ.render_md(result)) + "\n"
    (out / "answer_eval.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"結果: {out}")
    print("NG:\n  " + "\n  ".join(problems) if problems else "NG なし（時間と当たりは合否にしない）")
    return 1 if problems else 0


def _csv(choices: tuple):
    def parse(v: str) -> list[str]:
        items = [x.strip() for x in v.split(",") if x.strip()]
        bad = [x for x in items if x not in choices]
        if bad or not items:
            raise argparse.ArgumentTypeError(f"{', '.join(choices)} から選んでください")
        return items
    return parse


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="質問から回答までを本物のモデルで流し、時間の内訳と道具の使い方・正解の当たりを測る")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("ingest", help="資料を組んで専用の DB・資料フォルダへ取り込み、残す")
    i.add_argument("--workdir", required=True, help="作業場所（空か無いフォルダ）")
    i.add_argument("--corpus", action="append", help="資料の元（組み済みの一式・build_corpus.py のある評価セット・素のフォルダ。繰り返して重ねる。既定 eval/search-v1）")
    i.add_argument("--python", default=sys.executable)
    i.add_argument("--db", default=DB, help="専用の DB の名前（sherpa_answer_eval で始まる）")
    i.add_argument("--embed", choices=("none", "system"), default="none", help="埋め込み（none＝BM25 だけ・system＝--system-settings の全体設定）")
    i.add_argument("--system-settings", help="--embed system で DB へ書く全体設定（JSON のファイル・- は標準入力）")
    i.add_argument("--ocr", action="store_true", help="OCR のワーカー（docker）も動かし、OCR が落ち着くまで待つ")
    i.add_argument("--ocr-models", help="OCR のモデルの置き場")
    i.add_argument("--timeout", type=float, default=7200.0, help="取り込み・OCR の上限の秒")
    r = sub.add_parser("run", help="問いを流して測る")
    r.add_argument("--state", required=True, help="ingest の作業場所")
    r.add_argument("--questions", default=str(SEARCH_V1 / "questions.jsonl"), help="問いの一覧（JSON Lines）")
    r.add_argument("--ids", default="", help="流す問いの ID（カンマ区切り・書いた順）")
    r.add_argument("--kinds", default="", help="流す問いの種類（カンマ区切り）")
    r.add_argument("--limit", type=int, default=0, help="流す問いの数の上限")
    r.add_argument("--construct", choices=CONSTRUCTS, default="codex_ollama")
    r.add_argument("--model", required=True, help="モデル名（例 gpt-oss:20b）")
    r.add_argument("--ollama-url", help="Ollama の接続先（codex_ollama。最初に /api/tags でモデルを確かめる）")
    r.add_argument("--openai-key-env", help="codex_openai の鍵を入れた環境変数の名前（値は標準入力で codex login に渡すだけ）")
    r.add_argument("--budget-usd", type=float, help="codex_openai の費用の線（ドル・必須）。中継が、見積もりの上限が線を超える要求を送らない")
    r.add_argument("--question-max-usd", type=float, help="codex_openai の 1 問の上限（ドル・必須）。残りがこれ以上のときだけ次の問いを始める")
    r.add_argument("--max-output-tokens", type=int, default=16000, help="中継が要求に入れる出力の上限（最悪額の出力の量）")
    r.add_argument("--prices", default=str(aeb.PRICES_PATH), help="単価の表（JSON・既定 scripts/bench/openai_prices.json）")
    r.add_argument("--depths", type=_csv(DEPTHS), default=["standard"], help="深さ（quick,standard,deep,max）")
    r.add_argument("--scopes", type=_csv(SCOPES), default=["wide"], help="範囲（narrow＝正解のあるフォルダ・wide＝資料フォルダ全体）")
    r.add_argument("--narrow-top", action="store_true", help="narrow を正解のトップフォルダにする（既定は正解の共通の親フォルダ）")
    r.add_argument("--capture-input", action="store_true",
                   help="Codex と Ollama の間に中継を置き、最初の往復の入力の部品ごとの文字数を出す（1 ターンの内訳を見るときだけ）")
    r.add_argument("--env", action="append", default=[],
                   help="子（API・回答のワーカー・窓口）へ足す環境変数 KEY=VALUE（繰り返し可・鍵の類の名前は不可・meta に記録）")
    r.add_argument("--repeats", type=int, default=1, help="同じ組を流す回数（推論のばらつき用）")
    r.add_argument("--codex-bin", help="子の PATH の先頭に置く固定版の Codex の bin（既定 tools/codex/bin。path＝PATH の codex を使う）")
    r.add_argument("--turn-limit", type=float, default=5400.0, help="1 ターンの上限の秒（既定は製品と同じ 90 分）")
    r.add_argument("--settle", type=float, default=3.0, help="ターンとターンの間に置く秒")
    r.add_argument("--out", help="結果の置き場（既定 tmp/answer-eval/<時刻>-<id>）")
    r.add_argument("--manifest", help="登録した資料フォルダを確かめる許可リスト（既定は取り込みで書いた <作業場所>/src/corpus.manifest。"
                                      "許可リストより前の取り込みの作業場所は評価セットの corpus.manifest を渡す）")
    m = sub.add_parser("manifest", help="評価セットか資料の木から許可リスト（資料の一覧）を作る")
    m.add_argument("--corpus", required=True, help="評価セット（build_corpus.py があれば組む）か資料の木")
    m.add_argument("--out", required=True, help="書き出す許可リスト（例 eval/biz-v1/corpus.manifest）")
    m.add_argument("--python", default=sys.executable)
    c = sub.add_parser("cleanup", help="資料フォルダ・専用の DB・作業場所を消す")
    c.add_argument("--workdir", required=True)
    args = ap.parse_args(argv)
    return {"ingest": cmd_ingest, "run": cmd_run, "manifest": cmd_manifest, "cleanup": cmd_cleanup}[args.cmd](args)


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "--child":
        _child_main(sys.argv[2:])
    else:
        sys.exit(main())
