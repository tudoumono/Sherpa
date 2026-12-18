"""台帳の評価（ledger_eval.py）が起こすプロセスの扱い: 道具のサーバー（HTTP の窓口）の起動と確かめ・API と取り込みワーカーと回答のワーカーの起動と停止・
プロセスの待ちと停止・試行の間のログの読み取り・呼び出しの記録の保存。"""
from __future__ import annotations

import argparse
import contextlib
import os
from pathlib import Path
import subprocess
import sys
import time

try:
    from scripts.bench import ledger_scoring as scoring
except ImportError:
    import ledger_scoring as scoring

# ledger_scoring は ROOT を sys.path へ足す前に読む（台本として起動したとき ledger_eval と同じモジュールにする）。
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sherpa.mcp_http import endpoint  # noqa: E402
from sherpa.providers.codex.mcp_http_turn import KEY_ENV  # noqa: E402

WINDOW_WAIT_SEC = 30.0
API_WAIT_SEC = 120.0
ANSWER_WAIT_SEC = 60.0
POLL_SEC = 1.0
# 心拍をこの秒数より新しく書いた行だけを生きているとみなす（受付の判定 `sherpa.store.workers.STALE_SEC` と同じ値）。
BEAT_FRESH_SEC = 45
# 試行の間に利用枠の応答を探すログ（Codex を動かすのは回答のワーカー）。
TRIAL_LOGS = ("api", "answer-worker")
# 台本やアプリが決める名前（窓口の宛先・ターンごとの鍵）は --mcp-env で渡させない。
RESERVED_ENV = frozenset({endpoint.PORT_ENV, KEY_ENV})


def mcp_env_item(value: str) -> tuple[str, str]:
    """--mcp-env の 1 つ（NAME=VALUE）。名前は SHERPA_MCP_ で始まるものだけ。"""
    name, sep, raw = value.partition("=")
    name = name.strip()
    if not sep or not name.startswith("SHERPA_MCP_") or not name[len("SHERPA_MCP_"):].replace("_", "").isalnum():
        raise argparse.ArgumentTypeError("--mcp-env は SHERPA_MCP_ で始まる名前の NAME=VALUE です")
    if name in RESERVED_ENV:
        raise argparse.ArgumentTypeError(f"{name} は台本が決めるので --mcp-env では渡せません")
    return name, raw


def tool_env(args) -> dict:
    """--mcp-env で渡した道具の設定（名前 → 値）。"""
    return dict(getattr(args, "mcp_env", None) or ())


def tool_conditions(args, identity) -> dict:
    """版の指紋に入れる道具の設定。渡したときだけ入れる（渡さない結果の指紋を変えない）。
    値は identity（ledger_eval.env_identity）を通し、名前が秘密に当たるものは名前だけ残す。"""
    env = tool_env(args)
    if not env:
        return {}
    seen = identity(env)
    secret = seen["sherpa_env_secret_names"]
    return {"mcp_env": seen["sherpa_env"], **({"mcp_env_secret_names": secret} if secret else {})}


def window_python(root: Path, environ) -> str:
    """窓口の Python。scripts/run-mcp.sh と同じ順（PYTHON_BIN → SHERPA_VENV か <root>/.venv の python）で、どれも無ければこの台本の Python。"""
    if environ.get("PYTHON_BIN"):
        return environ["PYTHON_BIN"]
    venv = Path(environ.get("SHERPA_VENV") or root / ".venv")
    if os.access(venv / "bin" / "python", os.X_OK):
        return str(venv / "bin" / "python")
    return sys.executable


def wait_ready(proc, ready, seconds: float, name: str) -> None:
    """ready() が真になるまで待つ。プロセスが先に終わるか、上限を超えたら EvalError。"""
    deadline = time.monotonic() + seconds
    while True:
        if proc.poll() is not None:
            raise scoring.EvalError(f"{name} 起動失敗（runtime ログ参照）")
        try:
            if ready():
                return
        except (scoring.EvalError, OSError):
            pass
        if time.monotonic() > deadline:
            raise scoring.EvalError(f"{name} 起動待ちが上限を超えました")
        time.sleep(POLL_SEC)


def stop_process(proc, timeout: float = 20) -> None:
    """プロセスを止める（応答しなければ kill）。None は何もしない。"""
    if proc is None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def start_window(env: dict, port: int, log, root: Path = ROOT):
    """道具のサーバー（HTTP の窓口）を 127.0.0.1:port で起こし、probe が窓口と返すまで待つ。応答しなければ止めて EvalError。"""
    if endpoint.probe(port) != endpoint.DOWN:
        raise scoring.EvalError(f"道具のサーバーの専用ポートが使用中: {port}")
    proc = subprocess.Popen([window_python(root, os.environ), "-m", "sherpa.mcp_http"], cwd=root,
                            env={**env, endpoint.PORT_ENV: str(port)}, stdout=log, stderr=log)
    try:
        wait_ready(proc, lambda: endpoint.probe(port) == endpoint.WINDOW, WINDOW_WAIT_SEC, "道具のサーバー")
    except BaseException:
        stop_process(proc)
        raise
    return proc


