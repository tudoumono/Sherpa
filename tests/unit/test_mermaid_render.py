"""ネットワーク隔離と、描画プロセスとの入出力を検査する。"""
import json
import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image

from sherpa import mermaid_render as renderer

_NODES = ["受付", "倉庫"]
_EDGES = [[0, 1, "出荷", "確認済み"]]


@pytest.fixture
def tools(monkeypatch):
    monkeypatch.setattr(renderer.sys, "platform", "linux")
    monkeypatch.setenv("NODE_OPTIONS", "--invalid")
    monkeypatch.setattr(subprocess, "Popen", MagicMock(side_effect=AssertionError))
    return SimpleNamespace(disabled=set(), node=Path("/tools/node"), chrome=Path("/tools/chrome"),
                           bins={"mmdc": Path("/tools/mmdc")})


@pytest.mark.parametrize("kind,nodes,edges", [
    ("dot", _NODES, _EDGES), ("flow", ["file:///data"], _EDGES),
    ("sequence", ["受付\nlinks", "倉庫"], _EDGES), ("flow", _NODES, [[0, 1, "https://site", "推定"]]),
    ("sequence", _NODES, [[False, 1, "出荷", "確認済み"]]), ("flow", _NODES, _EDGES * 121),
    ("flow", _NODES, [[0, 1, "出荷", []]]), ("flow", {"受付": 1, "倉庫": 2}, _EDGES),
])
def test_invalid_input_never_runs(kind, nodes, edges, tools):
    with pytest.raises(renderer.MermaidError) as exc:
        renderer.render(kind, nodes, edges, env=tools)
    assert exc.value.stage == "input"


def _fake_process(monkeypatch, action):
    process = MagicMock(pid=123, returncode=0)
    kill = MagicMock()
    monkeypatch.setattr(renderer.os, "killpg", kill)

    def launch(argv, *, cwd, env, stderr, **kwargs):
        action(argv, cwd, env, stderr, process)
        return process

    monkeypatch.setattr(subprocess, "Popen", launch)
    return kill


@pytest.mark.parametrize("platform,kind", [("linux", "flow"), ("darwin", "sequence")])
def test_runs_only_structured_source_in_isolation(monkeypatch, tools, platform, kind):
    monkeypatch.setattr(renderer.sys, "platform", platform)

    def render(argv, root, env, stderr, proc):
        if platform == "linux":
            assert "--pid" in argv and "--mount-proc" in argv
            runtime = Path(env["XDG_RUNTIME_DIR"])
            assert runtime.parent == root and runtime.stat().st_mode & 0o777 == 0o700
            assert argv[0] == "/usr/bin/unshare" and "--net" in argv and "--kill-child" in argv
        else:
            assert argv[0] == "/usr/bin/sandbox-exec" and "(deny network*)" in argv[2]
        blocks = 131072 if platform == "linux" else 65536
        assert f"ulimit -f {blocks} " in argv[argv.index("-c") + 1]
        assert "/tools/mmdc" in argv and env["HOME"] == str(root) and "NODE_OPTIONS" not in env
        assert json.loads((root / "browser.json").read_text())["executablePath"] == "/tools/chrome"
        assert json.loads((root / "config.json").read_text())["securityLevel"] == "strict"
        assert "出荷（確認済み）" in (root / "graph.mmd").read_text()
        (root / "started").touch()
        Image.new("RGB", (8, 8)).save(root / "graph.png")

    _fake_process(monkeypatch, render)
    assert renderer.render(kind, _NODES, _EDGES, env=tools).startswith(b"\x89PNG")


