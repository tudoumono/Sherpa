"""取り込みの測定（`scripts/bench/ingest_load_check.py`）の測る部分: ps・空きメモリ・コンテナのメモリ・ディスク・ES・Neo4j・OCR の進み具合の読み取りと、
一定間隔の標本取り、小さな段の時間（取り込みの記録から）、結果の表。ストアには読むだけ（消すのは `neo4j_delete`・`es_delete_world` を呼んだときだけ）。
設計: docs/design/operations.md「取り込み前のディスク容量の見積もり」「取り込みの負荷の測定」
"""
from __future__ import annotations

import base64
import glob
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import answer_load_check as alc

ES_URL = (os.environ.get("ES_URL") or f"http://localhost:{os.environ.get('SHERPA_ES_PORT') or '9200'}").rstrip("/")
NEO4J_HTTP = f"http://localhost:{os.environ.get('SHERPA_NEO4J_HTTP_PORT') or '7474'}"
NEO4J_AUTH = (os.environ.get("NEO4J_USER", "neo4j"), os.environ.get("NEO4J_PASSWORD", "sherpa_dev"))
_UNITS = {"b": 1, "kb": 1000, "kib": 1024, "mb": 1000 ** 2, "mib": 1024 ** 2, "gb": 1000 ** 3, "gib": 1024 ** 3,
          "tb": 1000 ** 4, "tib": 1024 ** 4}
ROLE_LABELS = {"worker": "ワーカー", "children": "子", "api": "API"}
DISK_LABELS = {"derived": "派生物", "embed_cache": "埋め込みキャッシュ（派生物の内）", "es_store": "ES の索引",
               "observations": "OCR 観測", "logs": "記録", "tmp": "一時", "pg_db": "専用 DB"}
# 内訳に必ず出す小さな段（鍵・表の見出し・取り込みの記録の名前。None は段 office_md の時間）
SUBSTAGES = (("convert", "変換", None), ("graph_defs", "グラフの定義", "ソースを解析しています"),
             ("graph_links", "グラフの関係", "ソース同士の関係を結んでいます"),
             ("graph_mentions", "言及", "資料の言及を突き合わせています"), ("ledger_rows", "台帳の行", "台帳の行を作っています"),
             ("ledger_write", "台帳の下書き", "台帳の下書きを書いています"), ("neo4j_load", "Neo4j", "Neo4j に反映しています"),
             ("embed_vectors", "ES の埋め込み", "埋め込みを取っています"),
             ("embed_cache", "キャッシュの整理", "埋め込みのキャッシュを整理しています"),
             ("es_bulk", "bulk", "全文索引に書き込んでいます"), ("es_compact", "詰める", "検索の索引を詰めています"),
             ("es_swap", "付け替え", "全文索引を確定し、付け替えています"),
             ("fill_vectors", "ベクトルの足し直し", "ベクトルを足し直しています"),
             ("ocr_routes", "OCR の振り分け", "OCR の対象を決めています"), ("publish", "公開", "読める写しを公開しています"))
_SUBSTAGE_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) \S+ \S+: 取り込みの進み具合: (.+?) "
                            r"(を始めます|が終わりました|が途中で止まりました)")
# OCR の仕事が残っている（進められる）条件。`sherpa/store/ocr_jobs.py` の `_progressable_work` と同じ意味
_OCR_LEFT = ("(({a}status='queued' AND {a}attempts<{a}max_attempts) OR ({a}status='leased' AND {a}lease_expires_at IS NOT NULL "
             "AND ({a}attempts<{a}max_attempts OR {a}lease_expires_at>now())))")
OCR_STATE_SQL = f"""WITH j AS (
  SELECT count(*) FILTER (WHERE {_OCR_LEFT.format(a="")}) AS reading_jobs,
         count(DISTINCT source_rel_path) FILTER (WHERE {_OCR_LEFT.format(a="")}) AS reading_documents,
         count(*) FILTER (WHERE status='succeeded') AS jobs_succeeded, count(*) FILTER (WHERE status='failed') AS jobs_failed,
         count(*) FILTER (WHERE cache_hit) AS cache_hits, count(processing_ms) AS timed_jobs,
         coalesce(sum(processing_ms), 0) AS processing_ms_sum
  FROM ocr_jobs WHERE world=%(w)s),
d AS (
  SELECT count(*) AS documents,
         count(*) FILTER (WHERE doc.published_seq IS DISTINCT FROM doc.change_seq AND NOT EXISTS (
           SELECT 1 FROM ocr_jobs AS x WHERE x.world=doc.world AND x.source_rel_path=doc.source_rel_path
           AND x.engine_profile_hash=doc.engine_profile_hash AND {_OCR_LEFT.format(a="x.")})) AS awaiting_publication,
         count(*) FILTER (WHERE doc.published_seq = doc.change_seq) AS published_docs,
         coalesce(sum(doc.failed_inputs), 0) AS failed_inputs
  FROM ocr_documents AS doc WHERE doc.world=%(w)s)
SELECT extract(epoch FROM now()) AS now, j.*, d.*,
  (SELECT count(*) FROM ocr_refresh_runs WHERE world=%(w)s AND status IN ('queued','leased')) AS refresh_active
FROM j, d"""
# 公開済みの文書ごとの、公開の時刻と、その公開に入った仕事を読み終えた時刻（読んだ仕事が無ければ NULL）
OCR_PUBLISHED_SQL = (
    "SELECT doc.source_rel_path, doc.published_hash, extract(epoch FROM doc.published_at) AS published, "
    "extract(epoch FROM (SELECT max(job.finished_at) FROM ocr_jobs AS job WHERE job.world=doc.world "
    "AND job.source_rel_path=doc.source_rel_path AND job.source_content_hash=doc.source_content_hash "
    "AND job.engine_profile_hash=doc.engine_profile_hash AND job.status='succeeded')) AS read_done "
    "FROM ocr_documents AS doc WHERE doc.world=%(w)s AND doc.published_hash IS NOT NULL AND doc.published_seq = doc.change_seq")
