"""取り込みの回（`ingest/runs/`）の取り込みの 1 回ごとの出力を、外の境界だけを偽物にして固定する補助（部品の形を変えても出力が変わらないことの網）。

試験（test_worker_golden.py）と差分の道具（scripts/golden/worker_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- Postgres は本物（`tests/conftest.py` の使い捨て DB）。Neo4j は `world_neo4j` の関数を、ES は `urllib.request.urlopen` を偽物にする。
  Webhook・停止後の掃除・OCR の予約は `worker` の外のモジュールの関数を、呼び出しを記録するものへ差し替える。
  守ること: 取り込みの回の部品の中の名前（`sherpa.ingest.runs.*`）は差し替えない。失敗も外の名前で起こす。
- 各ケースは「準備（記録しない）→ 取り込みの操作（記録する）」。結果は 戻り値／新しい `ingest_runs` 行／台帳の表／`worlds` の行／
  失敗の一覧／外への呼び出しの起きた順の列／進み具合の段の列／派生の印、を 1 つの辞書にして正規化する。
- 署名（SHA-1 の 40 桁）は ctime を含むので毎回変わる。値は伏せ、同じ値かどうかだけが残る連番にする。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "worker"
FROZEN_INPUT = ROOT / "tests" / "unit" / "goldens" / "derived" / "input" / "world" / "設計"
WORLD = "golden_worker"
ES_BASE = "http://es-fake.test:9200"
FIXED_MTIME_NS = 1_700_000_000_000_000_000

# 走るたびに変わる値の名前（キー名で伏せる）。理由を 1 行ずつ書く。
VOLATILE_KEYS = {
    "started_at": "段・run の開始時刻",
    "finished_at": "段・run の終了時刻",
    "observed_at": "段の周期観測の時刻",
    "updated_at": "進み具合・行の更新時刻",
    "created_at": "行の作成時刻",
    "published_at": "反映時刻",
    "last_synced_at": "最終同期時刻",
    "step_started_at": "小さな段の開始時刻",
    "elapsed_ms": "段・ES 索引の所要時間（壁時計）",
    "duration_sec": "Neo4j 反映の所要時間（壁時計）",
    "embed_elapsed_ms": "埋め込みの所要時間（壁時計）",
    "wall_ms": "変換全体の所要時間（壁時計）",
    "actual_cumulative_ms": "実変換の所要時間の合計（壁時計）",
    "cache_restore_ms": "キャッシュ復元の所要時間（壁時計）",
    "child_cumulative_ms": "先読みの子プロセスの所要時間の合計（壁時計）",
    "mem": "段のメモリの実測値",
    "waits": "段の待ち時間の実測値",
    "resource": "取り込み全体の資源の実測値",
    "lock_id": "行の lock の鍵（実行ごとに採番）",
    "lock_ns": "行の lock の名前空間",
}
# 取り込み時点のファイル明細（相対パス→[mtime_ns, ctime_ns, 大きさ]）。ctime は作成のたびに変わるので伏せる
MANIFEST_KEYS = ("last_manifest", "source_list")
_SIG_RE = re.compile(r"(?<!ragchunk:)\b[0-9a-f]{40}\b")
_GEN_RE = re.compile(r"-g\d{6,}")
ENV = {
    "SHERPA_MCP_ARMS": "ooxml,pdf_text", "SHERPA_MD_WORKERS": "1", "SHERPA_MCP_LEGACY_BACKEND": "none",
    "SHERPA_LEGACY_EXTS": "", "SHERPA_DISABLE_EMBED": "1", "SHERPA_USE_FIXTURES": "1",
    "NEO4J_URI": "bolt://neo4j-fake.test:7687", "ES_URL": ES_BASE,
}
UNSET_ENV = ("SHERPA_OCR_ENABLED", "SHERPA_AUTH_DISABLED")


class Recorder:
    """外への呼び出しを、起きた順の 1 本の列に積む（スレッドから呼ばれても順を壊さない）。"""

    def __init__(self):
        self.events: list[dict] = []
        self.progress: list[dict] = []
        self.snapshot_stages: list[list[str]] = []
        self._lock = threading.Lock()

    def add(self, kind: str, **data) -> None:
        with self._lock:
            self.events.append({"call": kind, **data})

    def clear(self) -> None:
        with self._lock:
            self.events.clear()
            self.progress.clear()
            self.snapshot_stages.clear()


class FakeNeo4j:
    """`world_neo4j` のドライバを使う関数の偽物。呼び出しを記録し、資料フォルダごとの「載せた世代」を覚える。"""

    def __init__(self, rec: Recorder):
        self.rec = rec
        self.loaded: dict[str, dict] = {}
        self.fail_load: Exception | None = None
        self._n = 0

    def forget(self, world: str) -> None:
        self.loaded.pop(world, None)

    def load_world(self, nodes, edges, world_id, uri, user, password, plugin_failures=None, unparsed_sources=None,
                   build_report=None, *, row, on_written=None):
        draft = self.write_world(nodes, edges, world_id, uri, user, password, plugin_failures, unparsed_sources, build_report)
        if on_written is not None:
            on_written(draft)
        return self.switch_world(draft, uri, user, password, row=row)

    def write_world(self, nodes, edges, world_id, uri, user, password, plugin_failures=None, unparsed_sources=None,
                    build_report=None):
        """書く段。呼び出しは `neo4j.load_world` として記録する（失敗の差し込みもここ）。"""
        from sherpa.ingest.world_neo4j_write import GraphDraft
        by_label: dict = {}
        for n in nodes:
            by_label[n["label"]] = by_label.get(n["label"], 0) + 1
        by_type: dict = {}
        for e in edges:
            by_type[e["type"]] = by_type.get(e["type"], 0) + 1
        self.rec.add("neo4j.load_world", world=world_id, nodes=len(nodes), edges=len(edges),
                     by_label=dict(sorted(by_label.items())), by_type=dict(sorted(by_type.items())),
                     plugin_failures=list(plugin_failures or []), unparsed_sources=dict(unparsed_sources or {}),
                     build_report_keys=sorted(build_report or {}), error=type(self.fail_load).__name__ if self.fail_load else None)
        if self.fail_load is not None:
            raise self.fail_load
        self._n += 1
        prev = self.loaded.get(world_id)
        return GraphDraft(world_id, f"gen-{self._n}", prev["generation"] if prev else None, len(nodes), len(edges),
                          (len(nodes), len(edges)), build_report=dict(build_report or {}))

    def switch_world(self, draft, uri, user, password, *, row, tidy=True):
        """切り替える段（書いた世代を「載せた世代」にする）。`tidy` が偽なら古い世代を消した印は後片付けで付ける。"""
        from sherpa.store import replace_rows
        world_id = draft.world_id
        prev = self.loaded.get(world_id)
        replace_rows.before_swap(row, world_id, "graph", old=[prev["generation"]] if prev else [])
        self.loaded[world_id] = {"generation": draft.generation, "nodes": draft.expected_nodes, "edges": draft.expected_edges,
                                 "marks": draft.build_report.get("applied_sig") or ""}
        if tidy:
            replace_rows.after_old_removed(row, world_id, "graph")
        return draft.loaded

    def read_active(self, world_id):
        """公開中の世代（文書単位の言及の差し替えが、控えの世代と比べる）。"""
        cur = self.loaded.get(world_id)
        self.rec.add("neo4j.read_active", world=world_id, found=cur is not None)
        return None if cur is None else cur["generation"]

    def swap_doc_mentions(self, world_id, generation, rels, nodes, edges, *, row):
        """文書単位の言及の差し替え（公開中の世代の中で書く）。"""
        from sherpa.store import replace_rows
        self.rec.add("neo4j.swap_doc_mentions", world=world_id, generation=generation, rels=sorted(rels),
                     nodes=len(nodes), edges=len(edges))
        replace_rows.before_swap(row, world_id, "graph")
        replace_rows.after_old_removed(row, world_id, "graph")
        cur = self.loaded[world_id]
        return cur["nodes"], cur["edges"]

    def drop_old_generations(self, world_id, uri, user, password, *, row):
        from sherpa.store import replace_rows
        replace_rows.after_old_removed(row, world_id, "graph")

    def delete_world(self, world_id, uri, user, password, *, row):
        from sherpa.store import replace_rows
        self.rec.add("neo4j.delete_world", world=world_id, existed=world_id in self.loaded)
        prev = self.loaded.pop(world_id, None)
        replace_rows.before_swap(row, world_id, "graph", old=[prev["generation"]] if prev else [])
        replace_rows.after_old_removed(row, world_id, "graph")
        return (prev["nodes"] + 1) if prev else 0

    def orphan_worlds(self, valid_worlds, uri, user, password):
        self.rec.add("neo4j.orphan_worlds")
        return sorted(w for w in self.loaded if w not in set(valid_worlds or []))

    def check_graph_counts(self, world_id, uri, user, password, build_marks_sig: str = ""):
        cur = self.loaded.get(world_id)
        reason = ("no_stamp" if cur is None else "build_marks_changed" if cur["marks"] != (build_marks_sig or "") else None)
        self.rec.add("neo4j.check_graph_counts", world=world_id, reason=reason)
        return reason

    def read_build_marks_sig(self, world_id):
        cur = self.loaded.get(world_id)
        self.rec.add("neo4j.read_build_marks_sig", world=world_id, found=cur is not None)
        return None if cur is None else cur["marks"]

    def read_build_report(self, world_id):
        cur = self.loaded.get(world_id)
        self.rec.add("neo4j.read_build_report", world=world_id, found=cur is not None)
        return None if cur is None else {}


class FakeEs:
    """状態つきの偽の ES（`tests/unit/_es_golden.FakeEs` の継ぎ足し）。要求を `Recorder` の列へ積み、失敗・停止の差し込みを受ける。"""

    def __init__(self, rec: Recorder):
        if str(ROOT / "tests" / "unit") not in sys.path:
            sys.path.append(str(ROOT / "tests" / "unit"))
        from _es_golden import FakeEs as Base
        outer = self

        class _Es(Base):
            def urlopen(self, req, timeout=None):
                return outer._urlopen(self, req)

            def _answer(self, method, path, body):
                return outer._answer(self, method, path, body)

            def _bulk(self, path, text, ctype):
                return outer._bulk(self, path, text, ctype)

        self.base = _Es()
        self.rec = rec
        self.fail = None      # (method, path) -> 例外 or None
        self.hooks: list = []  # [(述語(method, path), 動作)]。一度だけ働く

    @property
    def stray(self):
        return self.base.stray

    def reset_state(self) -> None:
        self.base.indices.clear()
        self.base.aliases.clear()

    def _urlopen(self, es, req):
        url, method = req.full_url, req.get_method()
        path = url[len(ES_BASE):] if url.startswith(ES_BASE) else url
        if url.startswith(ES_BASE) and not path.startswith("/_nodes/stats/fs"):
            if "/_bulk" in path:
                acts = [json.loads(ln) for ln in (req.data or b"").decode("utf-8").strip("\n").split("\n")]
                ids = sorted(a["index"]["_id"] for a in acts if "index" in a)
                gone = sorted(a["delete"]["_id"] for a in acts if "delete" in a)
                self.rec.add("es", method=method, path=path, bulk_ids=ids, **({"bulk_deleted": gone} if gone else {}))
            else:
                self.rec.add("es", method=method, path=path)
        for hook in list(self.hooks):
            if hook[0](method, path):
                self.hooks.remove(hook)
                hook[1]()
        err = self.fail(method, path) if (self.fail and url.startswith(ES_BASE)) else None
        if err is not None:
            raise err
        return type(es).__mro__[1].urlopen(es, req)

    @staticmethod
    def _matching(idx: dict, query: dict) -> list:
        """断片の ID のうち `query`（doc_id の term・それに embedding の有無を足した bool）に当たるもの。当たる型でなければ None。"""
        flt = (query.get("bool") or {}).get("filter") or [query]
        want = next((f["term"]["doc_id"] for f in flt if "doc_id" in (f.get("term") or {})), None)
        if want is None:
            return None   # 1 文書の問いでない（足し直しの missing 判定など）は従来どおり全件・空で答える
        need_vec = any("exists" in f for f in flt)
        return [i for i, d in idx["docs"].items() if d.get("doc_id") == want and (not need_vec or "embedding" in d)]

    def _bulk(self, es, path, text, ctype):
        acts = [json.loads(ln) for ln in text.strip("\n").split("\n")]
        name = es._resolve(path[1:].split("/")[0])
        if es.indices[name].get("block"):
            raise urllib.error.HTTPError(path, 403, "blocked", {}, None)
        if not any("delete" in a for a in acts):
            return type(es).__mro__[1]._bulk(es, path, text, ctype)
        docs = es.indices[name]["docs"]
        for a in acts:
            if "delete" in a:
                docs.pop(a["delete"]["_id"], None)
        return {"errors": False, "items": []}

    def _answer(self, es, method, path, body):
        base = path.split("?")[0]
        if method == "POST" and base.endswith("/_refresh"):
            return {"_shards": {"failed": 0}}
        if method == "PUT" and base.endswith("/_block/write"):
            es.indices[es._resolve(base[1:-len("/_block/write")])]["block"] = True
            return {"acknowledged": True}
        if method == "PUT" and base.endswith("/_settings") and "index.blocks.write" in (body or {}):
            es.indices[es._resolve(base[1:-len("/_settings")])]["block"] = False
        if method == "POST" and "/_clone/" in base:
            src, dst = base[1:].split("/_clone/")
            es.indices[dst] = {"meta": dict(es.indices[src]["meta"]), "docs": dict(es.indices[src]["docs"])}
            return {"acknowledged": True}
        if method == "GET" and base.startswith("/_cluster/health/"):
            return {"timed_out": False, "status": "yellow"}
        if method == "POST" and base.endswith("/_search") and "scroll=" in path:
            idx = es.indices[es._resolve(base[1:-len("/_search")])]
            ids = self._matching(idx, body["query"]) or []
            pages = [[{"_id": i} for i in ids[s:s + body["size"]]] for s in range(0, len(ids), body["size"])]
            es.__dict__.setdefault("_scroll_pages", {})["s"] = pages
            return {"_scroll_id": "s", "hits": {"hits": pages.pop(0) if pages else []}}
        if base == "/_search/scroll":
            pages = es.__dict__.get("_scroll_pages", {}).get("s") or []
            return {"_scroll_id": "s", "hits": {"hits": pages.pop(0) if pages and method == "POST" else []}}
        if method == "POST" and base.endswith("/_count"):
            name = es._resolve(base[1:-len("/_count")])
            if name is None:
                from _es_golden import _index_not_found
                raise _index_not_found(path, base[1:-len("/_count")])
            hit = self._matching(es.indices[name], body["query"]) if body else None
            if hit is not None:
                return {"count": len(hit)}
            return {"count": len(es.indices[name]["docs"])}
        if method == "GET" and base.endswith("/_stats/docs"):
            name = es._resolve(base[1:-len("/_stats/docs")])
            return {"indices": {name: {"primaries": {"docs": {"count": len(es.indices[name]["docs"]), "deleted": 0}}}}}
        if method == "POST" and (base.endswith("/_delete_by_query") or base.endswith("/_update_by_query")):
            return {"deleted": 0, "updated": 0, "failures": []}
        return type(es).__mro__[1]._answer(es, method, path, body)


# ---- 資料の用意 -------------------------------------------------------------------------------------

_CBL_MAIN = ("       IDENTIFICATION DIVISION.\n       PROGRAM-ID. ORDRPT.\n       DATA DIVISION.\n"
             "       WORKING-STORAGE SECTION.\n           COPY ORDREC.\n       PROCEDURE DIVISION.\n"
             "           CALL 'ORDCALC'.\n           STOP RUN.\n")
_CBL_SUB = ("       IDENTIFICATION DIVISION.\n       PROGRAM-ID. ORDCALC.\n       PROCEDURE DIVISION.\n"
            "           STOP RUN.\n")
_CPY = "       01  ORD-REC.\n           05  ORD-NO    PIC X(10).\n"
_SPEC = "# 受注集計の仕様\n\nORDRPT は ORDCALC を呼び出して受注の合計を求める。項目は ORD-REC を使う。\n"


def _fix_mtimes(root: Path, offset_s: int = 0) -> None:
    for p in sorted(root.rglob("*"), reverse=True):
        os.utime(p, ns=(FIXED_MTIME_NS + offset_s * 10 ** 9,) * 2)
    os.utime(root, ns=(FIXED_MTIME_NS + offset_s * 10 ** 9,) * 2)


def make_world(root: Path) -> Path:
    """架空の資料フォルダ（COBOL 2 本・コピー句 1 本・設計 MD 1 本・docx 1 本・xlsx 1 本）を `root` に作る。"""
    src = root / "ソース"
    docs = root / "設計"
    src.mkdir(parents=True)
    docs.mkdir(parents=True)
    (src / "ORDRPT.cbl").write_text(_CBL_MAIN, encoding="utf-8")
    (src / "ORDCALC.cbl").write_text(_CBL_SUB, encoding="utf-8")
    (src / "ORDREC.cpy").write_text(_CPY, encoding="utf-8")
    (docs / "受注集計仕様.md").write_text(_SPEC, encoding="utf-8")
    shutil.copy(FROZEN_INPUT / "受注手順書.docx", docs / "受注手順書.docx")
    shutil.copy(FROZEN_INPUT / "受注一覧.xlsx", docs / "受注一覧.xlsx")
    _fix_mtimes(root)
    return root


def touch_text(path: Path, text: str, offset_s: int = 100) -> None:
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(FIXED_MTIME_NS + offset_s * 10 ** 9,) * 2)


# ---- 正規化 -----------------------------------------------------------------------------------------

class Norm:
    """結果を決まった形にする。時刻などの実測値と、一時ディレクトリ・署名・run の id・取り込みの番号だけを置き換える。"""

    def __init__(self, tmp: Path, run_base: int, no_base: int):
        self.paths = sorted({str(tmp), str(tmp.resolve())}, key=len, reverse=True)
        self.run_base, self.no_base = run_base, no_base
        self.sigs: dict[str, str] = {}

    def text(self, s: str) -> str:
        for p in self.paths:
            s = s.replace(p, "<TMP>")
        s = _GEN_RE.sub("-g<GEN>", s)
        return _SIG_RE.sub(lambda m: self.sigs.setdefault(m.group(0), f"<SIG#{len(self.sigs) + 1}>"), s)

    def run_id(self, v):
        return v - self.run_base if isinstance(v, int) else v

    def __call__(self, obj, key: str | None = None):
        if key in MANIFEST_KEYS and isinstance(obj, dict):
            return {self.text(rel): [v[0], "<ctime_ns>", *v[2:]] if isinstance(v, list) and len(v) >= 3 else self(v)
                    for rel, v in obj.items()}
        if key in VOLATILE_KEYS:
            return "<VOLATILE>" if obj is not None else None
        if key in ("id", "run_id") and isinstance(obj, int) and not isinstance(obj, bool):
            return self.run_id(obj)
        if key in ("ingest_no", "doc_ingest_no", "shown_ingest_no") and isinstance(obj, int):
            return obj - self.no_base if obj else 0
        if isinstance(obj, dict):
            return {k: self(v, k) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self(v) for v in obj]
        if isinstance(obj, set):
            return sorted(self(v) for v in obj)
        if isinstance(obj, Path):
            obj = str(obj)
        if isinstance(obj, str):
            return self.text(obj)
        if hasattr(obj, "isoformat"):
            return "<VOLATILE>"
        return obj


# ---- 結果の集め方 -----------------------------------------------------------------------------------

def _rows(sql: str, params=()) -> list[dict]:
    from sherpa.store import db
    with db._connect() as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


def _max_run_id() -> int:
    """これまでに採番された run の id の最大。消えた行・取り消された採番も数えるよう、表でなく採番の連番を読む。"""
    seq = _rows("SELECT pg_get_serial_sequence('ingest_runs', 'id') AS s")[0]["s"]
    r = _rows(f"SELECT last_value, is_called FROM {seq}")[0]
    return r["last_value"] if r["is_called"] else r["last_value"] - 1


def _ingest_no_now() -> int:
    r = _rows("SELECT last_value, is_called FROM ingest_no_seq")[0]
    return r["last_value"] if r["is_called"] else r["last_value"] - 1


def _tables(world: str, run_base: int) -> dict:
    from sherpa.store import db
    kb = db._KB_ID
    runs = _rows("SELECT id, layer, status, source_doc_ids, extraction_snapshot, published_snapshot, created_by, "
                 "progress, (published_at IS NOT NULL) AS published FROM ingest_runs WHERE kb_id=%s AND version=%s AND id>%s "
                 "ORDER BY id", (kb, world, run_base))
    w = _rows("SELECT world_id, root_path, label, storage_mode, last_sig, last_manifest, last_doc_count, last_scan_report, "
              "resolve_applied_sig, shown_ingest_no, (last_synced_at IS NOT NULL) AS synced FROM worlds "
              "WHERE kb_id=%s AND world_id=%s", (kb, world))
    return {
        "ingest_runs": runs,
        "worlds": w,
        "documents": _rows("SELECT name, layer, scope_path, doctype, branch, original_path, md_path, status, importance, "
                           "importance_reason, importance_source, ingest_no, doc_ingest_no FROM documents "
                           "WHERE kb_id=%s AND version=%s ORDER BY ingest_no, name", (kb, world)),
        "name_ledger": _rows("SELECT name, kind, source, rel_path, ingest_no FROM name_ledger WHERE world=%s "
                             "ORDER BY ingest_no, name, kind, source, rel_path", (world,)),
        "name_ledger_built": _rows("SELECT ingest_no FROM name_ledger_built WHERE world=%s ORDER BY ingest_no", (world,)),
        "world_failed_docs": _rows("SELECT rel, reason, tries FROM world_failed_docs WHERE world_id=%s ORDER BY rel", (world,)),
        "ingest_replacements": _rows("SELECT doc, kind, ingest_no, source_state, source_sig, source_list, settings, items, "
                                     "old_things, rebuild_reason, (lock_ns IS NOT NULL) AS locked FROM ingest_replacements "
                                     "WHERE kb_id=%s AND world=%s ORDER BY doc", (kb, world)),
    }


def _marker_value(path: Path):
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    try:
        return json.loads(text) if text.startswith("{") else text
    except ValueError:
        return text


def _derived_state(world: str) -> dict:
    from sherpa import worlds
    dd, md = worlds.derived_dir(world), worlds.derived_md_dir(world)
    files = sorted(p.relative_to(dd).as_posix() for p in dd.rglob("*") if p.is_file() and "_conv_cache" not in p.parts) if dd.is_dir() else []
    markers = {p.name: _marker_value(p) for p in sorted(md.glob(".*")) if p.is_file()} if md.is_dir() else {}
    versions = {}
    for p in sorted((dd / "ir").rglob("*.derived.json")) if (dd / "ir").is_dir() else []:
        try:
            versions[p.relative_to(dd / "ir").as_posix()] = json.loads(p.read_text(encoding="utf-8")).get("asset_versions")
        except ValueError:
            versions[p.relative_to(dd / "ir").as_posix()] = None
    return {"files": files, "markers": markers, "asset_versions": versions}


class Ctx:
    """1 ケースの作業場所（一時ディレクトリ・偽の外部境界・記録）。"""

    def __init__(self, tmp: Path, rec: Recorder, es: FakeEs, neo: FakeNeo4j):
        self.tmp, self.rec, self.es, self.neo = tmp, rec, es, neo
        self.root = tmp / "root"
        self.world = WORLD

    def make_world(self) -> Path:
        return make_world(self.root)

    def register(self) -> dict:
        from sherpa import worlds
        res = worlds.register(self.world, str(self.root.resolve()))
        assert res["status"] in ("auto_published", "auto_published_with_flags"), res
        return res

    def capture(self, action) -> dict:
        """`action()` の間の外への呼び出し・戻り値（例外）・新しい行・表を集める。"""
        run_base, no_base = _max_run_id(), _ingest_no_now()
        self.rec.clear()
        raised = result = None
        try:
            result = action()
        except Exception as e:
            raised = {"type": type(e).__name__, "message": str(e)}
        finally:
            from sherpa.ingest import background
            background._stop_event.clear()
            background.unbind_run()
        norm = Norm(self.tmp, run_base, no_base)
        out = {"result": norm(result), "raised": norm(raised), "calls": norm(list(self.rec.events)),
               "progress": norm(list(self.rec.progress)), "snapshot_stages": norm(list(self.rec.snapshot_stages)),
               "tables": norm(_tables(self.world, run_base)), "derived": norm(_derived_state(self.world)),
               "es_stray": list(self.es.stray)}
        return out


# ---- 偽物の差し込み ---------------------------------------------------------------------------------

@contextlib.contextmanager
def environment(tmp: Path):
    """外部境界を整える。`(ctx)` を返す。"""
    from sherpa import reconcile, store, webhooks
    import importlib.util
    from sherpa.ingest import background, world_neo4j, world_neo4j_meta
    rec, es, neo = Recorder(), None, None
    es = FakeEs(rec)
    neo = FakeNeo4j(rec)
    env = {**ENV, "SHERPA_DERIVED_DIR": str(tmp / "derived"), "SHERPA_OBSERVATION_DIR": str(tmp / "observations")}

    def _notify(world, run_id, op, status, *, doc_count=None):
        rec.add("webhooks.notify_run_terminal", world=world, run_id=run_id, op=op, status=status, doc_count=doc_count)

    real_progress, real_snapshot = store.update_ingest_run_progress, store.update_ingest_run_snapshot

    def _progress(run_id, payload):
        keep = {k: v for k, v in dict(payload).items() if k not in VOLATILE_KEYS}
        rec.progress.append({"run_id": run_id, **keep})
        return real_progress(run_id, payload)

    def _snapshot(run_id, payload):
        rec.snapshot_stages.append(list((payload or {}).get("stage_timings") or {}))
        return real_snapshot(run_id, payload)

    real_reconcile = reconcile.reconcile_derivatives

    def _reconcile(reflect=True):
        res = real_reconcile(reflect=reflect)
        rec.add("reconcile.reconcile_derivatives", reflect=reflect, result=res)
        return res

    with contextlib.ExitStack() as st:
        st.enter_context(mock.patch.dict(os.environ, env))
        for k in UNSET_ENV:
            os.environ.pop(k, None)
        st.enter_context(mock.patch("sherpa.store.get_system_settings", lambda *a, **k: {}))
        st.enter_context(mock.patch.object(urllib.request, "urlopen", es.base.urlopen))
        for mod in (world_neo4j, world_neo4j_meta):
            for name in ("load_world", "write_world", "switch_world", "drop_old_generations", "delete_world", "orphan_worlds",
                         "check_graph_counts", "read_build_marks_sig", "read_build_report"):
                if hasattr(mod, name):
                    st.enter_context(mock.patch.object(mod, name, getattr(neo, name)))
        if importlib.util.find_spec("sherpa.ingest.world_neo4j_mention") is not None:   # `--diff` の基点（文書単位の差し替えの前）には無い
            from sherpa.ingest import world_neo4j_mention
            for name in ("read_active", "swap_doc_mentions"):
                st.enter_context(mock.patch.object(world_neo4j_mention, name, getattr(neo, name)))
        st.enter_context(mock.patch.object(webhooks, "notify_run_terminal", _notify))
        st.enter_context(mock.patch.object(store, "update_ingest_run_progress", _progress))
        st.enter_context(mock.patch.object(store, "update_ingest_run_snapshot", _snapshot))
        st.enter_context(mock.patch.object(reconcile, "reconcile_derivatives", _reconcile))
        st.enter_context(mock.patch.object(background, "_stop_event", threading.Event()))
        yield Ctx(tmp, rec, es, neo)
        if hasattr(background._tls, "run_id"):
            background.unbind_run()


def _cleanup(ctx: Ctx) -> None:
    from sherpa import store, worlds
    try:
        worlds.delete(ctx.world)
    except Exception:
        pass
    store.delete_world_row(ctx.world)
    with contextlib.suppress(Exception):
        from sherpa.store import db
        with db._connect() as c:
            c.execute("DELETE FROM ingest_replacements WHERE kb_id=%s AND world=%s", (db._KB_ID, ctx.world))
            c.execute("DELETE FROM name_ledger WHERE world=%s", (ctx.world,))
            c.execute("DELETE FROM name_ledger_built WHERE world=%s", (ctx.world,))
            c.execute("DELETE FROM public.search_publications WHERE world=%s", (ctx.world,))


def run_case(name: str, base: Path) -> dict:
    from _worker_golden_cases import CASES
    tmp = Path(base) / name
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with environment(tmp) as ctx:
        try:
            return CASES[name](ctx)
        finally:
            _cleanup(ctx)


def case_names() -> list[str]:
    from _worker_golden_cases import CASES
    return list(CASES)


def run_all(names=None, base: Path | None = None) -> dict:
    own = base is None
    base = Path(tempfile.mkdtemp(prefix="worker-golden-")) if own else Path(base)
    try:
        return {n: run_case(n, base) for n in (names or case_names())}
    finally:
        if own:
            shutil.rmtree(base, ignore_errors=True)


def canonical(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=1) + "\n"


def digest(obj) -> str:
    return hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()


def golden_path(name: str) -> Path:
    return GOLDEN_DIR / f"{name}.json"


def read_golden(name: str):
    return json.loads(golden_path(name).read_text(encoding="utf-8"))


def write_golden(name: str, snap) -> None:
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    golden_path(name).write_text(canonical(snap), encoding="utf-8")


def diff_rows(old, new, limit: int = 20) -> list[str]:
    """2 つの結果を、途中の道筋つきの違いの行にする（先頭 `limit` 件）。"""
    rows: list[str] = []

    def walk(a, b, path):
        if len(rows) >= limit:
            return
        if isinstance(a, dict) and isinstance(b, dict):
            for k in sorted(set(a) | set(b)):
                if k not in a:
                    rows.append(f"+ {path}/{k}")
                elif k not in b:
                    rows.append(f"- {path}/{k}")
                else:
                    walk(a[k], b[k], f"{path}/{k}")
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                rows.append(f"~ {path}: 件数 {len(a)} -> {len(b)}")
            for i, (x, y) in enumerate(zip(a, b)):
                walk(x, y, f"{path}[{i}]")
        elif a != b:
            rows.append(f"~ {path}: {str(a)[:80]!r} -> {str(b)[:80]!r}")

    walk(old, new, "")
    return rows
