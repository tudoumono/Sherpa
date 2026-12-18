"""大きさと空き（診断の 6-1〜6-8）と、2 週間残すのに要る空きの計算。
守ること: 読むだけ。コンテナを起こさない・止めない。名前・パスを出さない。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import urllib.request
from pathlib import Path

from . import common

# 測って通ったことがある大きさ（暫定。手順書の「索引の大きさの条件」の表と一緒に直す）
PROVEN_INDEX_GB, PROVEN_ES_LIMIT_MB = 2, 2594
GIB = 1024 ** 3
_UNIT = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}


def need_space(old_total: float, largest_index: float, *, backup_elsewhere: bool) -> float:
    """2 週間残すのに要る空き（§4.2 の式・増えは新しい環境の 1 割）。"""
    new_env = old_total + largest_index * 2.5 + 10 * GIB
    base = new_env * 1.1
    return base if backup_elsewhere else base + old_total + new_env


def es_memory_limit_mb(docker_mem_bytes: int | None) -> int | None:
    """新版が ES に割り当てる上限の見込み（scripts/lib/mem_budget.sh の式・余裕は最大の 1024MB で見る）。"""
    if not docker_mem_bytes:
        return None
    heap = min(max(int(docker_mem_bytes / 1048576 * 5 / 100), 512), 4096)
    return heap * 2 + 1024


def index_judge(total_bytes: float, limit_mb: int | None, n_indices: int, n_aliases: int | None) -> str:
    """索引の大きさが、測って通ったことがある大きさに収まるか。"""
    if total_bytes > PROVEN_INDEX_GB * 1e9 or (limit_mb or 0) < PROVEN_ES_LIMIT_MB:
        return common.NG
    return common.INFO if n_aliases == n_indices else common.ASK


def machine_memory() -> int | None:
    """機械のメモリ（Linux は /proc/meminfo、macOS は sysctl）。"""
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    out = (common.run(["sysctl", "-n", "hw.memsize"], 5) or "").strip()
    return int(out) if out.isdigit() else None


def _du(path: Path) -> int | None:
    if not path.is_dir():
        return None
    out = common.run(["du", "-sk", str(path)], 600)
    try:
        return int(out.split()[0]) * 1024 if out else None
    except (ValueError, IndexError):
        return None


def _free(path: Path) -> tuple[int | None, int | None]:
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize, os.stat(path).st_dev
    except OSError:
        return None, None


def volume_sizes(project: str) -> dict:
    """3 つの箱の大きさ（`docker system df` の表示から）。"""
    out = common.run(["docker", "system", "df", "-v", "--format",
                      "{{range .Volumes}}{{.Name}} {{.Size}}{{println}}{{end}}"], 120) or ""
    sizes = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        m = re.match(r"^([0-9.]+)([A-Za-z]+)$", parts[1])
        for v in ("pg", "es", "neo4j"):
            if parts[0] == f"{project}_{v}" and m:
                sizes[v] = float(m.group(1)) * _UNIT.get(m.group(2), 1)
    return sizes


def es_url(env: dict, project: str) -> str:
    """ES の宛先（設定の ES_URL ＞ 箱の公開の番号 ＞ 既定）。"""
    if env.get("ES_URL"):
        return env["ES_URL"].rstrip("/")
    port = env.get("SHERPA_ES_PORT")
    if not port:
        out = common.run(["docker", "ps", "--filter", f"label=com.docker.compose.project={project}",
                          "--filter", "label=com.docker.compose.service=elasticsearch", "--format", "{{.Ports}}"], 15) or ""
        m = re.search(r":(\d+)->9200", out)
        port = m.group(1) if m else "9200"
    return f"http://127.0.0.1:{port}"


def es_get(url: str, path: str, timeout: float = 15, body: dict | None = None):
    """ES を読む（GET か、本文つきの検索）。失敗は None。"""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url + path, data=data, method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except (OSError, ValueError):
        return None


def index_stats(url: str) -> dict | None:
    """索引の本数・合計・最大・断片・ベクトルの数・別名の数。"""
    rows = es_get(url, "/_cat/indices/sherpa-kb-*?format=json&h=index,pri.store.size,docs.count&bytes=b")
    if not isinstance(rows, list) or not rows:
        return None
    sizes = [(int(r.get("pri.store.size") or 0), int(r.get("docs.count") or 0)) for r in rows]
    big = max(sizes)
    vc = es_get(url, "/sherpa-kb-*/_count", 60, {"query": {"exists": {"field": "embedding"}}})
    al = es_get(url, "/_cat/aliases/sherpa-kb-*?format=json&h=alias")
    return {"n": len(sizes), "total": sum(s for s, _ in sizes), "max": big[0], "docs": sum(d for _, d in sizes),
            "max_docs": big[1], "vectors": (vc or {}).get("count"),
            "aliases": len({a.get("alias") for a in al}) if isinstance(al, list) else None}


def es_container(project: str) -> dict | None:
    """ES のコンテナの今のメモリの上限・止められた印・起動し直した回数・起動時刻。"""
    name = common.compose_container(project, "elasticsearch", all_states=True)
    if not name:
        return None
    out = common.run(["docker", "inspect", "--format",
                      "{{.HostConfig.Memory}} {{.State.OOMKilled}} {{.RestartCount}} {{.State.StartedAt}}", name], 15)
    parts = (out or "").split()
    if len(parts) != 4:
        return None
    return {"memory": int(parts[0]), "oom": parts[1] == "true", "restarts": int(parts[2]), "started_at": parts[3]}


def report(rep: common.Report, root: Path, env: dict, project: str, record: dict) -> None:
    """6-1〜6-8 を出し、記録に大きさを入れる。"""

    def absp(v, d: str) -> Path:
        return Path(v) if v and v.startswith("/") else root / (v or d)

    users, derived = absp(env.get("SHERPA_USERS_DIR"), "data/users"), absp(env.get("SHERPA_DERIVED_DIR"), "data/derived")
    vols = volume_sizes(project) if shutil.which("docker") else {}
    rep.put("6-1", common.INFO, "箱（DB / 索引 / グラフ）", " / ".join(common.hsize(vols.get(v)) for v in ("pg", "es", "neo4j")))
    su, sd = _du(users), _du(derived)
    rep.put("6-2", common.INFO, "個人ファイル / 派生物", f"{common.hsize(su)} / {common.hsize(sd)}")
    caches = [p for p in derived.glob("*/semantic/embed_cache*") if p.is_file()] if derived.is_dir() else []
    rep.put("6-3", common.INFO, "埋め込みのキャッシュ", f"{common.hsize(sum(p.stat().st_size for p in caches))}（{len(caches)} ファイル）")
    droot = (common.run(["docker", "info", "--format", "{{.DockerRootDir}}"], 15) or "").strip()
    fr, dev_r = _free(root)
    fd, dev_d = _free(Path(droot)) if droot else (None, None)
    same = "別" if dev_d is not None and dev_r != dev_d else "同じ"
    rep.put("6-4", common.INFO, "空き（作業フォルダ / Docker）", f"{common.hsize(fr)} / {common.hsize(fd)}（{same}ディスク）")
    url = es_url(env, project)
    stats = index_stats(url)
    largest = (stats or {}).get("max", 0)
    if len(vols) == 3:
        old_total = sum(vols.values()) + (su or 0) + (sd or 0)
        a, b = need_space(old_total, largest, backup_elsewhere=True), need_space(old_total, largest, backup_elsewhere=False)
        j = common.OK if (fr or 0) >= b else (common.ASK if (fr or 0) >= a else common.NG)
        rep.put("6-5", j, "2 週間残すのに要る空き（同じディスクの場合）",
                f"控えは別の機械 {common.hsize(a)} / 控えも同じ場所 {common.hsize(b)}（旧の合計 {common.hsize(old_total)}・大きめの見積もり）")
        record["space"] = {"old_total": old_total, "need_backup_elsewhere": a, "need_same_place": b, "free": fr}
    else:
        rep.put("6-5", common.ASK, "2 週間残すのに要る空き", "箱の大きさが取れず計算できない")
    mem = (common.run(["docker", "info", "--format", "{{.MemTotal}}"], 15) or "").strip()
    limit = es_memory_limit_mb(int(mem) if mem.isdigit() else None)
    _report_index(rep, stats, limit)
    esc = es_container(project)
    if esc:
        j = common.ASK if esc["oom"] or esc["restarts"] else common.INFO
        rep.put("6-8", j, "ES のコンテナ（今）",
                f"メモリの上限 {'無し' if not esc['memory'] else common.hsize(esc['memory'])}・メモリ不足で止められた印 "
                f"{'あり' if esc['oom'] else 'なし'}・今のコンテナを作ってから自動で起動し直した回数 {esc['restarts']}")
    else:
        rep.put("6-8", common.ASK, "ES のコンテナ（今）", "見えない")
    rep.put("6-7", common.INFO, "メモリ（機械 / Docker）/ CPU",
            f"{common.hsize(machine_memory())} / {common.hsize(int(mem) if mem.isdigit() else None)} / {os.cpu_count()}")
    record["sizes"] = {"volumes": vols, "users": su, "derived": sd, "index": stats, "es_limit_mb": limit}


def _report_index(rep: common.Report, stats: dict | None, limit: int | None) -> None:
    if not stats:
        rep.put("6-6", common.ASK, "ES の索引", "大きさが取れない")
        return
    j = index_judge(stats["total"], limit, stats["n"], stats["aliases"])
    note = "（同じ大きさの架空の資料で、移行の更新を先に確かめる）" if j == common.NG else ""
    rep.put("6-6", j, "ES の索引",
            f"{stats['n']} 本（別名 {stats['aliases'] if stats['aliases'] is not None else '不明'}）・合計 {common.hsize(stats['total'])}・"
            f"断片 {stats['docs']}・最大の資料フォルダ {common.hsize(stats['max'])}（断片 {stats['max_docs']}）・"
            f"ベクトル {stats['vectors'] if stats['vectors'] is not None else '不明'}・新版の ES の上限の見込み {limit or '不明'}MB{note}")
