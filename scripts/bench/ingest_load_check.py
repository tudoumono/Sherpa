#!/usr/bin/env python3
"""取り込みの時間・メモリ・ディスクを、同じ入力・同じ条件で測る（改修の前後で比べる用・合否は付けない）。

専用の DB `sherpa_ingest_load` と専用の資料フォルダ名 `ingest-load-<id>` で、API（uvicorn）と取り込みワーカー
（`python -m sherpa.ingest.ingest_worker`。1 件ごとに終わるので `scripts/run-ingest-worker.sh` と同じく起こし直し続ける）を
別のプロセスで起こし、HTTP の API で登録（`POST /worlds`）・更新（`POST /worlds/{wid}/refresh`）・削除（`DELETE /worlds/{wid}`）を頼む。
共有の ES・Neo4j では、その資料フォルダの名前空間（索引 `sherpa-kb-ingest-load-<id>-*`・`world_id`）だけを使い、終わったら消す。
埋め込みは既定で外へ出ない決定的な偽物（本文の SHAKE-256 から作る `--embed-dim` 次元）。`--embed none` で埋め込みなし。
`--repo` で別の作業場所のコードを使って流せる（改修の前後を同じ入力で比べる）。
`--ocr` で OCR のワーカー（docker のイメージ `sherpa/ocr-worker`・手元のモデル）を専用の compose のプロジェクトで起こし、画像の中だけに描いた語が
grep 用の OCR の平文に出るまで（OCR・公開の待ちが無くなるまで）測る（OCR の部分は `scripts/bench/ingest_load_ocr.py`）。`--ocr-pause-during-es` で、ES の段の間は
OCR のワーカーのコンテナを止める方式 (a) を再現する。VM（ES のコンテナの中）の空き・回答用に残す線を下回った時間・OOM も測る。`--es-clone` で終わりに公開中の索引の複製を測る（`scripts/bench/es_clone_probe.py`）。
出力: `--out` に `summary.json`・`summary.md`・`samples.csv`（場面・秒・項目・値）。
設計: docs/design/operations.md「取り込みワーカーと版の照合」「取り込み前のディスク容量の見積もり」「取り込みの負荷の測定」
実行: `make ingest-load ARGS="--files 1000"`
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import json
import os
import platform
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BENCH = Path(__file__).resolve().parent

LOAD_DB = "sherpa_ingest_load"
WORLD_PREFIX = "ingest-load-"
OWNER_FILE = ".ingest-load-owner"
ADMIN = "ingest-load-admin"
PASSWORD = "ingest-load-check-pass"   # 専用の DB の確かめ用の管理者だけに使う
FAKE_PROVIDER = "loadfake"
TERMINAL = ("auto_published", "auto_published_with_flags", "failed")
SCENARIOS = ("full", "diff", "repeat")
START_SEC = 90.0
_STRIP_ENV = ("OPENAI_", "SHERPA_", "AZURE_OPENAI", "OLLAMA_")
_PASS_ENV = re.compile(r"^SHERPA_[A-Z0-9_]*(WORKERS|THREADS|CONCURRENCY|PARALLEL|POOL_MAX|POOL_MIN)$")


# ---------------------------------------------------------------------------
# 子のプロセスの中（API・取り込みワーカー・DB の準備）
# ---------------------------------------------------------------------------

def fake_vector(text: str, dim: int) -> list[float]:
    """本文の SHAKE-256 から決まる `dim` 次元のベクトル。"""
    return [(b - 128) / 128 for b in hashlib.shake_256(text.encode("utf-8")).digest(dim)]


def _no_reconcile(reflect: bool = True) -> dict:
    """孤児の派生物の掃除の代わり。何も消さない。"""
    return {"skipped": "ingest_load_check", "deleted": []}


def _guard(embed: str, dim: int) -> None:
    """API・取り込みワーカーのプロセスの中だけ、① 孤児の派生物の掃除を止める ② `embed` が fake なら埋め込みを偽物に差し替える。
    守ること: 専用の DB には測る資料フォルダしか無いので、掃除を止めないと共有の ES の索引・Neo4j のグラフをほかの資料フォルダの分まで孤児として消す。"""
    from sherpa import embeddings, reconcile
    reconcile.reconcile_derivatives = _no_reconcile
    if embed == "fake":
        ec = {"provider": FAKE_PROVIDER, "model": f"{FAKE_PROVIDER}-{dim}", "dim": dim}
        embeddings.cfg = lambda settings=None, **kw: dict(ec)
        embeddings.embed = lambda texts, c, **kw: [fake_vector(t, c["dim"]) for t in texts]


def _child_main(argv: list[str]) -> None:
    """`--child api|worker|prepare|ocrcheck <repo> <embed> <dim> [port・旧形式の変換の方式と ocr・OCR のモデルの置き場]`。`repo` のコードを使う。"""
    role, repo, embed, dim = argv[0], argv[1], argv[2], int(argv[3])
    sys.path.insert(0, repo)
    os.chdir(repo)
    import runpy
    if role == "prepare":
        from sherpa import auth, store
        from sherpa.store import db
        from sherpa.store import users as store_users
        db.init_schema()
        store_users.create_user(ADMIN, display_name=ADMIN, password_hash=auth.hash_password(PASSWORD), role="admin",
                                must_change_password=False)
        if argv[4] != "none":
            store.set_system_settings(None, {"legacy_backend": argv[4]})
        if argv[5:] == ["ocr"]:
            store.set_system_settings(None, {"ocr_enabled": True})
        return
    if role == "ocrcheck":
        from sherpa.ingest import ocr_engine
        prof, avail = ocr_engine.PADDLE_CPU_PROFILE, ocr_engine.paddle_availability(Path(argv[4]))
        print(json.dumps({"valid": avail.model_hashes_valid, "need": [prof.detection_model, prof.recognition_model],
                          "have": sorted(avail.model_hashes), "profile": ocr_engine.profile_hash()}))
        return
    _guard(embed, dim)
    if role == "api":
        sys.argv = ["uvicorn", "sherpa.api:app", "--host", "127.0.0.1", "--port", argv[4], "--workers", "1",
                    "--timeout-graceful-shutdown", "10"]
        runpy.run_module("uvicorn", run_name="__main__", alter_sys=True)
    else:
        sys.argv = ["sherpa.ingest.ingest_worker"]
        runpy.run_module("sherpa.ingest.ingest_worker", run_name="__main__", alter_sys=True)


# ---------------------------------------------------------------------------
# DB・プロセス・HTTP
# ---------------------------------------------------------------------------

def _dsn(db: str) -> str:
    pw = os.environ.get("PGPASSWORD") or os.environ.get("POSTGRES_PASSWORD") or "sherpa_dev"
    return f"host=127.0.0.1 port={os.environ.get('PGPORT', '5432')} dbname={db} user={os.environ.get('PGUSER', 'sherpa')} password={pw}"


def _pg(db: str, sql: str, params=(), autocommit: bool = False):
    import psycopg
    with psycopg.connect(_dsn(db), autocommit=autocommit, connect_timeout=5) as c:
        cur = c.execute(sql, params)
        return cur.fetchall() if cur.description else None


def _loaded_worlds() -> list[str]:
    """専用の DB に載っている資料フォルダ。DB か表が無ければ空。ほかの読み取りの失敗はそのまま上げる（消す判断に使うため）。"""
    if not _pg("postgres", "SELECT 1 FROM pg_database WHERE datname = %s", (LOAD_DB,)):
        return []
    if _pg(LOAD_DB, "SELECT to_regclass('public.worlds')")[0][0] is None:
        return []
    return sorted(r[0] for r in _pg(LOAD_DB, "SELECT world_id FROM public.worlds"))


def _fresh_db() -> str | None:
    """専用の DB を作り直す。前に `--keep` で残した資料フォルダが載っていれば作り直さず理由を返す。ほかの DB には触らない。"""
    try:
        rows = _loaded_worlds()
    except Exception as e:
        return f"{LOAD_DB} に載っている資料フォルダを確かめられないので作り直しません: {type(e).__name__}"
    if rows:
        return (f"{LOAD_DB} に前の資料フォルダ {rows} が残っています。"
                "`--cleanup <残した作業場所>` で片付けてから流してください")
    _pg("postgres", f'DROP DATABASE IF EXISTS "{LOAD_DB}" WITH (FORCE)', autocommit=True)
    _pg("postgres", f'CREATE DATABASE "{LOAD_DB}"', autocommit=True)
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Stop(Exception):
    """測る前に止める理由（そのまま問題に書く）。"""


class Proc:
    """子のプロセスを 1 つ、別のプロセスグループで起こす。"""

    def __init__(self, name: str, argv: list[str], env: dict, cwd: str, log: Path):
        self.name, self.argv, self.env, self.cwd, self.log = name, argv, env, cwd, log
        self.proc: subprocess.Popen | None = None

    def start(self) -> subprocess.Popen:
        with open(self.log, "ab") as log:
            self.proc = subprocess.Popen(self.argv, env=self.env, cwd=self.cwd, stdout=log, stderr=subprocess.STDOUT,
                                         start_new_session=True)
        return self.proc

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def tail(self) -> str:
        try:
            return self.log.read_text(encoding="utf-8", errors="replace")[-600:].replace("\n", " | ")
        except OSError:
            return "(ログなし)"

    def stop(self) -> bool:
        import answer_load_check as alc
        return alc.stop_group(self.proc, self.proc.pid) if self.proc else True


class Supervisor(Proc):
    """取り込みワーカーを起こし、終わったらすぐ次を起こす（異常終了が続けば 2・4・8…秒〔上限 60〕あける）。"""

    def __init__(self, *a, pids: list):
        super().__init__(*a)
        self.pids = pids
        self.exits: dict[int, tuple[float, int]] = {}
        self.bad = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        fails = 0
        while not self._stop.is_set():
            p = super().start()
            self.pids.append(p.pid)
            while p.poll() is None and not self._stop.wait(0.2):
                pass
            if self._stop.is_set():
                return
            self.exits[p.pid] = (time.monotonic(), p.returncode)
            fails = fails + 1 if p.returncode else 0
            self.bad += 1 if p.returncode else 0
            if fails:
                self._stop.wait(min(60, 2 ** fails))

    def start(self) -> None:
        self._thread.start()

    def wait_exit(self, pid: int, timeout: float) -> float | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pid in self.exits:
                return self.exits[pid][0]
            time.sleep(0.2)
        return None

    def stop(self) -> bool:
        self._stop.set()
        self._thread.join(5)
        return super().stop()


def _request(port: int, method: str, path: str, body: dict | None = None, cookie: str = "") -> tuple[int, dict]:
    import answer_load_check as alc
    status, headers, data = alc._request(port, method, path, body, cookie, timeout=120)
    try:
        payload = json.loads(data) if data else {}
    except ValueError:
        payload = {"raw": data[:300].decode("utf-8", "replace")}
    return status, {"_headers": headers, **(payload if isinstance(payload, dict) else {"body": payload})}


def _wait_http(port: int, proc: Proc) -> str | None:
    deadline = time.monotonic() + START_SEC
    while time.monotonic() < deadline:
        if not proc.alive():
            return f"{proc.name} が起動直後に終わりました: {proc.tail()}"
        with contextlib.suppress(OSError, Exception):
            if _request(port, "GET", "/healthz")[0] == 200:
                return None
        time.sleep(0.3)
    return f"{proc.name} が {START_SEC:.0f} 秒以内に応答しませんでした: {proc.tail()}"


def _base_env() -> dict:
    """OpenAI・Ollama・Sherpa の設定を外した、このプロセスの環境。"""
    return {k: v for k, v in os.environ.items() if not k.startswith(_STRIP_ENV)}


def _child_env(workdir: Path, args) -> tuple[dict, dict]:
    """子へ渡す環境と、記録する並列の設定。OpenAI・Ollama・Sherpa の設定を外し、専用の DB・一時の置き場へ向ける。"""
    env = _base_env()
    parallel = {k: v for k, v in os.environ.items() if _PASS_ENV.match(k)}
    for item in args.env:
        k, _, v = item.partition("=")
        parallel[k.strip()] = v
    env.update(parallel)
    for d in ("derived", "kb", "users", "observations", "run", "tmp", "children", "codex-home"):
        (workdir / d).mkdir(parents=True, exist_ok=True)
    env.update({"SHERPA_PG_DSN": _dsn(LOAD_DB), "SHERPA_DERIVED_DIR": str(workdir / "derived"),
                "SHERPA_KB_DIR": str(workdir / "kb"), "SHERPA_USERS_DIR": str(workdir / "users"),
                "SHERPA_OBSERVATION_DIR": str(workdir / "observations"),
                "RUN_DIR": str(workdir / "run"), "SHERPA_INGEST_CHILD_DIR": str(workdir / "children"),
                "TMPDIR": str(workdir / "tmp"), "CODEX_HOME": str(workdir / "codex-home"),
                "SHERPA_ENV": "development", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
                "MALLOC_ARENA_MAX": os.environ.get("MALLOC_ARENA_MAX", "2")})
    if args.embed == "none":
        env["SHERPA_DISABLE_EMBED"] = "1"
    soffice = _gen_module().find_soffice() if args.legacy_backend == "libreoffice" else None
    if soffice:
        env["SHERPA_SOFFICE_BIN"] = soffice
    parallel["MALLOC_ARENA_MAX"] = env["MALLOC_ARENA_MAX"]
    return env, parallel


# ---------------------------------------------------------------------------
# 資料（作る・写す・書き換える）
# ---------------------------------------------------------------------------

def _gen_module():
    sys.path.insert(0, str(BENCH))
    import gen_office_corpus
    return gen_office_corpus


def _prepare_corpus(args, workdir: Path) -> tuple[Path, Path, str]:
    """測る資料のフォルダ・明細の置き場・写し方。`--corpus` が無ければ作業場所の中に作る。"""
    if args.corpus:
        src = Path(os.path.realpath(args.corpus))
    else:
        src = workdir / "gen"
        argv = [args.python, str(BENCH / "gen_office_corpus.py"), "--out", str(src), "--files", str(args.files),
                "--seed", str(args.seed), "--legacy", str(args.legacy)] + (["--mix", args.mix] if args.mix else []) \
            + (["--ocr-mark"] if args.ocr else [])
        subprocess.run(argv, check=True)
    dst = workdir / "corpus"
    how = "ハードリンク"
    for d, _dirs, files in os.walk(src / "corpus"):
        rel = Path(d).relative_to(src / "corpus")
        (dst / rel).mkdir(parents=True, exist_ok=True)
        for name in files:
            try:
                if how == "ハードリンク":
                    os.link(Path(d) / name, dst / rel / name)
                    continue
            except OSError:
                how = "コピー"
            shutil.copy2(Path(d) / name, dst / rel / name)
    return dst, src, how


def rewrite_files(gen, rows: list[dict], corpus: Path, tmp: Path, k: int, seed: int, round_no: int,
                  ocr_mark: bool = False) -> dict[str, int]:
    """文字を持つ種類から `k` 件を選び（seed と回で決まる）、更新の語を足した中身で置き換える。原本の写しのリンクは切ってから書く。
    書き換えた資料ごとの、OCR の語を描いた画像の数を返す。"""
    cands = sorted((r for r in rows if r["kind"] in gen.DIFF_KINDS), key=lambda r: r["rel"])
    picked = random.Random(f"{seed}:diff:{round_no}").sample(cands, min(k, len(cands)))
    tmp.mkdir(parents=True, exist_ok=True)
    out: dict[str, int] = {}
    for r in picked:
        staged = tmp / Path(r["rel"]).name
        out[r["rel"]] = gen.build_file(r["kind"], int(r["idx"]), seed, staged, variant=round_no, ocr_mark=ocr_mark)
        os.replace(staged, corpus / r["rel"])
    return out


def apply_ocr_rewrite(images: dict[str, int], rewritten: dict[str, int]) -> int:
    """資料ごとの OCR の語の画像の数 `images` に書き換えた分を写し、OCR の語を持つ資料の数の増減を返す。"""
    delta = 0
    for rel, n in rewritten.items():
        delta += bool(n) - bool(images.get(rel))
        if n:
            images[rel] = n
        else:
            images.pop(rel, None)
    return delta


# ---------------------------------------------------------------------------
# 場面
# ---------------------------------------------------------------------------

def claimed_pid(claimed_by: str | None) -> int | None:
    """`ingest_runs.claimed_by`（`ingest:<ホスト>:<pid>:<乱数>`）から拾ったワーカーの pid を取り出す。"""
    m = re.search(r":(\d+):[0-9a-f]+$", claimed_by or "")
    return int(m.group(1)) if m else None


def _run_row(run_id: int) -> dict:
    rows = _pg(LOAD_DB, "SELECT status, extraction_snapshot, claimed_by FROM ingest_runs WHERE id = %s", (run_id,))
    return {"status": rows[0][0], "snapshot": rows[0][1] or {}, "pid": claimed_pid(rows[0][2])} if rows else {}


def _wait_run(ctx: dict, run_id: int, t0: float) -> dict:
    """回が終わるまで 1 秒ごとに見る。拾われた時刻・終わった時刻・終わった時に動いていたワーカーの pid を返す。"""
    out = {"claim": None, "end": None, "status": "timeout", "snapshot": {}, "worker_pid": None}
    deadline = t0 + ctx["timeout"]
    while time.monotonic() < deadline:
        row = _run_row(run_id)
        now = time.monotonic() - t0
        if row.get("status") and row["status"] != "queued" and out["claim"] is None:
            out["claim"] = now
        if row.get("status") in TERMINAL:
            out.update(end=now, status=row["status"], snapshot=row["snapshot"], worker_pid=row["pid"])
            return out
        if not ctx["api"].alive():
            out["status"] = "api_died"
            return out
        time.sleep(1.0)
    return out


def _stage_seconds(snapshot: dict) -> tuple[dict, list]:
    timings = snapshot.get("stage_timings") or {}
    order = sorted(timings, key=lambda k: timings[k].get("started_at") or "")
    return {k: (timings[k].get("elapsed_ms") or 0) / 1000 for k in order}, order


def _all_hit(series: list, name: str, term: str | None, expected: int | None, completeness: dict, st: dict) -> float | None:
    """期待の資料が全部当たった秒。系列は近似の数なので、終わりの正確な数が期待に届いていれば系列の最後の値に届いた秒。"""
    import ingest_load_probe as probe
    if not term:
        return None
    hits = f"search_hits.{term}"
    found = probe.first_time(series, name, hits, max(1, expected))
    exact = completeness.get({"mark": "mark_docs", "diff": "diff_docs"}[term])
    if found is None and expected and exact == expected and st.get(hits, {}).get("last"):
        found = probe.first_time(series, name, hits, st[hits]["last"])
    return found


def _completeness(ctx: dict) -> dict:
    """台帳の資料・ES の文書と資料・既知の語と更新の語で当たる資料・グラフのノードの数。"""
    import ingest_load_probe as probe
    out = {"mark_expected": ctx["mark_expected"], "diff_expected": len(ctx["changed"]) or None}
    checks = {"documents": lambda: _pg(LOAD_DB, "SELECT count(*) FROM documents WHERE version = %s", (ctx["world"],))[0][0],
              "neo4j_nodes": lambda: probe.neo4j_count(ctx["world"])}
    alias = None
    with contextlib.suppress(Exception):
        alias = probe.es_alias(ctx["es_prefix"])
    if alias:
        checks.update({"es_docs": lambda: probe.es_count(alias), "es_distinct_docs": lambda: probe.es_distinct_exact(alias),
                       "mark_docs": lambda: probe.es_distinct_exact(alias, ctx["mark"])})
        if ctx["changed"]:
            checks["diff_docs"] = lambda: probe.es_distinct_exact(alias, ctx["diff_mark"])
    for key, fn in checks.items():
        try:
            out[key] = fn()
        except Exception as e:
            out[key] = None
            ctx["notes"].append(f"{key} を数えられませんでした: {type(e).__name__}: {str(e)[:120]}")
    return out


def _submit(ctx: dict, name: str) -> tuple[int | None, str | None]:
    if name == "full" and not ctx["registered"]:
        status, data = _request(ctx["port"], "POST", "/worlds", {"path": str(ctx["corpus"]), "world_id": ctx["world"]},
                                ctx["cookie"])
        ctx["registered"] = status == 202
    else:
        status, data = _request(ctx["port"], "POST", f"/worlds/{ctx['world']}/refresh", None, ctx["cookie"])
    if status != 202:
        return None, f"{name}: 受付が断られました（{status}: {str(data)[:200]}）"
    return int(data["run_id"]), None


def run_scenario(name: str, ctx: dict, series: list, problems: list) -> dict:
    """1 つの場面（full＝初回の全体・diff＝K 件を書き換えて更新・repeat＝何も変えずに更新）を流して測る。"""
    import ingest_load_ocr as ocr
    import ingest_load_probe as probe
    if name == "diff":
        ctx["diff_round"] += 1
        rewritten = rewrite_files(ctx["gen"], ctx["rows"], ctx["corpus"], ctx["workdir"] / "rewrite", ctx["diff_k"],
                                  ctx["seed"], ctx["diff_round"], ctx["ocr"])
        ctx["changed"] |= set(rewritten)
        if ctx["ocr"]:
            ctx["ocr_expected"] += apply_ocr_rewrite(ctx["ocr_images"], rewritten)
            ctx["ocr_diff_mark"] = ctx["gen"].ocr_diff_mark(ctx["diff_round"])
            ctx["ocr_diff_expected"] = sum(1 for n in rewritten.values() if n)
    terms = {"full": {"mark": ctx["mark"]}, "diff": {"diff": ctx["diff_mark"]}}.get(name, {})
    if ctx["ocr"]:
        terms = {**terms, "ocr": ctx["ocr_mark"], **({"ocr_diff": ctx["ocr_diff_mark"]} if name == "diff" else {})}
    sctx = {**ctx["sample"], "search_terms": terms,
            **({"ocr_text_root": ctx["workdir"] / "observations" / ctx["world"] / "ocr-text"} if ctx["ocr"] else {})}
    res: dict = {}
    run_id = None
    with probe.Sampler(name, sctx, series) as s:
        t0 = s.t0
        run_id, why = _submit(ctx, name)
        if why:
            problems.append(why)
        else:
            res = _wait_run(ctx, run_id, t0)
            if res["worker_pid"]:
                done = ctx["worker"].wait_exit(res["worker_pid"], ctx["timeout"])
                res["worker_exit"] = None if done is None else done - t0
            if ctx["ocr"] and res.get("status") in ("auto_published", "auto_published_with_flags"):
                res["ocr_end"] = ocr.wait_settled(ctx, s, series, name)
            time.sleep(ctx["settle"])
    if res and res["status"] not in ("auto_published", "auto_published_with_flags"):
        problems.append(f"{name}: 取り込みの回が {res['status']} で終わりました（run {run_id}）")
    return _summary(name, ctx, s, series, res, run_id)


def _summary(name: str, ctx: dict, s, series: list, res: dict, run_id) -> dict:
    import ingest_load_ocr as ocr
    import ingest_load_probe as probe
    st = probe.series_stats(series, name)
    stages, order = _stage_seconds(res.get("snapshot") or {})
    term = {"full": "mark", "diff": "diff"}.get(name)
    expected = {"mark": ctx["mark_expected"], "diff": len(ctx["changed"]), None: None}[term]
    hits = f"search_hits.{term}"
    disk = {k[len("disk_bytes."):]: {"max": v["max"], "end": v["last"]} for k, v in st.items() if k.startswith("disk_bytes.")}
    snap = res.get("snapshot") or {}
    completeness = _completeness(ctx)
    all_hit = _all_hit(series, name, term, expected, completeness, st)
    out = {"scenario": name, "run_id": run_id, "status": res.get("status", "not_run"),
            "changed_files": len(ctx["changed"]) if name == "diff" else 0,
            "times": {"total_sec": res.get("end"), "claim_sec": res.get("claim"),
                      "run_sec": (res["end"] - res["claim"]) if res.get("end") and res.get("claim") else None,
                      "worker_exit_sec": res.get("worker_exit")},
            "stages": stages, "stages_order": order,
            "search": {"term": term, "expected": expected,
                       "first_hit_sec": probe.first_time(series, name, hits, 1) if term else None,
                       "all_hit_sec": all_hit},
            "memory": {"worker_tree_max_kb": s.peak["tree"], "children_max_kb": s.peak["children"],
                       "api_max_kb": s.peak["api"], "host_avail_min": st.get("host_avail_bytes", {}).get("min"),
                       "top_procs": s.tracker.top(), "by_comm": s.tracker.by_comm()},
            "docker": {k[len("docker_mem_bytes."):]: v["max"] for k, v in st.items() if k.startswith("docker_mem_bytes.")},
            "disk": disk, "es_fs_avail_min": st.get("es_fs_avail_bytes", {}).get("min"),
            "completeness": completeness, "run_counts": snap.get("counts"), "run_flags": flag_reasons(snap.get("flags")),
            "substages": _substages(ctx, s, res, stages), "mem_modes": ocr.mem_modes(ctx, s, series, name)}
    if ctx["ocr"] and res:
        out["ocr"] = ocr.summary(ctx, s, series, name, all_hit, res.get("ocr_end") or ("not_run", None))
    return out


def _substages(ctx: dict, s, res: dict, stages: dict) -> dict:
    """回の間（拾われた時刻〜終わった時刻）の取り込みの記録の行から、小さな段ごとの時間を出す。"""
    import ingest_load_probe as probe
    lo = s.wall_t0 + (res.get("claim") or 0.0) - 1.0
    hi = s.wall_t0 + (res.get("end") or (time.monotonic() - s.t0)) + 1.0
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts.reports import log_files
    folder = ctx["workdir"] / "run"
    paths = [p for name in log_files.default_names(folder) for p in log_files.list_generations(folder, name, True)]
    paths.extend(folder.glob("worker*.log*"))
    lines: list[str] = []
    for path in paths:
        with contextlib.suppress(*log_files.READ_ERRORS):
            lines.extend(line for line in log_files.read_lines(path) if "取り込みの進み具合: " in line)
    lines.sort(key=lambda line: line[:23])
    return probe.substage_table(probe.parse_substages(lines, lo, hi), stages)


def flag_reasons(flags) -> dict[str, int]:
    """取り込みの回の注記（`extraction_snapshot.flags`）を、理由の頭（`:` の手前）ごとの件数にする。"""
    out: dict[str, int] = {}
    for f in flags or []:
        key = str((f or {}).get("reason") or (f or {}).get("action") or "?").split(":", 1)[0]
        out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


# ---------------------------------------------------------------------------
# 準備・片付け・記録
# ---------------------------------------------------------------------------

def _disk_probes(workdir: Path, world: str, prefix: str) -> dict:
    import ingest_load_probe as probe
    return {"derived": lambda: probe.du_bytes(workdir / "derived"),
            "embed_cache": lambda: probe.glob_bytes(str(workdir / "derived" / world / "semantic" / "embed_cache*")),
            "es_store": lambda: sum(r["bytes"] for r in probe.es_indices(prefix)),
            "observations": lambda: probe.du_bytes(workdir / "observations"),
            "logs": lambda: probe.du_bytes(workdir / "run"),
            "tmp": lambda: probe.du_bytes(workdir / "tmp"),
            "pg_db": lambda: _pg(LOAD_DB, "SELECT pg_database_size(%s)", (LOAD_DB,))[0][0]}


def _start(ctx: dict, env: dict, args) -> str | None:
    """DB の準備 → API → 取り込みワーカーの見張りの順に起こし、管理者でログインする。起こせなければ理由を返す。"""
    me = str(Path(__file__).resolve())
    child = [args.python, me, "--child"]
    tail = [ctx["repo"], args.embed, str(args.embed_dim)]
    done = subprocess.run(child + ["prepare"] + tail + [args.legacy_backend] + (["ocr"] if args.ocr else []), env=env,
                          cwd=ctx["repo"], capture_output=True, text=True)
    if done.returncode:
        return f"DB の準備に失敗しました: {(done.stderr or done.stdout)[-600:]}"
    run = ctx["workdir"] / "run"
    ctx["api"] = Proc("API", child + ["api"] + tail + [str(ctx["port"])], env, ctx["repo"], run / "api.log")
    ctx["api"].start()
    ctx["sample"]["api_pid"] = ctx["api"].proc.pid
    why = _wait_http(ctx["port"], ctx["api"])
    if why:
        return why
    nice = ["nice", "-n", str(args.nice)] if args.nice else []
    ctx["worker"] = Supervisor("取り込みワーカー", nice + child + ["worker"] + tail, env, ctx["repo"], run / "worker.log",
                               pids=ctx["sample"]["worker_pids"])
    ctx["worker"].start()
    status, data = _request(ctx["port"], "POST", "/auth/login", {"username": ADMIN, "password": PASSWORD})
    if status != 200:
        return f"ログインできませんでした（{status}: {str(data)[:200]}）"
    ctx["cookie"] = data["_headers"].get("set-cookie", "").split(";", 1)[0]
    if args.ocr:
        import ingest_load_ocr as ocr
        ctx["ocr_workers"] = ocr.OcrWorkers(ctx, env, args.ocr_workers, _base_env(), LOAD_DB)
        why = ctx["ocr_workers"].start() or ocr.wait_ready(ctx, args.ocr_start_sec)
        if not why and args.ocr_pause_during_es:
            ctx["es_pause"] = ocr.EsPause(ctx["ocr_workers"], lambda: ocr.es_stage_active(ctx["dsn"], ctx["world"]),
                                         lambda: ocr.leased_jobs(ctx["dsn"], ctx["world"])).start()
        return why
    return None


def _stop_ocr(ctx: dict, out: Path, problems: list) -> None:
    """① 方式 (a) の見張りを止めて起こす ② OOM を集める ③ OCR のワーカーのコンテナを消す。"""
    import ingest_load_ocr as ocr
    if ctx.get("es_pause") is not None:
        ctx["es_pause_result"] = ctx["es_pause"].close()
        problems += [f"方式 (a) の止める・起こすに失敗しました: {e}" for e in ctx["es_pause_result"]["errors"]]
        ctx["es_pause"] = None
    if "oom" not in ctx and ctx["sample"].get("docker"):
        names = [n for n in (ctx["sample"].get("vm_container"),) if n] + (ctx["ocr_workers"].cids if ctx.get("ocr_workers") else [])
        ctx["oom"] = ocr.oom_state(names, ctx.get("oom_before"))
    if ctx.get("ocr_workers") is not None:
        left = ctx["ocr_workers"].remove(out / "ocr-worker.log")
        ctx["ocr_workers"] = None
        if left:
            problems.append(f"OCR のワーカーのコンテナが残っています: {left}")


def _clone_probe(ctx: dict, problems: list) -> dict:
    """公開中の索引を、部分の入れ替えと同じ API で複製して測る（`scripts/bench/es_clone_probe.py`）。"""
    import es_clone_probe as ecp
    try:
        src = ecp.published_index(ctx["world"])
        if not src:
            problems.append("ES の複製の測定: 公開中の索引が 1 つに決まりません")
            return {}
        res = ecp.measure(src)
    except Exception as e:
        problems.append(f"ES の複製の測定: 止まりました: {type(e).__name__}: {str(e)[:200]}")
        return {}
    problems += [f"ES の複製の測定: {p}" for p in res["problems"]]
    return res


def _delete_world(ctx: dict, problems: list) -> dict:
    """API の削除の依頼で資料フォルダを消し、その時間を測る。"""
    t0 = time.monotonic()
    status, data = _request(ctx["port"], "DELETE", f"/worlds/{ctx['world']}", None, ctx["cookie"])
    if status != 202:
        problems.append(f"削除の受付が断られました（{status}: {str(data)[:200]}）")
        return {"status": "refused"}
    res = _wait_run(ctx, int(data["run_id"]), t0)
    if res["status"] != "auto_published":
        problems.append(f"削除の回が {res['status']} で終わりました")
    return {"status": res["status"], "sec": res["end"]}


def purge(world: str, workdir: Path | None, problems: list, notes: list) -> None:
    """残った索引・グラフを直接消し、専用の DB と作業場所を消す。"""
    import ingest_load_probe as probe
    try:
        probe.require_load_world(world)
    except ValueError as e:
        problems.append(f"片付けを止めました（何も消していません）: {e}")
        return
    first = len(problems)
    if workdir is not None and _owner_of(workdir) != world:
        problems.append(f"片付けを止めました（何も消していません）: 作業場所 {workdir} の測定の印（{OWNER_FILE}）が {world} と一致しません")
        return
    try:
        left = probe.es_delete_world(world)
        if left:
            notes.append(f"削除の後に残った索引を直接消しました: {left}")
        n = probe.neo4j_delete(world)
        if n:
            notes.append(f"削除の後に残ったグラフのノード {n} 件を直接消しました")
        if probe.es_world_indices(world) or probe.neo4j_count(world):
            problems.append(f"資料フォルダ {world} の索引かグラフが消えずに残っています")
    except Exception as e:
        problems.append(f"共有のストアの片付けに失敗しました: {type(e).__name__}: {str(e)[:160]}")
    try:
        others = [w for w in _loaded_worlds() if w != world]
        if others:
            problems.append(f"専用の DB にほかの資料フォルダ {others} があるので DB は消しません")
        else:
            _pg("postgres", f'DROP DATABASE IF EXISTS "{LOAD_DB}" WITH (FORCE)', autocommit=True)
    except Exception as e:
        problems.append(f"専用の DB を消せませんでした: {type(e).__name__}: {str(e)[:160]}")
    if workdir is not None and len(problems) > first:
        problems.append(f"片付けに失敗したので、やり直せるよう作業場所を残しました: {workdir}")
    elif workdir is not None:
        shutil.rmtree(workdir, ignore_errors=True)
        if workdir.exists():
            problems.append(f"作業場所が残っています: {workdir}")


def _owner_of(workdir: Path) -> str | None:
    """作業場所を作った測定の資料フォルダの名前（印のファイル）。無ければ None。"""
    try:
        return (workdir / OWNER_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return None




def _others_check(before: dict, notes: list) -> None:
    """測る前と後で、ほかの資料フォルダの索引・グラフが減っていないかを見る（共有のストアをほかの作業も使うので注意の扱い）。"""
    import ingest_load_probe as probe
    try:
        es_after = probe.es_kb_indices()
        gone = sorted(set(before["es"]) - set(es_after))
        if gone:
            notes.append(f"測っている間にほかの索引が消えました（ほかの作業の可能性も）: {gone[:10]}")
        neo_after = probe.neo4j_world_counts()
        fewer = sorted(w for w, c in before["neo4j"].items() if neo_after.get(w, 0) < c)
        if fewer:
            notes.append(f"測っている間にほかの資料フォルダのグラフが減りました（ほかの作業の可能性も）: {fewer[:10]}")
    except Exception as e:
        notes.append(f"ほかの資料フォルダの照合ができませんでした: {type(e).__name__}")


def _git(repo: str, *argv: str) -> str:
    return subprocess.run(["git", "-C", repo, *argv], capture_output=True, text=True).stdout.strip()


def _machine() -> str:
    mem = None
    with contextlib.suppress(Exception):
        if sys.platform == "darwin":
            mem = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout)
        else:
            mem = int(re.search(r"MemTotal:\s+(\d+)", Path("/proc/meminfo").read_text()).group(1)) * 1024
    return f"{platform.system()} {platform.machine()}・CPU {os.cpu_count()}・メモリ {mem / 1024 ** 3:.0f} GB" if mem else platform.platform()


def _meta(args, ctx: dict, manifest: dict, parallel: dict, copy_how: str) -> dict:
    import ingest_load_ocr as ocr
    import ingest_load_probe as probe
    es_ver = None
    with contextlib.suppress(Exception):
        es_ver = probe.es_req("GET", "/")["version"]["number"]
    dirty = " (未コミットの変更あり)" if _git(ctx["repo"], "status", "--porcelain", "--untracked-files=no") else ""
    total = manifest.get("total", {})
    sha = _git(ctx["repo"], "rev-parse", "HEAD")
    commit = f"{_git(ctx['repo'], 'branch', '--show-current') or '(detached)'} {sha}{dirty}" if sha else "(git の作業場所でない)"
    return {"コミット": commit,
            "VERSION": (Path(ctx["repo"]) / "VERSION").read_text().strip() if (Path(ctx["repo"]) / "VERSION").exists() else None,
            "作業場所（コード）": ctx["repo"], "機械": _machine(), "Python": f"{args.python}",
            "資料": f"{total.get('files')} 件・{(total.get('bytes') or 0) / 1e6:,.1f} MB・seed {manifest.get('seed')}・"
                    f"digest {str(manifest.get('digest'))[:16]}（{copy_how}で写して登録）",
            "配合": json.dumps(manifest.get("mix"), ensure_ascii=False),
            "種類ごとの件数": json.dumps({k: v["files"] for k, v in manifest.get("kinds", {}).items()}, ensure_ascii=False),
            "旧形式": json.dumps(manifest.get("legacy"), ensure_ascii=False)
                    + f"・変換の方式 {args.legacy_backend}（{ctx.get('soffice') or 'soffice なし'}）",
            "場面": ",".join(ctx["scenarios"]) + f"（diff は {ctx['diff_k']} 件を書き換え）",
            "埋め込み": f"偽物 {args.embed_dim} 次元（{FAKE_PROVIDER}）" if args.embed == "fake" else "なし（SHERPA_DISABLE_EMBED=1）",
            "並列の設定（環境変数）": json.dumps(parallel, ensure_ascii=False) or "{}",
            "取り込みの経路": "API（POST /worlds・/refresh・DELETE）→ 取り込みワーカー（python -m sherpa.ingest.ingest_worker を"
                       f" 1 件ごとに起こし直す・nice {args.nice}）。孤児の掃除（reconcile_derivatives）は止めている",
            "標本の間隔": f"ps・空きメモリ {args.ps_sec:g} 秒・コンテナ {args.docker_sec:g} 秒・ディスク {args.disk_sec:g} 秒・検索 {args.search_sec:g} 秒",
            "ストア": f"PostgreSQL 専用 DB {LOAD_DB}・ES {es_ver}（共有・索引 {ctx['es_prefix']}*）・Neo4j（共有・world_id={ctx['world']}）",
            "VM の空き": _vm_meta(ctx, args),
            **({"OCR": f"動かした（{ocr.OCR_IMAGE}・{args.ocr_workers} 本・モデル {ctx.get('ocr_cache')}・engine profile "
                       f"{str(ctx.get('ocr_profile'))[:19]}・{ctx.get('ocr_budget') or 'compose の既定の資源'}）。画像の中だけの語 {ctx.get('ocr_mark')} を "
                       f"{ctx.get('ocr_expected')} 件に描いた。OCR の語の資料は grep 用の平文で数える。"
                       f"待ちが無くなり当たる数が {args.ocr_quiet:g} 秒変わらなければ終える（上限 {args.ocr_timeout:g} 秒）"
                       + ("。方式 (a): 取り込みの回が ES の段（段 es_index か ES の小さな段）にいる間は"
                          "ワーカーのコンテナを docker stop し、出たら docker start する" if args.ocr_pause_during_es else "")}
               if args.ocr else {})}


def _vm_meta(ctx: dict, args) -> str:
    vm = ctx.get("sample", {}).get("vm_container")
    if vm:
        return f"docker exec {vm} cat /proc/meminfo の MemAvailable・MemTotal（{args.docker_sec:g} 秒ごと）"
    return "この機械の /proc/meminfo（無ければ取らない）" if "vm_container" in ctx.get("sample", {}) else "取らない（docker なし）"


def _write_out(out: Path, result: dict, series: list) -> None:
    import ingest_load_probe as probe
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (out / "summary.md").write_text(probe.render_table(result["meta"], result["scenarios"], result["problems"], _mem(result))
                                    + _notes_md(result), encoding="utf-8")
    with open(out / "samples.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["scenario", "t_sec", "metric", "value"])
        w.writerows(series)


def _mem(result: dict) -> dict:
    return {"oom": result.get("oom"), "es_pause": result.get("es_pause")}


def _notes_md(result: dict) -> str:
    lines = [f"- 片付け（削除の回）: {result.get('cleanup')}"]
    lines += [f"- 注意: {n}" for n in result.get("notes", [])]
    if result.get("es_clone"):
        import es_clone_probe as ecp
        lines += ["", "### ES の複製（部分の入れ替えと同じ API）", "", ecp.render(result["es_clone"])]
    return "\n" + "\n".join(lines) + "\n"


def _args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="取り込みの時間・メモリ・ディスクを測る（専用 DB・専用の資料フォルダ・偽の埋め込み・合否なし）")
    ap.add_argument("--corpus", help="gen_office_corpus.py の出力（corpus/・manifest.json・files.tsv）。無ければ --files で作る")
    ap.add_argument("--files", type=int, default=1000)
    ap.add_argument("--mix", default="")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--legacy", type=int, default=6)
    ap.add_argument("--scenario", default=",".join(SCENARIOS), help="full,diff,repeat のどれか（カンマ区切り・順に流す）")
    ap.add_argument("--diff-files", type=int, default=10, help="diff で書き換える件数")
    ap.add_argument("--repo", default=str(ROOT), help="使うコードの作業場所（改修の前後の比べ用）")
    ap.add_argument("--python", default=sys.executable, help="子のプロセスの Python")
    ap.add_argument("--embed", choices=("fake", "none"), default="fake")
    ap.add_argument("--embed-dim", type=int, default=1536)
    ap.add_argument("--legacy-backend", choices=("libreoffice", "none"), default="libreoffice",
                    help="旧形式の変換の方式（全体設定 legacy_backend に書く・soffice は PATH か既定の置き場から探す）")
    ap.add_argument("--env", action="append", default=[], help="子へ渡す環境変数（KEY=VAL・繰り返し可。並列数など）")
    ap.add_argument("--nice", type=int, default=10)
    ap.add_argument("--timeout", type=float, default=43200.0, help="1 つの回の上限の秒")
    ap.add_argument("--ps-sec", type=float, default=1.0)
    ap.add_argument("--docker-sec", type=float, default=5.0)
    ap.add_argument("--disk-sec", type=float, default=10.0)
    ap.add_argument("--search-sec", type=float, default=2.0)
    ap.add_argument("--settle", type=float, default=2.0)
    ap.add_argument("--workdir", help="作業場所（既定は一時の置き場）")
    ap.add_argument("--out", help="結果の置き場（既定 OS 一時領域の専用フォルダ）")
    ap.add_argument("--keep", action="store_true", help="資料フォルダ・専用 DB・作業場所を残す")
    ap.add_argument("--cleanup", metavar="WORKDIR", help="--keep で残した作業場所の資料フォルダ・専用 DB・作業場所を消すだけ")
    ap.add_argument("--ocr", action="store_true", help="OCR のワーカー（docker）を動かして測る（資料の画像に OCR の語を描く）")
    ap.add_argument("--ocr-models", help="OCR のモデルの置き場（既定 SHERPA_OCR_MODEL_CACHE か <repo>/data/ocr-models・取り寄せない）")
    ap.add_argument("--ocr-workers", type=int, default=1, help="OCR のワーカーのコンテナの数")
    ap.add_argument("--ocr-start-sec", type=float, default=600.0, help="OCR のワーカーがそろうまでの上限の秒")
    ap.add_argument("--ocr-timeout", type=float, default=43200.0, help="1 つの場面で OCR が落ち着くまでの上限の秒（t0 から）")
    ap.add_argument("--ocr-quiet", type=float, default=30.0, help="待ちが無くなってから OCR の語で当たる数が変わらない秒")
    ap.add_argument("--ocr-pause-during-es", action="store_true",
                    help="方式 (a): 取り込みの回が ES の段にいる間は OCR のワーカーのコンテナを止める（--ocr と使う）")
    ap.add_argument("--es-clone", action="store_true", help="終わりに公開中の ES の索引の複製を測る（scripts/bench/es_clone_probe.py）")
    return ap.parse_args(argv)


def _cleanup_only(workdir: Path) -> int:
    try:
        state = json.loads((workdir / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"[NG ] {workdir}/state.json を読めないので片付けません（何も消していません）: {type(e).__name__}")
        return 2
    if not isinstance(state, dict) or state.get("db") != LOAD_DB:
        print(f"[NG ] state.json の DB が測定用（{LOAD_DB}）ではないので片付けません（何も消していません）")
        return 2
    problems, notes = [], []
    purge(state["world"], workdir, problems, notes)
    print("\n".join(notes + problems) or "片付けました")
    return 1 if problems else 0


def _is_own_corpus(entry: Path, workdir: Path, own_corpus: str | None, corpus: str | None) -> bool:
    """作業場所の中身が、評価の道具が組んで --corpus に渡した資料一式（作業場所の直下の実ディレクトリ）そのものか。"""
    if own_corpus is None or corpus is None or entry.is_symlink() or not entry.is_dir():
        return False
    return entry == workdir / Path(own_corpus).name and Path(own_corpus).parent.resolve() == workdir \
        and Path(os.path.realpath(corpus)) == entry and Path(os.path.realpath(own_corpus)) == entry


def main(argv=None, own_corpus: str | None = None) -> int:
    """取り込みの負荷を測る。own_corpus は評価の道具が作業場所の直下に組んだ資料一式（コマンドの引数からは渡せない）。"""
    args = _args(argv)
    if args.cleanup:
        return _cleanup_only(Path(args.cleanup))
    scenarios = [s.strip() for s in args.scenario.split(",") if s.strip()]
    if not scenarios or any(s not in SCENARIOS for s in scenarios):
        print(f"[NG ] --scenario は {','.join(SCENARIOS)} から選んでください")
        return 2
    if scenarios[0] != "full":
        scenarios.insert(0, "full")
    if args.ocr_pause_during_es and not args.ocr:
        print("[NG ] --ocr-pause-during-es は --ocr と使ってください")
        return 2
    import ingest_load_ocr as ocr
    import ingest_load_probe as probe
    why, ocr_info = ocr.preflight(args, str(Path(__file__).resolve()), _base_env()) if args.ocr else (None, {})
    if why:
        print(f"[NG ] {why}")
        return 1
    workdir = Path(os.path.realpath(args.workdir)) if args.workdir else None
    if workdir is not None and any((d / OWNER_FILE).exists() for d in workdir.parents):
        print(f"[NG ] --workdir {workdir} はほかの測定の作業場所の中なので使いません")
        return 2
    if workdir is not None and workdir.exists() and (
            not workdir.is_dir() or any(not _is_own_corpus(e, workdir, own_corpus, args.corpus) for e in workdir.iterdir())):
        print(f"[NG ] --workdir {workdir} は空のディレクトリでないので使いません（片付けで中身ごと消すため）")
        return 2
    try:
        before = {"es": probe.es_kb_indices(), "neo4j": probe.neo4j_world_counts()}
        why = _fresh_db()
    except Exception as e:
        print(f"[NG ] ストアに届きません（PostgreSQL・ES・Neo4j）: {type(e).__name__}: {str(e)[:200]}")
        return 1
    if why:
        print(f"[NG ] {why}")
        return 1
    rid = uuid.uuid4().hex[:8]
    workdir = workdir or Path(os.path.realpath(tempfile.mkdtemp(prefix=WORLD_PREFIX)))
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / OWNER_FILE).write_text(f"{WORLD_PREFIX}{rid}", encoding="utf-8")
    (workdir / "state.json").write_text(json.dumps({"world": f"{WORLD_PREFIX}{rid}", "db": LOAD_DB}), encoding="utf-8")
    out = Path(args.out or tempfile.mkdtemp(prefix="slouch-ingest-load-"))
    return _run(args, scenarios, rid, workdir, out, before, ocr_info)


def _run(args, scenarios: list, rid: str, workdir: Path, out: Path, before: dict, ocr_info: dict) -> int:
    import ingest_load_ocr as ocr
    import ingest_load_probe as probe
    world = f"{WORLD_PREFIX}{rid}"
    env, parallel = _child_env(workdir, args)
    soffice = env.get("SHERPA_SOFFICE_BIN")
    problems, notes, series, result = [], [], [], {}
    ctx = {"repo": os.path.realpath(args.repo), "workdir": workdir, "world": world, "es_prefix": probe.index_prefix(world),
           "port": _free_port(), "timeout": args.timeout, "settle": args.settle, "scenarios": scenarios,
           "diff_k": args.diff_files, "seed": args.seed, "diff_round": 0, "changed": set(), "registered": False,
           "notes": notes, "api": None, "worker": None, "gen": _gen_module(), "soffice": soffice, "rid": rid,
           "ocr": args.ocr, "ocr_workers": None, "ocr_timeout": args.ocr_timeout, "ocr_quiet": args.ocr_quiet,
           "dsn": _dsn(LOAD_DB), "ocr_budget": ocr.budget(_base_env(), env, args.ocr_workers) if args.ocr else {}, **ocr_info}
    ctx["sample"] = {"ps_sec": args.ps_sec, "docker_sec": args.docker_sec, "disk_sec": args.disk_sec,
                     "search_sec": args.search_sec, "docker": bool(shutil.which("docker")), "worker_pids": [],
                     "es_prefix": ctx["es_prefix"], "disk_probes": _disk_probes(workdir, world, ctx["es_prefix"]),
                     "ocr": args.ocr, "ocr_sec": 1.0, "dsn": ctx["dsn"], "world": world,
                     "ocr_mem": lambda: ctx["ocr_workers"].mem() if ctx["ocr_workers"] is not None else None}
    try:
        if ctx["sample"]["docker"]:
            ctx["sample"]["vm_container"] = probe.vm_container()
            ctx["oom_before"] = ocr.oom_state([n for n in (ctx["sample"]["vm_container"],) if n])
        if args.ocr:
            ctx["sample"].update(es_container=probe.es_container(), es_data_path=probe.es_data_path())
        corpus, src, how = _prepare_corpus(args, workdir)
        manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
        ctx.update(corpus=corpus, rows=ctx["gen"].read_files_tsv(src / "files.tsv"), seed=manifest["seed"],
                   mark=manifest["mark"], diff_mark=manifest["diff_mark"], mark_expected=manifest["searchable_expected"],
                   ocr_mark=manifest.get("ocr_mark"), ocr_expected=manifest.get("ocr_expected"),
                   ocr_images=dict(manifest.get("ocr_images_by_file") or {}))
        if args.ocr and not ctx["ocr_mark"]:
            raise _Stop("資料の明細に OCR の語がありません（--ocr-mark で作った資料を --corpus に渡すか、--corpus を外す）")
        if args.ocr and "diff" in scenarios and "ocr_images_by_file" not in manifest:
            raise _Stop("資料の明細に資料ごとの OCR の語の画像の数がありません（--ocr-mark で作り直した資料を --corpus に渡すか、--corpus を外す）")
        why = _start(ctx, env, args)
        if why:
            problems.append(why)
        else:
            result["scenarios"] = [run_scenario(name, ctx, series, problems) for name in scenarios]
            if args.es_clone:
                result["es_clone"] = _clone_probe(ctx, problems)
            _stop_ocr(ctx, out, problems)
            if not args.keep:
                result["cleanup"] = _delete_world(ctx, problems)
        result["meta"] = _meta(args, ctx, manifest, parallel, how)
    except _Stop as e:
        problems.append(str(e))
    except Exception as e:
        problems.append(f"測定が例外で止まりました: {type(e).__name__}: {str(e)[:300]}")
    finally:
        _stop_ocr(ctx, out, problems)
        for key in ("worker", "api"):
            if ctx.get(key) is not None and not ctx[key].stop():
                problems.append(f"{ctx[key].name} のプロセスグループを止めきれませんでした")
        if ctx["worker"] is not None and ctx["worker"].bad:
            notes.append(f"取り込みワーカーが 0 以外の終了コードで {ctx['worker'].bad} 回終わりました（{workdir / 'run' / 'worker.log'}）")
        notes += sorted(ctx["sample"].get("probe_errors", ()))
        if args.keep:
            (workdir / "state.json").write_text(json.dumps({"world": world, "db": LOAD_DB}), encoding="utf-8")
            notes.append(f"残しました: 作業場所 {workdir}・DB {LOAD_DB}・資料フォルダ {world}（片付け: --cleanup {workdir}）")
        else:
            purge(world, workdir, problems, notes)
        _others_check(before, notes)
    result.update(problems=problems, notes=notes, scenarios=result.get("scenarios", []), meta=result.get("meta", {}),
                  oom=ctx.get("oom"), es_pause=ctx.get("es_pause_result"))
    _write_out(out, result, series)
    print(probe.render_table(result["meta"], result["scenarios"], problems, _mem(result)) + _notes_md(result))
    print(f"結果: {out}")
    return 1 if problems else 0


if __name__ == "__main__":
    if len(sys.argv) >= 6 and sys.argv[1] == "--child":
        _child_main(sys.argv[2:])
    else:
        sys.exit(main())
