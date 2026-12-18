#!/usr/bin/env python3
"""質問から回答までの測定の結果（`answer_eval.json`）を前と後の 2 つ並べる。
比べの条件は「conditions の JSON 全体が、`--intended` で許した項目を除いて、キーの集合も値も完全に一致すること」だけ。
一致しなければ違う項目のパスを並べ、差と増減率を出さない。None（照合不能）が 1 つでもあれば一致としない。
わざと変えてよいのは比べる目的の条件（コミット・構成・モデル・env.<名前>）だけ。新しい形式（`format`）でない結果と、
問いの ID・範囲・深さに重複のある結果は比べない。
守ること: 結果に資料名・問いの文・環境変数の値を書かない（問い ID・数・ハッシュだけ。知らない項目の値は出さない）。
実行: `python scripts/bench/answer_eval_compare.py <前の結果> <後の結果> [--intended commit] [--out 比べ.md]`
（終了コード: 条件が一致 0・一致していないか比べられない 1・引数の誤り 2）
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import answer_eval_integrity as integ  # noqa: E402

INTENDED_FIELDS = {"commit": (("commit",), ("dirty",), ("branch",)), "construct": (("construct",),), "model": (("model",),)}
SHOWN = {tuple(f.split(".")) for f in integ.FIELD_CHECKS} | {("embed", k) for k in ("method", "provider", "model", "dim")}
METRICS = (("final_s", "確定 秒", ("times", "final")), ("rounds", "往復", ("timeline", "rounds")),
           ("tools", "道具", ("tool_total",)), ("shell", "シェル", ("shell", "calls")), ("code", "コードの実行", ("code", "calls")),
           ("input", "再送の入力トークン", ("timeline", "input_tokens_resent")), ("cited", "正解の出典", ("gold", "cited")))


def load(path: str) -> dict:
    p = Path(path)
    return json.loads((p / "answer_eval.json" if p.is_dir() else p).read_text(encoding="utf-8"))


def _get(d, *path):
    for k in path:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def intendable(name: str) -> bool:
    """`--intended` に指定できる条件か（比べる目的の条件だけ）。"""
    return name in INTENDED_FIELDS or (name.startswith("env.") and len(name) > 4)


def intended_paths(intended) -> set[tuple]:
    """`--intended` の名前を、取り除く項目のパス（キーのタプル）にする。`env.<名前>` は ("env", 名前)・("env_added", 名前) だけ。"""
    out: set = set()
    for x in intended:
        if x in INTENDED_FIELDS:
            out |= set(INTENDED_FIELDS[x])
        elif x.startswith("env.") and len(x) > 4:
            out |= {("env", x[4:]), ("env_added", x[4:])}
    return out


def new_format(result: dict) -> str | None:
    """新しい形式の結果でなければ、その理由。環境変数（`env`・`env_added`）は名前とハッシュ（か印）だけでなければならない。"""
    c = result.get("conditions")
    if not isinstance(c, dict) or c.get("format") != integ.CONDITIONS_FORMAT:
        return "条件の記録が新しい形式ではない"
    for key in ("env", "env_added"):
        v = c.get(key)
        if not isinstance(v, dict) or any(integ.known(f"{key}.{n}", x) is None for n, x in v.items()):
            return "環境変数が名前とハッシュの形ではない"
    return None


def _dump(v) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False)


def _strip(c: dict, paths: set[tuple]) -> dict:
    """`c` から `paths`（キーのタプル）の項目を取り除いた写し。"""
    out = json.loads(json.dumps(c))
    for path in paths:
        cur = out
        for k in path[:-1]:
            cur = cur.get(k) if isinstance(cur, dict) else None
        if isinstance(cur, dict):
            cur.pop(path[-1], None)
    return out


def _diff(a, b, path: tuple = ()) -> list[tuple[tuple, str]]:
    """2 つの JSON の違い（キーのタプルのパス, 種類）。辞書はキーごと、配列は位置ごと、ほかは JSON の文字列（型も含む）で比べる。"""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b), key=str):
            out += [(path + (k,), "片方にだけある")] if (k in a) != (k in b) else _diff(a[k], b[k], path + (k,))
        return out
    if isinstance(a, list) and isinstance(b, list):
        out = [(path + (i,), "片方にだけある") for i in range(min(len(a), len(b)), max(len(a), len(b)))]
        return [d for i in range(min(len(a), len(b))) for d in _diff(a[i], b[i], path + (i,))] + out
    return [] if _dump(a) == _dump(b) else [(path, "違う")]


def _nones(v, path: tuple = ()) -> list[tuple]:
    """None（照合不能）の項目のパス（キーのタプル）。"""
    if v is None:
        return [path]
    if isinstance(v, dict):
        return [p for k, x in v.items() for p in _nones(x, path + (k,))]
    if isinstance(v, list):
        return [p for i, x in enumerate(v) for p in _nones(x, path + (i,))]
    return []


_ABSENT = object()


def _at(c, path: tuple):
    cur = c
    for k in path:
        if (isinstance(cur, dict) and k in cur) or (isinstance(cur, list) and isinstance(k, int) and 0 <= k < len(cur)):
            cur = cur[k]
        else:
            return _ABSENT
    return cur


def label(path: tuple) -> str:
    """パスの表示（キーにドットを含むものは引用符で囲む）。"""
    return ".".join(json.dumps(k, ensure_ascii=False) if isinstance(k, str) and "." in k else str(k) for k in path)


def _show(path: tuple, v) -> str:
    """表に出す値。記録の側で決めた既知の項目（`SHOWN`）と環境変数のハッシュで、値が文字列・数・真偽値・None のときだけ出す
    （配列・辞書は既知の項目でも出さない）。"""
    if v is _ABSENT:
        return "(無い)"
    known_leaf = path in SHOWN or (len(path) == 2 and path[0] in ("env", "env_added"))
    if not known_leaf or not (v is None or isinstance(v, (str, int, float, bool))):
        return "(値は出さない)"
    text = v if isinstance(v, str) else _dump(v)
    return text[:16] if isinstance(v, str) and len(v) == 64 else text[:80]


def duplicates(c: dict) -> list[str]:
    """問いの ID・範囲・深さの重複。"""
    out = []
    for path in (("questions", "ids"), ("scopes",), ("depths",)):
        v = _at(c, path)
        if isinstance(v, list) and len(v) != len({_dump(x) for x in v}):
            out.append(label(path))
    return out


def compare_conditions(a: dict, b: dict, intended: tuple[str, ...] = ()) -> tuple[list[dict], bool]:
    """(違いの行, 一致したか)。一致は、意図した差の項目を取り除いた conditions の JSON の文字列（キーの順をそろえる）が同じで、
    None（照合不能）が 1 つも無いこと。意図した差は比べる目的の条件（`INTENDED_FIELDS`・env.<名前>）だけ。"""
    allowed = intended_paths(x for x in intended if intendable(x))
    if ("construct",) in allowed and a.get("construct") != b.get("construct"):
        allowed.add(("output_cap",))   # 出力の上限は構成で決まる（中継を使う構成だけが持つ）
    unknown = sorted(set(_nones(a)) | set(_nones(b)), key=label)
    rows = [{"label": label(p), "before": _show(p, _at(a, p)), "after": _show(p, _at(b, p)), "kind": "**照合不能**"}
            for p in unknown]
    for path, kind in _diff(a, b):
        if path in unknown:
            continue
        covered = any(path[:len(x)] == x for x in allowed)
        rows.append({"label": label(path), "before": _show(path, _at(a, path)), "after": _show(path, _at(b, path)),
                     "kind": "意図した差" if covered else f"**{kind}**"})
    same = _dump(_strip(a, allowed)) == _dump(_strip(b, allowed))
    return rows, same and not unknown


def _median(vals):
    v = [x for x in vals if isinstance(x, (int, float)) and not isinstance(x, bool)]
    return statistics.median(v) if v else None


def planned_groups(cond: dict) -> list[tuple]:
    """記録した問い × 範囲 × 深さの直積（予定の組）。どれかが既知でなければ空。`cond` は結果の conditions。"""
    ids, scopes, depths = (integ.known(f, _at(cond, tuple(f.split(".")))) for f in ("questions.ids", "scopes", "depths"))
    if not (ids and scopes and depths):
        return []
    return [(q, s, d) for q in ids for s in scopes for d in depths]


def measured(turn: dict) -> bool:
    """実測できた回か: 答えで終わり（status answer）、完了が complete、失敗の印（agentic_failure）が無く、確定の時間が 0 以上の数。"""
    final = _get(turn, "times", "final")
    return (turn.get("status") == "answer" and turn.get("completion") == "complete" and not turn.get("agentic_failure")
            and isinstance(final, (int, float)) and not isinstance(final, bool) and final >= 0)


def per_question(result: dict) -> dict:
    """(問い, 範囲, 深さ) ごとに、実測できた回（答えで終わり確定の時間がある回）だけの値の中央値と、実測できた回数（`measured`）・流した回数。"""
    groups: dict = {}
    for t in result.get("turns") or []:
        groups.setdefault((t.get("qid"), t.get("scope"), t.get("depth")), []).append(t)
    out = {}
    for key, ts in groups.items():
        got = [t for t in ts if measured(t)]
        row = {name: _median(_get(t, *path) for t in got) for name, _label, path in METRICS}
        row["n"] = _median(_get(t, "gold", "n") for t in got)
        row["measured"], row["turns"] = len(got), len(ts)
        row["complete"] = f"{sum(1 for t in ts if t.get('completion') == 'complete')}/{len(ts)}"
        out[key] = row
    return out


def checks_of(result: dict) -> dict:
    """結果に残った確かめ（資料の許可リスト・集計と記録の突き合わせ）の要約。"""
    corpus = result.get("corpus") if isinstance(result.get("corpus"), dict) else None
    turns = [t for t in result.get("turns") or [] if t.get("status") != "refused"]
    rec = [t.get("reconcile") for t in turns]
    return {"allowlist": (corpus or {}).get("allowlist"),
            "reconcile_bad": None if not turns or any(not isinstance(r, dict) or not isinstance(r.get("ok"), bool) for r in rec)
            else sum(1 for r in rec if not r["ok"]),
            "turns": len(turns)}


def _fmt(v) -> str:
    if v is None:
        return "-"
    return f"{v:,.1f}" if isinstance(v, float) and not v.is_integer() else f"{int(v):,}"


def _delta(b, a) -> str:
    if a is None or b is None:
        return "-"
    pct = f"（{(a - b) / b * 100:+.0f}%）" if b else ""
    return f"{a - b:+,.1f}{pct}" if isinstance(a - b, float) and not float(a - b).is_integer() else f"{int(a - b):+,}{pct}"


def _check_text(c: dict) -> str:
    corpus = UNKNOWN_TEXT if c["allowlist"] is None else f"許可リスト {c['allowlist'].get('files')} 件と一致"
    rec = UNKNOWN_TEXT if c["reconcile_bad"] is None else (
        "全ターン一致" if not c["reconcile_bad"] else f"**不一致 {c['reconcile_bad']} / {c['turns']} ターン**")
    return f"資料の確かめ: {corpus}・集計と記録の突き合わせ: {rec}"


UNKNOWN_TEXT = f"記録なし（{integ.UNKNOWN}）"


def _rates(a: dict, b: dict, ca: dict, cb: dict, ok: bool) -> list[str]:
    """問いごとの表と合計。実測の充足（前後それぞれ設定どおりの回数を実測できたか）は条件の一致と別に判定して出し、
    差と増減率は条件が一致し、かつ実測が充足した組だけに出す。"""
    pa, pb = per_question(a), per_question(b)
    ra, rb = integ.known("repeats", ca.get("repeats")), integ.known("repeats", cb.get("repeats"))
    keys = list(dict.fromkeys([*planned_groups(ca), *planned_groups(cb)]))
    full = [k for k in keys if isinstance(ra, int) and isinstance(rb, int)
            and (pa.get(k) or {}).get("measured") == ra and (pb.get(k) or {}).get("measured") == rb]
    short = [k for k in keys if k not in full]
    head = "| 問い | 範囲 | 深さ | 実測の回数 前・後 | 完了 前→後 |"
    for _name, label, _path in METRICS:
        head += f" {label} 前 | {label} 後 |" + (f" {label} 差（増減率） |" if ok else "")
    out = ["", "### 問いごと（実測できた回の中央値）", "", head, "|" + "---|" * (head.count("|") - 1)]
    for k in keys:
        x, y = pa.get(k, {}), pb.get(k, {})
        line = (f"| {k[0]} | {k[1]} | {k[2]} | {x.get('measured', 0)}/{_fmt(ra)}・{y.get('measured', 0)}/{_fmt(rb)} | "
                f"{x.get('complete', '-')}→{y.get('complete', '-')} |")
        for name, _label, _path in METRICS:
            fx, fy = _fmt(x.get(name)), _fmt(y.get(name))
            if name == "cited":
                fx, fy = f"{fx}/{_fmt(x.get('n'))}", f"{fy}/{_fmt(y.get('n'))}"
            line += f" {fx} | {fy} |" + ((f" {_delta(x.get(name), y.get(name))} |" if k in full else " 不足 |") if ok else "")
        out.append(line)
    out += ["", f"- 実測の充足（条件の一致とは別）: 両方で設定どおりの回数を実測できた組: {len(full)} / {len(keys)}"
            + (f"（不足 {len(short)} 組: " + "・".join(f"{k[0]} 前 {(pa.get(k) or {}).get('measured', 0)}/{_fmt(ra)}・"
                                                   f"後 {(pb.get(k) or {}).get('measured', 0)}/{_fmt(rb)}" for k in short)
               + "・率に入れない）" if short else "")]
    if ok and full:
        ta, tb = float(sum(pa[k]["final_s"] for k in full)), float(sum(pb[k]["final_s"] for k in full))
        out.append(f"- その組の確定の合計（中央値の和）: 前 {_fmt(ta)} 秒・後 {_fmt(tb)} 秒・差 {_delta(ta, tb)}")
    elif not ok:
        out.append("- 条件の一致: 一致していないので差を出さない")
    return out


def render(a: dict, b: dict, names: tuple[str, str], intended: tuple[str, ...] = ()) -> tuple[str, bool]:
    """比べの表（Markdown）と、条件が一致したか。新しい形式でない結果は比べない。"""
    why = [f"{side}: {w}" for side, w in (("前", new_format(a)), ("後", new_format(b))) if w]
    if why:
        return "\n".join(["## 前後の比べ", "", "**旧形式なので比べられない**: " + "・".join(why),
                          "", "（並べて読むときは、条件がそろっていることを別に確かめる）"]) + "\n", False
    ca, cb = a["conditions"], b["conditions"]
    dup = [f"{side}: {', '.join(d)}" for side, d in (("前", duplicates(ca)), ("後", duplicates(cb))) if d]
    if dup:
        return "\n".join(["## 前後の比べ", "", "**問いの ID・範囲・深さに重複があるので比べられない**: " + "・".join(dup)]) + "\n", False
    rows, ok = compare_conditions(ca, cb, intended)
    off = [r for r in rows if r["kind"] != "意図した差"]
    out = ["## 前後の比べ", "", f"- 前: {names[0]}", f"- 後: {names[1]}", ""]
    if ok:
        out.append("**条件は一致している**" + ("（意図した差: " + "・".join(r["label"] for r in rows) + "）" if rows else ""))
    else:
        out.append("**条件が一致していない**: " + "・".join(f"{r['label']}（{r['kind'].strip('*')}）" for r in off)
                   + "。差と増減率は出さない（前と後の値を並べるだけ・改善とは読まない）")
    out += ["", f"- 前の確かめ: {_check_text(checks_of(a))}", f"- 後の確かめ: {_check_text(checks_of(b))}", "",
            "### 条件の違い（conditions の JSON 全体を比べた結果・同じ項目は出さない）", "", "| 項目 | 前 | 後 | 判定 |", "|---|---|---|---|"]
    out += [f"| {r['label']} | {r['before']} | {r['after']} | {r['kind']} |" for r in rows] or ["| （違いなし） | | | |"]
    out += _rates(a, b, ca, cb, ok)
    return "\n".join(out) + "\n", ok


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="answer_eval の結果 2 つを、条件の一致を確かめてから並べる")
    ap.add_argument("before", help="前の結果（answer_eval.json かその置き場）")
    ap.add_argument("after", help="後の結果（answer_eval.json かその置き場）")
    ap.add_argument("--intended", action="append", default=[],
                    help="意図した差として扱う比べる目的の条件（commit・construct・model・env.<名前>）。繰り返し可")
    ap.add_argument("--out", help="表を書き出す置き場（Markdown）")
    args = ap.parse_args(argv)
    bad = [x for x in args.intended if not intendable(x)]
    if bad:
        print(f"[NG ] --intended に指定できるのは commit・construct・model・env.<名前> だけです: {', '.join(bad)}")
        return 2
    md, ok = render(load(args.before), load(args.after), (args.before, args.after), tuple(args.intended))
    if args.out:
        Path(args.out).write_text(md, encoding="utf-8")
    print(md)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
