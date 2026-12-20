"""保守調査60問の保存回答を採点する。設計は eval/maint-v020/README.md「正解の項目」。

python -m scripts.bench.maint_score <ledger_eval 出力先または単独試行の answer.json>
python -m scripts.bench.maint_score answers.jsonl --split all
JSONL は1行に {"qid":"SF-01","answer":{...}}。answer は保存済み回答と同じ形。
既定は dev。eval は最終測定用。本文の無い answer_eval.json は採点できない。

matched は必須の主張と条件の文面・同じ主張の原本位置がそろった件数の集計用。
出典は登録ルート相対かリポジトリ相対のパスに :3-5、:シート名!A1:B2、:段落7 等を付ける。
言い換え、余分な断定、範囲を調べて見つからなかったことの裏付けは review（要確認）。
実際の読み取りや意味の正しさは判定しない。出力には回答本文や資料名を含めない。
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from scripts.bench import answer_eval_metrics, ledger_scoring
from scripts.bench.maint_score_refs import Observations, observe, sentences


def load_questions(split: str = "dev") -> dict[str, dict]:
    if not (ROOT / "eval/maint-v020/verify.py").is_file():
        raise FileNotFoundError("保守評価セットがありません")
    verify = importlib.import_module("eval.maint-v020.verify")
    systems = verify.load_systems()
    out = {}
    for q in verify.load_questions():
        system = systems[q["system"]]
        if split in ("all", system["split"]):
            out[q["id"]] = {**q, "split": system["split"], "registered_dir": system["registered_dir"],
                            "top_folders": system["top_folders"]}
    return out


def _present(obs: Observations, parts: tuple[str, ...]) -> bool:
    return bool(parts) and any(tuple(obs.text[i:i+len(parts)]) == parts for i in range(len(obs.text)))


def _matched_group(groups, candidates, required=()):
    return next((g for g in groups if g and any(set(g).union(required) <= refs for refs in candidates)), None)


def _score_claim(claim: dict, obs: Observations, absence: set[str]) -> dict:
    text = sentences(claim["text"])
    visible = _present(obs, text)
    candidates = obs.supports[text] if visible else []
    groups = claim["supported_by"]
    matched = _matched_group(groups, candidates)
    return {"id": claim["id"], "kind": claim.get("kind", "fact"), "text_match": visible,
            "groups": groups, "matched_group": matched,
            "absence": sorted({r for g in groups for r in g} & absence),
            "declared_unknown": visible and text in obs.unknown}


def _impact(gold: dict, body: str, claims: list[dict], obs: Observations) -> dict | None:
    items = gold.get("items")
    if not items:
        return None
    names = answer_eval_metrics.item_recall(body, items)
    excluded = [{"name": n, "required": True} for n in gold.get("not_impacted", [])]
    alerts = answer_eval_metrics.item_recall(body, excluded)
    texts = {c["id"]: c["text"] for c in gold["claims"]}
    confirmed = [(texts[c["id"]], c["groups"]) for c in claims if c["matched_group"]]
    supported = sum(any(item["name"] in text and _matched_group(groups, obs.supports[sentences(text)], item["evidence"])
                        for text, groups in confirmed) for item in items if item["required"])
    return {**names, "supported": supported, "excluded_mentions": alerts["found"] if alerts else 0}


def _score_content(q: dict, body: str, obs: Observations, reconciliation: list[dict]) -> dict:
    gold = q["gold"]
    absence = {a["id"] for a in gold.get("absence", [])}
    required = [c for c in gold["claims"] if c["required"]]
    claims = [_score_claim(c, obs, absence) for c in required]
    conditions = [{"kind": c["kind"], "matched": _present(obs, sentences(c["text"]))} for c in gold["conditions"]]
    known = {part for c in required + gold["conditions"] for part in sentences(c["text"])}
    verdict = None
    if "verdict" in gold:
        conclusion = sentences(gold["conclusion"])
        known.update(conclusion)
        expected = gold["verdict"]
        consistent = all(isinstance(r, dict) and r.get("verdict") == expected for r in reconciliation)
        verdict = {"expected": expected, "matched": _present(obs, conclusion) and consistent}
    supported = sum(bool(c["matched_group"]) for c in claims)
    extra = sum(t not in known for t in obs.text)
    items = _impact(gold, body, claims, obs)
    matched = (len(claims) == supported and all(c["matched"] for c in conditions) and not extra
               and (not verdict or verdict["matched"]) and not obs.unresolved
               and not obs.other_top and not any(obs.excluded.values())
               and (not items or (items["required"] == items["supported"] and not items["excluded_mentions"])))
    return {"state": "matched" if matched else "review", "required": len(claims), "supported": supported,
            "claims": claims, "conditions": conditions, "verdict": verdict, "items": items,
            "excluded": {k: sorted(v) for k, v in obs.excluded.items()}, "other_top": obs.other_top,
            "located": sorted(obs.located), "path_only": sorted(obs.named - obs.located),
            "unresolved": obs.unresolved, "extra_sentences": extra, "keep_unconfirmed": len(gold["keep_unconfirmed"])}


def score_answer(question: dict, answer: dict | None) -> dict:
    """問い1件。停止・失敗・欠測を、主張や出典が足りない回答と分ける。"""
    row = {"qid": question["id"], "kind": question["kind"], "split": question["split"],
           "answerability": question["answerability"]}
    if not answer:
        return {**row, "state": "missing"}
    if answer.get("completion") in ("stopped", "failed") or answer.get("agentic_failure"):
        return {**row, "state": "unavailable"}
    body = answer.get("body", answer.get("headline", "")) or ""
    if not body.strip():
        return {**row, "state": "missing"}
    obs = observe(question, answer, body)
    details = _score_content(question, body, obs, (answer.get("data") or {}).get("reconciliation") or [])
    if answer.get("completion") != "complete" or answer.get("stop_kind") not in (None, "completed"):
        details["state"] = "review"
    return {**row, **details}


def _read_answer(target: Path) -> dict | None:
    path = target / "answer.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def _trial_info(result: dict, status: str) -> dict:
    style = result.get("style")
    return {"class": status, "attempt": result.get("attempt_no", 1),
            "style": style if style in ledger_scoring.STYLES else None}


def _saved(path: Path):
    if path.is_dir():
        for trial in ledger_scoring.collect(path, enrich=lambda target, _: {"saved": _read_answer(target)}):
            yield trial["id"], trial["saved"], _trial_info(trial, trial["class"])
    elif path.name == "answer.json":
        result = json.loads(path.with_name("result.json").read_text(encoding="utf-8"))
        answer = _read_answer(path.parent)
        cls = result.get("classification") or ledger_scoring.classify_trial(result, answer)
        yield result["id"], answer, _trial_info(result, cls["class"])
    elif path.suffix == ".jsonl":
        with path.open(encoding="utf-8") as stream:
            for i, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                entry = json.loads(line)
                if not isinstance(entry, dict) or not isinstance(entry.get("answer"), dict):
                    raise TypeError(f"{i} 行目に保存回答がありません")
                yield entry["qid"], entry["answer"], {"line": i}
    else:
        raise ValueError("ledger_eval の出力先、answer.json、または回答の JSONL を指定してください")


def score_saved(path: Path, split: str = "dev") -> dict:
    questions = load_questions("all")
    rows = []
    for qid, answer, info in _saved(path):
        if qid not in questions:
            raise ValueError("保守評価セットにない問い ID です")
        q = questions[qid]
        if split not in ("all", q["split"]):
            continue
        status = info.get("class", ledger_scoring.COMPLETE)
        unavailable = status not in ledger_scoring.COUNTED and status != ledger_scoring.UNVERIFIED
        row = score_answer(q, None if unavailable else answer)
        if unavailable:
            row["state"] = "unavailable"
        elif status != ledger_scoring.COMPLETE and row["state"] == "matched":
            row["state"] = "review"
        rows.append({**row, **info})
    if not rows:
        raise ValueError("対象の試行がありません")
    summary = {}
    for key in sorted({r["split"] for r in rows}):
        group = [r for r in rows if r["split"] == key]
        summary[key] = {"questions": len({r["qid"] for r in group}), "trials": len(group),
                        "states": Counter(r["state"] for r in group),
                        "required": sum(r.get("required", 0) for r in group),
                        "supported": sum(r.get("supported", 0) for r in group)}
    return {"by_split": summary, "rows": rows}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path", type=Path)
    parser.add_argument("--split", choices=("dev", "eval", "all"), default="dev")
    args = parser.parse_args(argv)
    try:
        report = score_saved(args.path, args.split)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
