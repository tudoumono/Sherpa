"""ページの OCR の通しの確かめ（`scripts/bench/ocr_page_live_check.py`）の、隔離・片付け・前提の確かめ・区分。Docker と DB は呼ばない。"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import signal
import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "bench" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


M = _load("ocr_page_live_check")


def _docker(monkeypatch, answers: dict | None = None) -> list[list[str]]:
    """`docker` などの外のコマンドを呼ばずに記録する。`answers` は「コマンドに含まれる語 → (終了コード, stdout, stderr)」。"""
    seen: list[list[str]] = []

    def fake(cmd, *, timeout=120, env=None):
        seen.append(list(cmd))
        for word, (code, out, err) in (answers or {}).items():
            if word in cmd:
                return subprocess.CompletedProcess(cmd, code, out, err)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(M, "_run", fake)
    return seen


def test_worker_project_reuses_the_dev_network_and_down_takes_no_wide_flags(tmp_path, monkeypatch):
    seen = _docker(monkeypatch)
    monkeypatch.setattr(M, "_budget", lambda: {})
    worker = M.ContainerWorker(tmp_path, {"cache": tmp_path / "models", "network": "dev_ocr-internal"})
    override = json.loads((tmp_path / "compose.override.json").read_text(encoding="utf-8"))
    assert all(net == {"external": True, "name": "dev_ocr-internal"} for net in override["networks"].values())
    assert set(override["networks"]) == {"ocr-internal", "default"}
    service = override["services"]["ocr-worker"]
    assert (service["pull_policy"], service["restart"], service["environment"]) == ("never", "no", {"PGDATABASE": M.CHECK_DB})
    assert service["volumes"] == [{"type": "bind", "source": str(M.ROOT / "sherpa"), "target": "/app/sherpa", "read_only": True}]
    assert worker.base[worker.base.index("-p") + 1] == M.PROJECT
    assert (tmp_path / "compose.env").read_text(encoding="utf-8") == ""

    worker.start()
    assert worker.remove() == []
    up = next(cmd for cmd in seen if "up" in cmd)
    assert {"--no-deps", "--no-build"} <= set(up) and up[up.index("--pull") + 1] == "never"
    down = next(cmd for cmd in seen if "down" in cmd)
    assert not {"-v", "--volumes", "--rmi", "--remove-orphans"} & set(down)


def test_preflight_reports_what_is_missing_and_never_fetches(tmp_path, monkeypatch):
    seen = _docker(monkeypatch, {"image": (0, "linux/amd64\n", ""), "run": (255, "", "exec /usr/local/bin/python: exec format error\n")})
    monkeypatch.setattr(M.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setenv("SHERPA_OCR_MODEL_CACHE", str(tmp_path / "no-models"))
    blockers, use = M._preflight()
    assert len(blockers) == 3 and use["network"] is None
    assert "モデル" in blockers[0] and "exec format error" in blockers[1] and "PostgreSQL" in blockers[2]
    assert not (tmp_path / "no-models").exists()
    for cmd in seen:
        assert not {"pull", "build", "create"} & set(cmd)
        assert "--pull" not in cmd or cmd[cmd.index("--pull") + 1] == "never"


def _compose_project(monkeypatch, tmp_path, volumes: list[str], *, rm_works: bool = True, ls_code: int = 0):
    """専用のプロジェクトのワーカーと、`docker` の代わり（ボリュームの一覧と削除だけ状態を持つ）。"""
    seen: list[list[str]] = []

    def fake(cmd, *, timeout=120, env=None):
        seen.append(list(cmd))
        if cmd[1:3] == ["volume", "rm"] and rm_works:
            volumes[:] = [v for v in volumes if v not in cmd[3:]]
        out = "\n".join(volumes) if cmd[1:3] == ["volume", "ls"] else ""
        return subprocess.CompletedProcess(cmd, ls_code if "ls" in cmd else 0, out, "")
    monkeypatch.setattr(M, "_run", fake)
    monkeypatch.setattr(M, "_budget", lambda: {})
    return M.ContainerWorker(tmp_path, {"cache": tmp_path / "models", "network": "dev_ocr-internal"}), seen


def test_removal_deletes_only_the_volumes_labelled_with_the_project(tmp_path, monkeypatch):
    volumes = [f"{M.PROJECT}_pg"]
    worker, seen = _compose_project(monkeypatch, tmp_path, volumes)
    assert worker.remove() == [] and volumes == []
    assert [cmd for cmd in seen if cmd[1:3] == ["volume", "rm"]] == [["docker", "volume", "rm", f"{M.PROJECT}_pg"]]
    for cmd in seen:
        if "ls" in cmd:
            assert cmd[cmd.index("--filter") + 1] == f"label=com.docker.compose.project={M.PROJECT}"


def test_removal_reports_a_volume_that_stays_and_a_listing_that_fails(tmp_path, monkeypatch):
    worker, _ = _compose_project(monkeypatch, tmp_path, [f"{M.PROJECT}_pg"], rm_works=False)
    assert worker.remove() == [f"ボリューム {M.PROJECT}_pg"]
    worker, _ = _compose_project(monkeypatch, tmp_path, [], ls_code=1)
    left = worker.remove()
    assert len(left) == 3 and all("確かめられません" in item for item in left)


def _postgres_containers(monkeypatch, containers: dict[str, tuple[str, list[str]]]) -> None:
    """`docker ps`・`docker inspect` の代わり。`containers` は「名前 → (ホストの側のポート, ネットワークの一覧)」（新しい順）。"""
    def fake(cmd, *, timeout=120, env=None):
        if cmd[1] == "ps":
            return subprocess.CompletedProcess(cmd, 0, "\n".join(containers), "")
        port, nets = containers[cmd[-1]]
        info = {"Ports": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": port}]}, "Networks": {n: {} for n in nets}}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(info), "")
    monkeypatch.setattr(M, "_run", fake)


def test_network_is_taken_from_the_postgres_on_host_port_5432_only(monkeypatch):
    dev = ("5432", ["dev_default", "dev_ocr-internal"])
    _postgres_containers(monkeypatch, {"other-postgres-1": ("55432", ["other_default", "other_ocr-internal"]), "dev-postgres-1": dev})
    assert M._dev_pg_network() == ("dev_ocr-internal", "dev-postgres-1")
    _postgres_containers(monkeypatch, {"other-postgres-1": ("55432", ["other_ocr-internal"])})
    assert M._dev_pg_network()[0] is None
    _postgres_containers(monkeypatch, {"a-postgres-1": ("5432", ["a_ocr-internal"]), "dev-postgres-1": dev})
    network, why = M._dev_pg_network()
    assert network is None and "1 つに決まりません" in why


def _worker_loop_calls(monkeypatch) -> list:
    """製品のワーカーの主ループと、DB・置き場を作る口を、呼ばれたら記録するだけの物に替える。"""
    from sherpa.ingest import ocr_engine, ocr_worker
    calls: list = []
    monkeypatch.setattr(ocr_engine, "paddle_availability", ocr_engine.paddle_availability)
    monkeypatch.setattr(ocr_engine, "PaddleProcessSupervisor", ocr_engine.PaddleProcessSupervisor)
    monkeypatch.setattr(ocr_worker, "main", lambda argv=None: calls.append(("worker", argv)) or 0)
    for name in ("_recreate_db", "_drop_db"):
        monkeypatch.setattr(M, name, lambda name=name: calls.append((name,)))
    monkeypatch.setattr(M.tempfile, "mkdtemp", lambda **kw: calls.append(("mkdtemp",)) or "/nonexistent")
    return calls


@pytest.mark.parametrize("flag", ["--rehearsal", "--rehearsal-worker", "--rehearsal-w"])
def test_mistyped_or_direct_hidden_flag_never_reaches_the_worker_loop(flag, monkeypatch):
    calls = _worker_loop_calls(monkeypatch)
    monkeypatch.delenv(M.REHEARSAL_ENV, raising=False)
    monkeypatch.setattr(sys, "argv", ["ocr_page_live_check.py", flag])
    try:
        code = M.main()
    except SystemExit as exit_:
        code = exit_.code
    assert code == 2 and calls == []


def test_hidden_worker_entry_needs_the_dedicated_db_the_temp_dirs_and_the_mark(tmp_path, monkeypatch):
    calls = _worker_loop_calls(monkeypatch)

    def isolated(**change) -> None:
        env = {"SHERPA_PG_DSN": M._dsn(), M.REHEARSAL_ENV: "mark-1", **{key: str(tmp_path / name) for name, key in M.ISOLATED_DIRS}}
        for key, value in {**env, **change}.items():
            monkeypatch.setenv(key, value)

    isolated()
    assert M._rehearsal_worker_main() == 2          # 環境変数だけがそろっている（台本の印のファイルが無い）
    (tmp_path / M.REHEARSAL_MARK).write_text("mark-1", encoding="utf-8")
    assert M._rehearsal_refusal() is None
    for change in ({"SHERPA_PG_DSN": M._dsn("sherpa")}, {M.REHEARSAL_ENV: "mark-2"}, {M.REHEARSAL_ENV: ""},
                   {"SHERPA_OBSERVATION_DIR": str(tmp_path / "elsewhere" / "observations")},
                   {"SHERPA_DERIVED_DIR": str(tmp_path / "data")}):
        isolated(**change)
        assert M._rehearsal_worker_main() == 2, change
    assert calls == []


def test_stop_signal_takes_the_cleanup_path(tmp_path, monkeypatch):
    cleaned: list = []
    unhandled: list = []
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
    signal.signal(signal.SIGTERM, lambda *_: unhandled.append(True))
    monkeypatch.setattr(sys, "argv", ["ocr_page_live_check.py", "--rehearse"])
    monkeypatch.setattr(M, "_free_port", lambda: 1)
    monkeypatch.setattr(M.tempfile, "mkdtemp", lambda **kw: str(tmp_path))

    def prepare(tmp, port, pages):
        os.kill(os.getpid(), signal.SIGTERM)
        return "合図が届きませんでした"
    monkeypatch.setattr(M, "_prepare", prepare)
    monkeypatch.setattr(M, "_cleanup", lambda ctx, window, tmp: cleaned.append(tmp) or [])
    try:
        assert M.main() == 130
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)
    assert cleaned == [tmp_path.resolve()] and unhandled == []


class _Worker:
    def remove(self):
        return ["コンテナ x"]


class _Window:
    pgid = 0

    def stop(self):
        raise PermissionError(1, "Operation not permitted")


def test_cleanup_goes_on_after_a_step_fails_and_lists_what_is_left(tmp_path, monkeypatch):
    dropped: list[bool] = []
    monkeypatch.setattr(M, "_drop_db", lambda: dropped.append(True))
    monkeypatch.setattr(M, "_db_exists", lambda: False)
    work = tmp_path / "work"
    (work / "derived").mkdir(parents=True)
    ctx = M.Ctx(0, work, None, None, worker=_Worker())
    assert M._cleanup(ctx, _Window(), work) == ["コンテナ x"]
    assert dropped == [True] and not work.exists()


def test_window_group_that_does_not_end_is_reported(monkeypatch):
    monkeypatch.setattr(M, "_group_members", lambda pgid: 1)
    monkeypatch.setattr(M, "_wait", lambda cond, seconds, step=0.5: 0.0 if cond() else None)
    monkeypatch.setattr(M.os, "killpg", lambda pgid, sig: None)
    window = _Window()
    window.pgid = 4242
    assert M._stop_window(window) is False


@pytest.mark.parametrize("body,failure,kind", [
    ({"doc_id": "a.pdf", "text": "x", "line_count": 1}, "", "完了"),
    ({"text": "x", "truncated": True, "byte_clipped": True}, "", "完了"),
    ({"text": "x", "truncated": True}, "", "途中まで"),
    ({"error": "tool_busy"}, "", "混雑"),
    ({"error": "OCR のワーカーが動いていません", "error_code": "ocr_worker_unavailable"}, "", "ocr_worker_unavailable"),
    ({"error": "doc_id が無効、または読み取り対象外です"}, "", "断り"),
    ({}, "ReadTimeout: x", "つながらない"),
])
def test_call_kind(body, failure, kind):
    from sherpa.mcp_http import limits
    if body.get("error") == "tool_busy":
        body = {"error": limits.BUSY_ERROR}
    assert M.Call("pdf_page_ocr", 0.1, body, failure).kind == kind


def test_unchecked_items_are_listed_as_unconfirmed_not_dropped():
    results = [M.cc.CheckResult("0_prepare", M.LABELS["0_prepare"], True, ""), M.cc.CheckResult("6a_never", M.LABELS["6a_never"], True, "")]
    M._fill_unchecked(results, "理由")
    assert sorted(r.key for r in results if r.ok is None) == ["1_text", "2_no_target", "3_again", "4_published", "5_concurrent",
                                                             "6b_stopped", "7_refused", "8_profile"]
