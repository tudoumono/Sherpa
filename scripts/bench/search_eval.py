#!/usr/bin/env python3
"""検索の比べ: 評価セット（eval/search-v1）の問いを ES（BM25／BM25＋ベクトル）と grep に流し、正解の資料が上位 k 件に入る割合を出す。

経路: `vector`＝kNN 単独・`bm25`＝`sherpa.es.search.search(vector=False)`・`hybrid`＝同じく `vector=True`（BM25 と kNN の RRF）・
`grep`＝`sherpa.grep_tool.grep_search`（問いの `grep` の語・製品の grep の道具と同じく OCR の平文も歩く）。資料フォルダは `search_eval_ingest.py ingest` で取り込んだもの
（作業場所の `search_eval_state.json`）。採点は資料の単位で上位 5／10／20 件（`chunk_terms` のある問いは箇所も）。
出力: `--out` に `<名前>.json`（設定・問いごとの順位と上位の資料・集計）と `<名前>.md`（表）。`compare` は 2 つの JSON の差を並べる。
実行: `python scripts/bench/search_eval.py run --state <作業場所> --route bm25,grep --out <置き場>`
保存済みの3経路を並べる: `python scripts/bench/search_replay.py grep.json bm25.json hybrid.json --out 比較`
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import inspect
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
QUESTIONS = ROOT / "eval" / "search-v1" / "questions.jsonl"
STATE_NAME = "search_eval_state.json"
KS = (5, 10, 20)
ES_K_MAX = 50   # sherpa.es.search の断片の数の上限（これを超える --k は受け付けない）
ROUTES = ("bm25", "hybrid", "grep", "vector")
KIND_LABEL = {"phrase": "業務の言い回し", "ident": "識別子", "long": "長文・表", "image": "画像の中の文字", "shape": "図形の文字"}


# ---------------------------------------------------------------------------
# 採点（ES にも grep にも触れない）
# ---------------------------------------------------------------------------

def ranked_docs(hits: list[dict]) -> list[str]:
    """ヒットの並びから、資料を初めて出た順に重複なく並べる。"""
    return list(dict.fromkeys(h["doc_id"] for h in hits if h.get("doc_id")))


def first_rank(ranked: list[str], gold: set[str]) -> int | None:
    """正解の資料のうち最も上の順位（1 始まり）。入っていなければ None。"""
    return next((i for i, d in enumerate(ranked, 1) if d in gold), None)


def _location_ranks(hits: list[dict], ranked: list[str], gold: set[str], terms: list[str]) -> tuple[int | None, int | None]:
    """正解の資料の1断片に語が全部そろう最初のヒットについて、資料の順位と断片の順位を返す。"""
    for i, h in enumerate(hits, 1):
        texts = h.get("fragments", [h.get("text") or ""])
        if h.get("doc_id") in gold and any(all(t in text for t in terms) for text in texts):
            return ranked.index(h["doc_id"]) + 1, i
    return None, None


def location_rank(hits: list[dict], gold: set[str], terms: list[str]) -> int | None:
    """正解の資料のヒットのうち、本文に `terms` が全部ある最初のヒットの資料の順位。無ければ None。"""
    return _location_ranks(hits, ranked_docs(hits), gold, terms)[0]


def rank_hits(q: dict, hits: list[dict]) -> dict:
    """1問の資料と箇所の順位を記録する。本文は保存しない。"""
    gold = {g["path"] for g in q["gold"]}
    ranked = ranked_docs(hits)
    row = {"id": q["id"], "kind": q["kind"], "variant": q.get("variant"), "rank": first_rank(ranked, gold),
           "top": ranked[:20], "docs": len(ranked), "hits": len(hits)}
    if q.get("chunk_terms"):
        row["loc_rank"], row["loc_hit_rank"] = _location_ranks(hits, ranked, gold, q["chunk_terms"])
    return row


def rates(ranks: list[int | None], ks=KS) -> dict:
    n = len(ranks)
    return {"n": n, **{f"top{k}": (sum(1 for r in ranks if r is not None and r <= k) / n if n else None) for k in ks}}


def score(rows: list[dict], ks=KS) -> dict:
    """問いごとの行（`kind`・`rank`・`loc_rank`・`docs`）から、全体・種類ごと・箇所の上位 k 件の割合と、資料が 20 件に届かなかった問いの数を出す。"""
    kinds = sorted({r["kind"] for r in rows}, key=lambda k: list(KIND_LABEL).index(k) if k in KIND_LABEL else 99)
    loc = [r for r in rows if "loc_rank" in r]
    return {"overall": rates([r["rank"] for r in rows], ks),
            "by_kind": {k: rates([r["rank"] for r in rows if r["kind"] == k], ks) for k in kinds},
            "location": rates([r["loc_rank"] for r in loc], ks),
            "short_lists": sum(1 for r in rows if isinstance(r.get("docs"), int) and r["docs"] < max(ks))}


def make_result(route: str, rows: list[dict], meta: dict) -> dict:
    """1 つの経路の結果。`meta["degraded"]` は縮退の理由ごとの問いの数（hybrid が BM25 だけになった問いなど）。"""
    degraded = dict(collections.Counter(r["reason"] for r in rows if r.get("reason")))
    return {"meta": {**meta, "route": route, "degraded": degraded}, "questions": rows, "score": score(rows)}


def exit_code(results: list[dict]) -> int:
    """縮退した問いが 1 つでもある経路があれば 3（BM25 の数をベクトル込みと読み違えないように）。"""
    return 3 if any(r["meta"].get("degraded") for r in results) else 0


def _delta(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None else round(b - a, 4)


_SAME_CONDITIONS = ("questions_sha256", "corpus_digest", "k", "max_hits")


def compare_warnings(a: dict, b: dict) -> list[str]:
    """前と後の meta で、比べの前提（問い・資料・取り方）が違う・取り込みが 0 以外で終わった、を知らせる行。"""
    out = [f"{key} が違う（前 {a.get(key)}・後 {b.get(key)}）" for key in _SAME_CONDITIONS if a.get(key) != b.get(key)]
    out += [f"{side}の取り込みの ingest_rc が {m.get('ingest_rc')}" for side, m in (("前", a), ("後", b)) if m.get("ingest_rc") != 0]
    return out


def compare(base: dict, head: dict) -> dict:
    """2 つの結果（同じ経路の前と後）の差。集計の差と、順位が変わった問いの一覧。"""
    def table(key: str) -> dict:
        a, b = base["score"], head["score"]
        groups = {"全体": (a["overall"], b["overall"]), "箇所": (a["location"], b["location"])}
        for kind in dict.fromkeys(list(a["by_kind"]) + list(b["by_kind"])):
            groups[kind] = (a["by_kind"].get(kind, {}), b["by_kind"].get(kind, {}))
        return {g: {"before": x.get(key), "after": y.get(key), "delta": _delta(x.get(key), y.get(key))}
                for g, (x, y) in groups.items()}
    before = {r["id"]: r for r in base["questions"]}
    changed = []
    for r in head["questions"]:
        b = before.get(r["id"])
        if b is None or b.get("rank") != r.get("rank") or b.get("loc_rank") != r.get("loc_rank"):
            changed.append({"id": r["id"], "kind": r["kind"], "rank": [None if b is None else b.get("rank"), r.get("rank")],
                            "loc_rank": [None if b is None else b.get("loc_rank"), r.get("loc_rank")]})
    missing = sorted(set(before) - {r["id"] for r in head["questions"]})
    return {"base": base["meta"], "head": head["meta"], "warnings": compare_warnings(base["meta"], head["meta"]),
            "rates": {f"top{k}": table(f"top{k}") for k in KS}, "changed": changed, "missing_in_head": missing}


# ---------------------------------------------------------------------------
# 表
# ---------------------------------------------------------------------------

def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:.0f}%"


def _label(kind: str) -> str:
    return KIND_LABEL.get(kind, kind)


def _degraded_note(m: dict) -> str:
    d = m.get("degraded") or {}
    return "" if not d else f"・縮退 {sum(d.values())} 問（" + "・".join(f"{k} {v}" for k, v in sorted(d.items())) + "）"


def render_md(result: dict) -> str:
    m, s = result["meta"], result["score"]
    lines = [f"## 検索の比べ（{m['route']}{_degraded_note(m)}）", "",
             f"- commit `{m['commit'][:12]}`・資料フォルダ `{m['world']}`・資料 {m.get('files')} 件・OCR {m.get('ocr')}・"
             f"埋め込み {m.get('embed')}・ES の k {m['k']}・grep の上限 {m['max_hits']}・問い {s['overall']['n']}", "",
             "| 種類 | 問い | 上位5 | 上位10 | 上位20 |", "|---|---:|---:|---:|---:|"]
    for kind, r in s["by_kind"].items():
        lines.append(f"| {_label(kind)} | {r['n']} | {_pct(r['top5'])} | {_pct(r['top10'])} | {_pct(r['top20'])} |")
    o, loc = s["overall"], s["location"]
    lines.append(f"| **全体** | {o['n']} | {_pct(o['top5'])} | {_pct(o['top10'])} | {_pct(o['top20'])} |")
    lines.append(f"| 箇所（chunk_terms のある問い） | {loc['n']} | {_pct(loc['top5'])} | {_pct(loc['top10'])} | {_pct(loc['top20'])} |")
    if s.get("short_lists"):
        lines += ["", f"資料が 20 件未満だった問い {s['short_lists']}（取った断片・ヒットの中の資料が 20 件に届かず、上位 20 の割合は届いた分だけで見ている）"]
    misses = [q for q in result["questions"] if q["rank"] is None or q["rank"] > 20]
    if misses:
        lines += ["", "上位 20 件に正解の資料が無かった問い: " + "・".join(
            f"{q['id']}{'（' + q['reason'] + '）' if q.get('reason') else ''}" for q in misses)]
    return "\n".join(lines) + "\n"


def render_compare_md(cmp: dict) -> str:
    b, h = cmp["base"], cmp["head"]
    lines = ["## 検索の比べ（前 → 後）", "",
             f"- 前: `{b['commit'][:12]}`・{b['route']}{_degraded_note(b)}・OCR {b.get('ocr')}・埋め込み {b.get('embed')}",
             f"- 後: `{h['commit'][:12]}`・{h['route']}{_degraded_note(h)}・OCR {h.get('ocr')}・埋め込み {h.get('embed')}", "",
             "| 種類 | 上位5 | 上位10 | 上位20 |", "|---|---|---|---|"]
    if cmp.get("warnings"):
        lines[4:4] = [f"- **警告**: {w}" for w in cmp["warnings"]]
    for group in cmp["rates"]["top5"]:
        cells = []
        for k in KS:
            c = cmp["rates"][f"top{k}"][group]
            d = c["delta"]
            cells.append(f"{_pct(c['before'])} → {_pct(c['after'])}" + ("" if not d else f"（{d * 100:+.0f}）"))
        lines.append(f"| {_label(group)} | " + " | ".join(cells) + " |")
    if cmp["changed"]:
        lines += ["", "| 問い | 種類 | 資料の順位 | 箇所の順位 |", "|---|---|---|---|"]
        for c in cmp["changed"]:
            lines.append(f"| {c['id']} | {_label(c['kind'])} | {c['rank'][0]} → {c['rank'][1]} | {c['loc_rank'][0]} → {c['loc_rank'][1]} |")
    if cmp["missing_in_head"]:
        lines += ["", "後に無い問い: " + "・".join(cmp["missing_in_head"])]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 流す（資料フォルダ・ES・grep）
# ---------------------------------------------------------------------------

def load_questions(path: Path = QUESTIONS) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _prepare(state: dict, repo: Path, embed: str) -> None:
    """製品のコードを import する前に、取り込んだ資料フォルダの DB・派生物・OCR の平文（観測の置き場）を向く環境にする。`embed=fake` は埋め込みを偽物にする。
    観測の置き場を持たない古い状態のファイルでは、警告して OCR の平文なしで流す。"""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ingest_load_check as ilc
    os.environ["SHERPA_PG_DSN"] = ilc._dsn(state["db"])
    os.environ["SHERPA_DERIVED_DIR"] = state["derived"]
    os.environ.pop("SHERPA_DISABLE_EMBED", None)
    if state.get("observations"):
        os.environ["SHERPA_OBSERVATION_DIR"] = state["observations"]
    else:
        os.environ.pop("SHERPA_OBSERVATION_DIR", None)
        print("[注意] 取り込みの状態に観測の置き場（observations）がありません。grep は OCR の平文なしで流します")
    sys.path.insert(0, str(repo))
    if embed == "fake":
        ilc._guard("fake", int(state["embed_dim"]))


def _with_chunk_text(world: str, hits: list[dict]) -> list[dict]:
    """ES のヒットの本文（ハイライトの断片）を、断片の本文の全体に差し替える（箇所の採点が断片の切れ目で外れないように）。"""
    from sherpa.es import reading
    groups = [[cid for cid in [h.get("chunk_id"), *h.get("row_group_chunk_ids", [])] if cid] for h in hits]
    ids = list(dict.fromkeys((h["doc_id"], cid) for h, group in zip(hits, groups, strict=True) for cid in group))
    if not ids:
        return hits
    full = {}
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        by_doc = {}
        for doc, cid in batch:
            by_doc.setdefault(doc, []).append(cid)
        clauses = [{"bool": {"filter": [{"term": {"doc_id": doc}}, {"terms": {"chunk_id": chunks}}]}}
                   for doc, chunks in by_doc.items()]
        res = reading.index_req(world, "POST", "/_search", {
            "size": len(batch), "_source": ["doc_id", "chunk_id", "text"],
            "query": {"bool": {"should": clauses, "minimum_should_match": 1}},
        })
        for row in res["hits"]["hits"]:
            src = row["_source"]
            full[src["doc_id"], src["chunk_id"]] = src.get("text") or ""
    return [dict(h, fragments=[full[h["doc_id"], cid] for cid in group]) if group else h
            for h, group in zip(hits, groups, strict=True)]


def _ocr_kw(grep_search, state: dict) -> dict:
    """grep に OCR の平文も歩かせる引数。観測の置き場が無い・`ocr` 引数の無い（OCR を grep 専用にする前の）コードでは付けない。"""
    if not state.get("observations") or "ocr" not in inspect.signature(grep_search).parameters:
        return {}
    return {"ocr": True}


def _search(route: str, q: dict, state: dict, k: int, max_hits: int) -> tuple[list[dict], str | None]:
    from sherpa import grep_tool, scope_sel, worlds
    from sherpa.es import search
    world = state["world"]
    if route == "grep":
        with worlds.pin_world_root(world, Path(state["corpus"])):
            return grep_tool.grep_search(q["grep"], world, max_hits=max_hits, scope_paths=scope_sel.ALL, **_ocr_kw(grep_tool.grep_search, state)), None
    query = q.get("query") or q["question"]
    if route == "vector":
        hits, reason = search.search_knn_only(world, query, scope_paths=scope_sel.ALL, k=k)
    else:
        hits, reason = search.search(world, query, scope_paths=scope_sel.ALL, k=k, vector=(route == "hybrid"))
    return (_with_chunk_text(world, hits) if q.get("chunk_terms") else hits), reason


def run_route(route: str, questions: list[dict], state: dict, k: int, max_hits: int) -> list[dict]:
    """1 つの経路で全部の問いを流し、問いごとの行（順位・箇所の順位・上位 20 件の資料・縮退の理由・秒）を返す。"""
    rows = []
    for q in questions:
        t0 = time.monotonic()
        hits, reason = _search(route, q, state, k, max_hits)
        row = rank_hits(q, hits)
        row["sec"] = round(time.monotonic() - t0, 3)
        if reason:
            row["reason"] = reason
        rows.append(row)
    return rows


def _git(repo: Path, *argv: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, text=True).stdout.strip()


def run_meta(state: dict, embed: str, k: int, max_hits: int, qpath: Path, commit: str, dirty: bool) -> dict:
    """結果の meta（経路は `make_result` が足す）。"""
    return {"commit": commit, "dirty": dirty, "world": state["world"], "files": state.get("files"), "ocr": state.get("ocr"),
            "embed": embed, "embed_dim": state.get("embed_dim"), "k": k, "max_hits": max_hits,
            "ingest_commit": state.get("commit"), "corpus_digest": state.get("corpus_digest"), "ingest_rc": state.get("ingest_rc"),
            "questions": str(qpath), "questions_sha256": hashlib.sha256(qpath.read_bytes()).hexdigest(),
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


def cmd_run(args) -> int:
    if not 1 <= args.k <= ES_K_MAX:
        print(f"[NG ] --k は 1〜{ES_K_MAX} にしてください（ES の検索がそれより多くは返さない）")
        return 2
    state = json.loads((Path(args.state) / STATE_NAME).read_text(encoding="utf-8"))
    if state.get("ingest_rc") != 0:
        print(f"[NG ] 取り込みが終了コード {state.get('ingest_rc')} で終わっています（{args.state} の測定の出力を見て、取り込み直してください）")
        return 2
    repo = Path(args.repo or state["repo"]).resolve()
    routes = [r.strip() for r in args.route.split(",") if r.strip()]
    if not routes or any(r not in ROUTES for r in routes):
        print(f"[NG ] --route は {','.join(ROUTES)} から選んでください")
        return 2
    embed = args.embed or state["embed"]
    if {"hybrid", "vector"}.intersection(routes) and embed == "none":
        print("[NG ] 埋め込みなしで取り込んだ資料フォルダでは hybrid・vector を流せません")
        return 2
    _prepare(state, repo, embed)
    qpath = Path(args.questions)
    questions = load_questions(qpath)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results = []
    for route in routes:
        rows = run_route(route, questions, state, args.k, args.max_hits)
        meta = run_meta(state, embed, args.k, args.max_hits, qpath, _git(repo, "rev-parse", "HEAD"),
                        bool(_git(repo, "status", "--porcelain", "sherpa")))
        result = make_result(route, rows, meta)
        results.append(result)
        name = f"{args.label + '-' if args.label else ''}{route}"
        (out / f"{name}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        (out / f"{name}.md").write_text(render_md(result), encoding="utf-8")
        print(render_md(result))
    print(f"結果: {out}")
    rc = exit_code(results)
    if rc:
        print("[NG ] 縮退した問いがあります（表の見出しの「縮退」を見てください）")
    return rc


def cmd_compare(args) -> int:
    base = json.loads(Path(args.base).read_text(encoding="utf-8"))
    head = json.loads(Path(args.head).read_text(encoding="utf-8"))
    cmp = compare(base, head)
    text = render_compare_md(cmp)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.with_suffix(".json").write_text(json.dumps(cmp, ensure_ascii=False, indent=1), encoding="utf-8")
        out.with_suffix(".md").write_text(text, encoding="utf-8")
    print(text)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="検索の比べ（正解の資料が上位 k 件に入る割合）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="問いを流して採点する")
    r.add_argument("--state", required=True, help="search_eval_ingest.py ingest の作業場所")
    r.add_argument("--route", default="bm25,grep", help="bm25,hybrid,grep,vector のどれか（カンマ区切り）")
    r.add_argument("--embed", choices=("fake", "system", "none"),
                   help="問いの埋め込み（既定は取り込みと同じ。fake＝偽物・system＝DB の埋め込みの設定のまま）")
    r.add_argument("--k", type=int, default=50, help=f"ES から取る断片の数（1〜{ES_K_MAX}）")
    r.add_argument("--max-hits", type=int, default=50, help="grep のヒットの上限")
    r.add_argument("--questions", default=str(QUESTIONS))
    r.add_argument("--repo", help="使うコードの作業場所（既定は取り込みに使ったもの）")
    r.add_argument("--label", default="", help="出力の名前の頭")
    r.add_argument("--out", required=True)
    c = sub.add_parser("compare", help="2 つの結果の差を並べる")
    c.add_argument("--base", required=True, help="前の <経路>.json")
    c.add_argument("--head", required=True, help="後の <経路>.json")
    c.add_argument("--out", help="書き出す名前（.json と .md を作る）")
    args = ap.parse_args(argv)
    return cmd_run(args) if args.cmd == "run" else cmd_compare(args)


if __name__ == "__main__":
    sys.exit(main())
