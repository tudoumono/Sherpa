"""運用アシスタント用のサーバー診断。パス・コマンド・SQL はモデルから受け取らない。"""
from __future__ import annotations

import os
import platform
import re
import shutil
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import psycopg

from . import app_version, connectivity_tools, log_setup, ops_resources, store
from .providers.codex import sandbox, tool_checks, tool_env
from .store.db import _connect

SOURCES = {"server", "processes", "database", "errors", "tools", "tool_probe", "mcp_probe"}
_ERROR_TYPES = {
    "時間切れ": (b"timeout", b"timed out"),
    "メモリ不足": (b"out of memory", b"memoryerror", b"oom-kill"),
    "容量不足": (b"no space left on device",),
    "接続拒否": (b"connection refused",),
    "権限不足": (b"permission denied", b"operation not permitted"),
    "ブラウザ終了": (b"target closed", b"failed to launch"),
    "デプロイなし": (b"deploymentnotfound",),
    "名前解決": (b"name or service not known", b"getaddrinfo failed"),
    "レート制限": (b"ratelimiterror", b"too many requests"),
}


def _number(path):
    try:
        value = path.read_text().strip()
        return int(value) if value.isdecimal() else None
    except (OSError, ValueError):
        return None


def _server():
    system = platform.system()
    data = {"os": system, "version": app_version.current(), "cpu_count": os.cpu_count(),
            "root_user": os.geteuid() == 0 if hasattr(os, "geteuid") else None}
    for key, target in (("temp", tempfile.gettempdir()), ("runtime", log_setup.run_dir()), ("shared_memory", "/dev/shm")):
        try:
            size = shutil.disk_usage(target)
            data[key] = {"free_bytes": size.free, "total_bytes": size.total,
                         "writable": os.access(target, os.W_OK | os.X_OK)}
        except OSError:
            data[key] = None
    if system == "Linux":
        data["max_user_namespaces"] = _number(Path("/proc/sys/user/max_user_namespaces"))
        data["unprivileged_userns_clone"] = _number(Path("/proc/sys/kernel/unprivileged_userns_clone"))
        data["apparmor_restrict_userns"] = _number(Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns"))
        group = Path("/sys/fs/cgroup")
        data["cgroup_root"] = {name: _number(group / name) for name in
                               ("memory.current", "memory.max", "pids.current", "pids.max")}
        try:
            events = dict(line.split() for line in (group / "memory.events").read_text().splitlines())
            data["cgroup_root"]["oom_kill_total"] = int(events["oom_kill"])
        except (KeyError, OSError, ValueError):
            pass
    return data


def _errors():
    """固定ログの末尾だけを分類し、本文・任意の識別子は返さない。"""
    path = log_setup.run_dir() / "errors.log"
    limit = 256 * 1024
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if path.is_symlink():
        return {"error": "エラーログが通常ファイルではありません"}
    with open(path, "rb", opener=lambda p, _: os.open(p, flags)) as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            return {"error": "エラーログが通常ファイルではありません"}
        f.seek(max(0, info.st_size - limit))
        lines = f.read(limit).lower().splitlines()
    counts = {key: sum(any(word in line for word in words) for line in lines)
              for key, words in _ERROR_TYPES.items()}
    return {"matching_lines": counts, "lines": len(lines), "partial": info.st_size > limit,
            "modified": datetime.fromtimestamp(info.st_mtime, UTC).isoformat(),
            "note": "現行ログ末尾の分類別一致行数。発生回数ではなく、同じ行の重複や未分類もある。"}


def _database():
    with _connect(connect_timeout=3, options="-c default_transaction_read_only=on -c statement_timeout=3000") as conn:
        return dict(conn.execute("""
            SELECT count(*) AS connections,
                   count(*) FILTER (WHERE state='active') AS active,
                   count(*) FILTER (WHERE wait_event_type='Lock') AS lock_waits,
                   count(*) FILTER (WHERE state='idle in transaction') AS idle_in_transaction,
                   max(extract(epoch FROM now()-query_start)::int) FILTER (WHERE state='active') AS longest_active_seconds,
                   current_setting('max_connections')::int AS cluster_max_connections
            FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()
        """).fetchone())


def _processes():
    snap = ops_resources.snapshot()
    rows = sorted(snap["processes"], key=lambda p: p.get("memory_used") or 0, reverse=True)
    return {"at": snap["at"], "workers": snap["workers"], "app": snap["app"],
            "server": snap["server"], "largest": rows[:12], "count": len(rows),
            "note": "Slouch 配下で確認できたプロセスのみ。取得できない環境では空になる。"}


def _tools(settings):
    env = sandbox.tool_environment()
    disabled = tool_env.disabled_names(settings)
    rows = []
    for row in env.rows():
        item = {k: row[k] for k in ("id", "installed", "available", "detail")}
        item["enabled"] = item["id"] not in disabled
        if not item["enabled"]:
            item.update(available=False, detail="管理者が無効にしています")
        if re.fullmatch(r"\d+(?:\.\d+){1,3}", row.get("version") or ""):
            item["version"] = row["version"]
        rows.append(item)
    return {"tools": rows, "managed_codex": bool(tool_env.managed_codex()), "node": bool(env.node),
            "managed_executable_chromium": bool(env.chrome),
            "headless_shell": bool(env.chrome and env.chrome.name in ("chrome-headless-shell", "headless_shell"))}


class Diagnostics:
    """1 回の調査内で、同じ試験の再実行と不要な負荷を避ける。"""

    def __init__(self, actor):
        self.actor = actor
        self.probes = {}

    def read(self, spec):
        source = spec["read"]
        try:
            if source in ("tool_probe", "mcp_probe"):
                return self._probe(source, spec.get("tool"))
            if source == "tools":
                return _tools(store.get_system_settings())
            return {"server": _server, "errors": _errors, "database": _database, "processes": _processes}[source]()
        except (OSError, RuntimeError, ValueError, psycopg.Error):
            return {"error": "診断情報を取得できません。未確認として扱ってください。"}

    def _probe(self, source, tool):
        if source == "mcp_probe":
            tool = "tools_list"
        elif not isinstance(tool, str) or tool not in tool_env.LABELS:
            return {"error": "一覧の追加ツールを指定してください"}
        if tool in self.probes:
            return self.probes[tool]
        if len(self.probes) >= 2:
            return {"error": "今回の実測は2種類までです"}
        self.probes[tool] = {"error": "実測を完了できませんでした"}
        store.audit(self.actor, "admin.ops.probe", "connectivity", tool)
        if source == "mcp_probe":
            row = connectivity_tools.run_server_checks(False, uid=self.actor, ids=[tool], total_timeout_s=20)[0]
            result = {k: row.get(k) for k in ("id", "status", "failed_stage", "elapsed_ms")}
        else:
            result = tool_checks.probe([tool], settings=store.get_system_settings())[0]
        self.probes[tool] = result
        return result
