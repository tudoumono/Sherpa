"""search_eval.py run の保存済み順位を経路別に集計する。検索・取り込み・モデル呼び出しは行わない。

python scripts/bench/search_replay.py grep.json bm25.json hybrid.json --out 比較
別の架空資料は run と同じ --questions 問い.jsonl を指定する。規程・障害報告は正解ファイル名の語で分類する。
箇所は chunk_terms のある問いのみ。loc_rank は該当断片を含む資料の順位、loc_hit_rank はその断片の順位。
欠測・縮退は未検証として分母から外す。上位20件の外は同名資料の判定に使わない。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path, PurePosixPath

if __package__:
    from . import search_eval as se
else:
    import search_eval as se

GROUPS = {"all": "全体", "direct": "資料と同じ語", "paraphrase": "言い換え", "policy": "規程",
          "incident": "障害報告", "location": "箇所（資料順）", "fragment": "箇所（断片順）"}
LOCATION_KEYS = {"location": "loc_rank", "fragment": "loc_hit_rank"}


def _index(rows: list[dict]) -> dict:
    by_id = {}
    for row in rows:
        qid = row["id"]
        if qid in by_id:
            raise ValueError(f"問いの ID が重複しています（{qid}）")
        by_id[qid] = row
    return by_id


def _groups(q: dict) -> list[str]:
    groups = ["all"]
    if q.get("variant") in ("direct", "paraphrase"):
        groups.append(q["variant"])
    for key in ("policy", "incident"):
        if any(GROUPS[key] in PurePosixPath(g["path"]).name for g in q["gold"]):
            groups.append(key)
    if q.get("chunk_terms"):
        groups.extend(LOCATION_KEYS)
    return groups


def _other_first(top: list[str], gold: set[str]) -> dict | None:
    """最初の正解より上にある、別トップの同名資料を探す。"""
    names = {}
    for path in gold:
        if "/" in path:
            names.setdefault(PurePosixPath(path).name, set()).add(path.split("/", 1)[0])
    for i, path in enumerate(top, 1):
        if path in gold:
            break
        roots = names.get(PurePosixPath(path).name)
        if roots and "/" in path and path.split("/", 1)[0] not in roots:
            return {"path": path, "rank": i}
    return None


def _location(saved: dict, gold: set[str]) -> dict:
    if "loc_rank" not in saved:
        return {}
    rank, loc, hit = saved["rank"], saved["loc_rank"], saved.get("loc_hit_rank")
    if loc is not None:
        if type(loc) is not int or rank is None or not rank <= loc <= saved["docs"]:
            raise ValueError(f"{saved['id']} の箇所順位が不正です")
        if loc <= len(saved["top"]) and saved["top"][loc - 1] not in gold:
            raise ValueError(f"{saved['id']} の箇所が正解の資料にありません")
    if "loc_hit_rank" not in saved:
        return {"loc_rank": loc}
    if (loc is None) != (hit is None) or (hit is not None and (type(hit) is not int or not loc <= hit <= saved["hits"])):
        raise ValueError(f"{saved['id']} の箇所と断片の順位が一致しません")
    return {"loc_rank": loc, "loc_hit_rank": hit}


def _row(q: dict, saved: dict | None) -> dict:
    if saved is None:
        return {"reason": "記録なし"}
    if saved.get("reason"):
        return {"reason": saved["reason"]}
    top, docs = saved.get("top"), saved.get("docs")
    if not isinstance(top, list) or type(docs) is not int or len(top) != min(docs, max(se.KS)) or "rank" not in saved:
        return {"reason": "順位の欠測"}
    gold = {g["path"] for g in q["gold"]}
    rank = saved["rank"]
    if rank is not None and (type(rank) is not int or not 1 <= rank <= docs):
        raise ValueError(f"{q['id']} の資料順位が不正です")
    expected = rank if rank is not None and rank <= len(top) else None
    if len(set(top)) != len(top) or se.first_rank(top, gold) != expected:
        raise ValueError(f"{q['id']} の資料順位と上位のパスが一致しません")
    row = {"rank": rank, "other_first": _other_first(top, gold)}
    if len(gold) > 1:
        row["gold_top5"] = sorted(gold.intersection(top[:5]))
    if q.get("chunk_terms"):
        row.update(_location(saved, gold))
    return row


def _summary(questions: list[dict], group: str) -> dict:
    key = LOCATION_KEYS.get(group, "rank")
    targets = [q for q in questions if group in q["groups"]]
    summary = {"target": len(targets)}
    for route in se.ROUTES:
        rows = [q["routes"][route] for q in targets if key in q["routes"][route]]
        values = se.rates([r[key] for r in rows])
        values["missing"] = len(targets) - len(rows)
        if key == "rank":
            values["other_first"] = sum(r["other_first"] is not None for r in rows) if rows else None
        summary[route] = values
    return summary


def replay(qpath: Path, results: list[dict]) -> dict:
    """同じ問い・資料・取得上限で保存された順位を、問いの ID で並べる。"""
    questions = _index(se.load_questions(qpath))
    digest = hashlib.sha256(qpath.read_bytes()).hexdigest()
    meta, saved = {}, {}
    for result in results:
        m = result["meta"]
        route = m["route"]
        if route not in se.ROUTES or route in meta:
            raise ValueError(f"経路が不明または重複しています（{route}）")
        if m.get("questions_sha256") != digest:
            raise ValueError(f"{route} の questions_sha256 が問いのファイルと一致しません")
        warnings = se.compare_warnings(results[0]["meta"], m)
        if warnings:
            raise ValueError("・".join(warnings))
        meta[route] = m
        saved[route] = _index(result["questions"])
        if saved[route].keys() - questions.keys():
            raise ValueError(f"{route} の結果に未知の問いがあります")
    rows = [{"id": qid, "groups": _groups(q), "gold_count": len({g["path"] for g in q["gold"]}),
             "routes": {route: _row(q, saved.get(route, {}).get(qid)) for route in se.ROUTES}}
            for qid, q in questions.items()]
    return {"meta": meta, "questions": rows, "groups": {k: _summary(rows, k) for k in GROUPS}}


def _cell(q: dict, route: str) -> str:
    row = q["routes"][route]
    if row.get("reason"):
        return f"未検証（{row['reason']}）"
    keys = ["rank"]
    if "location" in q["groups"]:
        keys.extend(LOCATION_KEYS.values())
    parts = [str(row[k] or "なし") if k in row else "未検証" for k in keys]
    other = row["other_first"]
    suffix = f"（別システムの同名が{other['rank']}位）" if other else ""
    return " / ".join(parts) + suffix


def _multi_doc_lines(questions: list[dict]) -> list[str]:
    rows = []
    for q in questions:
        total = q["gold_count"]
        if total <= 1:
            continue
        hits = [q["routes"][route].get("gold_top5") for route in se.ROUTES]
        cells = [f"{len(paths)}/{total}" if paths is not None else "未検証" for paths in hits]
        rows.append(f"| {q['id']} | " + " | ".join(cells) + " |")
    if not rows:
        return []
    return ["", "正解資料が複数の問いで上位5件に入った資料数／正解資料数。原本確認や回答の合否は別に調べる。",
            "", "| 問い | " + " | ".join(se.ROUTES) + " |", "|" + "---|" * (1 + len(se.ROUTES)), *rows]


def render_md(report: dict) -> str:
    lines = ["## 検索経路の比較（保存済み順位）", "",
             "grep は指定語、bm25 は全文、vector はベクトル単独、hybrid は全文とベクトルの併用。fake は模擬埋め込み。",
             "規程・障害報告は正解ファイル名にその語を含む問い。区分は重複する。",
             "欠測・縮退は未検証。割合の分母は経路ごとの検証数。別システムの同名は上位20資料で正解より先に出た問数。", ""]
    for route, m in report["meta"].items():
        lines.append(f"- {route}　埋め込み {m.get('embed')}・OCR {m.get('ocr')}・k {m.get('k')}・grep 上限 {m.get('max_hits')}")
    lines += ["", "| 区分 | 経路 | 対象 | 検証 | 未検証 | 上位5 | 上位10 | 上位20 | 別システムの同名 |",
              "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for key, label in GROUPS.items():
        group = report["groups"][key]
        for route in se.ROUTES:
            r = group[route]
            rates = " | ".join(f"{r[f'top{k}']:.0%}" if r["n"] else "—" for k in se.KS)
            other = r.get("other_first", "—") if r["n"] else "—"
            lines.append(f"| {label} | {route} | {group['target']} | {r['n']} | {r['missing']} | {rates} | {other} |")
    lines += _multi_doc_lines(report["questions"])
    lines += ["", "順位は資料順。chunk_terms のある問いは「資料 / 該当断片を含む資料 / 該当断片」の順。",
              "「なし」は取得分に該当なし。", "", "| 問い | " + " | ".join(se.ROUTES) + " |", "|" + "---|" * (1 + len(se.ROUTES))]
    for q in report["questions"]:
        lines.append(f"| {q['id']} | " + " | ".join(_cell(q, route) for route in se.ROUTES) + " |")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="検索経路の比較（保存済み順位から再集計）")
    ap.add_argument("results", nargs="+", type=Path, help="search_eval.py run の JSON（経路ごとに1つ）")
    ap.add_argument("--questions", type=Path, default=se.QUESTIONS)
    ap.add_argument("--out", type=Path, help="書き出す名前（.json と .md を作る）")
    args = ap.parse_args(argv)
    try:
        report = replay(args.questions, [json.loads(p.read_text(encoding="utf-8")) for p in args.results])
    except (OSError, ValueError, KeyError) as exc:
        print(f"[NG ] {exc}")
        return 2
    text = render_md(report)
    if args.out:
        outputs = {args.out.with_suffix(".json"): json.dumps(report, ensure_ascii=False, indent=1),
                   args.out.with_suffix(".md"): text}
        if any(path.exists() or path.is_symlink() for path in outputs):
            print("[NG ] 既存ファイルには上書きできません。新しい --out を指定してください。")
            return 2
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            for path, content in outputs.items():
                with path.open("x", encoding="utf-8") as stream:
                    stream.write(content)
        except OSError as exc:
            print(f"[NG ] 比較の保存に失敗しました（{type(exc).__name__}）")
            return 2
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
