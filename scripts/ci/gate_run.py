"""`scripts/ci/gate_slice.py` の実行側（予想の時間・実行の記録・二重起動の検知・流す前の確かめ）。選択の規則は持たない。

記録は作業場所ごとの `tmp/gate/runs.jsonl`（git の対象外）。試験の名前・秒数・コミット・環境のハッシュだけを書き、
環境変数の値や試験の出力は書かない。記録だけを理由に試験を省くことはしない（省くのは `--since` を明示したときだけ）。
別の担当が流した結果を検収に使えるかは `reusable_run` が判定する。設計: docs/20-開発ハーネス.md「検収の結果の再利用」
"""
from __future__ import annotations

import fcntl
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from scripts.ci.gate_refs import has_slow_tests

DURATIONS = "scripts/ci/gate_durations.json"
_RUNS = "tmp/gate/runs.jsonl"
_LOCK_DIR = Path(os.environ.get("SHERPA_GATE_LOCK_DIR", "/tmp/sherpa-gate-running"))
_ENV_PREFIXES = ("SHERPA_", "OPENAI", "AZURE", "CODEX", "OLLAMA", "PYTEST", "PYTHON", "LANG", "LC_", "TZ",
                 "DATABASE_URL", "PG", "NEO4J", "ES_", "PATH", "PLAYWRIGHT_")
_SESSION_ENV = ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TOOL_CALL_ID")  # 試験が参照しないセッションと操作の識別子
_MAX_AGE_SEC = 24 * 3600
_MAX_RUNS = 50
# サービスやブラウザが動いていないために飛ばした、という理由の書き方。OS や道具の違いで飛ばすものは含めない。
_RE_OUTAGE = re.compile(r"\b(DB|infra|PG|ES|PostgreSQL|Postgres\S*|Neo4j|Elasticsearch)\b.*(down|未起動|未接続|不達|接続できない|届かない|unavailable)"
                        r"|Connection refused|Chromium for Playwright|playwright is not installed", re.IGNORECASE | re.DOTALL)
# 前回の結果を使い回してよいスイート。API・結合は外のサービスの状態に左右されるので、毎回流す。
_REUSABLE_SUITES = ("tests/unit/", "tests/contract/", "tests/e2e/")

# 流す単位。1 つの試験ファイルを、印 slow の無い分（fast）と付いた分（slow）に分ける。
Item = tuple[str, str]


@dataclass
class Part:
    """コマンド 1 つの結果。"""
    name: str
    returncode: int
    tests: int
    skipped: int
    seconds: float
    outages: int = 0            # 飛ばした試験のうち、サービスやブラウザが動いていないためのもの


@dataclass
class RunRecord:
    """ゲート 1 回の記録。"""
    started: float
    head: str
    dirty: str                  # 未コミットの変更のハッシュ（無ければ空）
    merge_base: str
    environment: str            # Python・パッケージ・関係する環境変数のハッシュ
    items: list[Item]
    seconds: float = 0.0
    returncode: int = -1        # -1 は途中で止まった回
    tests: int = 0
    skipped: int = 0
    failed_files: list[str] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)      # 1 件でも飛ばした試験があるファイル（確かめたことにならない）
    since: str = ""
    moved: bool = False         # 流している間に、コミットか作業ツリーが変わった
    parts: list[Part] = field(default_factory=list)

    @property
    def outages(self) -> int:
        return sum(p.outages for p in self.parts)


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-c", "core.quotePath=false", *args], cwd=root, text=True)


def dirty_hash(root: Path) -> str:
    """未コミットの変更（未追跡のファイルの中身を含む）のハッシュ。きれいなら空。"""
    if not git(root, "status", "--porcelain").strip():
        return ""
    digest = hashlib.sha256()
    with subprocess.Popen(["git", "diff", "HEAD", "--binary"], cwd=root, stdout=subprocess.PIPE) as proc:
        for block in iter(lambda: proc.stdout.read(1024 * 1024), b""):
            digest.update(block)
        if proc.wait():
            raise subprocess.CalledProcessError(proc.returncode, proc.args)
    paths = subprocess.check_output(["git", "ls-files", "-z", "--others", "--exclude-standard"], cwd=root)
    for rel in paths.split(b"\0"):
        if not rel:
            continue
        digest.update(rel + b"\0")
        path = root / os.fsdecode(rel)
        if path.is_symlink():
            digest.update(os.fsencode(os.readlink(path)))
        elif path.is_file():
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
    return digest.hexdigest()[:16]


