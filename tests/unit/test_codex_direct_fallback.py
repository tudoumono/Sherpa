"""道具のサーバーの窓口に届かないターンが、資料を直接読む形で最後まで動くこと・動かしてはいけない条件では起動しないことを、偽の Codex で確かめる。
偽の Codex は、受け取った引数・指示文・AGENTS.md・config.toml・スキルの名前を 1 起動 1 行で控える。
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import tomllib
from pathlib import Path

import pytest

from _codex_workspace_authoring import (  # noqa: F401  (fixture を含む)
    _DOC, _PY, _ctx, _install_codex, _msg, _result_env, _unit_compat_env,
)

from sherpa import agents as A
from sherpa import path_rules, turn_activity_format, worlds
from sherpa.mcp_http import endpoint
from sherpa.providers.codex import direct_fallback as D
from sherpa.providers.codex import mcp_http_turn as T
from sherpa.providers.codex import sandbox

pytestmark = pytest.mark.unit

_ANSWER = f"消費税の計算を確かめました。\n\n参照した資料:\n{_DOC}\n"
_TOOL_WORDS = ("graph_neighbors", "ask_user", "ripgrep_search", "mcp__sherpa", "list_docs")
_CAPTURE = _PY + r'''
import json, os, pathlib, sys
args = sys.argv[1:]
run_dir = pathlib.Path(args[args.index("-C") + 1])
home = pathlib.Path(os.environ["CODEX_HOME"])
skills = run_dir / ".agents" / "skills"
with open(r"__LOG__", "a", encoding="utf-8") as f:
    f.write(json.dumps({
        "args": args, "prompt": sys.stdin.read(), "agents": (run_dir / "AGENTS.md").read_text(encoding="utf-8"),
        "config": (home / "config.toml").read_text(encoding="utf-8"), "key": "SHERPA_MCP_HTTP_KEY" in os.environ,
        "skills": sorted(p.name for p in skills.iterdir()) if skills.is_dir() else [],
        "personal_index": (home / ".personal_index.json").exists()}) + "\n")
print(json.dumps({"type": "thread.started", "thread_id": "SID-DIRECT"}))
print(json.dumps({"type": "item.completed", "item": {
    "id": "c1", "type": "command_execution", "command": "ls", "status": "completed", "exit_code": 0}}))
'''


class Window:
    """窓口の偽物。`up` が真なら応答する。`script` があれば、確かめるたびに先頭から使う。"""

    def __init__(self, monkeypatch):
        self.up, self.script, self.probes = True, [], 0
        monkeypatch.setattr(endpoint, "probe", self.probe)
        monkeypatch.setattr(T, "PROBE_WAIT_SEC", 0.0)

    def probe(self, port=None, timeout=1.0):
        self.probes += 1
        return endpoint.WINDOW if (self.script.pop(0) if self.script else self.up) else "closed"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """`v1` の写し（秘匿ファイル 1 つを足す）。"""
    root = tmp_path / "corpus"
    shutil.copytree(Path(__file__).resolve().parents[2] / "fixtures/corpus/v1", root)
    (root / "4期/02_設計/.env").write_text("DUMMY=1\n", encoding="utf-8")
    monkeypatch.setattr(worlds, "world_dir", lambda w: root)
    monkeypatch.setattr(sandbox, "_kb_read_roots", lambda w: [str(root.resolve())])
    return root


@pytest.fixture
def turn(tmp_path, monkeypatch, world):
    log = tmp_path / "launch.jsonl"
    body = _CAPTURE.replace("__LOG__", str(log)) + _msg(_ANSWER) \
        + 'print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}))\n'
    _install_codex(tmp_path, monkeypatch, body, sandbox="1")
    monkeypatch.delenv("SHERPA_CODEX_OUTPUT_SCHEMA")

    def run(uid="direct-u1", prov=None, **kw):
        before = len(_launches(log))
        make = kw.pop("make_sources", lambda docs: [{"doc_id": d} for d in docs])
        events = list((prov or A.CodexProvider()).run(_ctx(uid, make, **kw)))
        return _result_env(events), _launches(log)[before:]
    return run


@pytest.fixture
def window(monkeypatch):
    return Window(monkeypatch)


def _launches(log) -> list[dict]:
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def _notices(env) -> dict:
    return {n["kind"]: n["text"] for n in env.get("notices") or []}


def _fell_back(env) -> bool:
    """直接読む形へ切り替えた印が、管理者向けの記録にあるか。"""
    return ((env.get("activity") or {}).get("settings") or {}).get("mcp_fallback") == "direct_read"


def _profile(launch) -> dict:
    """config.toml のうち、読み書きの許可の部分（作業フォルダと CODEX_HOME の乱数の名前はならす）。"""
    home = json.dumps(tomllib.loads(launch["config"])["permissions"], sort_keys=True, ensure_ascii=False)
    return json.loads(re.sub(r"\.codexhome-[0-9A-Za-z_-]+", ".codexhome-X", home))


def _is_direct(launch) -> bool:
    return "mcp_servers" not in launch["config"] and not launch["key"] \
        and not any("mcp_servers" in a for a in launch["args"])


def test_turn_reads_directly_while_the_window_is_down_and_returns_to_tools_after(turn, window, caplog):
    caplog.set_level(logging.INFO)
    env, (normal,) = turn()
    assert "[mcp_servers.sherpa]" in normal["config"] and normal["key"] and not _fell_back(env)
    assert "mcp_fallback" not in caplog.text

    window.up = False
    env, (direct,) = turn()
    assert _is_direct(direct) and window.probes >= T.PROBE_TRIES
    assert not [w for w in _TOOL_WORDS if w in direct["prompt"] + direct["agents"]]
    assert not [s for s in direct["skills"] if s.startswith("investigate-")]
    assert "--output-schema" not in direct["args"]
    assert _fell_back(env) and not _notices(env) and env["completion"] == "complete"
    assert [s["doc_id"] for s in env["sources"]] == [_DOC]
    assert "消費税の計算を確かめました" in env["headline"]
    settings = env["activity"]["settings"]
    assert settings["mode"] == "standard" and settings["mcp_fallback"] == "direct_read"
    assert "mcp_fallback=direct_read" in "\n".join(turn_activity_format.format_turn({"activity": env["activity"]}))
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("mcp_fallback "))
    assert "phase=prepare" in line and "消費税" not in line

    window.up = True
    env, (again,) = turn()
    assert "[mcp_servers.sherpa]" in again["config"] and again["key"] and not _fell_back(env)
    assert again["agents"] == normal["agents"] and again["prompt"] == normal["prompt"]


def test_denied_paths_are_the_same_as_a_normal_turn(turn, window, world, monkeypatch):
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({"v1": [
        {"path": "4期/02_設計/01_基本設計", "kind": "exclude", "outside_scope": False, "target_type": "folder"}]}))
    scope = {"world": "v1", "scope_paths": ["4期/02_設計", "4期/03_開発"], "source": "explicit"}
    _, (normal,) = turn(scope_meta=scope)
    window.up = False
    _, (direct,) = turn(scope_meta=scope)
    assert _is_direct(direct) and _profile(direct) == _profile(normal)
    denied = json.dumps(_profile(direct), ensure_ascii=False)
    for rel in ("4期/02_設計/.env", "4期/02_設計/01_基本設計", "4期/04_運用"):   # 秘匿・除外・範囲の外
        assert f'{(world / rel).resolve()}": "deny"' in denied, rel


@pytest.mark.parametrize("case", ["no_sandbox", "layer_docs", "layer_code", "personal_only", "no_direct_read"])
def test_turns_that_need_the_tools_do_not_start(turn, window, monkeypatch, case):
    kw, text = {}, None
    if case == "no_sandbox":
        monkeypatch.setenv("SHERPA_CODEX_SANDBOX", "0")
        text = D.UNSUPPORTED_MESSAGE
    elif case.startswith("layer_"):
        kw["scope_meta"] = {"world": "v1", "scope_paths": [], "source": "all", "layer": case[6:]}
        text = D.UNSUPPORTED_MESSAGE
    elif case == "personal_only":
        monkeypatch.setattr("sherpa.providers.codex.personal_tools.allowed_files", lambda uid: ["メモ.txt"])
        kw.update(personal=True, personal_only=True, scope_meta={"world": "v1", "scope_paths": [], "source": "none"})
        text = D.PERSONAL_ONLY_MESSAGE
    else:
        def broken(*_a, **_k):
            raise RuntimeError("enum_failed")
        monkeypatch.setattr(sandbox, "turn_deny", broken)
        text = D.NO_DIRECT_READ_MESSAGE
    window.up = False
    env, launches = turn(**kw)
    assert launches == [] and env["completion"] == "failed"
    assert text in json.dumps(env, ensure_ascii=False) and not _fell_back(env)


def test_plain_mode_also_continues_without_tools(turn, window):
    prov = A.CodexProvider(system_settings={"codex_mode": "plain"})
    window.up = False
    env, (direct,) = turn(prov=prov)
    assert _is_direct(direct) and not [w for w in _TOOL_WORDS if w in direct["prompt"] + direct["agents"]]
    assert _fell_back(env) and not _notices(env) and env["activity"]["settings"]["mode"] == "plain"
    window.up = True
    env, (normal,) = turn(prov=prov)
    assert normal["key"] and not _fell_back(env)


def test_failure_after_reaching_the_window_does_not_switch(turn, window, monkeypatch):
    from sherpa.store import mcp_keys

    def broken(*_a, **_k):
        raise OSError("db down")
    monkeypatch.setattr(mcp_keys, "issue_key", broken)
    env, launches = turn()
    assert launches == [] and env["completion"] == "failed" and not _fell_back(env)


@pytest.mark.parametrize("conversation", [None, 9302])   # CODEX_HOME を毎回捨てる形／会話で使い続ける形
def test_window_lost_just_before_launch_is_rebuilt_once(turn, window, conversation):
    window.script, window.up = [True], False   # 準備の確かめだけ通り、起動の直前から届かない
    env, launches = turn(conversation_id=conversation)
    assert len(launches) == 1 and _is_direct(launches[0])
    assert not [w for w in _TOOL_WORDS if w in launches[0]["prompt"] + launches[0]["agents"]]
    assert not [s for s in launches[0]["skills"] if s.startswith("investigate-")]
    assert "--output-schema" not in launches[0]["args"]
    assert _fell_back(env) and env["completion"] == "complete"
    assert env["activity"]["settings"]["mcp_fallback"] == "direct_read"


@pytest.mark.parametrize("script", [[], [True]])
def test_personal_files_are_not_offered_and_the_answer_says_so(turn, window, monkeypatch, tmp_path, script):
    monkeypatch.setattr("sherpa.providers.codex.personal_tools.allowed_files", lambda uid: ["私用メモ.txt"])
    (tmp_path / "users/direct-u1/workspace/files").mkdir(parents=True)
    window.script, window.up = script, False
    env, (launch,) = turn(personal=True)
    assert _is_direct(launch) and not launch["personal_index"]
    assert "私用メモ" not in launch["prompt"] and "個人ファイルを読めない" in launch["prompt"]
    assert _notices(env) == {"personal_unreadable": D.PERSONAL_NOTICE} and _fell_back(env)


def test_authoring_turn_does_not_ask_for_a_missing_tool(turn, window):
    window.up = False
    _, (launch,) = turn(lens="author")
    assert _is_direct(launch) and not [w for w in _TOOL_WORDS if w in launch["prompt"] + launch["agents"]]


def test_conversation_resumes_across_the_switch(turn, window):
    turn(conversation_id=9301)
    window.up = False
    env, launches = turn(conversation_id=9301, codex_session_id="SID-DIRECT")
    assert launches and "resume" in launches[0]["args"] and _is_direct(launches[0])
    assert _fell_back(env)
    window.up = True
    _, launches = turn(conversation_id=9301, codex_session_id="SID-DIRECT")
    assert "resume" in launches[0]["args"] and "[mcp_servers.sherpa]" in launches[0]["config"]


def test_waiting_for_the_window_ends_when_the_user_stops(window, monkeypatch):
    monkeypatch.setattr(T, "PROBE_WAIT_SEC", 30.0)
    window.up = False
    stop = threading.Event()
    stop.set()
    assert T.wait_reachable(1, stop) is False and window.probes == 1


@pytest.mark.parametrize("roots", [None, ()])
def test_unverified_derived_texts_are_not_pointed_to(turn, window, monkeypatch, roots):
    """照合できない派生物は読めないので、置き場を案内せず、読めないことを書かせる。"""
    from sherpa.publication import sources
    monkeypatch.setattr(sources, "derived_roots", lambda w: roots)
    window.up = False
    _, (launch,) = turn()
    assert "変換済みテキストは今回使えない" in launch["prompt"] and ".rag.md」" not in launch["prompt"]


def test_extension_output_is_checked_and_registered_without_tools(tmp_path, monkeypatch, window):
    from uuid import uuid4

    from _codex_workspace_authoring import _run_fake

    from sherpa import extension_outputs, store
    uid = "test-direct-" + uuid4().hex[:12]
    store.upsert_user(uid, display_name="出力試験", password_hash="x")
    folder = Path(__file__).resolve().parents[2] / "examples/chat-extensions/export-notes"
    prov = A.CodexProvider()
    prov._extension_output = extension_outputs.load_spec(folder, ["csv"])["csv"]
    text = "要点,出典\n確認,example.txt\n"
    window.up = False
    _, env = _run_fake(tmp_path, monkeypatch, _PY + f"import pathlib\npathlib.Path('export.csv').write_text({text!r})\n"
                       + _msg("出力済み"), uid, lens="author", prov=prov, sandbox="1")
    files = list((tmp_path / f"users/{uid}/workspace/files").glob("*"))
    assert len(files) == 1 and files[0].read_text() == text and not _notices(env)


def test_authoring_keeps_the_open_diagram_directory_when_mcp_drops(turn, window, monkeypatch):
    from contextlib import contextmanager
    from sherpa.providers.codex import diagram_bridge

    watched = []

    @contextmanager
    def serve(tmp, settings):
        folder = tmp / "mermaid"
        folder.mkdir()
        identity = folder.stat()
        yield []
        watched.append(folder.exists() and folder.stat().st_ino == identity.st_ino)

    monkeypatch.setattr(diagram_bridge, "serve", serve)
    window.script, window.up = [True], False
    _, (launch,) = turn(lens="author")
    assert _is_direct(launch) and watched == [True]
