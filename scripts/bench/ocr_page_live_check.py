#!/usr/bin/env python3
"""ページの OCR（`pdf_page_ocr`）を、Paddle を入れた本物の OCR のワーカーのコンテナで通す確かめ（OpenAI・Codex は呼ばない）。

専用の資料フォルダ（スキャンのページの画像から作る PDF と `tests/_scan_pdf.py` の PDF）を、専用のデータベースと一時の置き場へ取り込み、
OCR のワーカーを専用の compose のプロジェクトで起こし（`docker-compose.yml` の `ocr-worker` の定義のまま・今の `sherpa/` を読み取り専用で重ね、
開発用の PostgreSQL がつながっている OCR 用の閉じたネットワークに足を出す）、
窓口を別プロセスで起こして、公式 `mcp` のクライアントで `pdf_page_ocr` を直接呼ぶ。終わりにコンテナ・データベース・置き場を片付ける。
合否（終了コード 1）は区分と中身、片付けで残った物があるかだけ。時間とメモリは表に出すだけ。イメージ・モデルが無い・動かせないときは、取り寄せも作成もせず「未確認」で終わる。
`--rehearse` は台本そのものの予行（Docker を使わず、製品のワーカーの主ループを偽の推論で回す）で、本物の OCR の確かめにはならない。
設計: docs/design/codex.md「MCP の道具」、docs/design/rag.md「OCR（非同期・隔離ワーカー）」

実行: `make ocr-page-live`（準備: 127.0.0.1:5432 の開発用 PostgreSQL・イメージ `sherpa/ocr-worker:paddleocr-3.7.0-cpu`・OCR のモデル）
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from scripts.dev import codex_compat as cc   # noqa: E402  (CheckResult を共有する)
from mcp_http_live_check import LIVE_DB, Window, _free_port, _live_dsn   # noqa: E402

CHECK_DB = "sherpa_ocr_page_live"
WORLD = "ocr-page-live"
PROJECT = "sherpa-ocr-page-live"
IMAGE = "sherpa/ocr-worker:paddleocr-3.7.0-cpu"
USER_PREFIX = "ocr-page-live-"
SCAN_IMAGE = ROOT / "fixtures" / "eval" / "office_ja" / "assets" / "scan-page.png"
DOC_FIRST, DOC_MANY, DOC_TEXT = "in/scan-a.pdf", "in/scan-b.pdf", "in/three.pdf"
DOC_SENSITIVE, DOC_OUTSIDE = "in/credentials.pdf", "out/three.pdf"
SCOPE = ["in"]
TOOL = "pdf_page_ocr"
OBSERVATION_MARK = "AI画像観測"   # 完了の結果の observation_kind の先頭（OCR の文字であることの印）
OTHER_TOOL = ("list_docs", {"limit": 20, "offset": 0})
STRIP_ENV = ("OPENAI_", "AZURE_OPENAI")
READ_TIMEOUT_SEC = 180.0   # 道具の期限（既定 120 秒）より長く待つ
STALE_MARGIN_SEC = 15.0
REHEARSE_READ_SEC = 1.0
REHEARSE_LINES = ("予行の 1 行目", "予行の 2 行目")
REHEARSAL_ENV = "OCR_PAGE_LIVE_REHEARSAL_MARK"   # 台本が予行のワーカーへ渡す印（同じ値を一時の置き場の REHEARSAL_MARK に書く）
REHEARSAL_MARK = "rehearsal.mark"
ISOLATED_DIRS = (("derived", "SHERPA_DERIVED_DIR"), ("observations", "SHERPA_OBSERVATION_DIR"), ("kb", "SHERPA_OCR_WORLD_ROOT"))
TERMINAL = ("succeeded", "failed", "stale", "cancelled")
LABELS = {
    "0_prepare": f"準備（専用のデータベース {CHECK_DB}・資料フォルダ {WORLD} を取り込み、振り分けの一覧ができる）",
    "0_window": "準備（窓口を起こす）",
    "1_text": "1. 画像だけのページを頼むと、文字が返る",
    "2_no_target": "2. 文字の層があるページ（OCR の対象に選ばれていないページ）は ocr_no_target",
    "3_again": "3. 成功済みのページをもう一度頼むと、すぐ返る（待たない）",
    "4_published": "4. 急ぎで読んだ文字が、その文書の残りの仕事が終わった後、公開（観測のファイル）に入る",
    "5_concurrent": "5. 別々の鍵・別々のページを同時に頼む。その間、同じ窓口のほかの道具が混雑にならずに通る",
    "6a_never": "6a. OCR のワーカーを起こす前に頼むと ocr_worker_unavailable（行が積まれない）",
    "6b_stopped": "6b. OCR のワーカーを止めた後に頼むと ocr_worker_unavailable（行が積まれない）",
    "7_refused": "7. 秘匿名の PDF・範囲の外の PDF は断られ、行が積まれない",
    "8_profile": "8. 窓口のプロセスとワーカーのコンテナの OCR の設定（engine profile）が一致する",
}


# ---------------------------------------------------------------------------
# 隔離（専用のデータベース・一時の置き場・資料フォルダ）
# ---------------------------------------------------------------------------

def _dsn(db: str = CHECK_DB) -> str:
    return _live_dsn().replace(f"dbname={LIVE_DB}", f"dbname={db}")


def _admin(sql: str, params: tuple = ()):
    """開発用の PostgreSQL の管理用のデータベースで 1 文を流す（結果があれば最初の行を返す）。"""
    import psycopg
    with psycopg.connect(_dsn("postgres"), autocommit=True, connect_timeout=5) as c:
        cur = c.execute(sql, params)
        return cur.fetchone() if cur.description else None


def _drop_db() -> None:
    """専用のデータベースを消す（つないだままの接続は切る）。ほかのデータベースには触らない。"""
    _admin(f'DROP DATABASE IF EXISTS "{CHECK_DB}" WITH (FORCE)')


def _recreate_db() -> None:
    """専用のデータベースを空で作り直す（資料フォルダは 1 本しか登録できないので、毎回空から始める）。"""
    _drop_db()
    _admin(f'CREATE DATABASE "{CHECK_DB}"')


def _db_exists() -> bool:
    return _admin("SELECT 1 FROM pg_database WHERE datname = %s", (CHECK_DB,)) is not None


def _isolate(tmp: Path, port: int) -> None:
    """このプロセス（と、ここから起こす窓口・ワーカー）の環境を、専用のデータベースと一時の置き場に向ける。

    守ること: sherpa を import する前に呼ぶ。ES・Neo4j・埋め込み・OpenAI へは向けない。`.env` は読まない（窓口とワーカーに同じ環境変数だけを渡す）。
    """
    for key in [k for k in os.environ if k.startswith(STRIP_ENV)]:
        os.environ.pop(key)
    os.environ.pop("SHERPA_OCR_ENABLED", None)
    os.environ.update({
        "SHERPA_PG_DSN": _dsn(), "SHERPA_MCP_HTTP_PORT": str(port),
        "SHERPA_DERIVED_DIR": str(tmp / "derived"), "SHERPA_OBSERVATION_DIR": str(tmp / "observations"),
        "SHERPA_USERS_DIR": str(tmp / "users"), "SHERPA_KB_DIR": str(tmp / "kb-unused"), "RUN_DIR": str(tmp / "run"),
        "SHERPA_OCR_WORLD_ROOT": str(tmp / "kb"),
        "SHERPA_DISABLE_EMBED": "1", "ES_URL": "http://127.0.0.1:9", "NEO4J_URI": "bolt://127.0.0.1:9",
    })
    for name in ("derived", "observations", "users", "run"):
        (tmp / name).mkdir(parents=True, exist_ok=True)


def _build_corpus(src: Path, pages: int) -> None:
    """資料フォルダを作る。スキャンの PDF（画像だけのページ・ページごとに違う印を描く）と、`three_page_pdf`（3 ページ目が文字だけ）。"""
    from PIL import Image, ImageDraw
    from tests._scan_pdf import three_page_pdf
    base = Image.open(SCAN_IMAGE).convert("RGB")

    def scan(rel: str, count: int, tag: str) -> None:
        images = []
        for n in range(1, count + 1):
            image = base.copy()
            ImageDraw.Draw(image).text((70, 760), f"PAGE {tag}-{n:02d}", fill=(0, 0, 0))
            images.append(image)
        path = src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        images[0].save(path, "PDF", resolution=100.0, save_all=True, append_images=images[1:])

    scan(DOC_FIRST, 2, "A")
    scan(DOC_MANY, pages, "B")
    for rel in (DOC_TEXT, DOC_SENSITIVE, DOC_OUTSIDE):
        three_page_pdf(src / rel)


def _ingest(src: Path) -> str | None:
    """OCR を入にして資料フォルダを登録し、取り込む（グラフ・全文索引へは入れない）。振り分けの一覧ができていなければ理由を返す。"""
    from sherpa import store, worlds
    from sherpa.ingest import ocr_page_target
    from sherpa.store import db
    db.init_schema()
    store.set_system_settings(USER_PREFIX + "admin", {"ocr_enabled": True})
    res = worlds.register(WORLD, str(src), reflect=False)
    if res.get("status") == "failed":
        return f"取り込みが失敗で終わりました: {res.get('flags')}"
    expect = {(DOC_FIRST, 1): ocr_page_target.FOUND, (DOC_MANY, 1): ocr_page_target.FOUND,
              (DOC_TEXT, 3): ocr_page_target.NO_TARGET}
    got = {k: ocr_page_target.page_target(WORLD, *k).status for k in expect}
    return None if got == expect else f"振り分けの一覧が想定と違います: {got}"


# ---------------------------------------------------------------------------
# 鍵と、公式 mcp のクライアント
# ---------------------------------------------------------------------------

def _open_key(name: str, tmp: Path, scope: list[str] | None = None):
    """利用者 1 人の鍵を、回答の側と同じ `open_turn` で発行する。戻りはターンの状態（`_close_keys` に渡す）。"""
    from sherpa.providers.codex import mcp_http_turn
    if scope is None:
        scope = SCOPE.copy()
    home = tmp / "homes" / name
    home.mkdir(parents=True, exist_ok=True)
    st = SimpleNamespace(codex_home=home, _mcp_http=None, turn_uid=f"{USER_PREFIX}{name}", sp=scope, _ask_disabled=False,
                         _layer=None, _rules=None, _mcp_budget_env={}, _wall_clock_state={"hit": False}, _wall_clock_limit_s=900,
                         uid=f"{USER_PREFIX}{name}", popen_env={})
    mcp_http_turn.open_turn(SimpleNamespace(world=WORLD, conversation_id=None), st)
    return st


def _close_keys(sts: list) -> None:
    from sherpa.providers.codex import mcp_http_turn
    for st in sts:
        with contextlib.suppress(Exception):
            mcp_http_turn.finish_turn(st)


@dataclass
class Call:
    """道具の 1 回の呼び出しの結果。`failure` はつなげなかった・返らなかったときの理由。"""
    name: str
    sec: float
    body: dict
    failure: str = ""

    @property
    def kind(self) -> str:
        """完了・途中まで・混雑・断られた理由のコード、のどれか。"""
        from sherpa.mcp_http import limits
        if self.failure:
            return "つながらない"
        err = self.body.get("error")
        if err == limits.BUSY_ERROR:
            return "混雑"
        if err:
            return str(self.body.get("error_code") or "断り")
        return "途中まで" if self.body.get("truncated") and not self.body.get("byte_clipped") else "完了"


@contextlib.asynccontextmanager
async def _mcp(port: int, key: str):
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    client = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, trust_env=False,
                                timeout=httpx2.Timeout(30.0, read=READ_TIMEOUT_SEC))
    async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            yield session


async def _tool(session, name: str, args: dict) -> Call:
    started = time.perf_counter()
    try:
        res = await session.call_tool(name, args)
    except Exception as e:
        return Call(name, time.perf_counter() - started, {}, f"{type(e).__name__}: {str(e)[:160]}")
    text = res.content[0].text if getattr(res, "content", None) else ""
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    return Call(name, time.perf_counter() - started, body if isinstance(body, dict) else {"error": text[:160] or "(空の結果)"})


async def _calls(port: int, key: str, plan: list[tuple[str, dict]], until: asyncio.Event | None = None) -> list[Call]:
    """1 本のセッションで `plan` を順に呼ぶ。`until` を渡すと、それが立つまで `plan` を 0.5 秒おきに繰り返す。"""
    out: list[Call] = []
    try:
        async with _mcp(port, key) as session:
            while True:
                for name, args in plan:
                    out.append(await _tool(session, name, args))
                if until is None or until.is_set():
                    break
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(until.wait(), 0.5)
    except BaseException as e:
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        out.append(Call("(connect)", 0.0, {}, f"{type(e).__name__}: {str(e)[:160]}"))
    return out


def _ocr(port: int, st, doc_id: str, page: int) -> Call:
    return asyncio.run(_calls(port, st._mcp_http.key, [(TOOL, {"doc_id": doc_id, "page": page})]))[-1]


# ---------------------------------------------------------------------------
# 専用のデータベースの中の、仕事の行・生存の記録・公開
# ---------------------------------------------------------------------------

def _jobs(rel: str | None = None) -> list[dict]:
    """資料フォルダの仕事の行（`rel` を渡すとその文書だけ）。"""
    from sherpa.store.db import _connect
    with _connect() as c:
        rows = c.execute("SELECT id, source_rel_path, route_input_id, status, attempts, rush_at, rush_until FROM ocr_jobs "
                         "WHERE world = %s ORDER BY id", (WORLD,)).fetchall()
    return [row for row in rows if rel is None or row["source_rel_path"] == rel]


def _heartbeat() -> dict | None:
    from sherpa.store.db import _connect
    with _connect() as c:
        return c.execute("SELECT worker_id, engine_profile_hash, available, unavailable_reason, model_hashes_valid, status, "
                         "metadata, last_seen_at FROM ocr_worker_heartbeats ORDER BY last_seen_at DESC LIMIT 1").fetchone()


def _selected_inputs(rel: str) -> int:
    """その文書の振り分けの一覧の、選ばれた入力の数。"""
    from sherpa.ingest import ocr_page_target
    manifest = ocr_page_target.page_target(WORLD, rel, 1).manifest
    return sum(1 for d in manifest.decisions if d.status == "selected") if manifest is not None else 0


def _published(rel: str) -> bool:
    """その文書の選ばれた入力が全部仕事の行になって終わり、公開が今の仕事の行に追いついているか。"""
    from sherpa.store.db import _connect
    with _connect() as c:
        doc = c.execute("SELECT change_seq, published_seq FROM ocr_documents WHERE world = %s AND source_rel_path = %s",
                        (WORLD, rel)).fetchone()
    rows = _jobs(rel)
    return bool(doc and len(rows) == _selected_inputs(rel) and doc["published_seq"] == doc["change_seq"]
                and all(r["status"] in TERMINAL for r in rows))


def _states(rows: list[dict]) -> str:
    return "・".join(f"{s} {sum(1 for r in rows if r['status'] == s)}" for s in sorted({r["status"] for r in rows})) or "なし"


def _observation_texts(rel: str) -> list[str] | None:
    """その文書の grep 用の OCR の平文の本文の行（見出しを除く）。平文が無ければ None。"""
    from sherpa import worlds
    from sherpa.ingest import ocr_text
    path = ocr_text.document_path(ocr_text.tree_dir(worlds.observation_dir(WORLD)), rel)
    if not path.is_file():
        return None
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if not line.startswith("#")]


def _wait(cond, seconds: float, step: float = 0.5) -> float | None:
    """`cond()` が真になるまで待つ。かかった秒数を返す。`seconds` を過ぎたら None。"""
    started = time.monotonic()
    while True:
        if cond():
            return time.monotonic() - started
        if time.monotonic() - started >= seconds:
            return None
        time.sleep(step)


# ---------------------------------------------------------------------------
# OCR のワーカー（本物のコンテナ・予行）
# ---------------------------------------------------------------------------

def _run(cmd: list[str], *, timeout: float = 120, env: dict | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 255, "", f"{type(e).__name__}: {e}")


def _tail(text: str, lines: int = 3) -> str:
    return " | ".join(text.strip().splitlines()[-lines:])[:400]


def _dev_pg_network() -> tuple[str | None, str]:
    """開発用の PostgreSQL のコンテナがつながっている OCR 用の閉じたネットワークの名前。見つからなければ (None, 理由)。"""
    names = _run(["docker", "ps", "--filter", "label=com.docker.compose.service=postgres", "--format", "{{.Names}}"]).stdout.split()
    found: list[tuple[str, str]] = []
    for name in names:
        try:
            info = json.loads(_run(["docker", "inspect", "-f", "{{json .NetworkSettings}}", name]).stdout or "{}")
        except ValueError:
            continue
        if not any(str(b.get("HostPort")) == "5432" for b in (info.get("Ports") or {}).get("5432/tcp") or []):
            continue   # 守ること: 台本がつなぐ 127.0.0.1:5432 と同じ PostgreSQL だけを採る（別のスタックの物を選ばない）
        found += [(net, name) for net in info.get("Networks") or {} if net.endswith("ocr-internal")]
    if len(found) == 1:
        return found[0]
    return None, ("ホストの 5432 へ出している開発用の PostgreSQL のコンテナ（ocr-internal につながったもの）が"
                  + ("見つかりません" if not found else f" 1 つに決まりません（{'・'.join(n for _, n in found)}）"))


def _preflight() -> tuple[list[str], dict]:
    """本物のワーカーを起こせない理由の一覧（空なら起こせる）と、起こすのに使う値。取り寄せ・作成はしない。"""
    from sherpa.ingest import ocr_engine
    blockers: list[str] = []
    use: dict = {"cache": Path(os.environ.get("SHERPA_OCR_MODEL_CACHE") or ROOT / "data" / "ocr-models").resolve()}
    profile = ocr_engine.PADDLE_CPU_PROFILE
    avail = ocr_engine.paddle_availability(use["cache"])
    if not avail.model_hashes_valid:
        want = (profile.detection_model, profile.recognition_model)
        lack = [n for n in want if n not in avail.model_hashes]
        blockers.append(f"OCR のモデルがありません／固定した中身と合いません（置き場 {use['cache']}・要るもの {'・'.join(want)}・"
                        f"{'無いもの ' + '・'.join(lack) if lack else '中身のハッシュが違う'}。`make ocr-models` で取得できます）")
    if shutil.which("docker") is None or _run(["docker", "info"], timeout=30).returncode != 0:
        return blockers + ["Docker を使えません（docker が無い・デーモンに届かない）"], use
    platform = _run(["docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}", IMAGE]).stdout.strip()
    if not platform:
        blockers.append(f"イメージ {IMAGE} がありません（`make start` か `scripts/ocr/ocr-up.sh` で作れます）")
    else:
        probe = _run(["docker", "run", "--rm", "--pull", "never", "--network", "none", "--platform", platform,
                      "--entrypoint", "python", IMAGE, "-c", "print('ok')"], timeout=180)
        if probe.returncode != 0 or "ok" not in probe.stdout:
            blockers.append(f"この Docker ではイメージ {IMAGE}（{platform}）を動かせません: {_tail(probe.stderr or probe.stdout)}")
    use["network"], why = _dev_pg_network()
    if use["network"] is None:
        blockers.append(why)
    return blockers, use


def _budget() -> dict:
    """ワーカーのメモリと CPU の割り振り（`scripts/ocr/ocr-up.sh` と同じ計算）。取れなければ空（compose の既定）。"""
    keys = ("SHERPA_OCR_MEMORY_LIMIT", "SHERPA_OCR_CPUS_RESOLVED", "SHERPA_OCR_THREADS_RESOLVED")
    script = '. "$1/scripts/lib/mem_budget.sh" && mem_budget_apply && for k in ' + " ".join(keys) + \
             '; do eval "v=\\${$k:-}"; [ -n "$v" ] && echo "$k=$v"; done; true'
    out = _run(["bash", "-c", script, "bash", str(ROOT)], timeout=60).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if line.split("=", 1)[0] in keys)


def _owned(kind: str) -> tuple[list[str], bool]:
    """専用のプロジェクトの印（ラベル）が付いた `kind`（container・network・volume）の名前の一覧と、一覧を引けたか。"""
    out = _run(["docker", kind, "ls", *(["-a"] if kind == "container" else []), "--filter",
                f"label=com.docker.compose.project={PROJECT}", "--format", "{{.Names}}" if kind == "container" else "{{.Name}}"])
    return out.stdout.split(), out.returncode == 0


class ContainerWorker:
    """本物の OCR のワーカー。専用の compose のプロジェクトで `ocr-worker` だけを起こし、終わりに消す。"""
    label = "本物のコンテナ"

    def __init__(self, tmp: Path, use: dict):
        override = tmp / "compose.override.json"
        external = {"external": True, "name": use["network"]}
        override.write_text(json.dumps({
            "services": {"ocr-worker": {
                "pull_policy": "never", "restart": "no", "environment": {"PGDATABASE": CHECK_DB},
                "volumes": [{"type": "bind", "source": str(ROOT / "sherpa"), "target": "/app/sherpa", "read_only": True}]}},
            "networks": {"ocr-internal": external, "default": external}}), encoding="utf-8")
        empty = tmp / "compose.env"
        empty.write_text("", encoding="utf-8")
        self.base = ["docker", "compose", "--env-file", str(empty), "-p", PROJECT, "-f", str(ROOT / "docker-compose.yml"),
                     "-f", str(ROOT / "docker" / "ocr" / "compose.version.yml"), "-f", str(override), "--profile", "ocr"]
        self.env = dict(os.environ, SHERPA_OCR_MODEL_CACHE=str(use["cache"]), **_budget())
        self.env.setdefault("SHERPA_OCR_UID", str(os.getuid()))
        self.env.setdefault("SHERPA_OCR_GID", str(os.getgid()))
        self.cid = ""
        self.mem_peak_mb = 0.0
        self._stop = threading.Event()
        self._sampler = threading.Thread(target=self._sample, daemon=True)

    def resources(self) -> str:
        return "・".join(f"{k.removeprefix('SHERPA_OCR_').removesuffix('_RESOLVED').lower()}={self.env[k]}"
                        for k in ("SHERPA_OCR_MEMORY_LIMIT", "SHERPA_OCR_CPUS_RESOLVED", "SHERPA_OCR_THREADS_RESOLVED")
                        if self.env.get(k)) or "compose の既定"

    def start(self) -> str | None:
        up = _run(self.base + ["up", "-d", "--no-deps", "--no-build", "--pull", "never", "ocr-worker"], timeout=300, env=self.env)
        self.cid = (_run(self.base + ["ps", "-aq", "ocr-worker"], env=self.env).stdout.split() or [""])[0]
        if up.returncode != 0 or not self.cid:
            return f"compose up が失敗しました: {_tail(up.stderr)}"
        self._sampler.start()
        return None

    def _sample(self) -> None:
        while not self._stop.is_set():
            raw = _run(["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", self.cid], timeout=20).stdout.split("/")[0].strip()
            for unit, scale in (("GiB", 1024.0), ("MiB", 1.0), ("KiB", 1 / 1024.0)):
                if raw.endswith(unit):
                    with contextlib.suppress(ValueError):
                        self.mem_peak_mb = max(self.mem_peak_mb, float(raw[:-len(unit)]) * scale)
            self._stop.wait(1.0)

    def running(self) -> bool:
        return _run(["docker", "inspect", "-f", "{{.State.Running}}", self.cid]).stdout.strip() == "true"

    def profile(self) -> dict | None:
        """コンテナの中の OCR の設定（engine profile を決める値）。読めなければ None。"""
        code = ("import json; from dataclasses import asdict; from sherpa.ingest import ocr_engine as e; "
                "print(json.dumps(asdict(e.PADDLE_CPU_PROFILE)))")
        out = _run(["docker", "exec", self.cid, "python", "-c", code], timeout=120)
        with contextlib.suppress(ValueError):
            return json.loads(out.stdout.strip().splitlines()[-1]) if out.returncode == 0 else None
        return None

    def log_tail(self, lines: int = 12) -> str:
        out = _run(["docker", "logs", "--tail", str(lines), self.cid])
        return _tail(out.stdout + out.stderr, lines)

    def stop(self) -> None:
        _run(self.base + ["stop", "-t", "30", "ocr-worker"], timeout=120, env=self.env)

    def remove(self) -> list[str]:
        """専用のプロジェクトのコンテナと、その印が付いたボリュームを消す。残った物の一覧を返す。"""
        self._stop.set()
        if self._sampler.is_alive():
            self._sampler.join(25)
        _run(self.base + ["down", "-t", "30"], timeout=180, env=self.env)
        volumes = _owned("volume")[0]
        if volumes:
            _run(["docker", "volume", "rm", *volumes], timeout=60)
        left: list[str] = []
        for kind, label in (("container", "コンテナ"), ("network", "ネットワーク"), ("volume", "ボリューム")):
            names, listed = _owned(kind)
            left += [f"{label} {n}" for n in names] if listed else [f"{label}（一覧を引けないので、残っているか確かめられません）"]
        return left


class RehearsalWorker:
    """予行のワーカー。製品のワーカーの主ループを、推論だけ偽にして別プロセスで回す（Docker を使わない）。"""
    label = "予行（偽の推論）"
    mem_peak_mb = 0.0

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.log_path = tmp / "rehearsal-worker.log"
        self.proc: subprocess.Popen | None = None

    def resources(self) -> str:
        return "このマシンのプロセス"

    def start(self) -> str | None:
        mark = secrets.token_hex(16)
        (self.tmp / REHEARSAL_MARK).write_text(mark, encoding="utf-8")
        with open(self.log_path, "wb") as log:
            self.proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--rehearsal-worker"],
                                         env=dict(os.environ, **{REHEARSAL_ENV: mark}), cwd=str(ROOT), stdout=log,
                                         stderr=subprocess.STDOUT)
        return None

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def profile(self) -> dict | None:
        return None

    def log_tail(self, lines: int = 12) -> str:
        with contextlib.suppress(OSError):
            return _tail(self.log_path.read_text(encoding="utf-8", errors="replace"), lines)
        return "(ログなし)"

    def stop(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        self.proc.send_signal(signal.SIGTERM)
        try:
            self.proc.wait(30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(10)

    def remove(self) -> list[str]:
        self.stop()
        return [] if self.proc is None or self.proc.poll() is not None else [f"予行のワーカーのプロセス {self.proc.pid}"]


def _rehearsal_refusal() -> str | None:
    """予行のワーカーを動かしてはいけない理由。接続先が専用のデータベースで、置き場が台本の作った一時の置き場（台本の印つき）のときだけ None。"""
    if os.environ.get("SHERPA_PG_DSN") != _dsn():
        return f"接続先が専用のデータベース {CHECK_DB} ではありません"
    dirs = [Path(os.environ.get(key) or "/") for _, key in ISOLATED_DIRS]
    if [d.name for d in dirs] != [name for name, _ in ISOLATED_DIRS] or len({d.parent for d in dirs}) != 1:
        return "置き場が台本の作った一時の置き場ではありません"
    mark = os.environ.get(REHEARSAL_ENV, "")
    try:
        same = bool(mark) and (dirs[0].parent / REHEARSAL_MARK).read_text(encoding="utf-8") == mark
    except OSError:
        same = False
    return None if same else "台本が渡す印が、一時の置き場の印と合いません"


def _rehearsal_worker_main() -> int:
    """`--rehearsal-worker`: 製品のワーカーの `main` を、推論の境界（Paddle の有無の確かめとエンジン）だけ差し替えて回す。

    守ること: 台本が起こしたとき（`_rehearsal_refusal` が None）以外は、何もせずに 2 で返す。
    """
    why = _rehearsal_refusal()
    if why:
        print(f"予行のワーカーは台本（--rehearse）からだけ起こせます: {why}", file=sys.stderr)
        return 2
    from sherpa.ingest import ocr_engine, ocr_worker
    profile = ocr_engine.profile_hash()

    class Engine:
        engine_profile_hash = model_revision = profile
        loaded = False

        def predict(self, image_bytes: bytes, *, media_type: str) -> ocr_engine.OCRPrediction:
            time.sleep(REHEARSE_READ_SEC)
            return ocr_engine.OCRPrediction([ocr_engine.EngineLine(text=text, confidence=0.95, bbox=[1, 2 + 10 * n, 30, 10 + 10 * n],
                                                                   line_id=str(n)) for n, text in enumerate(REHEARSE_LINES)])

        def close(self) -> None:
            pass

    ocr_engine.paddle_availability = lambda cache_home=None: ocr_engine.OCRAvailability(
        True, None, True, "(rehearsal)", None, None, None, None, {}, profile)
    ocr_engine.PaddleProcessSupervisor = lambda cache_home=None: Engine()
    return ocr_worker.main(["--worker-id", "ocr-page-live-rehearsal", "--poll-seconds", "0.5"])


# ---------------------------------------------------------------------------
# 確かめる項目
# ---------------------------------------------------------------------------

@dataclass
class Ctx:
    port: int
    tmp: Path
    args: argparse.Namespace
    add: object
    worker: object = None
    first: Call | None = None

    def result(self, key: str, ok: bool | None, detail: str) -> None:
        self.add(cc.CheckResult(key, LABELS[key], ok, detail))


def _error_shape(call: Call) -> str:
    extra = call.failure or (str(call.body.get("error") or "")[:60] if call.kind == "断り" else "")
    return f"区分={call.kind}・{call.sec:.1f} 秒" + (f"・{extra}" if extra else "") + \
        (f"・job_error_code={call.body['job_error_code']}" if call.body.get("job_error_code") else "")


def _rush_marks(rows: list[dict]) -> list[tuple]:
    return [(r["id"], r["status"], r["attempts"], r["rush_at"], r["rush_until"]) for r in rows]


def _page_rows(rel: str, page: int) -> list[dict]:
    """その文書のそのページの、選ばれた入力の仕事の行。"""
    from sherpa.ingest import ocr_page_target
    ids = {d.route_input_id for d in ocr_page_target.page_target(WORLD, rel, page).decisions}
    return [r for r in _jobs(rel) if r["route_input_id"] in ids]


def _check_no_worker(ctx: Ctx, key: str, note: str = "") -> None:
    """ワーカーが動いていない状態で頼むと `ocr_worker_unavailable` で、仕事の行が増えず・急ぎも立たない。"""
    st = _open_key(key, ctx.tmp)
    try:
        before = _rush_marks(_jobs())
        call = _ocr(ctx.port, st, DOC_FIRST, 1)
        after = _rush_marks(_jobs())
    finally:
        _close_keys([st])
    ok = call.body.get("error_code") == "ocr_worker_unavailable" and before == after
    ctx.result(key, ok, f"{note}{_error_shape(call)}・仕事の行 前 {len(before)} 件 → 後 {len(after)} 件"
                        f"（{'変化なし' if before == after else '変化あり'}）")


def _check_refused(ctx: Ctx) -> None:
    """秘匿名の PDF・範囲の外の PDF は入口で断られ、その文書に急ぎの行が立たない。"""
    st = _open_key("refuse", ctx.tmp, scope=SCOPE)
    try:
        calls = {doc: _ocr(ctx.port, st, doc, 1) for doc in (DOC_SENSITIVE, DOC_OUTSIDE)}
    finally:
        _close_keys([st])
    rushed = [r for doc in calls for r in _jobs(doc) if r["rush_at"] is not None or r["rush_until"] is not None]
    refused = all(c.kind == "断り" and "text" not in c.body for c in calls.values())
    detail = "・".join(f"{'秘匿名' if doc == DOC_SENSITIVE else '範囲の外'}: {_error_shape(c)}" for doc, c in calls.items())
    ctx.result("7_refused", refused and not rushed, f"{detail}・急ぎの立った行 {len(rushed)} 件（範囲は {SCOPE}）")


def _check_profile(ctx: Ctx, hb: dict | None, wait_sec: float | None) -> bool:
    """窓口の側とワーカーの側の engine profile が同じか。ワーカーを使えるなら True。"""
    from dataclasses import asdict
    from sherpa.ingest import ocr_engine
    mine = ocr_engine.profile_hash()
    if hb is None:
        gone = not ctx.worker.running()
        ctx.result("8_profile", False if gone else None,
                   ("ワーカーが終わっていました" if gone else f"{ctx.args.start_wait:.0f} 秒待っても生存の記録が出ません")
                   + f"。ワーカーの記録の末尾: {ctx.worker.log_tail()}")
        return False
    if hb["engine_profile_hash"] != mine:
        theirs = ctx.worker.profile() or {}
        diff = {k: (v, theirs.get(k)) for k, v in asdict(ocr_engine.PADDLE_CPU_PROFILE).items() if theirs.get(k) != v}
        ctx.result("8_profile", False, f"食い違い（窓口の値, ワーカーの値）: {diff or '値を読めませんでした'}")
        return False
    if not hb["available"]:
        ctx.result("8_profile", None, f"engine profile は一致・ただしワーカーが使えない状態です（理由 {hb['unavailable_reason']}）。"
                                      f"ワーカーの記録の末尾: {ctx.worker.log_tail()}")
        return False
    ctx.result("8_profile", True, f"ワーカー: {ctx.worker.label}・engine profile {mine[:19]}… が一致・生存の記録まで {wait_sec:.1f} 秒"
                                  f"・状態 {hb['status']}・資源 {ctx.worker.resources()}")
    return True


def _check_first(ctx: Ctx) -> bool:
    """画像だけのページを頼むと文字が返る。期限内に読み終わらず混雑が返ったら、同じページをもう一度頼む。"""
    st = _open_key("first", ctx.tmp)
    try:
        asked = _states(_page_rows(DOC_FIRST, 1))
        tries: list[Call] = []
        while len(tries) < ctx.args.first_tries:
            tries.append(_ocr(ctx.port, st, DOC_FIRST, 1))
            if tries[-1].kind != "混雑" or not ctx.worker.running():
                break
    finally:
        _close_keys([st])
    call, total = tries[-1], sum(c.sec for c in tries)
    shape = (f"区分={call.kind}・{total:.1f} 秒（{len(tries)} 回・{'+'.join(f'{c.sec:.1f}' for c in tries)}）"
             f"・頼んだ時点のそのページの行: {asked}")
    if call.body.get("error_code") == "ocr_memory_wait":
        hb = _heartbeat() or {}
        ctx.result("1_text", None, f"{shape}・ワーカーが空きメモリを待っています（空き {(hb.get('metadata') or {}).get('mem_available_mb')} MB）")
        return False
    if call.kind == "混雑":
        gone = not ctx.worker.running()
        ctx.result("1_text", False if gone else None, f"{shape}・{'ワーカーが終わっていました' if gone else '期限内に読み終わりませんでした'}。"
                                                      f"ワーカーの記録の末尾: {ctx.worker.log_tail()}")
        return False
    body = call.body
    ok = (call.kind == "完了" and bool(str(body.get("text") or "").strip()) and int(body.get("line_count") or 0) >= 1
          and str(body.get("observation_kind") or "").startswith(OBSERVATION_MARK))
    head = str(body.get("text") or "").splitlines()[:1]
    ctx.result("1_text", ok, f"{shape}・line_count={body.get('line_count')}・low_confidence_lines={body.get('low_confidence_lines')}"
                             f"・inputs={body.get('inputs')}・observation_kind={body.get('observation_kind')}・1 行目「{(head or [''])[0][:40]}」"
                             f"・返った時点: その文書の行 {_states(_jobs(DOC_FIRST))}（選ばれた入力 {_selected_inputs(DOC_FIRST)}）"
                             f"・観測のファイル {'あり' if _observation_texts(DOC_FIRST) is not None else 'なし'}"
                             + (f"・{_error_shape(call)}" if not ok else ""))
    ctx.first = call if ok else None
    return ok


def _check_no_target_and_again(ctx: Ctx) -> None:
    """文字の層があるページは `ocr_no_target`。成功済みのページをもう一度頼むと、行を書かずに同じ文字がすぐ返る。"""
    st = _open_key("again", ctx.tmp)
    try:
        no_target = _ocr(ctx.port, st, DOC_TEXT, 3)
        before = _rush_marks(_page_rows(DOC_FIRST, 1))
        again = _ocr(ctx.port, st, DOC_FIRST, 1)
        after = _rush_marks(_page_rows(DOC_FIRST, 1))
    finally:
        _close_keys([st])
    ctx.result("2_no_target", no_target.body.get("error_code") == "ocr_no_target", _error_shape(no_target))
    same = ctx.first is not None and again.body.get("text") == ctx.first.body.get("text")
    untouched = bool(before) and before == after
    ctx.result("3_again", again.kind == "完了" and same and untouched,
               f"区分={again.kind}・{again.sec:.2f} 秒・文字は 1 回目と{'同じ' if same else '違う'}"
               f"・そのページの行は{'書かれていない' if untouched else '書かれた'}")


def _check_concurrent(ctx: Ctx) -> None:
    """別々の鍵で別々のページを同時に頼む。その間、同じ窓口のほかの道具が混雑にならずに通る。"""
    n = ctx.args.concurrency
    early = sum(1 for p in range(1, n + 1)
                if (rows := _page_rows(DOC_MANY, p)) and all(r["status"] == "succeeded" for r in rows))
    sts = [_open_key(f"many-{p}", ctx.tmp) for p in range(1, n + 1)]
    other = _open_key("other", ctx.tmp)
    peak_before = ctx.worker.mem_peak_mb

    async def go():
        until = asyncio.Event()
        poll = asyncio.create_task(_calls(ctx.port, other._mcp_http.key, [OTHER_TOOL], until))
        got = await asyncio.gather(*[_calls(ctx.port, st._mcp_http.key, [(TOOL, {"doc_id": DOC_MANY, "page": p})])
                                     for p, st in enumerate(sts, start=1)])
        until.set()
        return [calls[-1] for calls in got], await poll
    started = time.perf_counter()
    try:
        calls, others = asyncio.run(go())
    finally:
        _close_keys(sts + [other])
    wall = time.perf_counter() - started
    kinds = [c.kind for c in calls]
    bad = [f"ページ {p}: {_error_shape(c)}" for p, c in enumerate(calls, start=1) if c.kind not in ("完了", "混雑")]
    other_bad = [c for c in others if c.kind != "完了"]
    detail = (f"同時 {n} 件の区分: 完了 {kinds.count('完了')}・混雑 {kinds.count('混雑')}・そのほか {len(bad)}／ページごとの秒 "
              + " ".join(f"{p}:{c.sec:.1f}{'' if c.kind == '完了' else '(' + c.kind + ')'}" for p, c in enumerate(calls, start=1))
              + f"／全体 {wall:.1f} 秒・頼む前に読み終わっていたページ {early} 件／{OTHER_TOOL[0]} {len(others)} 回"
              f"（最大 {max((c.sec for c in others), default=0):.2f} 秒・混雑や失敗 {len(other_bad)} 回）"
              f"／ワーカーのメモリの最大 {ctx.worker.mem_peak_mb:.0f}MB（この項目の前まで {peak_before:.0f}MB・0 は取れず）"
              + ("／" + "／".join(bad) if bad else ""))
    if bad or other_bad or not others:
        ctx.result("5_concurrent", False, detail)
    else:
        ctx.result("5_concurrent", True if "完了" in kinds else None,
                   detail + ("" if "完了" in kinds else "／1 件も期限内に読み終わりませんでした"))


def _check_published(ctx: Ctx) -> None:
    """急ぎで読んだ文字が、その文書の残りの仕事が終わった後、観測のファイルに入る。"""
    if ctx.first is None:
        ctx.result("4_published", None, "1 の文字が取れていないので比べられません")
        return
    waited = _wait(lambda: _published(DOC_FIRST), ctx.args.publish_wait)
    state = f"{_states(_jobs(DOC_FIRST))}（選ばれた入力 {_selected_inputs(DOC_FIRST)}）"
    if waited is None:
        ctx.result("4_published", None, f"{ctx.args.publish_wait:.0f} 秒待っても、その文書の仕事と公開が終わりません（仕事の行: {state}）")
        return
    texts = _observation_texts(DOC_FIRST)
    lines = [line for line in str(ctx.first.body.get("text") or "").splitlines() if line.strip()]
    found = sum(1 for line in lines if texts and line in texts)
    ctx.result("4_published", texts is not None and found == len(lines) and bool(lines),
               f"待ち {waited:.1f} 秒・仕事の行: {state}・観測のファイル {'あり' if texts is not None else 'なし'}"
               f"・1 で返った {len(lines)} 行のうちファイルにある行 {found} 行")


def _with_worker(ctx: Ctx) -> None:
    """ワーカーを起こして 8 → 1 → 2・3 → 7 → 5 → 4 を見て、止めてから 6b を見る。"""
    from sherpa.ingest import ocr_engine
    from sherpa.store import ocr_jobs
    why = ctx.worker.start()
    if why:
        ctx.result("8_profile", False, why)
        return
    waited = _wait(lambda: _heartbeat() is not None or not ctx.worker.running(), ctx.args.start_wait, 0.1)
    usable = _check_profile(ctx, _heartbeat() if waited is not None else None, waited)
    first = usable and _check_first(ctx)
    if first:
        _check_no_target_and_again(ctx)
    _check_refused(ctx)
    if first:
        _check_concurrent(ctx)
        _check_published(ctx)
    ctx.worker.stop()
    if not usable:
        return
    limit = 60 + STALE_MARGIN_SEC
    profile = ocr_engine.profile_hash()
    stale = _wait(lambda: not ocr_jobs.worker_availability_summary(profile, stale_seconds=60)["available"], limit, 1.0)
    if stale is None:
        ctx.result("6b_stopped", False, f"止めてから {limit:.0f} 秒たっても、生存の記録が使える扱いのままです")
    else:
        _check_no_worker(ctx, "6b_stopped", f"止めてから使えない扱いになるまで {stale:.0f} 秒・")


# ---------------------------------------------------------------------------
# 本体
# ---------------------------------------------------------------------------

def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="ページの OCR を本物の OCR のワーカーのコンテナで通す確かめ", allow_abbrev=False)
    ap.add_argument("--rehearse", action="store_true", help="台本の予行（Docker を使わず偽の推論で流す。本物の確かめにはならない）")
    ap.add_argument("--concurrency", type=int, default=8, help="同時に頼む件数（別々の鍵・別々のページ）")
    ap.add_argument("--start-wait", type=float, default=300.0, help="ワーカーの生存の記録を待つ秒数の上限")
    ap.add_argument("--publish-wait", type=float, default=600.0, help="文書の残りの仕事と公開を待つ秒数の上限")
    ap.add_argument("--first-tries", type=int, default=3, help="最初の 1 ページが混雑で返ったときに頼み直す回数の上限")
    ap.add_argument("--rehearsal-worker", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if not 1 <= args.concurrency <= 32:
        ap.error("--concurrency は 1〜32 にしてください")
    return args


def _checks(ctx: Ctx, blockers: list[str], use: dict) -> None:
    """窓口が起きている間に流す確かめ。ワーカーを起こせないときは、ワーカーが要らない項目だけを見て、残りを未確認にする。"""
    _check_no_worker(ctx, "6a_never")
    if blockers:
        _check_refused(ctx)
        return
    ctx.worker = RehearsalWorker(ctx.tmp) if ctx.args.rehearse else ContainerWorker(ctx.tmp, use)
    _with_worker(ctx)


def _prepare(tmp: Path, port: int, pages: int) -> str | None:
    """専用のデータベースを作り、環境を向け、資料フォルダを作って取り込む。できなければ理由を返す。"""
    try:
        _recreate_db()
    except Exception as e:
        return f"専用のデータベースを作れません（127.0.0.1:5432 の開発用 PostgreSQL が要ります）: {type(e).__name__}: {str(e)[:160]}"
    _isolate(tmp, port)
    _build_corpus(tmp / "kb" / WORLD, pages)
    return _ingest(tmp / "kb" / WORLD)


def _fill_unchecked(results: list, why: str) -> None:
    seen = {r.key for r in results}
    for key, label in LABELS.items():
        if key not in seen and not key.startswith("0_"):
            results.append(cc.CheckResult(key, label, None, why))


def _group_members(pgid: int) -> int:
    """プロセスグループに残っているプロセスの数（終わって回収を待つだけのものは数えない）。"""
    out = _run(["ps", "-A", "-o", "pgid=,stat="]).stdout
    return sum(1 for row in (line.split() for line in out.splitlines())
               if len(row) == 2 and row[0] == str(pgid) and not row[1].startswith("Z"))


def _stop_window(window: Window) -> bool:
    """窓口とその子を止める。プロセスグループに残りが無ければ True。"""
    with contextlib.suppress(OSError):
        if window.stop():
            return True
    if not window.pgid or _wait(lambda: not _group_members(window.pgid), 10.0) is not None:
        return True
    with contextlib.suppress(OSError):
        os.killpg(window.pgid, signal.SIGKILL)
    return _wait(lambda: not _group_members(window.pgid), 5.0) is not None


def _cleanup(ctx: Ctx | None, window: Window | None, tmp: Path) -> list[str]:
    """ワーカー・窓口・専用のデータベース・一時の置き場を片付ける。残った物の一覧を返す。"""
    left: list[str] = []
    if ctx is not None and ctx.worker is not None:
        try:
            left += ctx.worker.remove()
        except OSError as e:
            left.append(f"OCR のワーカー（消せたか確かめられません: {type(e).__name__}）")
    if window is not None and not _stop_window(window):
        left.append(f"窓口のプロセス（グループ {window.pgid}）")
    with contextlib.suppress(Exception):
        from sherpa.store import db
        db.close_pg_pool()
    try:
        _drop_db()
        if _db_exists():
            left.append(f"データベース {CHECK_DB}")
    except Exception as e:
        left.append(f"データベース {CHECK_DB}（消せたか確かめられません: {type(e).__name__}）")
    shutil.rmtree(tmp, ignore_errors=True)
    if tmp.exists():
        left.append(f"置き場 {tmp}")
    return left


def _on_stop_signals(handler) -> None:
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, handler)


def _as_interrupt(_signum, _frame) -> None:
    """SIGTERM・SIGHUP を Ctrl-C と同じ扱いにする（2 度目からは無視する）。"""
    _on_stop_signals(signal.SIG_IGN)
    raise KeyboardInterrupt


def _left_line(left: list[str]) -> str:
    return f"片付け: {'残した物なし' if not left else '残った物 → ' + '・'.join(left)}"


def _report(results: list, left: list[str], blockers: list[str], rehearse: bool) -> int:
    print("\n== まとめ ==")
    order = {"OK": 0, "NG": 0, "未確認": 0}
    for r in sorted(results, key=lambda r: r.key):
        mark = "OK" if r.ok else ("未確認" if r.ok is None else "NG")
        order[mark] += 1
        print(f"[{mark}] {r.label}")
    for b in blockers:
        print(f"本物の OCR のワーカーを起こせない理由: {b}")
    print("\n" + _left_line(left))
    note = "（予行＝偽の推論。本物の OCR の確かめではありません）" if rehearse else ""
    print(f"\n{'NG があります' if order['NG'] else 'NG なし'}・OK {order['OK']}・NG {order['NG']}・未確認 {order['未確認']}"
          f"（時間とメモリの数字は合否にしない）{note}")
    return 1 if order["NG"] or left else 0


def main() -> int:
    args = _args()
    if args.rehearsal_worker:
        return _rehearsal_worker_main()
    results: list[cc.CheckResult] = []

    def add(r: cc.CheckResult) -> None:
        results.append(r)
        print(f"[{'OK' if r.ok else ('未確認' if r.ok is None else 'NG')}] {r.label}\n       {r.detail}", flush=True)

    port = _free_port()
    tmp = Path(tempfile.mkdtemp(prefix="ocr-page-live-")).resolve()
    ctx: Ctx | None = None
    window: Window | None = None
    blockers: list[str] = []
    interrupted = False
    _on_stop_signals(_as_interrupt)
    try:
        why = _prepare(tmp, port, args.concurrency)
        add(cc.CheckResult("0_prepare", LABELS["0_prepare"], why is None, why or f"置き場 {tmp}・窓口のポート {port}"))
        if why is None:
            use: dict = {}
            if not args.rehearse:
                blockers, use = _preflight()
            window = Window(port, tmp)
            ctx = Ctx(port, tmp, args, add)
            started = window.start()
            if started:
                add(cc.CheckResult("0_window", LABELS["0_window"], False, started))
            else:
                _checks(ctx, blockers, use)
    except KeyboardInterrupt:
        interrupted = True
    finally:
        _on_stop_signals(signal.SIG_IGN)   # 守ること: 片付けの途中で止めさせない
        left = _cleanup(ctx, window, tmp)
    if interrupted:
        print("\n止める合図で中断しました。" + _left_line(left), flush=True)
        return 130
    _fill_unchecked(results, "本物の OCR のワーカーを起こせないので確かめていません" if blockers else "前の項目が通らなかったので確かめていません")
    return _report(results, left, blockers, args.rehearse)


if __name__ == "__main__":
    sys.exit(main())