def environment_hash() -> str:
    packages = sorted(f"{d.metadata['Name']}=={d.version}" for d in importlib.metadata.distributions())
    env = sorted(f"{k}={v}" for k, v in os.environ.items() if k.startswith(_ENV_PREFIXES) and k not in _SESSION_ENV)
    text = "\n".join([sys.version, platform.platform(), *packages, *env])
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]


# --- 流す単位 -------------------------------------------------------------------------------


def expand_items(root: Path, selected: list[str], not_slow_dirs: list[str], slow_files: list[str]) -> set[Item]:
    """選んだファイル・ディレクトリを、ファイルごとの単位に開く（slow は、印の付いた試験を持つファイルだけ）。"""
    out: set[Item] = set()
    for sel in selected:
        path = root / sel
        for f in sorted(path.rglob("test_*.py")) if path.is_dir() else [path]:
            rel = f.relative_to(root).as_posix()
            out.add((rel, "fast"))
            if sel not in not_slow_dirs and has_slow_tests(f):
                out.add((rel, "slow"))
    return out | {(f, "slow") for f in slow_files}


def commands_for(root: Path, items: set[Item], suites: list[str]) -> list[list[str]]:
    """ファイルごとの単位を、スイート別・印の有無別の pytest コマンドにする。"""
    pytest = [sys.executable, "-m", "pytest"]
    kinds: dict[str, set[str]] = {}
    for path, kind in items:
        kinds.setdefault(path, set()).add(kind)
    commands = []
    for suite in sorted({p.split("/")[1] for p in kinds}, key=lambda s: (suites.index(s) if s in suites else len(suites), s)):
        mine = {p: have for p, have in kinds.items() if p.split("/")[1] == suite}
        whole = sorted(p for p, have in mine.items() if len(have) == 2 or (have == {"fast"} and not has_slow_tests(root / p)))
        for paths, marker in ((whole, []),
                              (sorted(p for p in mine if mine[p] == {"fast"} and p not in whole), ["-m", "not slow"]),
                              (sorted(p for p in mine if mine[p] == {"slow"}), ["-m", "slow"])):
            if paths:
                commands.append([*pytest, *paths, *marker, "-q"])
    return commands


# --- 予想の時間 -----------------------------------------------------------------------------


def load_durations(root: Path) -> dict[str, dict]:
    try:
        return json.loads((root / DURATIONS).read_text(encoding="utf-8"))["files"]
    except (OSError, ValueError, KeyError):
        return {}


def estimate(items: set[Item], durations: dict[str, dict]) -> tuple[float, list[tuple[float, str]], int]:
    """`(合計の秒, 遅い順の (秒, ファイル), 実測の無いファイルの数)`。"""
    seconds: dict[str, float] = {}
    unknown: set[str] = set()
    for path, kind in items:
        known = durations.get(path)
        if known is None:
            unknown.add(path)
        else:
            seconds[path] = seconds.get(path, 0.0) + known.get(kind, 0.0)
    return sum(seconds.values()), sorted(((s, p) for p, s in seconds.items()), reverse=True), len(unknown)


def _human(seconds: float) -> str:
    return f"{int(seconds) // 60}分{int(seconds) % 60:02d}秒" if seconds >= 60 else f"{seconds:.0f}秒"


# --- 記録 -----------------------------------------------------------------------------------


def load_runs(root: Path) -> list[RunRecord]:
    try:
        lines = (root / _RUNS).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            raw = json.loads(line)
            raw["items"] = [tuple(i) for i in raw["items"]]
            raw["parts"] = [Part(**p) for p in raw.get("parts", [])]
            out.append(RunRecord(**raw))
        except (ValueError, TypeError, KeyError):
            continue
    return out


