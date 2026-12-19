"""`es.build.index_world`・検索が ES へ送る中身を、外部境界（`urllib.request.urlopen`）で捕まえて正規化する補助。

試験（test_es_bulk_golden.py）と差分の道具（scripts/golden/es_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- 偽の ES（`FakeEs`）が別名・索引・`_count`・`_mapping` の `_meta`・`_bulk`・`_search`・`_refresh` に答え、受けた要求を記録する。
  偽物を通らない通信（別の宛先・知らない経路）があれば `stray` に残し、試験を失敗させる。
- `_bulk` は複数スレッドで飛ぶので、バッチの間の順は比べず、文書を `_id` で並べた集合で比べる。
- 世代の索引名の接尾（`-g<数字>`）は `-g<GEN>` に置き換える。`redact=True` のときは `arms_sig`・`human_md_sig`・
  `analyzer_config_sig` を伏せ字にする（機械や設定に左右されるため。差分の道具は生のまま比べる）。
- 埋め込みは `embeddings.cfg`／`embeddings.embed` だけを差し替える（本文の SHA-256 から決まる 8 次元。量子化は本物）。
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "fixtures" / "corpus"
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "es_bulk"
INPUT_DIR = GOLDEN_DIR / "input"
FROZEN_WORLD = "golden_es"
ES_BASE = "http://es-fake.test:9200"
FIXTURE_WORLDS = ("v1", "period-proj")
CASES = (*FIXTURE_WORLDS, FROZEN_WORLD)
MODES = ("plain", "embed")
SIG_KEYS = ("arms_sig", "human_md_sig", "analyzer_config_sig")
CONTENT_SIG = "golden-content-sig"
EC = {"provider": "golden", "model": "golden-8", "dim": 8}
_GEN_RE = re.compile(r"-g\d{6,}")


def fake_embed(texts, ec, **kw):
    """本文の SHA-256 から決まる 8 次元の小さなベクトル。"""
    return [[(b - 128) / 128 for b in hashlib.sha256(t.encode("utf-8")).digest()[:ec["dim"]]] for t in texts]


class _Resp:
    def __init__(self, data: dict):
        self._raw = json.dumps(data).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _not_found(path: str, error) -> urllib.error.HTTPError:
    """本物の ES と同じ本文の 404（索引は `index_not_found_exception`・別名は `alias [x] missing`）。"""
    return urllib.error.HTTPError(path, 404, "nf", {}, io.BytesIO(json.dumps({"error": error, "status": 404}).encode()))


def _index_not_found(path: str, name: str) -> urllib.error.HTTPError:
    return _not_found(path, {"type": "index_not_found_exception", "reason": f"no such index [{name}]"})


class FakeEs:
    """状態つきの偽の ES。物理索引ごとに `_meta`・文書・refresh 済みかを持ち、別名は 1 つの物理索引を指す。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.indices: dict[str, dict] = {}
        self.aliases: dict[str, str] = {}
        self.log: list[dict] = []          # bulk 以外の要求（主スレッドの順）
        self.bulks: list[dict] = []        # bulk の 1 バッチごと（順は比べない）
        self.searches: list[dict] = []
        self.stray: list[str] = []

    def urlopen(self, req, timeout=None):
        url, method = req.full_url, req.get_method()
        if not url.startswith(ES_BASE):
            with self.lock:
                self.stray.append(f"{method} {url}")
            raise urllib.error.URLError("stray request blocked")
        path = url[len(ES_BASE):]
        raw = req.data or b""
        ctype = req.get_header("Content-type")
        if path.endswith("/_bulk") or "/_bulk?" in path:
            return _Resp(self._bulk(path, raw.decode("utf-8"), ctype))
        body = json.loads(raw) if raw else None
        with self.lock:
            if "/_search" in path:
                self.searches.append({"path": path, "body": body})
            elif path != "/_nodes/stats/fs":   # 空きの確認は時間で回数が変わる
                self.log.append({"method": method, "path": path, "body": body})
            return _Resp(self._answer(method, path, body))

    def _resolve(self, name: str) -> str | None:
        return name if name in self.indices else self.aliases.get(name)

    def _answer(self, method: str, path: str, body) -> dict:
        base = path.split("?")[0]
        if method == "GET" and base == "/":
            return {"version": {"number": "9.0.0"}}
        if method == "GET" and base.startswith("/_alias/"):
            alias = base[len("/_alias/"):]
            if alias not in self.aliases:
                raise _not_found(path, f"alias [{alias}] missing")
            return {self.aliases[alias]: {"aliases": {alias: {}}}}
        if method == "GET" and base.startswith("/_cat/indices/"):
            pat = base[len("/_cat/indices/"):].rstrip("*")
            return [{"index": n} for n in sorted(self.indices) if n.startswith(pat)]
        if method == "POST" and base.endswith("/_search"):
            return {"hits": {"hits": []}}
        if method == "GET" and base == "/_nodes/stats/fs":
            return {"nodes": {"n1": {"fs": {"total": {"available_in_bytes": 500 * 1024 ** 3}}}}}
        if method == "PUT" and base.count("/") == 1 and not base.startswith("/_"):
            name = base[1:]
            self.indices[name] = {"meta": dict((body.get("mappings") or {}).get("_meta") or {}), "docs": {}}
            return {"acknowledged": True}
        if method == "PUT" and base.endswith("/_mapping"):
            name = self._resolve(base[1:-len("/_mapping")])
            self.indices[name]["meta"] = dict(body.get("_meta") or {})
            return {"acknowledged": True}
        if method == "PUT" and base.endswith("/_settings"):
            return {"acknowledged": True}
        if method == "GET" and base.endswith("/_mapping"):
            name = self._resolve(base[1:-len("/_mapping")])
            if name is None:
                raise _index_not_found(path, base[1:-len("/_mapping")])
            return {name: {"mappings": {"_meta": self.indices[name]["meta"]}}}
        if method == "GET" and base.endswith("/_count"):
            name = self._resolve(base[1:-len("/_count")])
            if name is None:
                raise _index_not_found(path, base[1:-len("/_count")])
            return {"count": len(self.indices[name]["docs"])}
        if method == "POST" and base == "/_aliases":
            for act in body["actions"]:
                if "remove" in act and self.aliases.get(act["remove"]["alias"]) == act["remove"]["index"]:
                    del self.aliases[act["remove"]["alias"]]
                if "add" in act:
                    self.aliases[act["add"]["alias"]] = act["add"]["index"]
            return {"acknowledged": True}
        if method == "DELETE":
            self.indices.pop(base[1:], None)
            return {"acknowledged": True}
        self.stray.append(f"unhandled {method} {path}")
        return {}

    def _bulk(self, path: str, text: str, ctype: str | None) -> dict:
        lines = text.strip("\n").split("\n")
        pairs = [(json.loads(a), json.loads(b)) for a, b in zip(lines[0::2], lines[1::2])]
        name = path[1:].split("/")[0]
        with self.lock:
            idx = self.indices[self._resolve(name)]
            for action, doc in pairs:
                idx["docs"][action["index"]["_id"]] = doc
            self.bulks.append({"path": path, "ctype": ctype, "pairs": pairs})
        return {"errors": False, "items": []}


