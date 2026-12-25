"""取り込みの測定（`scripts/bench/ingest_load_check.py --ocr`）の OCR の部分: 起こせるかの確かめ・ワーカーのコンテナ・待ち・集計。
設計: docs/design/operations.md「取り込みの負荷の測定」
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import ingest_load_probe as probe

ROOT = Path(__file__).resolve().parents[2]
OCR_IMAGE = "sherpa/ocr-worker:paddleocr-3.7.0-cpu"
# ES の段: 段 es_index か、ES の小さな段（`ingest_runs.progress` の step）
ES_STEPS = ("embed_vectors", "embed_cache", "es_bulk", "es_compact", "es_swap", "fill_vectors")
ES_STAGE_SQL = ("SELECT count(*) AS n FROM ingest_runs WHERE version=%(w)s AND status='extracting' "
                "AND (progress->>'stage' = 'es_index' OR progress->>'step' = ANY(%(steps)s))")


def sh(argv: list[str], timeout: float = 60, env: dict | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(argv, 255, "", f"{type(e).__name__}: {e}")


def dev_pg_network() -> tuple[str | None, str]:
    """127.0.0.1 の PGPORT へ出している開発用の PostgreSQL のコンテナがつながっている OCR 用の閉じたネットワーク。"""
    found: list[str] = []
    for name in sh(["docker", "ps", "--filter", "label=com.docker.compose.service=postgres", "--format", "{{.Names}}"]).stdout.split():
        with contextlib.suppress(ValueError):
            info = json.loads(sh(["docker", "inspect", "-f", "{{json .NetworkSettings}}", name]).stdout or "{}")
            ports = (info.get("Ports") or {}).get("5432/tcp") or []
            if any(str(b.get("HostPort")) == os.environ.get("PGPORT", "5432") for b in ports):
                found += [n for n in info.get("Networks") or {} if n.endswith("ocr-internal")]
    if len(found) == 1:
        return found[0], ""
    return None, f"開発用の PostgreSQL の OCR 用のネットワーク（*ocr-internal）が 1 つに決まりません（{found or 'なし'}）"


def preflight(args, check_script: str, base_env: dict) -> tuple[str | None, dict]:
    """OCR のワーカーを起こせない理由（起こせるなら None）と、起こすのに使う値。ストアには触れない。イメージ・モデルの取り寄せや作成はしない。
    `check_script` は `--child ocrcheck` を流す測定の本体・`base_env` は子へ渡す元の環境。"""
    if not shutil.which("docker") or sh(["docker", "info"], timeout=30).returncode:
        return "Docker を使えません（docker が無い・デーモンに届かない）", {}
    if sh(["docker", "image", "inspect", OCR_IMAGE]).returncode:
        return f"OCR のワーカーのイメージ {OCR_IMAGE} がありません（`scripts/ocr/ocr-up.sh` で作れます。この道具は作りません）", {}
    repo = os.path.realpath(args.repo)
    cache = Path(os.path.realpath(args.ocr_models or os.environ.get("SHERPA_OCR_MODEL_CACHE") or Path(repo) / "data" / "ocr-models"))
    env = dict(base_env)
    env.update(item.partition("=")[::2] for item in args.env if item.startswith("SHERPA_OCR_"))
    done = sh([args.python, check_script, "--child", "ocrcheck", repo, args.embed, str(args.embed_dim), str(cache)],
              timeout=600, env=env)
    try:
        info = json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return f"OCR のモデルを確かめられませんでした: {(done.stderr or done.stdout)[-400:]}", {}
    if not info["valid"]:
        return (f"OCR のモデルがありません／固定した中身と合いません（置き場 {cache}・要るもの {'・'.join(info['need'])}・"
                f"あるもの {'・'.join(info['have']) or 'なし'}）。この道具はダウンロードしません"
                "（`make ocr-models` で取得し、--ocr-models か SHERPA_OCR_MODEL_CACHE で置き場を渡す）"), {}
    network, why = dev_pg_network()
    if network is None:
        return why, {}
    return None, {"ocr_cache": cache, "ocr_profile": info["profile"], "ocr_network": network}


def budget(base_env: dict, child_env: dict, workers: int) -> dict:
    """OCR のワーカーのメモリと CPU の割り振り（`scripts/ocr/ocr-up.sh` と同じ計算）。取れなければ空（compose の既定）。
    `base_env` に、子へ渡す環境（`--env` を含む）の `SHERPA_OCR_*` とワーカーの数 `workers` を足した環境で計算する。"""
    keys = ("SHERPA_OCR_MEMORY_LIMIT", "SHERPA_OCR_CPUS_RESOLVED", "SHERPA_OCR_THREADS_RESOLVED")
    script = '. "$1/scripts/lib/mem_budget.sh" && mem_budget_apply && for k in ' + " ".join(keys) + \
             '; do eval "v=\\${$k:-}"; [ -n "$v" ] && echo "$k=$v"; done; true'
    env = dict(base_env)
    env.update({k: v for k, v in child_env.items() if k.startswith("SHERPA_OCR_")})
    env["SHERPA_OCR_WORKERS"] = str(workers)
    out = sh(["bash", "-c", script, "bash", str(ROOT)], env=env).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if line.split("=", 1)[0] in keys)


class OcrWorkers:
    """OCR のワーカーのコンテナを専用の compose のプロジェクトで起こし（`docker-compose.yml` の ocr-worker のまま・`--repo` の
    `sherpa/` を読み取り専用で重ね・開発用の PostgreSQL の OCR 用のネットワークにつなぐ）、終わりに消す。"""

    def __init__(self, ctx: dict, env: dict, n: int, base_env: dict, db: str):
        work, repo = ctx["workdir"], Path(ctx["repo"])
        external = {"external": True, "name": ctx["ocr_network"]}
        override = work / "ocr-compose.override.json"
        override.write_text(json.dumps({"services": {"ocr-worker": {
            "pull_policy": "never", "restart": "no", "environment": {"PGDATABASE": db},
            "volumes": [{"type": "bind", "source": str(repo / "sherpa"), "target": "/app/sherpa", "read_only": True}]}},
            "networks": {"ocr-internal": external, "default": external}}), encoding="utf-8")
        (work / "ocr-compose.env").write_text("", encoding="utf-8")
        self.project, self.n, self.cids = f"sherpa-ingest-load-{ctx['rid']}", n, []
        self.base = ["docker", "compose", "--env-file", str(work / "ocr-compose.env"), "-p", self.project,
                     "-f", str(repo / "docker-compose.yml"), "-f", str(repo / "docker" / "ocr" / "compose.version.yml"),
                     "-f", str(override), "--profile", "ocr"]
        self.env = dict(base_env)
        self.env.update({k: v for k, v in env.items() if k.startswith("SHERPA_OCR_")})
        self.env.update(ctx["ocr_budget"])
        self.env.update({"SHERPA_OCR_WORLD_ROOT": str(ctx["corpus"]), "SHERPA_DERIVED_DIR": env["SHERPA_DERIVED_DIR"],
                         "SHERPA_OBSERVATION_DIR": env["SHERPA_OBSERVATION_DIR"], "SHERPA_OCR_MODEL_CACHE": str(ctx["ocr_cache"]),
                         "SHERPA_OCR_UID": str(os.getuid()), "SHERPA_OCR_GID": str(os.getgid()),
                         "POSTGRES_PASSWORD": os.environ.get("PGPASSWORD") or os.environ.get("POSTGRES_PASSWORD") or "sherpa_dev"})

    def start(self) -> str | None:
        up = sh(self.base + ["up", "-d", "--no-deps", "--no-build", "--pull", "never", "--scale", f"ocr-worker={self.n}",
                             "ocr-worker"], timeout=600, env=self.env)
        self.cids = sh(self.base + ["ps", "-aq", "ocr-worker"], env=self.env).stdout.split()
        if up.returncode or not self.cids:
            return f"OCR のワーカーを起こせませんでした: {(up.stderr or up.stdout)[-400:]}"
        return None

    def running(self) -> bool:
        out = sh(["docker", "inspect", "-f", "{{.State.Running}}", *self.cids]).stdout.split()
        return "true" in out

    def mem(self) -> int | None:
        got = probe.parse_docker_mem(sh(["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}",
                                         *self.cids], timeout=30).stdout)
        return sum(got.values()) if got else None

    def log_tail(self, lines: int = 12) -> str:
        out = sh(["docker", "logs", "--tail", str(lines), self.cids[0]]) if self.cids else None
        return (out.stdout + out.stderr)[-600:].replace("\n", " | ") if out else "(ログなし)"

    def remove(self, log: Path) -> list[str]:
        """記録を `log` に写してからコンテナを消す。残った物の一覧を返す。"""
        with contextlib.suppress(OSError):
            log.parent.mkdir(parents=True, exist_ok=True)
            done = [sh(["docker", "logs", "--tail", "400", c]) for c in self.cids]
            log.write_text("".join(f"{d.stdout}{d.stderr}\n" for d in done), encoding="utf-8")
        sh(self.base + ["down", "-t", "30", "-v", "--remove-orphans"], timeout=300, env=self.env)
        left = sh(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.project}"])
        return left.stdout.split() if left.returncode == 0 else ["(一覧を引けません)"]


def leased_jobs(dsn: str, world: str) -> int:
    """資料フォルダ `world` で今読んでいる（lease 中の）OCR の仕事の数。"""
    return int(probe.pg_dicts(dsn, "SELECT count(*) AS n FROM ocr_jobs WHERE world=%(w)s AND status='leased'", {"w": world})[0]["n"])


def es_stage_active(dsn: str, world: str) -> bool:
    """資料フォルダ `world` の動いている取り込みの回が ES の段にいるか。"""
    return bool(probe.pg_dicts(dsn, ES_STAGE_SQL, {"w": world, "steps": list(ES_STEPS)})[0]["n"])


class EsPause:
    """方式 (a) の再現: 取り込みの回が ES の段に入ったら、動いている OCR のワーカーのコンテナを `docker stop` し、出たらそのコンテナだけ
    `docker start` する。止める前に落ちていたコンテナ（OOM を含む）は起こさずに記録へ残す。
    守ること: 終わり（`close`）で必ず起こしてから返す。"""

    def __init__(self, workers: OcrWorkers, in_es, leased=lambda: 0, sec: float = 1.0):
        self.workers, self.in_es, self.leased, self.sec = workers, in_es, leased, sec
        self.paused_at: float | None = None
        self.stopped: list[str] = []
        self.spans: list[tuple[float, float]] = []
        self.errors: set[str] = set()
        self.down: dict[str, dict] = {}
        self.interrupted = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    @property
    def paused(self) -> bool:
        return self.paused_at is not None

    def tick(self) -> None:
        """① ES の段にいるかを読む ② 入っていて止めていなければ、動いているものだけ止める ③ 出ていて止めていれば起こす。"""
        busy = self.in_es()
        if busy and self.paused_at is None:
            running = self._running_cids()
            self.interrupted += int(self.leased() or 0)
            self.paused_at, self.stopped = time.monotonic(), running
            done = sh(["docker", "stop", "-t", "30", *running], timeout=120) if running else None
            if done is not None and done.returncode:
                self.errors.add(f"止められません: {(done.stderr or done.stdout)[-160:]}")
        elif not busy:
            self.resume()

    def _running_cids(self) -> list[str]:
        """動いているコンテナの ID。落ちているもの（OOMKilled・終了コード）は `down` に残す。"""
        fmt = "{{.Id}}\t{{.Name}}\t{{.State.Running}}\t{{.State.OOMKilled}}\t{{.State.ExitCode}}"
        done = sh(["docker", "inspect", "-f", fmt, *self.workers.cids])
        if done.returncode:
            self.errors.add(f"状態を読めません: {(done.stderr or done.stdout)[-160:]}")
            return list(self.workers.cids)
        running = []
        for line in done.stdout.splitlines():
            cid, name, run, oom, code = (line.split("\t") + [""] * 5)[:5]
            if run == "true":
                running.append(next((c for c in self.workers.cids if cid.startswith(c) or c.startswith(cid)), cid))
            else:
                self.down.setdefault(name.lstrip("/"), {"oom_killed": oom == "true", "exit_code": code})
        return running

    def resume(self) -> None:
        if self.paused_at is None:
            return
        done = sh(["docker", "start", *self.stopped], timeout=120) if self.stopped else None
        if done is not None and done.returncode:
            self.errors.add(f"起こせません: {(done.stderr or done.stdout)[-160:]}")
            return
        self.spans.append((self.paused_at, time.monotonic()))
        self.paused_at, self.stopped = None, []

    def stopped_sec(self, lo: float, hi: float) -> float:
        """時刻 `lo`〜`hi`（monotonic）の中で止めていた秒。"""
        spans = self.spans + ([(self.paused_at, hi)] if self.paused_at is not None else [])
        return sum(max(0.0, min(b, hi) - max(a, lo)) for a, b in spans)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:
                self.errors.add(f"{type(e).__name__}: {str(e)[:120]}")
            self._stop.wait(self.sec)

    def start(self) -> EsPause:
        self._thread.start()
        return self

    def close(self) -> dict:
        """見張りを止め、止めていれば起こし、止めた回数・合計の秒・止めで中断した仕事・止める前に落ちていたコンテナ・失敗を返す。"""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(180)
        self.resume()
        return {"spans": len(self.spans), "total_sec": sum(b - a for a, b in self.spans), "interrupted_jobs": self.interrupted,
                "down_before_stop": self.down, "errors": sorted(self.errors)}


def oom_state(names: list[str], before: dict | None = None) -> dict:
    """コンテナごとの OOMKilled・再起動の回数・動いているか（`docker inspect`）。`before` に同じ名前があれば測定中に増えた再起動の回数も。"""
    fmt = "{{.Name}}\t{{.State.OOMKilled}}\t{{.RestartCount}}\t{{.State.Running}}"
    done = sh(["docker", "inspect", "-f", fmt, *names]) if names else None
    out: dict[str, dict] = {}
    for line in (done.stdout if done else "").splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or not parts[2].isdigit():
            continue
        name, restarts = parts[0].lstrip("/"), int(parts[2])
        prev = (before or {}).get(name)
        out[name] = {"oom_killed": parts[1] == "true", "restarts": restarts, "running": parts[3] == "true",
                     "restarts_during": restarts - prev["restarts"] if prev else None}
    return out


STOP_FAILED_SQL = ("SELECT count(*) AS n FROM ocr_jobs WHERE world=%(w)s AND status='failed' "
                   "AND error_code IN ('worker_stopping','lease_expired')")


def mem_modes(ctx: dict, s, series: list, name: str) -> dict:
    """場面 `name` の VM の空きの最小・回答用に残す線を下回った秒・OCR が止まっていた秒・譲った／戻った回数・空きメモリ待ちの秒。"""
    st = probe.series_stats(series, name)
    total = st.get("vm_mem_total_bytes", {}).get("max")
    reserve = probe.reserve_bytes(total)
    avail = [(t, v) for lab, t, m, v in series if lab == name and m == "vm_mem_available_bytes" and v is not None]
    waits = [(t, v) for lab, t, m, v in series if lab == name and m == "ocr.memory_wait_workers"]
    pause = ctx.get("es_pause")
    return {"vm_avail_min": st.get("vm_mem_available_bytes", {}).get("min"), "vm_total": total, "reserve_bytes": reserve,
            "below_reserve_sec": probe.hold_sum(avail, lambda v: v < reserve) if reserve and avail else None,
            "ocr_paused_sec": pause.stopped_sec(s.t0, time.monotonic()) if pause is not None else None,
            "memory_yields": probe.counter_increase(series, name, "ocr_hb.memory_yields."),
            "memory_resumes": probe.counter_increase(series, name, "ocr_hb.memory_resumes."),
            "memory_wait_sec": probe.hold_sum(waits, float) if waits and all(v is not None for _t, v in waits) else None,
            "stop_failed_jobs": probe.pg_dicts(ctx["dsn"], STOP_FAILED_SQL, {"w": ctx["world"]})[0]["n"] if pause is not None else None}


def wait_ready(ctx: dict, sec: float) -> str | None:
    """OCR のワーカーの生存の記録がそろうまで待つ。使えない・設定が食い違う・止まった・時間切れなら理由を返す。"""
    deadline = time.monotonic() + sec
    workers = ctx["ocr_workers"]
    while time.monotonic() < deadline:
        rows = probe.pg_dicts(ctx["dsn"], "SELECT engine_profile_hash, available, unavailable_reason, status "
                                          "FROM ocr_worker_heartbeats", {})
        if any(not r["available"] for r in rows):
            reason = next(r["unavailable_reason"] for r in rows if not r["available"])
            return f"OCR のワーカーが使えないと記録しました（{reason}）: {workers.log_tail()}"
        if any(r["engine_profile_hash"] != ctx["ocr_profile"] for r in rows):
            return "OCR のワーカーと取り込みの側で OCR の設定（engine profile）が食い違います（--env の SHERPA_OCR_* を確かめる）"
        if len(rows) >= workers.n:
            return None
        if not workers.running():
            return f"OCR のワーカーが止まりました: {workers.log_tail()}"
        time.sleep(2.0)
    return f"OCR のワーカーが {sec:.0f} 秒以内にそろいませんでした: {workers.log_tail()}"


def wait_settled(ctx: dict, s, series: list, name: str) -> tuple[str, float | None]:
    """OCR の展開・読み取り・公開の待ちが無くなり、場面の OCR の語（diff は書き換えた回の語）で
    当たる数が `ocr_quiet` 秒変わらなくなるまで待つ。"""
    deadline = s.t0 + ctx["ocr_timeout"]
    metric = "search_hits.ocr_diff" if name == "diff" else "search_hits.ocr"
    idle_since = None
    while time.monotonic() < deadline:
        now = time.monotonic() - s.t0
        since = probe.last_change(series, name, metric)
        if not probe.ocr_idle(s.ocr_last):
            idle_since = None
        elif idle_since is None:
            idle_since = now
        if idle_since is not None and since is not None and now - max(since, idle_since) >= ctx["ocr_quiet"]:
            return "settled", now
        if not ctx["api"].alive():
            return "api_died", None
        pause = ctx.get("es_pause")
        if not ctx["ocr_workers"].running() and not (pause is not None and pause.paused):
            return "ocr_worker_stopped", None
        time.sleep(1.0)
    return "timeout", None


def stop_workers(ctx: dict, out: Path, problems: list) -> None:
    """① 方式 (a) の見張りを止めて起こす ② OOM を集める ③ OCR のワーカーのコンテナを消す。"""
    if ctx.get("es_pause") is not None:
        ctx["es_pause_result"] = ctx["es_pause"].close()
        problems += [f"方式 (a) の止める・起こすに失敗しました: {e}" for e in ctx["es_pause_result"]["errors"]]
        ctx["es_pause"] = None
    if "oom" not in ctx and ctx["sample"].get("docker"):
        names = [n for n in (ctx["sample"].get("vm_container"),) if n] + (ctx["ocr_workers"].cids if ctx.get("ocr_workers") else [])
        ctx["oom"] = oom_state(names, ctx.get("oom_before"))
    if ctx.get("ocr_workers") is not None:
        left = ctx["ocr_workers"].remove(out / "ocr-worker.log")
        ctx["ocr_workers"] = None
        if left:
            problems.append(f"OCR のワーカーのコンテナが残っています: {left}")


def end_problem(name: str, ended_by: str, timeout: float) -> str | None:
    """OCR の待ちが落ち着かずに終わった理由（時間切れ・停止）。落ち着いたなら None。読み損ねの数は測定値なので問題にしない。"""
    if ended_by == "settled":
        return None
    why = {"timeout": f"上限 {timeout:g} 秒で時間切れになりました", "ocr_worker_stopped": "OCR のワーカーが停止しました",
           "api_died": "API が停止しました"}.get(ended_by, ended_by)
    return f"{name}: OCR の待ちが終わる前に{why}（{ended_by}・測定は未完了）"


def summary(ctx: dict, s, series: list, name: str, t_first, ended: tuple) -> dict:
    """OCR の時刻（T_first・T_all）・仕事・読み終えてから平文の公開までの時間・ワーカーのメモリ・ES の置き場の大きさ。
    diff の T_all は、書き換えた回の資料の画像だけに描いた語で数える（全体の OCR の語は `mark_total`）。"""
    st = probe.series_stats(series, name)
    if name == "diff":
        out = probe.ocr_times(series, name, t_first, ctx["ocr_diff_expected"], ended[0], "search_hits.ocr_diff")
        out.update(term="ocr_diff", mark_total={"expected": ctx["ocr_expected"],
                                                "final_hits": st.get("search_hits.ocr", {}).get("last")})
    else:
        out = {**probe.ocr_times(series, name, t_first, ctx["ocr_expected"], ended[0]), "term": "ocr"}
    since = s.db_t0 or 0.0
    args = {"w": ctx["world"], "t": since}
    jobs = probe.pg_dicts(ctx["dsn"], "SELECT status, cache_hit, processing_ms FROM ocr_jobs "
                                      "WHERE world=%(w)s AND finished_at >= to_timestamp(%(t)s)", args)
    failed = probe.pg_dicts(ctx["dsn"], "SELECT id FROM ocr_refresh_runs WHERE world=%(w)s AND status='failed' "
                                         "AND finished_at >= to_timestamp(%(t)s)", args)
    out.update(refresh_failed=len(failed), settle_sec=ended[1], state_end={k: (s.ocr_last or {}).get(k) for k in probe.OCR_SERIES},
               jobs={"succeeded": sum(j["status"] == "succeeded" for j in jobs), "failed": sum(j["status"] == "failed" for j in jobs),
                     "cache_hits": sum(bool(j["cache_hit"]) for j in jobs),
                     "processing_ms": probe.dist(j["processing_ms"] for j in jobs)},
               publish_latency=probe.dist(lat for pub, lat in (s.publish_seen or {}).values() if pub > 0),
               worker_mem_max=st.get("ocr_worker_mem_bytes", {}).get("max"),
               es={"data_du": {"max": st.get("es_data_du_bytes", {}).get("max"), "end": st.get("es_data_du_bytes", {}).get("last")},
                   "index_max": {k[len("es_index_bytes."):]: v["max"] for k, v in st.items() if k.startswith("es_index_bytes.")}})
    return out