def save_run(root: Path, record: RunRecord) -> None:
    path = root / _RUNS
    path.parent.mkdir(parents=True, exist_ok=True)
    recent = [r for r in load_runs(root) if record.started - r.started < _MAX_AGE_SEC][-(_MAX_RUNS - 1):]
    draft = path.with_suffix(".tmp")
    draft.write_text("".join(json.dumps(asdict(r), ensure_ascii=False) + "\n" for r in [*recent, record]), encoding="utf-8")
    draft.replace(path)


def new_record(root: Path, base: str, items: set[Item], since: str = "") -> RunRecord:
    return RunRecord(started=time.time(), head=git(root, "rev-parse", "HEAD").strip(), dirty=dirty_hash(root),
                     merge_base=git(root, "merge-base", base, "HEAD").strip(), environment=environment_hash(),
                     items=sorted(items), since=since)


def _unusable(old: RunRecord, now: RunRecord) -> str:
    """`old` の結果を `now` の検収に使えない理由。使えるなら空。"""
    checks = ((old.head != now.head, "コミットが違います"),
              (bool(old.dirty or now.dirty), "未コミットか未追跡の変更があります"),
              (old.moved, "流している間にコミットか作業ツリーが変わりました"),
              (old.merge_base != now.merge_base, "比較の基点が違います"),
              (old.environment != now.environment, "Python・パッケージ・環境変数が違います"),
              (not set(now.items) <= set(old.items), "流していない試験があります"),
              (old.returncode != 0, f"成功していません（終了コード {old.returncode}）"),
              (bool(old.outages), f"サービスの停止で飛ばした試験が {old.outages} 件あります"),
              (now.started - old.started > _MAX_AGE_SEC, "24 時間を過ぎています"))
    return next((why for bad, why in checks if bad), "")


def reusable_run(root: Path, record: RunRecord) -> tuple[RunRecord | None, str]:
    """`(検収に使える前の回, 無いときの理由)`。新しい順に見て、同じコミットで成功しなかった回があれば、それより前の成功は使わない。"""
    first = ""
    for old in reversed(load_runs(root)):
        why = _unusable(old, record)
        if not why:
            return old, ""
        failed = old.head == record.head and not old.dirty and old.returncode
        first = first or ("同じコミットで、後から流した回が成功していません" if failed else why)
        if failed:
            break
    return None, first or "この作業場所で流した記録がありません"


def is_commit(root: Path, ref: str) -> bool:
    return not subprocess.run(["git", "cat-file", "-e", ref + "^{commit}"], cwd=root, capture_output=True).returncode


def items_after(root: Path, since: str, record: RunRecord, changed_since: set[Item]) -> tuple[set[Item], str]:
    """`since` のコミットで流した回の結果を引き継ぎ、残りだけを返す。`(流す単位, 引き継げない理由)`。

    残り＝前の回で流していないもの＋`since` より後の変更に関係するもの＋前の回で落ちたか飛ばしたファイル＋外のサービスを使うスイート。
    引き継げないときは全部を返す。
    """
    need = set(record.items)
    if not is_commit(root, since):
        return need, f"コミット {since} が見つかりません"
    sha = git(root, "rev-parse", since + "^{commit}").strip()
    if subprocess.run(["git", "merge-base", "--is-ancestor", sha, "HEAD"], cwd=root).returncode:
        return need, f"{since} は今のコミットの祖先ではありません"
    past = [r for r in load_runs(root) if r.head == sha and not r.dirty and r.returncode in (0, 1) and not r.since and not r.moved and r.items]
    if not past:
        return need, f"{since} を未コミットの変更なしで最後まで流した記録がありません"
    old = past[-1]
    if old.merge_base != record.merge_base:
        return need, "基点が前の回と違います"
    if old.environment != record.environment:
        return need, "Python・パッケージ・環境変数が前の回と違います"
    if time.time() - old.started > _MAX_AGE_SEC:
        return need, "前の回から 24 時間を過ぎています"
    here = [f for r in load_runs(root) if r.head == record.head and not r.dirty for f in r.failed_files]      # 今のコミットで落ちたもの
    again = {*old.failed_files, *old.skipped_files, *here}
    if (not all(f.startswith("tests/") for f in again) or bool(old.returncode) != bool(old.failed_files)
            or bool(old.skipped) != bool(old.skipped_files)):
        return need, "前の回で落ちたか飛ばした試験のファイルが特定できません"
    kept = {i for i in set(old.items) - changed_since if i[0].startswith(_REUSABLE_SUITES) and i[0] not in again}
    return need - kept, ""