OCR_BUSY = ("refresh_active", "reading_jobs", "awaiting_publication")
OCR_SERIES = ("reading_jobs", "reading_documents", "awaiting_publication", "published_docs", "jobs_succeeded", "jobs_failed",
              "cache_hits", "timed_jobs", "processing_ms_sum", "refresh_active")


# ---------------------------------------------------------------------------
# 純粋な部分（読み取りの形・集計・表）
# ---------------------------------------------------------------------------

def parse_vm_stat(text: str) -> int | None:
    """macOS の `vm_stat` から空き（free＋inactive＋speculative のページ）をバイトで返す。読めなければ None。"""
    m = re.search(r"page size of (\d+) bytes", text)
    if not m:
        return None
    pages = {k.strip().lower(): int(v) for k, v in re.findall(r"^Pages ([a-z ]+):\s+(\d+)\.", text, re.M)}
    if "free" not in pages:
        return None
    return int(m.group(1)) * (pages["free"] + pages.get("inactive", 0) + pages.get("speculative", 0))


def parse_meminfo(text: str) -> int | None:
    """Linux の `/proc/meminfo` の MemAvailable をバイトで返す。無ければ None。"""
    m = re.search(r"^MemAvailable:\s+(\d+) kB", text, re.M)
    return int(m.group(1)) * 1024 if m else None


def meminfo_bytes(text: str, key: str) -> int | None:
    """`/proc/meminfo` の項目 `key`（MemAvailable・MemTotal など）をバイトで返す。無ければ None。"""
    m = re.search(rf"^{re.escape(key)}:\s+(\d+) kB", text or "", re.M)
    return int(m.group(1)) * 1024 if m else None


def reserve_bytes(total: int | None) -> int | None:
    """回答用に残す線（全体の 1 割か 1.5GB の大きい方・`sherpa/ingest/mem_guard.py` の `free_floor_bytes` と同じ式）。"""
    return max(int(total * 0.10), int(1.5 * 1024 ** 3)) if total else None


def hold_sum(points: list[tuple[float, float]], weight) -> float:
    """標本 (秒, 値) を次の標本まで続いたとみなし、`weight(値)`×その秒を足す（最後の標本は 0 秒）。"""
    pts = sorted(points)
    return sum(weight(v) * (pts[i + 1][0] - t) for i, (t, v) in enumerate(pts[:-1]))


def counter_increase(series: list[tuple], label: str, prefix: str) -> int | None:
    """`prefix` で始まる項目（ワーカーごとの累積の数）が場面 `label` の間に増えた分の合計。項目が無ければ None。
    数は 0 から数え始め、前より減ったら起こし直しとみなして新しい値を足す。"""
    prev: dict[str, int] = {}
    total, seen = 0, False
    for lab, _t, metric, value in series:
        if not metric.startswith(prefix) or value is None:
            continue
        before = prev.get(metric, 0)
        if lab == label:
            seen = True
            total += value - before if value >= before else value
        prev[metric] = value
    return total if seen else None


def parse_size(text: str) -> int | None:
    """`1.5GiB`・`249.1MiB`・`5.7kb`・`12b` のような大きさをバイトにする。読めなければ None。"""
    m = re.fullmatch(r"\s*([0-9.]+)\s*([A-Za-z]+)\s*", text or "")
    if not m or m.group(2).lower() not in _UNITS:
        return None
    return int(float(m.group(1)) * _UNITS[m.group(2).lower()])


def parse_docker_mem(text: str) -> dict[str, int]:
    """`docker stats --no-stream --format '{{.Name}}\\t{{.MemUsage}}'` の出力を {名前: 使っているバイト} にする。"""
    out = {}
    for line in text.splitlines():
        name, _, usage = line.partition("\t")
        size = parse_size(usage.split("/")[0])
        if name.strip() and size is not None:
            out[name.strip()] = size
    return out


LOAD_WORLD_RE = re.compile(r"(?:ingest-load|answer-eval|search-eval)-[0-9a-f]{8}")


def require_load_world(world) -> str:
    """測定用の資料フォルダの名前（`ingest-load-`・回答と検索の評価の `answer-eval-`・`search-eval-` に 16 進 8 桁）でなければ止める。消す処理はすべてこれを通す。"""
    if not isinstance(world, str) or not LOAD_WORLD_RE.fullmatch(world):
        raise ValueError(f"測定用の資料フォルダの名前ではありません: {world!r}")
    return world


def index_prefix(world: str) -> str:
    """`sherpa/es/base.py::_index` と同じ形の索引名の頭（ハッシュの手前まで）。"""
    slug = re.sub(r"[^a-z0-9._-]", "-", world.lower())[:40].strip("-._") or "w"
    return f"sherpa-kb-{slug}-"


