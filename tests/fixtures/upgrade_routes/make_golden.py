"""移行の道具の経路の判定（scripts/upgrade_parts/routes.py）と照らす答えの表を、旧の 3 つの版と今の版の実際の関数から 1 回だけ作る台本。
使い方: python tests/fixtures/upgrade_routes/make_golden.py   （golden.json を書き直す。DB・外部へはつながない）
守ること: 旧の版は git archive で一時フォルダへ出して別のプロセスで読む。作業ツリーと枝は変えない。
"""
from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OUT = Path(__file__).resolve().parent / "golden.json"

# 旧の版（系統の名前 → コミット）。今の版は "new"（この作業ツリー）。
LINEAGES = {"v0198": "3b7c50015", "v0198b": "afebf9f4e", "oct": "f9d745622"}

SYS_AXES = {
    "cli": (True, False),
    "auth_json": (True, False),
    "key": ("none", "real", "invalid_endpoint"),
    "research": ("", "ollama", "openai", "bad"),
    "default": ("", "ollama", "openai", "bad"),
    "sandbox": (True, False),
}
USER_AGENTS = ("", "simple", "codex", "bad")
USER_PROVIDERS = ("", "ollama", "openai", "bad")

_CHILD = r'''
import itertools, json, os, shutil, sys, tempfile
tree, lineage = sys.argv[1], sys.argv[2]
sys.path.insert(0, tree)
os.environ["SHERPA_PG_DSN"] = "host=127.0.0.1 port=1 dbname=none user=x connect_timeout=1"
axes = json.loads(sys.argv[3]); agents = json.loads(sys.argv[4]); provs = json.loads(sys.argv[5])
import sherpa.store as store
from sherpa import required_tools, providers
from sherpa import agents as facade
state = {"sys": {}, "admin": {}, "cli": False}
store.get_system_settings = lambda *a, **k: dict(state["sys"])
store._read_system_settings_fresh = lambda *a, **k: dict(state["sys"])
store.get_settings = lambda uid=None, *a, **k: dict(state["admin"])
if hasattr(store, "get_system_run_settings"):
    _run_default = store.get_system_run_settings
real_which = shutil.which
shutil.which = lambda name, *a, **k: ("/opt/codex/bin/codex" if state["cli"] else None) if name == "codex" else real_which(name, *a, **k)
required_tools.codex_cli_missing = lambda *a, **k: not state["cli"]
home_yes, home_no = tempfile.mkdtemp(), tempfile.mkdtemp()
open(os.path.join(home_yes, "auth.json"), "w").write("{}")

def dest(p):
    name = type(p).__name__
    if name == "_UnwiredProvider":
        return "none"
    if name == "CodexProvider":
        return "ollama" if getattr(p, "_ollama_base_url", None) else "external"
    pid = getattr(p, "provider_id", None)
    return {"ollama": "ollama", "openai": "external"}.get(pid, "unknown:" + name)

def code(d):
    return {"external": "e", "ollama": "o", "none": "n"}.get(d, "?")

def sys_settings(c):
    s = {"ollama_url": "http://127.0.0.1:11434",
         "model_catalog": {"codex": {"codex": {"allowed": ["gpt-oss:20b"], "default": "gpt-oss:20b"}}}}
    if c["key"] != "none":
        s["openai_api_key"] = "sk-golden-0123456789abcdefghijklmnop"
    if c["key"] == "invalid_endpoint":
        s["openai_endpoint_kind"] = "broken"
    for k, v in (("research_default_provider", c["research"]), ("codex_default_model_provider", c["default"])):
        if v:
            s[k] = v
    return s

def user(agent, prov):
    u = {"agent": agent, "codex_model_provider": prov, "ollama_url": "", "openai_api_key": ""}
    return u

def safe(fn):
    try:
        return fn()
    except Exception as e:
        return "error:" + type(e).__name__

rows = []
keys = list(axes)
for vals in itertools.product(*axes.values()):
    c = dict(zip(keys, vals))
    state["sys"], state["cli"] = sys_settings(c), c["cli"]
    os.environ["CODEX_HOME"] = home_yes if c["auth_json"] else home_no
    os.environ["SHERPA_CODEX_SANDBOX"] = "1" if c["sandbox"] else "0"
    sys_s = dict(state["sys"])
    users = []
    for a, pv in itertools.product(agents, provs):
        u = user(a, pv)
        chat = safe(lambda: dest(providers.get_provider(u, system_settings=sys_s)))
        if lineage == "new":
            po = "none" if not c["sandbox"] else chat
            pcontent = po == "external" or po == "ollama"
        elif hasattr(providers, "personal_only_provider_for"):
            p = safe(lambda: providers.personal_only_provider_for(u, sys_s))
            if p is not None and not isinstance(p, str):
                po, pcontent = dest(p), True
            else:
                p2 = safe(lambda: providers.plain_provider_for(u, sys_s))
                p2 = p2 if p2 is not None else safe(lambda: providers.get_provider(u, system_settings=sys_s))
                po, pcontent = (p2 if isinstance(p2, str) else dest(p2)), False
        else:
            p2 = safe(lambda: providers.plain_provider_for(u, sys_s))
            p2 = p2 if p2 is not None else safe(lambda: providers.get_provider(u, system_settings=sys_s))
            po, pcontent = (p2 if isinstance(p2, str) else dest(p2)), False
        users.append(code(chat) + code(po) + ("1" if pcontent else "0"))
    jobs = []
    for pv in provs:
        state["admin"] = user("codex", pv)
        from sherpa import codex_jobs_worker as w
        js = w._codex_settings()
        jobs.append(code(safe(lambda: dest(providers.get_provider(js, system_settings=sys_s)))))
    rows.append(",".join(str(c[k]) for k in keys) + ":" + " ".join(users) + ":" + "".join(jobs))
print(json.dumps(rows, ensure_ascii=False))
'''


def _export(commit: str, dest: Path) -> Path:
    data = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", commit, "sherpa"],
                          check=True, capture_output=True).stdout
    tar_path = dest / f"{commit}.tar"
    tar_path.write_bytes(data)
    out = dest / commit
    out.mkdir()
    with tarfile.open(tar_path) as t:
        t.extractall(out, filter="data")
    return out


def _run(tree: Path, lineage: str) -> list:
    args = [sys.executable, "-I", "-c", _CHILD, str(tree), lineage, json.dumps(SYS_AXES),
            json.dumps(USER_AGENTS), json.dumps(USER_PROVIDERS)]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENAI", "SHERPA_", "CODEX_"))}
    r = subprocess.run(args, check=True, capture_output=True, text=True, env=env, cwd=str(tree))
    return json.loads(r.stdout)


def main() -> int:
    result = {"axes": {**SYS_AXES, "user_agent": USER_AGENTS, "user_provider": USER_PROVIDERS},
              "lineages": {**LINEAGES, "new": "worktree"}, "rows": {}}
    with tempfile.TemporaryDirectory() as tmp:
        for name, commit in LINEAGES.items():
            result["rows"][name] = _run(_export(commit, Path(tmp)), name)
    result["rows"]["new"] = _run(ROOT, "new")
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