# --- 実行 -----------------------------------------------------------------------------------


def _read_junit(path: Path, root: Path) -> tuple[int, int, int, set[str], set[str], dict[str, float]]:
    """pytest の結果の XML → `(件数, 飛ばした件数, そのうちサービスの停止, 落ちたファイル, 飛ばした試験のあるファイル, ファイルごとの秒)`。"""
    total = skipped = outages = 0
    failed: set[str] = set()
    passed_over: set[str] = set()
    seconds: dict[str, float] = {}
    for case in ET.parse(path).getroot().iter("testcase"):
        parts = (case.get("classname") or case.get("name") or "").split(".")
        while parts and not (root / ("/".join(parts) + ".py")).is_file():
            parts.pop()
        name = "/".join(parts) + ".py" if parts else "(不明)"
        total += 1
        over = case.find("skipped")
        if over is not None:
            skipped += 1
            outages += bool(_RE_OUTAGE.search(f"{over.get('message') or ''} {over.text or ''}"))
            passed_over.add(name)
        if case.find("failure") is not None or case.find("error") is not None:
            failed.add(name)
        seconds[name] = seconds.get(name, 0.0) + float(case.get("time") or 0)
    return total, skipped, outages, failed, passed_over, seconds


def _part_name(cmd: list[str]) -> str:
    """表示用の名前（スイートと、印で絞っていればその印）。"""
    suites = sorted({a.split("/")[1] for a in cmd if a.startswith("tests/") and "/" in a})
    return "+".join(suites) + (f"（{cmd[cmd.index('-m', 3) + 1]}）" if "-m" in cmd[3:] else "")


def run(root: Path, commands: list[list[str]], record: RunRecord, *, split: bool = False) -> RunRecord:
    """コマンドを順に流して記録する。最初に出た非ゼロを終了コードにし、後のスイートも流す。"""
    env = {**os.environ, "SHERPA_USE_FIXTURES": "1", "PYTEST_ADDOPTS": ""}     # 外からの指定で、試験を絞ったり途中で止めたりさせない
    failed: set[str] = set()
    passed_over: set[str] = set()
    codes: list[int] = []
    begin = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="sherpa-gate-") as tmp:
        for i, cmd in enumerate(commands):
            report, started = Path(tmp) / f"{i}.xml", time.monotonic()
            if split and cmd[3:5] == ["tests/unit", "tests/contract"]:
                from scripts.ci import gate_shards
                codes.append(gate_shards.run(root, cmd, env, report))
            else:
                codes.append(subprocess.run([*cmd, f"--junitxml={report}"], cwd=root, env=env).returncode)
            try:
                total, skipped, outages, bad, over, seconds = _read_junit(report, root)
                if split:
                    for path, elapsed in sorted(seconds.items(), key=lambda pair: -pair[1])[:10]:
                        print(f"  {elapsed:.2f} 秒 {path}", flush=True)
            except (OSError, ET.ParseError):
                total, skipped, outages, bad, over = 0, 0, 0, {"(結果なし)"}, set()
                codes[-1] = codes[-1] if codes[-1] not in (0, 5) else 2     # 何を確かめたか分からない回を成功にしない
            record.parts.append(Part(_part_name(cmd), codes[-1], total, skipped, round(time.monotonic() - started, 1), outages))
            record.tests, record.skipped = record.tests + total, record.skipped + skipped
            failed |= bad
            passed_over |= over
    record.seconds = round(time.monotonic() - begin, 1)
    record.failed_files, record.skipped_files = sorted(failed), sorted(passed_over)
    # 1（試験が落ちた）以外の非ゼロは、収集や中断の失敗。引き継ぎに使わせない。
    # 5（1 件も選ばれない）は、印で絞ったコマンドに限って問題にしない。ただし全体で 0 件なら成功にしない。
    codes = [0 if c == 5 and "-m" in cmd[3:] else c for c, cmd in zip(codes, commands, strict=True)]
    record.returncode = next((c for c in codes if c not in (0, 1)), max(codes, default=0)) or (0 if record.tests else 5)
    record.moved = (git(root, "rev-parse", "HEAD").strip(), dirty_hash(root)) != (record.head, record.dirty)
    save_run(root, record)
    return record