@pytest.mark.parametrize("failure,stage", [
    ("isolation", "isolation"), ("browser", "render"), ("timeout", "render"),
    ("link", "output"), ("broken", "output"), ("large", "output"),
])
def test_failure_closed(monkeypatch, tools, failure, stage):
    def fail(argv, root, env, stderr, proc):
        if failure == "isolation":
            raise FileNotFoundError("/private/example")
        (root / "started").touch()
        if failure == "timeout":
            proc.returncode = None
            proc.wait.side_effect = subprocess.TimeoutExpired(argv, 60)
        elif failure == "browser":
            proc.returncode = 1
            stderr.write(b"Target closed /private/example")
        elif failure == "link":
            (root / "graph.png").symlink_to(root / "graph.mmd")
        elif failure == "large":
            with (root / "graph.png").open("wb") as out:
                out.truncate(17 * 1024 * 1024)
        else:
            (root / "graph.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    kill = _fake_process(monkeypatch, fail)
    with pytest.raises(renderer.MermaidError) as exc:
        renderer.render("sequence", _NODES, _EDGES, env=tools)
    assert exc.value.stage == stage and "/private" not in str(exc.value)
    if failure == "timeout":
        kill.assert_called_once_with(123, signal.SIGKILL)
    if failure == "browser":
        assert "接続が終了" in str(exc.value)


def test_skill_receives_isolated_png_before_document_creation(tmp_path, monkeypatch, tools):
    from importlib import import_module

    from sherpa.providers.codex import diagram_bridge, tool_env

    tools.enabled = True
    monkeypatch.setattr(diagram_bridge.sandbox, "tool_environment", lambda: tools)
    monkeypatch.chdir(tmp_path)
    tmp = tmp_path / ".tmp"
    tmp.mkdir()
    diagram = import_module("sherpa.skills_base.create-diagram.scripts.diagram")
    with diagram_bridge.serve(tmp, {tool_env.DISABLED_KEY: ["mmdc"]}):
        with pytest.raises(RuntimeError, match="利用できません"):
            diagram.render("sequence", _NODES, _EDGES, "図.png")

    def render(argv, root, env, stderr, proc):
        (root / "started").touch()
        Image.new("RGB", (8, 8)).save(root / "graph.png")

    _fake_process(monkeypatch, render)
    monkeypatch.setattr(diagram_bridge, "_MAX_DIAGRAMS", 2)
    with diagram_bridge.serve(tmp, {}) as errors:
        for kind in ("sequence", "flow"):
            diagram.render(kind, _NODES, _EDGES, kind + ".png")
            with Image.open(kind + ".png") as image:
                image.verify()
        with pytest.raises(RuntimeError, match="上限"):
            diagram.render("flow", _NODES, _EDGES, "追加.png")
    assert not errors


def test_request_cannot_read_link(tmp_path):
    import os

    from sherpa.providers.codex import diagram_bridge

    (tmp_path / "sample").write_text('["0123456789abcdef0123456789abcdef", "flow", [], []]')
    (tmp_path / "request").symlink_to(tmp_path / "sample")
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(OSError):
            diagram_bridge._receive(directory)
    finally:
        os.close(directory)


def test_stop_reaps_active_renderer(monkeypatch, tools):
    from threading import Event

    stop = Event()

    def started(argv, root, env, stderr, proc):
        (root / "started").touch()
        proc.returncode = None
        stop.set()

    kill = _fake_process(monkeypatch, started)
    with pytest.raises(renderer.MermaidError) as exc:
        renderer.render("sequence", _NODES, _EDGES, env=tools, stop=stop)
    assert exc.value.stage == "cancel"
    kill.assert_called_once_with(123, signal.SIGKILL)


def test_setup_failure_does_not_claim_isolation(monkeypatch, tools):
    monkeypatch.setattr(renderer, "TemporaryDirectory", MagicMock(side_effect=OSError))
    with pytest.raises(renderer.MermaidError) as exc:
        renderer.render("flow", _NODES, _EDGES, env=tools)
    assert exc.value.stage == "setup"


@pytest.mark.parametrize("error,expected", [
    (b"sh: exec: /private/sample/mmdc: Permission denied", "Mermaid CLI の起動"),
    (b"env: node: Permission denied /private/sample", "Node.js の起動"),
    (b"EPERM: operation not permitted, mkdtemp '/private/sample'", "フォルダの作成"),
    (b"EACCES: permission denied, open '/private/sample/graph.png'", "描画結果"),
    (b"EACCES: permission denied, open '/private/sample/browser.json'", "設定ファイル"),
    (b"EACCES: permission denied, open '/private/sample/node_modules/file'", "依存ファイル"),
    (b"EACCES: /private/sample\n    at spawn (node:internal)", "特定できません"),
])
def test_permission_failure_reports_only_known_operation(error, expected):
    reason = renderer._mermaid_failure(error)
    assert expected in reason and "/private/sample" not in reason


@pytest.mark.parametrize("error,expected", [
    (b"failed to open /proc/1/status: Permission denied", "/proc"),
    (b"Error: kill EPERM", "シグナル"),
    (b"crashpad: Permission denied", "障害記録"),
    (b"zygote: Operation not permitted", "子プロセス"),
    (b"EROFS: read-only file system, open '/private/sample'", "読み取り専用"),
    (b"socketpair() failed: Operation not permitted", "ソケット"),
    (b"namespace: Permission denied", "名前空間"),
    (b"EACCES: permission denied, scandir '/private/sample/node_modules/pkg'", "依存ファイル"),
    (b"EACCES: permission denied, open '/private/sample'", "ファイルを開く"),
])
def test_permission_operation_is_sanitized(error, expected):
    detail = renderer._mermaid_failure(error)
    assert expected in detail and "/private" not in detail


def test_proc_mount_denied_stops_before_rendering(monkeypatch, tools):
    def fail(argv, root, env, stderr, proc):
        proc.returncode = 1
        stderr.write(b"unshare: mount /proc failed: Permission denied /private/sample")

    _fake_process(monkeypatch, fail)
    with pytest.raises(renderer.MermaidError, match="/proc") as exc:
        renderer.render("sequence", _NODES, _EDGES, env=tools)
    assert exc.value.stage == "isolation" and "/private" not in str(exc.value)


@pytest.mark.parametrize("detail,code,expected", [
    (b"Generating single mermaid chart", 1, "図の作成を開始した後"),
    (b"", 127, "終了コード 127"),
    (b"", -9, "シグナル 9"),
    (b"", -signal.SIGXFSZ, "ファイルサイズ"),
    (b"Failed to launch Chromium: SIGXFSZ", 1, "ファイルサイズ"),
    (b"Parse error on line 4", 1, "図の記述"),
    (b"ProtocolError: Protocol error (Page.captureScreenshot)", 1, "命令が失敗"),
    (b"Error: read ECONNRESET", 1, "通信が切れ"),
    (b"JavaScript heap out of memory", 1, "メモリが不足"),
])
def test_render_failure_identifies_only_known_details(detail, code, expected):
    reason = renderer._mermaid_failure(detail + b" /private/sample", code)
    assert expected in reason and "/private" not in reason


def test_last_browser_error_survives_verbose_output(monkeypatch, tools):
    def launch(argv, *, cwd, stdout, stderr, **kwargs):
        (cwd / "started").touch()
        stdout.write(b"Generating single mermaid chart\n")
        stderr.write(b"warning\n" * 20000 + b"Error: write EPIPE /private/sample")
        return MagicMock(returncode=1)

    monkeypatch.setattr(subprocess, "Popen", launch)
    with pytest.raises(renderer.MermaidError, match="通信が切れ") as exc:
        renderer.render("sequence", _NODES, _EDGES, env=tools)
    assert exc.value.stage == "render" and "/private" not in str(exc.value)
