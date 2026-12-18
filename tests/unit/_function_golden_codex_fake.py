"""回答の実行の流れの固定で使う偽の codex（本物のサブプロセスで動かす）の本文と、その置き方。

偽の codex は起動ごとに自分の見た状態（引数・標準入力・cwd・設定・指示のファイル・作業領域のファイル）を 1 行記録し、
起動の通し番号の手順（`steps[n-1]`・足りなければ最後）どおりにファイルを書き、標準出力へ行を流して終わる。
`facts` は子の道具のサーバー（別のプロセス）が書いた呼び出しの記録の行（事実の欄つき）として書く。
記録の置き場とターンの ID は、偽の窓口の鍵の控え（`tests/_mcp_window_fake.py`）から読む。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

import _mcp_window_fake

_SCRIPT = r'''
import json, os, pathlib, sys, time
args = sys.argv[1:]
prompt = sys.stdin.read() if args[-1:] == ["-"] else ""
cwd = pathlib.Path.cwd()
root = next(p for p in [cwd, *cwd.parents] if (p / "plan.json").is_file())
home = os.environ.get("CODEX_HOME")
cfg = pathlib.Path(home) / "config.toml" if home else None
cfg_text = cfg.read_text(encoding="utf-8") if cfg is not None and cfg.is_file() else None
agents = cwd / "AGENTS.md"
skills = cwd / ".agents" / "skills"
seen = []
for dirpath, dirnames, filenames in os.walk(cwd):
    dirnames[:] = [d for d in dirnames if d != ".agents"]
    seen += [os.path.relpath(os.path.join(dirpath, f), cwd) for f in filenames]
seen.sort()
rec = {"argv": args, "prompt": prompt, "cwd": str(cwd), "codex_home": home, "config": cfg_text,
       "agents_md": agents.read_text(encoding="utf-8") if agents.is_file() else None,
       "skills": sorted(p.name for p in skills.iterdir()) if skills.is_dir() else [],
       "env_keys": sorted(os.environ), "files": seen}
with open(root / "launch.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
with open(root / "launch.jsonl", encoding="utf-8") as f:
    n = sum(1 for _ in f)
steps = json.loads((root / "plan.json").read_text(encoding="utf-8"))
step = steps[n - 1] if n - 1 < len(steps) else steps[-1]
__READ_CONTEXT__
menv = dict(os.environ)
menv.update(_mcp_key_context())
o_path = pathlib.Path(args[args.index("-o") + 1]) if "-o" in args else None


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def append(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)) + "\n")


for rel, text in (step.get("files") or {}).items():
    put(cwd / rel, text)
inv = cwd / ".tmp" / "investigation"
ledger = step.get("ledger") or {}
if ledger.get("manifest") is not None:
    put(inv / "manifest.json", json.dumps(ledger["manifest"], ensure_ascii=False))
for item_id, item in (ledger.get("items") or {}).items():
    put(inv / "items" / f"{item_id}.json", json.dumps(item, ensure_ascii=False))
for name in ("coverage", "reviews"):
    if ledger.get(name):
        append(inv / f"{name}.jsonl", ledger[name])
if ledger.get("delete_manifest") and (inv / "manifest.json").exists():
    (inv / "manifest.json").unlink()
if "plan_md" in step:
    put(inv / "plan.md", step["plan_md"])
log_dir = menv.get("SHERPA_MCP_CALL_LOG_DIR")
for kind, key, proc, tag in (("calls", "calls", 4242, "c"), ("graph", "graph", 4242, "c"), ("calls", "facts", 4343, "f")):
    rows = step.get(key)
    if rows and log_dir:
        out = []
        for i, r in enumerate(rows):
            if isinstance(r, str):
                out.append(r)
                continue
            base = {"v": 1, "turn": menv.get("SHERPA_MCP_TURN_ID", ""), "conv": menv.get("SHERPA_MCP_CONVERSATION_ID"),
                    "attempt": n, "proc": proc, "seq": i + 1, "call_id": f"{tag}{n}-{i + 1}", "ts": 1000.0 + n * 100 + i}
            out.append({**base, **r})
        append(pathlib.Path(log_dir) / f"{kind}-{proc}-{n}.jsonl", out)
for rel, rows in (step.get("sessions") or {}).items():
    if home:
        append(pathlib.Path(home) / "sessions" / rel, rows)
if o_path is not None and "o" in step:
    put(o_path, step["o"])
if o_path is not None and step.get("o_dir"):
    o_path.mkdir(parents=True, exist_ok=True)
if o_path is not None and step.get("ro_tmp"):
    o_path.parent.chmod(0o555)
if o_path is not None and step.get("rw_tmp"):
    o_path.parent.chmod(0o755)
if step.get("stderr"):
    sys.stderr.write(step["stderr"])
    sys.stderr.flush()
for line in step.get("lines") or []:
    if isinstance(line, dict) and "__bytes__" in line:
        sys.stdout.buffer.write(bytes.fromhex(line["__bytes__"]) + b"\n")
        sys.stdout.buffer.flush()
        continue
    sys.stdout.write((line if isinstance(line, str) else json.dumps(line, ensure_ascii=False)) + "\n")
    sys.stdout.flush()
if step.get("close_stdout"):
    sys.stdout.flush()
    os.close(1)
if step.get("hang"):
    time.sleep(step["hang"])
sys.stdout.flush()
sys.stderr.flush()
os._exit(step.get("exit", 0))
'''


def _shared_bin(broken: bool) -> Path:
    """偽の codex の置き場（中身ごとに 1 つ・プロセスをまたいで使い回す）。手順と記録は起動した場所の上の `plan.json` から引く。
    守ること: ケースごとに新しい実行ファイルを書かない（macOS では新しいファイルの最初の起動が遅い）。"""
    shebang = "#!/nonexistent/sherpa-golden-python\n" if broken else f"#!{sys.executable} -I -S\n"
    body = shebang + _SCRIPT.replace("__READ_CONTEXT__", _mcp_window_fake.READ_CONTEXT)
    tag = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    bin_dir = Path(tempfile.gettempdir()) / f"sherpa-golden-codex-{tag}"
    exe = bin_dir / "codex"
    if not exe.is_file():
        bin_dir.mkdir(exist_ok=True)
        part = bin_dir / f".codex.{os.getpid()}"
        part.write_text(body, encoding="utf-8")
        part.chmod(0o755)
        os.replace(part, exe)
    return bin_dir


def install(tmp: Path, steps: list, *, broken: bool = False) -> tuple[Path, Path]:
    """偽の codex の手順を `tmp/plan.json` に置く。`broken` は起動できない形（存在しない解釈系を指す）。戻り値は (codex の置き場, 起動の記録)。"""
    (tmp / "bin").mkdir(exist_ok=True)
    rec = tmp / "launch.jsonl"
    (tmp / "plan.json").write_text(json.dumps(steps, ensure_ascii=False), encoding="utf-8")
    rec.unlink(missing_ok=True)
    return _shared_bin(broken), rec


def launches(rec: Path) -> list:
    if not rec.exists():
        return []
    return [json.loads(ln) for ln in rec.read_text(encoding="utf-8").splitlines() if ln.strip()]


def reset_launches(rec: Path, steps: list) -> None:
    """続けて流すターンのために、起動の記録を空にして手順を差し替える。"""
    rec.unlink(missing_ok=True)
    (rec.parent / "plan.json").write_text(json.dumps(steps, ensure_ascii=False), encoding="utf-8")


def env_path(bin_dir: Path) -> str:
    return f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin"