def _redact(obj, on: bool):
    if isinstance(obj, dict):
        return {k: ("<SIG>" if on and k in SIG_KEYS and v is not None else _redact(v, on)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, on) for v in obj]
    if isinstance(obj, str):
        return _GEN_RE.sub("-g<GEN>", obj)
    return obj


def snapshot(es: FakeEs, result: dict, redact: bool) -> dict:
    """偽の ES が受けた要求と `index_world` の戻り値を、比べやすい決まった形にする。"""
    docs = sorted(((a["index"]["_id"], d, p["path"].split("?")[0]) for p in es.bulks for a, d in p["pairs"]),
                  key=lambda x: x[0])
    batches = sorted(({"docs": len(p["pairs"]), "refresh": "refresh=true" in p["path"], "ctype": p["ctype"],
                       "first_id": p["pairs"][0][0]["index"]["_id"]} for p in es.bulks),
                     key=lambda b: b["first_id"])
    out = {
        "requests": [{"method": r["method"], "path": r["path"], "body": r["body"]} for r in es.log],
        "bulk_batches": batches,
        "bulk_docs": [{"_id": i, "index": p, "doc": d} for i, d, p in docs],
        "result": {k: v for k, v in result.items()
                   if k not in ("embed_metrics", "embed_elapsed_ms")},
        "embed_metrics_available": (result.get("embed_metrics") or {}).get("available"),
    }
    return _redact(out, redact)


def _frozen_world(tmp: Path) -> Path:
    """凍結した入力から資料フォルダ（本文の文書＋空の原本）と派生物（rag.md・rag_chunks.jsonl）を `tmp` に組む。"""
    wd = tmp / "world"
    shutil.copytree(INPUT_DIR / "world", wd)
    rag_src = INPUT_DIR / "rag"
    for md in rag_src.rglob("*.rag.md"):
        rel = md.relative_to(rag_src).as_posix()[:-len(".rag.md")]
        orig = wd / rel
        orig.parent.mkdir(parents=True, exist_ok=True)
        orig.write_bytes(b"")
    shutil.copytree(rag_src, tmp / "derived" / FROZEN_WORLD / "rag")
    return wd


