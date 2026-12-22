#!/usr/bin/env python3
"""道具の HTTP の窓口（sherpa/mcp_http/）の負荷・メモリ・止め方の確かめ（Codex も実 API も使わない）。
公式 `mcp` のクライアント（streamable HTTP）で、別々の利用者の鍵を張ったセッションを同時に開き、本物の道具を順に呼ぶ。
鍵は回答の側と同じ `mcp_http_turn.open_turn` で発行し、`finish_turn` で閉じて無効にする。窓口は `mcp_http_live_check.Window` で別プロセスとして起こす。
合否（終了コード 1）は、つながらない・道具がそのほかのエラーを返す・無効にした鍵で呼べる・SIGTERM の後 30 秒で終わらない／子が残る、だけ。時間とメモリは表に出すだけ。
設計: docs/design/codex.md「MCP の道具」

実行: `make mcp-http-load`（準備: 127.0.0.1:5432 の開発用 PostgreSQL）
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import json
import os
import random
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from mcp_http_live_check import Window, _free_port, _live_dsn, LIVE_DB   # noqa: E402

LOAD_DB = "sherpa_mcp_load"
USER_PREFIX = "mcp-load-"
STOP_LIMIT_SEC = 30.0   # deploy/systemd/sherpa-mcp.service の TimeoutStopSec
CHILD_GRACE_SEC = 2.0
CATEGORIES = ("ok", "busy", "pool_failed", "timeout", "other", "connect")
LABELS = {"ok": "成功", "busy": "混雑", "pool_failed": "プールの失敗", "timeout": "時間切れ",
          "other": "そのほかのエラー", "connect": "つながらない"}
_TEXT_EXT = {".md", ".txt", ".cbl", ".cob", ".cpy", ".jcl", ".sql", ".pc", ".c", ".h", ".java", ".py", ".cs"}
_JA_RE = re.compile(r"[぀-ヿ一-鿿]{2,6}")
_ASCII_RE = re.compile(r"^[A-Z][A-Z0-9-]{2,}$")


# ---------------------------------------------------------------------------
# 専用のデータベースと鍵
# ---------------------------------------------------------------------------

def _dsn(db: str = LOAD_DB) -> str:
    return _live_dsn().replace(f"dbname={LIVE_DB}", f"dbname={db}")


def _ensure_db() -> None:
    """専用のデータベースを（無ければ）作る。ほかのデータベースには触らない。"""
    import psycopg
    with psycopg.connect(_dsn("postgres"), autocommit=True, connect_timeout=5) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (LOAD_DB,)).fetchone():
            c.execute(f'CREATE DATABASE "{LOAD_DB}"')


def _purge_keys() -> int:
    """この確かめが発行した鍵の行を消す（専用のデータベースの中だけ）。"""
    from sherpa.store.db import _connect
    with _connect() as c:
        return c.execute("DELETE FROM mcp_keys WHERE user_id LIKE %s", (USER_PREFIX + "%",)).rowcount


def _open_keys(n: int, round_no: int, world: str, root: Path, workdir: Path) -> list:
    """別々の利用者の鍵を n 本、回答の側と同じ `open_turn` で発行する。戻りはターンの状態（`finish_turn` に渡す）。"""
    from sherpa import scope_sel, worlds
    from sherpa.providers.codex import mcp_http_turn
    sts = []
    for i in range(n):
        home = workdir / f"home-{round_no}-{i}"
        home.mkdir(parents=True, exist_ok=True)
        st = SimpleNamespace(codex_home=home, _mcp_http=None, turn_uid=f"load-{round_no}-{i}", sp=scope_sel.ALL,
                             _ask_disabled=False, _layer=None, _rules=None, _mcp_budget_env={},
                             _wall_clock_state={"hit": False}, _wall_clock_limit_s=600, uid=f"{USER_PREFIX}u{i}",
                             popen_env={})
        with worlds.pin_world_root(world, root):
            mcp_http_turn.open_turn(SimpleNamespace(world=world, conversation_id=None), st)
        sts.append(st)
    return sts


def _close_keys(sts: list) -> list[str]:
    """閉じる口で文脈を捨て、鍵を無効にする（`finish_turn`）。戻りは無効にした鍵（値は表示しない）。"""
    from sherpa.providers.codex import mcp_http_turn
    keys = [st._mcp_http.key for st in sts]
    for st in sts:
        mcp_http_turn.finish_turn(st)
    return keys


# ---------------------------------------------------------------------------
# 呼び出しの並び（資料フォルダの中身から作る）
# ---------------------------------------------------------------------------

def _plan(root: Path, backends: bool, seed: int = 7) -> list[tuple[str, dict]]:
    """道具と引数の並び。種類を順にまわして混ぜる。同じ道具・同じ引数は 2 度出さない（重複の検出に当てない）。"""
    rels, ja = [], collections.Counter()
    for dirpath, dirnames, files in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for f in sorted(files):
            p = Path(dirpath) / f
            if f.startswith(".") or p.suffix.lower() not in _TEXT_EXT:
                continue
            rels.append(p.relative_to(root).as_posix())
            if p.suffix.lower() == ".md" and sum(ja.values()) < 50000:
                ja.update(_JA_RE.findall(p.read_text(encoding="utf-8", errors="replace")[:4096]))
    rnd = random.Random(seed)
    ascii_words = sorted({Path(r).stem for r in rels if _ASCII_RE.match(Path(r).stem)})
    ascii_words = rnd.sample(ascii_words, min(8, len(ascii_words)))
    ja_words = [w for w, _ in sorted(ja.items(), key=lambda kv: (-kv[1], kv[0]))[:8]]
    docs = rnd.sample(rels, min(40, len(rels)))
    folders = sorted({str(Path(r).parent.as_posix()) for r in rels if "/" in r})[:12]
    exts = sorted({Path(r).suffix.lower() for r in rels})
    kinds = [
        [("ripgrep_search", {"query": w}) for w in ascii_words],
        [("ripgrep_search", {"query": w}) for w in ja_words],
        [("read_doc", {"doc_id": d}) for d in docs],
        [("folder_tree", {"path_prefix": f}) for f in [""] + folders],
        [("list_docs", {"limit": 20, "offset": k * 20}) for k in range(max(1, min(10, len(rels) // 20)))],
        [("glob_search", {"pattern": f"*{e}"}) for e in exts],
    ]
    if backends:
        kinds += [[("es_search", {"query": w}) for w in ja_words],
                  [("graph_neighbors", {"name": w}) for w in ascii_words]]
    seq = []
    while any(kinds):
        for k in kinds:
            if k:
                seq.append(k.pop(0))
    return seq


# ---------------------------------------------------------------------------
# 負荷（公式 mcp のクライアント）
# ---------------------------------------------------------------------------

def _classify(res) -> tuple[str, str]:
    """道具の結果の区分と、そのほかのエラーなら短い理由。"""
    from sherpa.mcp_http import limits
    text = res.content[0].text if getattr(res, "content", None) else ""
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    if getattr(res, "is_error", False):
        code = str(body.get("error") or "")
        cat = {limits.BUSY_ERROR: "busy", limits.POOL_FAILED_ERROR: "pool_failed",
               "tool_deadline_exceeded": "timeout"}.get(code, "other")
        return cat, ("" if cat != "other" else (code or text[:120]))
    return ("timeout" if body.get("deadline_exceeded") is True else "ok"), ""


async def _session(port: int, key: str, calls: list, out: list) -> None:
    """1 本のセッションで `calls` を順に呼び、(道具, 秒, 区分, 理由) を `out` に足す。"""
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    try:
        client = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, trust_env=False,
                                    timeout=httpx2.Timeout(30.0, read=120.0))
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                for name, args in calls:
                    t = time.perf_counter()
                    try:
                        cat, why = _classify(await s.call_tool(name, args))
                    except Exception as e:   # 呼び出しごとの失敗（窓口が止まった・読み取りの時間切れなど）
                        cat = "timeout" if "timeout" in type(e).__name__.lower() else "other"
                        why = f"{type(e).__name__}: {str(e)[:120]}"
                    out.append((name, time.perf_counter() - t, cat, why))
    except BaseException as e:
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        out.append(("(connect)", 0.0, "connect", f"{type(e).__name__}: {str(e)[:160]}"))


def _run_load(port: int, keys: list[str], plan: list, calls: int, out: list | None = None) -> list:
    """鍵ごとに 1 本のセッションを同時に張り、それぞれ `calls` 回呼ぶ。`out` を渡すと結果をそこへ順に足す。"""
    out = [] if out is None else out

    async def go():
        await asyncio.gather(*[_session(port, k, plan[i:i + calls], out) for i, k in enumerate(keys)])
        return out
    return asyncio.run(go())


def _still_callable(port: int, keys: list[str]) -> int:
    """無効にした鍵のうち、まだつながって道具を呼べたものの数。"""
    async def one(k):
        out: list = []
        await _session(port, k, [("folder_tree", {"path_prefix": ""})], out)
        return any(c == "ok" for _, _, c, _ in out)

    async def go():
        return sum(await asyncio.gather(*[one(k) for k in keys]))
    return asyncio.run(go())


def _stats(recs: list) -> dict:
    times = sorted(t for name, t, cat, _ in recs if name != "(connect)")
    cats = collections.Counter(c for _, _, c, _ in recs)

    def pct(p):
        return round(times[min(len(times) - 1, int(p * len(times)))] * 1000, 1) if times else None
    return {"calls": len(times), "p50_ms": pct(0.50), "p95_ms": pct(0.95),
            "max_ms": round(times[-1] * 1000, 1) if times else None,
            "categories": {k: cats.get(k, 0) for k in CATEGORIES},
            "other_examples": sorted({w for _, _, c, w in recs if c in ("other", "connect") and w})[:3]}


# ---------------------------------------------------------------------------
# メモリ（ps）と止め方
# ---------------------------------------------------------------------------

def _group(pgid: int) -> tuple[int, int]:
    """プロセスグループの (RSS の合計 KB, プロセスの数)。"""
    out = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,rss="], capture_output=True, text=True, check=False).stdout
    rows = [line.split() for line in out.splitlines()]
    mine = [int(r[2]) for r in rows if len(r) == 3 and r[1] == str(pgid)]
    return sum(mine), len(mine)


class _Peak:
    """負荷の間、プロセスグループの RSS の合計と数の最大を 0.2 秒ごとに取る。"""

    def __init__(self, pgid: int):
        self.pgid, self.rss, self.procs = pgid, 0, 0
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)

    def _loop(self):
        while not self._stop.is_set():
            rss, n = _group(self.pgid)
            self.rss, self.procs = max(self.rss, rss), max(self.procs, n)
            self._stop.wait(0.2)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join(5)


def _stop_check(window: Window, port: int, sts: list, plan: list) -> dict:
    """負荷の最中に窓口の親だけへ SIGTERM を送り、親が終わるまでの秒数と、子の残りを測る。"""
    keys = [st._mcp_http.key for st in sts]
    calls = max(1, len(plan) - len(keys))
    recs: list = []
    t = threading.Thread(target=_run_load, args=(port, keys, plan, calls, recs), daemon=True)
    t.start()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and len(recs) < len(keys):
        time.sleep(0.02)   # 守ること: 道具が走っている間に送る
    before, done = _group(window.pgid)[1], len(recs)
    sent = time.monotonic()
    os.kill(window.proc.pid, signal.SIGTERM)
    exited = None
    while time.monotonic() - sent < STOP_LIMIT_SEC:
        if window.proc.poll() is not None:
            exited = time.monotonic() - sent
            break
        time.sleep(0.05)
    at_exit = _group(window.pgid)[1]
    time.sleep(CHILD_GRACE_SEC)
    left = _group(window.pgid)[1]
    t.join(30)
    return {"procs_before": before, "exit_sec": None if exited is None else round(exited, 2),
            "left_at_exit": at_exit, "left_after_grace": left, "grace_sec": CHILD_GRACE_SEC,
            "limit_sec": STOP_LIMIT_SEC, "calls_planned": calls * len(keys), "calls_done_before_signal": done,
            "categories_after_signal": dict(collections.Counter(c for _, _, c, _ in recs[done:]))}


# ---------------------------------------------------------------------------
# 本体
# ---------------------------------------------------------------------------

def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="道具の HTTP の窓口の負荷・メモリ・止め方の確かめ")
    ap.add_argument("--concurrency", default="1,4,8,16", help="同時のセッションの数（カンマ区切り）")
    ap.add_argument("--calls", type=int, default=10, help="1 本のセッションが順に呼ぶ回数")
    ap.add_argument("--world-dir", default=None, help="資料フォルダの木（既定 fixtures/corpus/v1）")
    ap.add_argument("--with-es-neo4j", action="store_true", help="ES・Neo4j が要る道具も混ぜる")
    ap.add_argument("--minutes", type=float, default=0.5, help="長く動かす形のラウンドを繰り返す分数（0 で省く）")
    ap.add_argument("--settle", type=float, default=5.0, help="負荷の後に RSS を取るまで置く秒数")
    ap.add_argument("--json", default=None, help="結果を JSON で書くパス")
    return ap.parse_args()


def _mb(kb: int) -> str:
    return f"{kb / 1024:.0f}MB"


def _row(label: str, s: dict) -> str:
    c = s["categories"]
    return (f"{label:>6} {s['calls']:>6} {s['p50_ms'] or 0:>8} {s['p95_ms'] or 0:>8} {s['max_ms'] or 0:>8}  "
            + " ".join(f"{c[k]:>5}" for k in CATEGORIES))


def _round(window: Window, port: int, n: int, no: int, cfg: dict, problems: list) -> dict:
    """鍵を n 本発行 → 同時に呼ぶ → 鍵を無効にする → 無効にした鍵で呼べないかを見る、を 1 回。"""
    sts = _open_keys(n, no, cfg["world"], cfg["root"], cfg["workdir"])
    try:
        with _Peak(window.pgid) as peak:
            recs = _run_load(port, [st._mcp_http.key for st in sts], cfg["plan"], cfg["calls"])
    finally:
        keys = _close_keys(sts)
    still = _still_callable(port, keys)
    s = _stats(recs)
    s.update(sessions=n, peak_rss_kb=peak.rss, peak_procs=peak.procs, revoked_still_callable=still)
    if s["categories"]["connect"]:
        problems.append(f"ラウンド {no}: 鍵つきでつながらないセッション {s['categories']['connect']} 本 {s['other_examples']}")
    if s["categories"]["other"]:
        problems.append(f"ラウンド {no}: そのほかのエラー {s['categories']['other']} 件 {s['other_examples']}")
    if still:
        problems.append(f"ラウンド {no}: 無効にした鍵 {still} 本でまだ呼べました")
    return s


def _phases(window: Window, port: int, cfg: dict, args, problems: list) -> dict:
    """同時の数ごとの負荷 → 長く動かす形 → 置いた後の RSS → 止め方、を順に流して結果を返す。"""
    res: dict = {"start": dict(zip(("rss_kb", "procs"), _group(window.pgid)))}
    levels = [int(x) for x in args.concurrency.split(",") if x.strip()]
    print("\n== 同時の数ごと（1 回の呼び出しの時間 ms・結果の区分ごとの件数） ==")
    print(f"{'同時':>6} {'回数':>6} {'p50':>8} {'p95':>8} {'最大':>8}  " + " ".join(f"{LABELS[k]}" for k in CATEGORIES))
    res["levels"], no = [], 0
    for n in levels:
        no += 1
        s = _round(window, port, n, no, cfg, problems)
        res["levels"].append(s)
        print(_row(str(n), s) + f"  ピーク RSS {_mb(s['peak_rss_kb'])}・プロセス {s['peak_procs']}")
    res["soak"] = []
    if args.minutes > 0:
        n = max(levels)
        print(f"\n== 長く動かす形（{args.minutes} 分・同時 {n}・ラウンドごとに 鍵の発行→負荷→無効化） ==")
        print("ラウンド 経過秒  RSS(後)  子の数  回数   p50    p95    最大  エラー  無効の鍵で呼べた")
        end, t0 = time.monotonic() + args.minutes * 60, time.monotonic()
        while time.monotonic() < end:
            no += 1
            s = _round(window, port, n, no, cfg, problems)
            rss, procs = _group(window.pgid)
            s.update(elapsed_sec=round(time.monotonic() - t0, 1), rss_after_kb=rss, children_after=procs - 1)
            res["soak"].append(s)
            errs = sum(v for k, v in s["categories"].items() if k != "ok")
            print(f"{no:>8} {s['elapsed_sec']:>6} {_mb(rss):>8} {procs - 1:>6} {s['calls']:>5} {s['p50_ms'] or 0:>6} "
                  f"{s['p95_ms'] or 0:>6} {s['max_ms'] or 0:>6} {errs:>6} {s['revoked_still_callable']:>6}")
    time.sleep(args.settle)
    res["after"] = dict(zip(("rss_kb", "procs"), _group(window.pgid)), settle_sec=args.settle)
    print("\n== 止め方（負荷の最中に窓口の親へ SIGTERM） ==")
    sts = _open_keys(max(levels), no + 1, cfg["world"], cfg["root"], cfg["workdir"])
    stop = _stop_check(window, port, sts, cfg["plan"])
    try:
        _close_keys(sts)
    except Exception:
        pass   # 窓口は止まっている（鍵は終わりにまとめて消す）
    res["stop"] = stop
    if stop["exit_sec"] is None:
        problems.append(f"SIGTERM の後 {STOP_LIMIT_SEC:.0f} 秒たっても窓口の親が終わりませんでした")
    if stop["left_after_grace"]:
        problems.append(f"窓口の親が終わった {CHILD_GRACE_SEC:.0f} 秒後もプロセスが {stop['left_after_grace']} 個残っています")
    return res


def _summary(res: dict) -> None:
    peak = max([s["peak_rss_kb"] for s in res["levels"] + res["soak"]] or [0])
    print("\n== メモリ（窓口のプロセスグループの RSS の合計） ==")
    print(f"起動直後 {_mb(res['start']['rss_kb'])}（{res['start']['procs']} 個）・負荷の最中の最大 {_mb(peak)}・"
          f"負荷の後 {res['after']['settle_sec']:.0f} 秒 {_mb(res['after']['rss_kb'])}（{res['after']['procs']} 個）")
    st = res["stop"]
    print(f"止め方: 送る前のプロセス {st['procs_before']} 個・親が終わるまで {st['exit_sec']} 秒（上限 {st['limit_sec']:.0f} 秒）・"
          f"親が終わった時点の残り {st['left_at_exit']} 個・{st['grace_sec']:.0f} 秒後の残り {st['left_after_grace']} 個・"
          f"呼び出し {st['calls_planned']} 件の予定のうち送る前に終わった {st['calls_done_before_signal']} 件・"
          f"送った後の区分 {st['categories_after_signal']}")


def main() -> int:
    args = _args()
    root = Path(args.world_dir).resolve() if args.world_dir else ROOT / "fixtures" / "corpus" / "v1"
    if not root.is_dir():
        print(f"[NG ] 資料フォルダがありません: {root}")
        return 1
    world = "v1" if args.world_dir is None else "loadcheck"
    _ensure_db()
    port = _free_port()
    os.environ.update({"SHERPA_PG_DSN": _dsn(), "SHERPA_MCP_HTTP_PORT": str(port)})
    from sherpa.mcp_http import limits
    from sherpa.store import db
    db.init_schema()
    problems: list[str] = []
    res: dict = {}
    with tempfile.TemporaryDirectory(prefix="mcp-http-load-") as tmp:
        workdir = Path(tmp)
        os.environ["SHERPA_USERS_DIR"] = str(workdir / "users")
        plan = _plan(root, args.with_es_neo4j)
        calls = min(args.calls, max(1, len(plan) - max(int(x) for x in args.concurrency.split(","))))
        print(f"資料フォルダ {root}（world={world}）・呼び出しの並び {len(plan)} 件・1 セッション {calls} 回・"
              f"同時の上限 {limits.max_inflight()}・プール {limits.pool_size()}・rg {limits.rg_max()}・DB {LOAD_DB}")
        cfg = {"world": world, "root": root, "workdir": workdir, "plan": plan, "calls": calls}
        _purge_keys()
        window = Window(port, workdir)
        try:
            why = window.start()
            if why:
                problems.append(f"窓口を起こせませんでした: {why}")
            else:
                res = _phases(window, port, cfg, args, problems)
                _summary(res)
        finally:
            stopped = window.stop()
            purged = _purge_keys()
        if not stopped:
            problems.append("終わりに窓口のプロセスグループを止めきれませんでした")
    res.update(problems=problems, purged_keys=purged, root=str(root), world=world, calls_per_session=calls)
    if args.json:
        Path(args.json).write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n片付け: 窓口を止めた={'はい' if stopped else 'いいえ'}・鍵の行を消した {purged} 件")
    print("\n" + ("NG:\n  " + "\n  ".join(problems) if problems else "NG なし（時間とメモリの数字は合否にしない）"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