class Tracker:
    """ps の標本から、区分（worker・children・api）ごとの RSS の合計の最大と、プロセスごとの最大を覚える。"""

    def __init__(self):
        self.procs: dict[tuple[int, str], dict] = {}

    def add(self, rows: list[dict], roots: set[int], api: int | None) -> dict[str, int]:
        parent = {r["pid"]: r["ppid"] for r in rows}
        now = {"worker": 0, "children": 0, "api": 0, "procs": 0}
        for r in rows:
            role = _role(r, parent, roots, api)
            if role is None:
                continue
            now[role] += r["rss_kb"]
            now["procs"] += role != "api"
            slot = self.procs.setdefault((r["pid"], r["started"]), {"comm": os.path.basename(r["comm"]) or "?",
                                                                    "role": role, "max_rss_kb": 0})
            slot["max_rss_kb"] = max(slot["max_rss_kb"], r["rss_kb"])
        return now

    def top(self, n: int = 8) -> list[dict]:
        rows = sorted(self.procs.values(), key=lambda v: -v["max_rss_kb"])
        return [dict(v) for v in rows[:n]]

    def by_comm(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for v in self.procs.values():
            slot = out.setdefault(v["comm"], {"procs": 0, "max_rss_kb": 0})
            slot["procs"] += 1
            slot["max_rss_kb"] = max(slot["max_rss_kb"], v["max_rss_kb"])
        return dict(sorted(out.items(), key=lambda kv: -kv[1]["max_rss_kb"]))


def _role(r: dict, parent: dict, roots: set[int], api: int | None) -> str | None:
    pid = r["pid"]
    if pid == api:
        return "api"
    if pid in roots:
        return "worker"
    if r["pgid"] in roots:
        return "children"
    seen, p = set(), parent.get(pid)
    while p and p not in seen:
        if p in roots:
            return "children"
        seen.add(p)
        p = parent.get(p)
    return None


def series_stats(series: list[tuple], label: str) -> dict[str, dict]:
    """(場面, 秒, 項目, 値) の並びから、場面 `label` の項目ごとの最大・最小・最後を出す。"""
    out: dict[str, dict] = {}
    for lab, _t, metric, value in series:
        if lab != label or value is None:
            continue
        s = out.setdefault(metric, {"max": value, "min": value, "last": value, "n": 0})
        s["max"], s["min"], s["last"], s["n"] = max(s["max"], value), min(s["min"], value), value, s["n"] + 1
    return out


def first_time(series: list[tuple], label: str, metric: str, at_least: int) -> float | None:
    """場面 `label` で、項目 `metric` が初めて `at_least` 以上になった秒。"""
    for lab, t, m, value in series:
        if lab == label and m == metric and value is not None and value >= at_least:
            return t
    return None


def last_change(series: list[tuple], label: str, metric: str) -> float | None:
    """場面 `label` で、項目 `metric` の値が最後に変わった秒（最初の標本も変わったとみなす）。標本が無ければ None。"""
    out, prev = None, object()
    for lab, t, m, value in series:
        if lab == label and m == metric and value is not None and value != prev:
            out, prev = t, value
    return out


def dist(values) -> dict:
    """件数・中央・90%・最大（最も近い順位で取る）。値が無ければ件数 0 だけ。"""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return {"n": 0}
    pick = lambda q: vals[min(len(vals) - 1, max(0, -(-len(vals) * q // 100) - 1))]   # noqa: E731
    return {"n": len(vals), "median": pick(50), "p90": pick(90), "max": vals[-1]}


def ocr_idle(state: dict | None) -> bool:
    """OCR の展開・読み取り・公開の待ちが全部 0 か。"""
    return bool(state) and not any(state.get(k) for k in OCR_BUSY)


def ocr_times(series: list[tuple], label: str, t_first: float | None, expected: int | None, ended_by: str,
              metric: str = "search_hits.ocr") -> dict:
    """OCR の語で当たる資料の数の系列（`metric`）から、T_first の時点の数・最後の数・T_all を出す。
    T_all は、落ち着いて終えたなら最後の数（期待から読み損ねを除いた数）に、そうでなければ期待の数に届いた秒。"""
    hits = [(t, v) for lab, t, m, v in series if lab == label and m == metric and v is not None]
    final = hits[-1][1] if hits else None
    at_first = None
    if t_first is not None:
        before = [v for t, v in hits if t <= t_first]
        at_first = before[-1] if before else 0
    target = final if ended_by == "settled" else expected
    t_all = next((t for t, v in hits if target and v >= target), None)
    unread = expected - final if expected is not None and final is not None else None
    return {"expected": expected, "t_first_sec": t_first, "hits_at_t_first": at_first, "final_hits": final,
            "target": target, "t_all_sec": t_all, "unread": unread, "ended_by": ended_by}


def parse_substages(lines, t_from: float, t_to: float) -> dict[str, dict]:
    """取り込みの記録の行から、時刻 `t_from`〜`t_to`（エポック秒）の小さな段ごとの合計の秒と回数を、始まった順に返す。"""
    started: dict[str, float] = {}
    out: dict[str, dict] = {}
    for line in lines:
        m = _SUBSTAGE_LINE.match(line)
        if not m:
            continue
        t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S,%f").timestamp()
        if not t_from <= t <= t_to:
            continue
        label, what = m.group(2), m.group(3)
        if what == "を始めます":
            started[label] = t
            out.setdefault(label, {"sec": 0.0, "n": 0, "first": t})
        elif label in started:
            slot = out.setdefault(label, {"sec": 0.0, "n": 0, "first": started[label]})
            slot["sec"] += t - started.pop(label)
            slot["n"] += 1
    return {k: {"sec": round(v["sec"], 3), "n": v["n"]} for k, v in sorted(out.items(), key=lambda kv: kv[1]["first"])}


def substage_table(found: dict[str, dict], stages: dict) -> dict:
    """内訳の表: `SUBSTAGES` の鍵ごとの秒（取れなければ None）・取れなかった見出し・そのほかに記録にあった段。"""
    labels = {label for _k, _h, label in SUBSTAGES}
    wanted = {k: (stages.get("office_md") if label is None else (found.get(label) or {}).get("sec"))
              for k, _h, label in SUBSTAGES}
    missing = [h for k, h, _label in SUBSTAGES if wanted[k] is None]
    return {"wanted": wanted, "missing": missing, "others": {k: v for k, v in found.items() if k not in labels}}


def _mb(b) -> str:
    return "-" if b is None else f"{b / 1024 / 1024:,.0f}"


def _sec(v) -> str:
    return "-" if v is None else f"{v:,.1f}"


def render_table(meta: dict, scenarios: list[dict], problems: list[str], mem: dict | None = None) -> str:
    """測った値を Markdown の表にする。`mem` は測定の終わりの OOM（`oom`）と方式 (a) の止め方（`es_pause`）。"""
    out = ["## 取り込みの測定", ""] + [f"- {k}: {v}" for k, v in meta.items()]
    out += ["", "### 時間（秒）", "",
            "| 場面 | 結果 | 全体 | 拾うまで | 実行 | ワーカーの終了まで | 最初に検索で当たる | 全件が当たる |",
            "|---|---|---:|---:|---:|---:|---:|---:|"]
    for s in scenarios:
        t, q = s["times"], s["search"]
        out.append(f"| {s['scenario']} | {s['status']} | {_sec(t.get('total_sec'))} | {_sec(t.get('claim_sec'))} | "
                   f"{_sec(t.get('run_sec'))} | {_sec(t.get('worker_exit_sec'))} | {_sec(q.get('first_hit_sec'))} | "
                   f"{_sec(q.get('all_hit_sec'))} |")
    stages = sorted({k for s in scenarios for k in s["stages"]}, key=lambda k: min(
        (s["stages_order"].index(k) for s in scenarios if k in s["stages_order"]), default=99))
    if stages:
        out += ["", "### 段ごとの時間（秒・取り込みの回の記録）", "", "| 場面 | " + " | ".join(stages) + " |",
                "|---|" + "---:|" * len(stages)]
        out += [f"| {s['scenario']} | " + " | ".join(_sec(s["stages"].get(k)) for k in stages) + " |" for s in scenarios]
    out += ["", "### メモリ（MB）", "",
            "| 場面 | ワーカー＋子の合計の最大 | 子の合計の最大 | 1 プロセスの最大 | API の最大 | ホストの空きの最小 |",
            "|---|---:|---:|---|---:|---:|"]
    for s in scenarios:
        m = s["memory"]
        top = next((t for t in m["top_procs"] if t["role"] != "api"), None)
        one = f"{_mb(top['max_rss_kb'] * 1024)}（{top['comm']}・{ROLE_LABELS.get(top['role'], top['role'])}）" if top else "-"
        out.append(f"| {s['scenario']} | {_mb(m['worker_tree_max_kb'] * 1024)} | {_mb(m['children_max_kb'] * 1024)} | "
                   f"{one} | {_mb(m['api_max_kb'] * 1024)} | {_mb(m['host_avail_min'])} |")
    names = sorted({k for s in scenarios for k in s["docker"]})
    if names:
        out += ["", "### コンテナのメモリの最大（MB・共有のコンテナはほかの作業の分も入る）", "",
                "| 場面 | " + " | ".join(names) + " |", "|---|" + "---:|" * len(names)]
        out += [f"| {s['scenario']} | " + " | ".join(_mb(s["docker"].get(n)) for n in names) + " |" for s in scenarios]
    disks = sorted({k for s in scenarios for k in s["disk"]})
    out += ["", "### ディスク（MB・最大／終了時）", "", "| 場面 | " + " | ".join(DISK_LABELS.get(d, d) for d in disks) + " |", "|---|" + "---|" * len(disks)]
    out += [f"| {s['scenario']} | " + " | ".join(
        f"{_mb(s['disk'].get(d, {}).get('max'))}／{_mb(s['disk'].get(d, {}).get('end'))}" for d in disks) + " |" for s in scenarios]
    out += ["", "### 結果の完全性", "",
            "| 場面 | 台帳の資料 | ES の文書 | ES の資料（別の数） | 既知の語で当たる資料／期待 | 更新の語で当たる資料／期待 | グラフのノード |",
            "|---|---:|---:|---:|---|---|---:|"]
    for s in scenarios:
        c = s["completeness"]
        out.append(f"| {s['scenario']} | {c.get('documents')} | {c.get('es_docs')} | {c.get('es_distinct_docs')} | "
                   f"{c.get('mark_docs')}／{c.get('mark_expected')} | {c.get('diff_docs')}／{c.get('diff_expected')} | "
                   f"{c.get('neo4j_nodes')} |")
    flagged = [f"- {s['scenario']} の取り込みの注記（理由ごとの件数）: {json.dumps(s['run_flags'], ensure_ascii=False)}"
               for s in scenarios if s.get("run_flags")]
    out += [""] + flagged if flagged else []
    out += render_substages(scenarios) + render_ocr(scenarios) + render_mem_modes(scenarios, mem or {})
    out += ["", "問題: なし" if not problems else "問題:\n" + "\n".join(f"- {p}" for p in problems)]
    return "\n".join(out) + "\n"


def render_substages(scenarios: list[dict]) -> list[str]:
    """小さな段ごとの時間の表（取り込みの記録の行から・取れなかった段の一覧つき）。"""
    rows = [s for s in scenarios if s.get("substages")]
    if not rows:
        return []
    out = ["", "### 内訳（秒・小さな段ごと・取り込みの回の記録から）", "",
           "| 場面 | " + " | ".join(h for _k, h, _l in SUBSTAGES) + " |", "|---|" + "---:|" * len(SUBSTAGES)]
    out += [f"| {s['scenario']} | " + " | ".join(_sec(s["substages"]["wanted"].get(k)) for k, _h, _l in SUBSTAGES) + " |"
            for s in rows]
    for s in rows:
        sub = s["substages"]
        if sub["missing"]:
            out.append(f"- {s['scenario']} で取れない段（この回の記録に無い＝動かなかったか段の記録が無い）: {'・'.join(sub['missing'])}")
        if sub["others"]:
            out.append(f"- {s['scenario']} のそのほかの段: "
                       + "・".join(f"{k} {_sec(v['sec'])}（{v['n']} 回）" for k, v in sub["others"].items()))
    return out


def render_ocr(scenarios: list[dict]) -> list[str]:
    """OCR を動かした測定の表（T_first・T_all・仕事・読み終えてから平文の公開までの時間・メモリ）。"""
    rows = [s for s in scenarios if s.get("ocr")]
    if not rows:
        return []
    out = ["", "### OCR（秒・t0＝取り込みを頼んだ時刻）", "",
           "| 場面 | 終わり方 | T_first | その時の OCR の語の資料 | T_all | OCR の語の資料／期待 | 読み損ね | 仕事 成功／失敗／取り置き |"
           " 処理 ms 中央／90%／最大 | 読み終えてから公開まで 秒 中央／90%／最大 | ワーカーのメモリの最大 MB |",
           "|---|---|---:|---:|---:|---|---:|---|---|---|---:|"]
    for s in rows:
        o, j = s["ocr"], s["ocr"]["jobs"]
        pm, lat = j["processing_ms"], o["publish_latency"]
        out.append(f"| {s['scenario']} | {o['ended_by']} | {_sec(o['t_first_sec'])} | {o['hits_at_t_first']} | "
                   f"{_sec(o['t_all_sec'])} | {o['final_hits']}／{o['expected']} | {o['unread']} | "
                   f"{j['succeeded']}／{j['failed']}／{j['cache_hits']} | {pm.get('median', '-')}／{pm.get('p90', '-')}／"
                   f"{pm.get('max', '-')} | {_sec(lat.get('median'))}／{_sec(lat.get('p90'))}／"
                   f"{_sec(lat.get('max'))} | {_mb(o['worker_mem_max'])} |")
    for s in rows:
        if s["ocr"].get("mark_total"):
            mt = s["ocr"]["mark_total"]
            out.append(f"- {s['scenario']} の T_all・OCR の語の資料・読み損ねは、書き換えた資料の画像だけに描いた回の語で数えた"
                       f"（全体の OCR の語の資料 {mt['final_hits']}／{mt['expected']}）")
        es = s["ocr"]["es"]
        out.append(f"- {s['scenario']} の ES のデータの置き場（MB・最大／終了時）: du {_mb(es['data_du']['max'])}／"
                   f"{_mb(es['data_du']['end'])}・索引ごとの最大 "
                   + ("・".join(f"{k} {_mb(v)}" for k, v in es["index_max"].items()) or "-"))
    out.append("- 読み終えてから公開までは、文書の公開の時刻と、その公開に入った仕事の最後の終わりの時刻の差。取り込みを頼む前に公開済みだった文書と、"
               "読む仕事の無い文書は数えない。OCR の語の資料の数は grep 用の平文（本文の行）で数える")
    return out


def _n(v) -> str:
    return "なし" if v is None else str(v)


def render_mem_modes(scenarios: list[dict], mem: dict) -> list[str]:
    """VM の空き・回答用に残す線を下回った時間・OCR が止まっていた時間・譲った／戻った回数・空きメモリ待ちと、測定の終わりの OOM の表。"""
    rows = [s for s in scenarios if s.get("mem_modes")]
    if not rows and not mem.get("oom"):
        return []
    out = ["", "### メモリの取り合い（VM の空き・OCR の譲り方・OOM）", "",
           "| 場面 | VM の空きの最小 MB | VM の全体 MB | 回答用に残す線 MB | 線を下回った秒 | OCR が止まっていた秒 | 譲った回数 |"
           " 戻った回数 | 空きメモリ待ちの秒（ワーカー秒） |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for s in rows:
        m = s["mem_modes"]
        out.append(f"| {s['scenario']} | {_mb(m['vm_avail_min'])} | {_mb(m['vm_total'])} | {_mb(m['reserve_bytes'])} | "
                   f"{_sec(m['below_reserve_sec'])} | {_sec(m['ocr_paused_sec'])} | {_n(m['memory_yields'])} | "
                   f"{_n(m['memory_resumes'])} | {'なし' if m['memory_wait_sec'] is None else _sec(m['memory_wait_sec'])} |")
    oom = mem.get("oom") or {}
    out.append("- OOM（測定の終わりの docker inspect）: " + ("・".join(
        f"{name} OOMKilled {v['oom_killed']}・再起動 {v['restarts']} 回"
        + ("" if v.get("restarts_during") is None else f"（測定中 +{v['restarts_during']}）")
        + ("・動いている" if v["running"] else "・止まっている") for name, v in oom.items()) or "取れませんでした"))
    pause = mem.get("es_pause")
    if pause:
        down = pause.get("down_before_stop") or {}
        failed = next((s["mem_modes"].get("stop_failed_jobs") for s in reversed(rows)
                       if s["mem_modes"].get("stop_failed_jobs") is not None), None)
        out.append(f"- 方式 (a)（ES の段の間は OCR のワーカーのコンテナを止める）: 止めた回数 {pause['spans']}・合計 {_sec(pause['total_sec'])} 秒"
                   f"・止めで中断した仕事 {_n(pause.get('interrupted_jobs'))}・止めのせいで失敗に確定した仕事 {_n(failed)}"
                   + ("・止める前に落ちていた " + "・".join(f"{k}（OOMKilled {v['oom_killed']}・終了コード {v['exit_code']}）"
                                                          for k, v in down.items()) if down else "")
                   + (f"・失敗 {'・'.join(pause['errors'])}" if pause["errors"] else ""))
    if pause:
        out.append("- 止めのせいで失敗に確定した仕事は最後の場面の終わりの数。後の場面で書き換えた文書の失敗の行は製品が消すので数えない")
    out.append("- 線を下回った秒・空きメモリ待ちの秒は、標本の値が次の標本まで続いたとみなして足した値（誤差は標本の間隔まで）")
    return out


# ---------------------------------------------------------------------------
# 読み取り（ホスト・コンテナ・ディスク・ES・Neo4j）
# ---------------------------------------------------------------------------

def host_available() -> int | None:
    """ホストの空きメモリ（macOS は vm_stat、Linux は MemAvailable）。取れなければ None。"""
    try:
        if os.path.exists("/proc/meminfo"):
            return parse_meminfo(Path("/proc/meminfo").read_text())
        return parse_vm_stat(subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=10).stdout)
    except (OSError, subprocess.SubprocessError):
        return None


def docker_mem() -> dict[str, int]:
    try:
        out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}"],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return parse_docker_mem(out)


def du_bytes(path: Path) -> int | None:
    """木の使っている大きさ（`du -sk`・ハードリンクは 1 回）。無ければ 0、測れなければ None。"""
    if not path.exists():
        return 0
    try:
        out = subprocess.run(["du", "-sk", str(path)], capture_output=True, text=True, timeout=600).stdout
        return int(out.split()[0]) * 1024
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def glob_bytes(pattern: str) -> int:
    total = 0
    for p in glob.glob(pattern):
        try:
            total += os.stat(p).st_blocks * 512
        except OSError:
            pass
    return total


def es_req(method: str, path: str, body=None, timeout: float = 30):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(ES_URL + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def es_indices(prefix: str) -> list[dict]:
    """`prefix` で始まる物理索引の {index, bytes, docs}。無ければ空。"""
    rows = es_req("GET", f"/_cat/indices/{prefix}*?format=json&bytes=b&h=index,store.size,docs.count&expand_wildcards=all")
    return [{"index": r["index"], "bytes": int(r.get("store.size") or 0), "docs": int(r.get("docs.count") or 0)} for r in rows]


def es_alias(prefix: str) -> str | None:
    """`prefix` で始まる別名（検索が見る名前）。まだ無ければ None。"""
    rows = es_req("GET", f"/_cat/aliases/{prefix}*?format=json&h=alias")
    return rows[0]["alias"] if rows else None


def _phrase(term: str) -> dict:
    return {"multi_match": {"query": term, "type": "phrase", "fields": ["text", "labels", "region_context"]}}


def es_distinct(alias: str, term: str | None = None) -> int:
    """別名の中で、`term` を含む（無ければ全部の）文書の `doc_id` の別の数（近似・4 万まで正確）。"""
    body = {"size": 0, "track_total_hits": False,
            "aggs": {"d": {"cardinality": {"field": "doc_id", "precision_threshold": 40000}}}}
    if term:
        body["query"] = _phrase(term)
    return int(es_req("POST", f"/{alias}/_search", body)["aggregations"]["d"]["value"])


def ocr_text_distinct(root, term: str) -> int:
    """grep 用の OCR の平文の木で、本文の行（見出しを除く）に `term` を含む平文の数（文書の数）。"""
    n = 0
    for path in sorted(Path(root).rglob("*.ocr.md")) if Path(root).is_dir() else ():
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            continue
        n += any(term in line for line in lines if not line.startswith("#"))
    return n


def es_distinct_exact(alias: str, term: str | None = None) -> int:
    """`es_distinct` の正確な版（composite で全部たどる）。"""
    total, after = 0, None
    while True:
        comp = {"size": 10000, "sources": [{"d": {"terms": {"field": "doc_id"}}}]}
        if after:
            comp["after"] = after
        body = {"size": 0, "track_total_hits": False, "aggs": {"c": {"composite": comp}}}
        if term:
            body["query"] = _phrase(term)
        agg = es_req("POST", f"/{alias}/_search", body, timeout=120)["aggregations"]["c"]
        total += len(agg["buckets"])
        after = agg.get("after_key")
        if not after or not agg["buckets"]:
            return total


def es_count(alias: str) -> int:
    return int(es_req("GET", f"/{alias}/_count")["count"])


def es_fs_available() -> int | None:
    try:
        nodes = es_req("GET", "/_nodes/stats/fs")["nodes"]
        return sum(int(n["fs"]["total"]["available_in_bytes"]) for n in nodes.values())
    except (OSError, ValueError, KeyError, urllib.error.URLError):
        return None


def es_kb_indices() -> dict[str, int]:
    """全部の `sherpa-kb-*` の物理索引と文書数（ほかの資料フォルダに触れていないかの照合用）。"""
    rows = es_req("GET", "/_cat/indices/sherpa-kb-*?format=json&h=index,docs.count&expand_wildcards=all")
    return {r["index"]: int(r.get("docs.count") or 0) for r in rows}


def es_world_indices(world: str) -> list[str]:
    """測定用の資料フォルダ `world` の索引（`sherpa/es/base.py::_index` の名前と、その世代 `-g<数字>`）の名前。"""
    base = index_prefix(require_load_world(world)) + hashlib.sha1(world.encode("utf-8")).hexdigest()[:10]
    return [r["index"] for r in es_indices(base) if re.fullmatch(re.escape(base) + r"(-g\d+)?", r["index"])]


def es_delete_world(world: str) -> list[str]:
    """`es_world_indices` の索引だけを消す。"""
    names = es_world_indices(world)
    for name in names:
        es_req("DELETE", "/" + name)
    return names


def es_container() -> str | None:
    """ES_URL のポートを 9200 へ出している docker のコンテナの名前。見つからなければ None。"""
    port = re.search(r":(\d+)$", ES_URL)
    try:
        out = subprocess.run(["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"], capture_output=True, text=True,
                             timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    want = f":{port.group(1) if port else '9200'}->9200/tcp"
    return next((line.split("\t")[0] for line in out.splitlines() if want in line), None)


def vm_container() -> str | None:
    """VM の空きを読むコンテナ（ES のコンテナ。ポートで決まらなければ名前に elasticsearch を含む動いているもの）。"""
    name = es_container()
    if name:
        return name
    try:
        out = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return next((n for n in out.split() if "elasticsearch" in n), None)


def vm_meminfo(container: str | None) -> tuple[int | None, int | None]:
    """VM（コンテナ `container` の中、無ければこの機械）の `/proc/meminfo` の (MemAvailable, MemTotal)。読めなければ None。"""
    if container is None and not os.path.exists("/proc/meminfo"):
        return None, None
    text = in_es_host(container, ["cat", "/proc/meminfo"], timeout=30) or ""
    return meminfo_bytes(text, "MemAvailable"), meminfo_bytes(text, "MemTotal")


def es_data_path() -> str | None:
    """ES のデータの置き場（1 つ目のノードの最初の data の path）。"""
    try:
        nodes = es_req("GET", "/_nodes/stats/fs")["nodes"]
        return next(iter(nodes.values()))["fs"]["data"][0]["path"]
    except (OSError, ValueError, KeyError, IndexError, StopIteration, urllib.error.URLError):
        return None


def in_es_host(container: str | None, argv: list[str], timeout: float = 300) -> str | None:
    """ES の置き場の見えるところ（docker のコンテナの中か、このマシン）でコマンドを流し、標準出力を返す。流せなければ None。"""
    cmd = ["docker", "exec", container, *argv] if container else argv
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def du_kb_many(container: str | None, paths: list[str]) -> dict[str, int] | None:
    """`du -sk` を 1 回で流す（ハードリンクは先に出た path の側で 1 回だけ数える）。{path: KB}。"""
    out = in_es_host(container, ["du", "-sk", *paths])
    if out is None:
        return None
    return {line.split("\t", 1)[1]: int(line.split("\t", 1)[0]) for line in out.splitlines() if "\t" in line}


def pg_dicts(dsn: str, sql: str, params: dict) -> list[dict]:
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(dsn, connect_timeout=5, row_factory=dict_row) as c:
        return c.execute(sql, params).fetchall()


def ocr_state(dsn: str, world: str) -> tuple[dict, list[dict]]:
    """OCR の進み具合の数（`OCR_STATE_SQL`）と、公開済みの文書（公開のハッシュ・公開の時刻・読み終えた時刻）。"""
    state = pg_dicts(dsn, OCR_STATE_SQL, {"w": world})[0]
    state = {k: (float(v) if k == "now" and v is not None else v) for k, v in state.items()}
    return state, pg_dicts(dsn, OCR_PUBLISHED_SQL, {"w": world})


def ocr_heartbeats(dsn: str) -> list[dict]:
    """生存の記録が新しい（記録の間隔の 3 倍以内）OCR のワーカーの worker_id と metadata。"""
    return pg_dicts(dsn, "SELECT worker_id, metadata FROM ocr_worker_heartbeats "
                         "WHERE last_seen_at >= now() - interval '45 seconds' ORDER BY worker_id", {})


def neo4j_query(statement: str, params: dict | None = None) -> list[list]:
    body = json.dumps({"statements": [{"statement": statement, "parameters": params or {}}]}).encode("utf-8")
    token = base64.b64encode(f"{NEO4J_AUTH[0]}:{NEO4J_AUTH[1]}".encode()).decode()
    req = urllib.request.Request(NEO4J_HTTP + "/db/neo4j/tx/commit", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Basic {token}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        res = json.loads(r.read())
    if res.get("errors"):
        raise RuntimeError(f"Neo4j: {res['errors'][0].get('message', '')[:200]}")
    return [row["row"] for row in res["results"][0]["data"]]


def neo4j_count(world: str) -> int:
    return int(neo4j_query("MATCH (n) WHERE n.world_id = $w RETURN count(n)", {"w": world})[0][0])


def neo4j_world_counts() -> dict[str, int]:
    rows = neo4j_query("MATCH (n) WHERE n.world_id IS NOT NULL RETURN n.world_id, count(n)")
    return {str(w): int(c) for w, c in rows}


def neo4j_delete(world: str) -> int:
    """`world_id` が `world` のノードを 1 万件ずつ消す。消した数を返す。"""
    require_load_world(world)
    total = 0
    while True:
        n = int(neo4j_query("MATCH (n) WHERE n.world_id = $w WITH n LIMIT 10000 DETACH DELETE n RETURN count(*)",
                            {"w": world})[0][0])
        total += n
        if n == 0:
            return total


# ---------------------------------------------------------------------------
# 標本取り（場面ごと）
# ---------------------------------------------------------------------------

class Sampler:
    """場面の間、ps と空きメモリ（`ps_sec`）・コンテナ（`docker_sec`）・ディスク（`disk_sec`）・検索で当たる数（`search_sec`）を取る。"""

    def __init__(self, label: str, ctx: dict, series: list):
        self.label, self.ctx, self.series = label, ctx, series
        self.tracker = Tracker()
        self.peak = {"worker": 0, "children": 0, "api": 0, "tree": 0}
        self._stop = threading.Event()
        self.t0 = time.monotonic()
        self.wall_t0 = time.time()
        self.ocr_last: dict | None = None
        self.db_t0: float | None = None
        self.publish_seen: dict[tuple, tuple[float, float]] | None = None
        self._baseline: set = set()
        loops = [(self._ps, ctx["ps_sec"]), (self._disk, ctx["disk_sec"]), (self._search, ctx["search_sec"])]
        if ctx.get("docker"):
            loops.append((self._docker, ctx["docker_sec"]))
        if "vm_container" in ctx:
            loops.append((self._vm_mem, ctx["docker_sec"]))
        if ctx.get("ocr"):
            loops += [(self._ocr, ctx["ocr_sec"]), (self._ocr_mem, ctx["ocr_sec"]), (self._ocr_hb, ctx["ocr_sec"])]
        self._threads = [threading.Thread(target=self._loop, args=(fn, sec), daemon=True) for fn, sec in loops]

    def put(self, metric: str, value, t: float | None = None) -> None:
        self.series.append((self.label, round(time.monotonic() - self.t0, 1) if t is None else t, metric, value))

    def _loop(self, fn, sec: float) -> None:
        while True:
            try:
                fn()
            except Exception as e:
                self.ctx.setdefault("probe_errors", set()).add(f"{fn.__name__}: {type(e).__name__}: {str(e)[:120]}")
            if self._stop.wait(sec):
                return

    def _ps(self) -> None:
        rows = alc.parse_ps(alc._ps(alc.PS_FIELDS))
        now = self.tracker.add(rows, set(self.ctx["worker_pids"]), self.ctx.get("api_pid"))
        for k in ("worker", "children", "api"):
            self.peak[k] = max(self.peak[k], now[k])
        self.peak["tree"] = max(self.peak["tree"], now["worker"] + now["children"])
        self.put("rss_kb.worker_tree", now["worker"] + now["children"])
        self.put("rss_kb.children", now["children"])
        self.put("rss_kb.api", now["api"])
        self.put("procs.worker_tree", now["procs"])
        self.put("host_avail_bytes", host_available())

    def _docker(self) -> None:
        for name, b in docker_mem().items():
            self.put(f"docker_mem_bytes.{name}", b)

    def _disk(self) -> None:
        for name, fn in self.ctx["disk_probes"].items():
            self.put(f"disk_bytes.{name}", fn())
        self.put("es_fs_avail_bytes", es_fs_available())
        if self.ctx.get("ocr"):
            for r in es_indices(self.ctx["es_prefix"]):
                self.put(f"es_index_bytes.{r['index']}", r["bytes"])
            path = self.ctx.get("es_data_path")
            du = du_kb_many(self.ctx.get("es_container"), [path]) if path else None
            self.put("es_data_du_bytes", du[path] * 1024 if du and path in du else None)

    def _ocr(self) -> None:
        """OCR の進み具合と、新しく公開された文書の（公開の秒, 読み終えてから公開までの秒）
        （最初の標本で公開済みの文書と、読む仕事の無い文書は数えない）。"""
        state, published = ocr_state(self.ctx["dsn"], self.ctx["world"])
        if self.db_t0 is None:
            self.db_t0 = state["now"] - (time.monotonic() - self.t0)
        for k in OCR_SERIES:
            self.put(f"ocr.{k}", state.get(k))
        self.ocr_last = state
        rows = {(r["source_rel_path"], r["published_hash"]): r for r in published}
        if self.publish_seen is None:
            self.publish_seen = {}
            self._baseline = set(rows)
            return
        for key, r in rows.items():
            if key in self.publish_seen or key in self._baseline or r["published"] is None or r["read_done"] is None:
                continue
            self.publish_seen[key] = (float(r["published"]) - self.db_t0, float(r["published"]) - float(r["read_done"]))

    def _ocr_mem(self) -> None:
        self.put("ocr_worker_mem_bytes", self.ctx["ocr_mem"]())

    def _vm_mem(self) -> None:
        avail, total = vm_meminfo(self.ctx["vm_container"])
        t = round(time.monotonic() - self.t0, 1)
        self.put("vm_mem_available_bytes", avail, t)
        self.put("vm_mem_total_bytes", total, t)

    def _ocr_hb(self) -> None:
        """空きメモリ待ちのワーカーの数と、ワーカーごとの譲った・戻った回数（古いコードで項目が無ければ記録しない）。"""
        rows = [(r["worker_id"], r["metadata"] or {}) for r in ocr_heartbeats(self.ctx["dsn"])]
        t = round(time.monotonic() - self.t0, 1)
        waits = [bool(m["memory_wait"]) for _w, m in rows if "memory_wait" in m]
        self.put("ocr.memory_wait_workers", sum(waits) if waits or not rows else None, t)
        for wid, m in rows:
            for key in ("memory_yields", "memory_resumes"):
                if isinstance(m.get(key), int):
                    self.put(f"ocr_hb.{key}.{wid}", m[key], t)

    def _search(self) -> None:
        """同じ回の質問は、回の頭の同じ時刻で記録する。"""
        t = round(time.monotonic() - self.t0, 1)
        alias = es_alias(self.ctx["es_prefix"])
        ocr_root = self.ctx.get("ocr_text_root")
        for name, term in self.ctx["search_terms"].items():
            if ocr_root is not None and name in ("ocr", "ocr_diff"):    # OCR の文字は grep 用の平文にだけ入る
                self.put(f"search_hits.{name}", ocr_text_distinct(ocr_root, term), t)
            else:
                self.put(f"search_hits.{name}", es_distinct(alias, term) if alias else 0, t)

    def __enter__(self):
        for t in self._threads:
            t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        for t in self._threads:
            t.join(660)
        last = (self._ps, self._disk, self._search) + ((self._ocr,) if self.ctx.get("ocr") else ())
        for fn in last:   # 終わった時点の値を必ず 1 回取る
            try:
                fn()
            except Exception as e:
                self.ctx.setdefault("probe_errors", set()).add(f"{fn.__name__}: {type(e).__name__}: {str(e)[:120]}")