@contextlib.contextmanager
def environment(case: str, mode: str, tmp: Path):
    """偽の ES・埋め込み・資料フォルダ・派生の置き場を整える。`(es, world)` を返す。"""
    from sherpa import embeddings, worlds
    from sherpa.ingest import background  # noqa: F401  # 取り込みの区切りの確認を先に読み込んでおく
    wd = _frozen_world(tmp) if case == FROZEN_WORLD else CORPUS / case
    es = FakeEs()
    env = {"ES_URL": ES_BASE, "SHERPA_DERIVED_DIR": str(tmp / "derived"), "SHERPA_USE_FIXTURES": "1",
           "SHERPA_OBSERVATION_DIR": str(tmp / "observations")}
    with contextlib.ExitStack() as st:
        st.enter_context(mock.patch.dict(os.environ, env))
        if mode == "plain":
            os.environ["SHERPA_DISABLE_EMBED"] = "1"
        else:
            os.environ.pop("SHERPA_DISABLE_EMBED", None)
            st.enter_context(mock.patch.object(embeddings, "cfg", lambda settings=None, **kw: dict(EC)))
            st.enter_context(mock.patch.object(embeddings, "embed", fake_embed))
            st.enter_context(mock.patch("sherpa.store.get_system_settings", lambda *a, **k: {}))
        st.enter_context(mock.patch.object(urllib.request, "urlopen", es.urlopen))
        st.enter_context(worlds.pin_world_root(case, wd))
        yield es, case


def run_index(case: str, mode: str, redact: bool = True) -> dict:
    """1 つの資料フォルダを `index_world` で索引し、偽の ES が受けた中身を返す。"""
    from sherpa.es import build as es_build
    from tests._replace_row import offline_row
    with tempfile.TemporaryDirectory(prefix="es-golden-") as t:
        with environment(case, mode, Path(t)) as (es, world):
            result = es_build.index_world(world, {}, CONTENT_SIG, row=offline_row(world))
            snap = snapshot(es, result, redact)
        snap["stray"] = es.stray
    return snap


SEARCH_QUERIES = (
    ("search_hybrid", "search", ("受注番号 ORD-0003",), {"k": 5, "settings": {}}),
    ("search_bm25_scoped", "search", ("手順 確認",), {"k": 3, "settings": {}, "vector": False,
                                                    "scope_paths": ["設計/"], "layer": "docs"}),
    ("search_hybrid_exact", "search", ("品目 数量",), {"k": 4, "settings": {}, "exact": ["ORD-0003", "ITM-002"]}),
    ("search_exact", "search_exact", (["ORD-0003", "JOB-0042"],), {"k": 6}),
    ("search_knn_only", "search_knn_only", ("月初バッチの実行手順",), {"k": 5, "settings": {}, "exact": ["JOB-0042"]}),
)


def run_search(redact: bool = True) -> dict:
    """凍結した資料フォルダを（埋め込みありで）索引した後に、検索の関数が `_search` へ送る本文を返す。"""
    from sherpa import scope_sel
    from sherpa.es import build, search
    from tests._replace_row import offline_row
    out = {}
    with tempfile.TemporaryDirectory(prefix="es-golden-") as t:
        with environment(FROZEN_WORLD, "embed", Path(t)) as (es, world):
            build.index_world(world, {}, CONTENT_SIG, row=offline_row(world))
            for name, fn, args, kw in SEARCH_QUERIES:
                es.searches.clear()
                hits, reason = getattr(search, fn)(world, *args, **{"scope_paths": scope_sel.ALL, **kw})  # 指定の無い問いは全体（明示）
                out[name] = {"hits": len(hits), "reason": reason,
                             "bodies": [{"path": s["path"], "body": s["body"]} for s in es.searches]}
        out["stray"] = es.stray
    return _redact(out, redact)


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


def golden_names() -> list[str]:
    return [*(f"{c}.{m}" for c in CASES for m in MODES), "search"]


def compute(name: str, redact: bool = True):
    if name == "search":
        return run_search(redact)
    case, mode = name.rsplit(".", 1)
    return run_index(case, mode, redact)


def diff_rows(old, new, limit: int = 10) -> list[str]:
    """2 つの正規化結果を、途中の道筋つきの差の行にする（先頭 `limit` 件）。"""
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