@contextlib.contextmanager
def window(env: dict, port: int, log_path: Path, root: Path = ROOT):
    """窓口を起こして返し、抜けるときに止める。ログは log_path へ追記する。"""
    with log_path.open("ab") as log:
        proc = start_window(env, port, log, root)
        try:
            yield proc
        finally:
            stop_process(proc)


def answer_worker_ready(env: dict, pid: int) -> bool:
    """心拍の表（`ingest_workers`・役割 `answer`）に、起こした回答のワーカー（pid）の、新しくて止まる途中でない行があるか。
    読む先は env の PG* が指す DB。届かない・表がまだ無いときは False。"""
    import psycopg
    try:
        with psycopg.connect(host=env["PGHOST"], port=env["PGPORT"], user=env["PGUSER"], password=env["PGPASSWORD"],
                             dbname=env["PGDATABASE"], connect_timeout=3) as conn:
            return bool(conn.execute(
                "SELECT EXISTS (SELECT 1 FROM ingest_workers WHERE role='answer' AND pid=%s AND state<>'stopping' "
                "AND beat_at > now() - make_interval(secs => %s))", (pid, BEAT_FRESH_SEC)).fetchone()[0])
    except psycopg.Error:
        return False


@contextlib.contextmanager
def services(env: dict, api_port: int, logs: Path, style: str, api_ready, root: Path = ROOT):
    """API・取り込みワーカー・回答のワーカーを同じ環境変数で起こし、抜けるときに逆の順で止める（例外・中断でも止める）。
    ① API（api_ready() が真になるまで待つ）② 取り込みワーカー ③ 回答のワーカー（心拍の表に載るまで待つ。載らなければ EvalError）。
    ログは logs の `<api|ingest-worker|answer-worker>-<style>.log` へ追記する。"""
    with contextlib.ExitStack() as stack:
        def start(name: str, argv: list[str]):
            log = stack.enter_context((logs / f"{name}-{style}.log").open("ab"))
            proc = subprocess.Popen([sys.executable, "-m", *argv], cwd=root, env=env, stdout=log, stderr=log)
            stack.callback(stop_process, proc)
            return proc

        api = start("api", ["uvicorn", "sherpa.api:app", "--host", "127.0.0.1", "--port", str(api_port),
                            "--workers", "1", "--no-access-log"])
        wait_ready(api, api_ready, API_WAIT_SEC, "API")
        start("ingest-worker", ["sherpa.ingest.ingest_worker"])
        answer = start("answer-worker", ["sherpa.answer_worker"])
        wait_ready(answer, lambda: answer_worker_ready(env, answer.pid), ANSWER_WAIT_SEC, "回答のワーカー")
        yield


def log_marks(logs: Path, style: str) -> dict:
    """試行の前に呼ぶ。試行の間に読むログ（`TRIAL_LOGS`）の、今の大きさ（パス → バイト数。無ければ 0）。"""
    paths = [logs / f"{name}-{style}.log" for name in TRIAL_LOGS]
    return {path: path.stat().st_size if path.exists() else 0 for path in paths}


def log_since(marks: dict) -> str:
    """`log_marks` の後に書かれた分をつないだ文字。無いログは読まない。"""
    parts = []
    for path, offset in marks.items():
        if path.exists():
            with path.open("rb") as log:
                log.seek(offset)
                parts.append(log.read().decode("utf-8", errors="replace"))
    return "\n".join(parts)


def read_calls(api, conversation_id, conv: dict) -> dict:
    """最後の回答の調査の記録の `detail.calls`（今ある API で読む）。無ければ `{"absent": 理由}`。"""
    ids = [m.get("id") for m in conv.get("messages", []) if m.get("role") == "assistant" and m.get("id") is not None]
    if not ids:
        return {"absent": "no_message"}
    try:
        record = api.request("GET", f"/conversations/{conversation_id}/messages/{ids[-1]}/investigation?format=json")
    except scoring.UsageLimit:
        raise
    except scoring.EvalError:
        return {"absent": "no_record"}
    calls = (record.get("detail") or {}).get("calls") if isinstance(record, dict) else None
    return calls if isinstance(calls, dict) else {"absent": "no_calls"}


def save_conversation(api, target: Path, conversation_id, conv: dict, dump) -> None:
    """会話（conversation.json）と、その回答の呼び出しの記録（calls.json）を試行のフォルダへ保存する。"""
    dump(target / "conversation.json", conv)
    dump(target / "calls.json", read_calls(api, conversation_id, conv))