class AlreadyRunning(RuntimeError):
    pass


def hold_worktree(root: Path):
    """この作業場所のゲートの札を取る（プロセスが終われば外れる）。ほかのゲートが流れていれば `AlreadyRunning`。"""
    _LOCK_DIR.mkdir(parents=True, exist_ok=True)
    path = _LOCK_DIR / (hashlib.sha256(str(root).encode()).hexdigest()[:16] + ".lock")
    handle = path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.seek(0)
        holder = handle.read().strip()
        handle.close()
        raise AlreadyRunning(holder) from None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{root}（{time.strftime('%H:%M')} から・プロセス {os.getpid()}）")
    handle.flush()
    return handle


def others_running() -> list[str]:
    """ほかの作業場所で流れているゲート。"""
    out = []
    for path in sorted(_LOCK_DIR.glob("*.lock")) if _LOCK_DIR.is_dir() else []:
        with path.open("r", encoding="utf-8") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                out.append(f.read().strip())
    return out


# --- 流す前の確かめ -------------------------------------------------------------------------


def _reachable(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def missing_services(suites: set[str]) -> list[str]:
    """`suites` の試験が使うサービスのうち、届かないもの（流す前に気づくための目安。確かめられたかどうかは、飛ばした理由で判定する）。
    Postgres は単体・契約の一部も使う。"""
    from psycopg import conninfo

    env = os.environ
    places: dict[str, tuple[str, int]] = {}
    if suites & {"unit", "contract", "api", "integration"}:
        dsn = conninfo.conninfo_to_dict(env.get("SHERPA_TEST_PG_DSN") or env.get("SHERPA_PG_DSN") or env.get("DATABASE_URL") or "")
        places["Postgres"] = (dsn.get("host") or env.get("PGHOST") or "127.0.0.1", int(dsn.get("port") or env.get("PGPORT") or 5432))
    if suites & {"api", "integration"}:
        for name, value, default in (("Neo4j", env.get("NEO4J_URI"), f"bolt://127.0.0.1:{env.get('SHERPA_NEO4J_BOLT_PORT') or 7687}"),
                                     ("Elasticsearch", env.get("ES_URL"), f"http://127.0.0.1:{env.get('SHERPA_ES_PORT') or 9200}")):
            url = urlsplit(value or default)
            places[name] = (url.hostname or "127.0.0.1", url.port or urlsplit(default).port)
    return [f"{name}（{host}:{port}）" for name, (host, port) in places.items() if not _reachable(host, port)]


def preflight(root: Path, changed_files: list[str], items: set[Item]) -> tuple[list[str], list[str]]:
    """`(流しても無駄なので止める理由, 知らせるだけのこと)`。"""
    stop = [f"{m} が {sys.executable} にありません（PY= で開発用の venv を指定してください）"
            for m in ("pytest", "psycopg", "fastapi") if importlib.util.find_spec(m) is None]
    for f in changed_files:
        path = root / f
        if f.endswith(".py") and path.is_file() and not f.startswith(("fixtures/", "tests/fixtures/")):
            try:
                compile(path.read_text(encoding="utf-8"), f, "exec", dont_inherit=True)
            except (SyntaxError, ValueError) as e:
                stop.append(f"構文エラー: {f}:{getattr(e, 'lineno', '?')}")
    notes = []
    notes += [f"{name} に届きません。API・結合の試験は飛ばされ、確かめたことになりません"
              for name in missing_services({p.split("/")[1] for p, _ in items})]
    notes += [f"ほかの作業場所でゲートが流れています（時間が延びます）: {who}" for who in others_running()]
    return stop, notes


def summary_lines(items: set[Item], durations: dict[str, dict], escalation: list[str]) -> list[str]:
    """流す前に見せるまとめ。"""
    files = sorted({p for p, _ in items})
    suites: dict[str, int] = {}
    for p in files:
        suites[p.split("/")[1]] = suites.get(p.split("/")[1], 0) + 1
    total, slowest, unknown = estimate(items, durations)
    lines = ["試験のファイル: " + ("・".join(f"{s} {n}" for s, n in suites.items()) or "なし"),
             "全件への昇格: " + ("あり" if escalation else "なし")]
    if durations:
        lines.append(f"予想の時間: 約{_human(total)}（{DURATIONS} の実測の合計。起動の時間は別"
                     + (f"・実測の無いファイル {unknown} 件" if unknown else "") + "）")
        lines += [f"  時間のかかる試験: {p} {_human(s)}" for s, p in slowest[:5] if s >= 5]
    return lines


def reuse_lines(items: set[Item], past: tuple[RunRecord | None, str], dry_run: bool) -> list[str]:
    """検収に使える前の回の知らせ。ログと突き合わせる行は、流さないときだけ出す（途中で止まったログに、前の回の行を残さない）。"""
    old, why = past
    if not items:
        return ["検収に使える結果: 流す試験がありません"]
    if old is None:
        return [f"検収に使える結果: なし（{why}）"]
    if not dry_run:
        return ["同じ条件で通った結果がもうあります（make gate-plan で確かめれば、流し直さなくてよい）"]
    return ["検収に使える結果: あり（流し直さなくてよい。渡されたログに次の行があることを確かめる）", f"  {_identity(old)}",
            *([f"  飛ばした試験のあるファイル: {', '.join(old.skipped_files)}"] if old.skipped_files else [])]


def _identity(record: RunRecord) -> str:
    """ログと記録を突き合わせるための 1 行。"""
    return (f"ゲートの結果: 記録 {time.strftime('%m/%d %H:%M:%S', time.localtime(record.started))}・コミット {record.head[:9]}・基点 {record.merge_base[:9]}・"
            f"終了コード {record.returncode}・{record.tests} 件（スキップ {record.skipped}）")


def result_line(record: RunRecord, expected: float) -> str:
    notes = ((record.dirty, "未コミットか未追跡の変更あり（検収に使えません）"),
             (record.moved, "流している間にコミットか作業ツリーが変わりました（検収に使えません）"),
             (record.outages, f"サービスの停止で飛ばした {record.outages} 件（確かめたことになりません）"),
             (expected, f"予想 {_human(expected)}"),
             (record.failed_files, f"落ちたファイル {', '.join(record.failed_files)}"))
    return _identity(record) + "\n  " + "・".join([f"実際 {_human(record.seconds)}", *(text for shown, text in notes if shown)])


def write_durations(root: Path, reports: list[str]) -> int:
    """`種類=結果の XML`（種類は fast・slow・both）から、予想に使う実測の表を作り直す。"""
    files: dict[str, dict] = {}
    for spec in reports:
        kind, _, path = spec.partition("=")
        seconds = _read_junit(Path(path), root)[-1]
        for name, value in seconds.items():
            entry = files.setdefault(name, {})
            key = "fast" if kind == "both" else kind
            entry[key] = round(entry.get(key, 0.0) + value, 2)
    head = {"measured": time.strftime("%Y-%m-%d"), "commit": git(root, "rev-parse", "--short", "HEAD").strip()}
    rows = ",\n".join(f"{json.dumps(k, ensure_ascii=False)}:{json.dumps(v)}" for k, v in sorted(files.items()))
    (root / DURATIONS).write_text(json.dumps(head)[:-1] + ', "files": {\n' + rows + "\n}}\n", encoding="utf-8")
    return len(files)


if __name__ == "__main__":
    print(f"{write_durations(Path(__file__).resolve().parents[2], sys.argv[1:])} ファイルの秒数を {DURATIONS} に書きました")
