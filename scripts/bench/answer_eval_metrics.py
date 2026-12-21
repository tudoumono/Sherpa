"""質問から回答までの測定（`answer_eval.py`）の集計: 1 ターンの記録（Codex の会話の記録・道具の呼び出しの記録・窓口の記録・
回答の出典）から時刻・内訳・道具とシェルの使い方・正解の資料の当たりを数え、範囲・深さごとにまとめて表にする。
DB・プロセスには触れない（読むのは渡された値だけ）。
守ること: 出力には本文・資料名・検索語・問いの文を入れない（数・道具の名前・プログラム名・問い ID だけ）。
"""
from __future__ import annotations

import json
import re
import shlex
import statistics
import sys
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.bench.codex_logs import log_head
from scripts.reports import conversation_trace as ct  # noqa: E402
from scripts.reports import trace_commands
from scripts.reports import turn_timeline as tt  # noqa: E402

OTHER_PROGRAM = "(その他)"
DERIVED_SUFFIXES = (".rag.md", ".ocr.md")
LISTING_TOOLS = frozenset({"list_docs", "glob_search", "folder_tree"})
LISTING_PROGRAMS = frozenset({"ls", "find", "tree", "cd"})
_OPS = frozenset({"|", "||", "&&", ";", "&", "|&", "(", ")"})
_SHELLS = frozenset({"bash", "sh", "zsh"})
_CODE_TOOLS = ct._ev.CODE_TOOLS  # コードの実行（code_mode）。シェルとは別に数える
_OUTPUT_TYPES = frozenset({"function_call_output", "custom_tool_call_output", "mcp_tool_call_end", "exec_command_end"})
_LOG_KV = re.compile(r"(\w+)=(\S+)")
METRIC_KEYS = ("duration_ms", "phase_prepare_ms", "phase_agent_ms", "phase_post_ms", "api_rounds_total",
                "compactions_total", "tool_calls_total", "tool_result_bytes_total", "auto_continues",
                "repeated_tool_call", "input_tokens", "cached_input_tokens", "output_tokens",
                "reasoning_output_tokens", "investigation_continuations", "sources_count", "stop_kind", "completion",
                "depth_profile", "reasoning", "total_budget_hit", "tool_calls_exhausted")


# ---------------------------------------------------------------------------
# 正解の照合
# ---------------------------------------------------------------------------

def _plain(name: str) -> str:
    """位置の注記・区切りをそろえ、派生の名前（`.rag.md`・`.ocr.md`・`.md`）を外した形。"""
    bare = ct._bare_name(name)
    for suffix in DERIVED_SUFFIXES:
        if bare.endswith(suffix) and PurePosixPath(bare[:-len(suffix)]).suffix:
            return bare[:-len(suffix)]
    if bare.endswith(".md") and PurePosixPath(bare[:-3]).suffix:
        bare = bare[:-3]
    return bare


def doc_matches(name: str, gold: str) -> bool:
    """回答の出典の名前 `name` が正解の資料（資料フォルダの根からの相対パス）`gold` を指すか。
    同じパスか、`name` の末尾が `gold` のパス全体（`gold` が根の直下のときは同じパスだけ）。ファイル名だけの一致は数えない。"""
    n, g = _plain(name), gold.strip("/")
    if not n:
        return False
    return n == g or ("/" in g and n.endswith("/" + g))


def cited_gold(source_names: list[str], gold_paths: list[str], distractor_paths: list[str] | None = None) -> dict:
    """出典に挙がった正解の資料の数（同じ資料は何度挙がっても 1）・1 つでも当たったか・再現率と、
    正解でない出典の数（`other`）・誤りの候補として用意した資料（`distractor_paths`）を出典に挙げた数（`distractors`）。"""
    cited = sum(1 for g in dict.fromkeys(gold_paths) if any(doc_matches(s, g) for s in source_names))
    n = len(dict.fromkeys(gold_paths))
    plain = list(dict.fromkeys(_plain(s) for s in source_names if _plain(s)))
    return {"n": n, "cited": cited, "hit": cited > 0, "recall": round(cited / n, 3) if n else None,
            "sources": len(plain), "other": sum(1 for p in plain if not any(doc_matches(p, g) for g in gold_paths)),
            "distractors": sum(1 for d in dict.fromkeys(distractor_paths or []) if any(doc_matches(p, d) for p in plain))}


def item_recall(text: str, items: list[dict] | None) -> dict | None:
    """網羅の問いの必須の項目（`items` の `required`）のうち、回答の文に名前が出た数と再現率。項目が無ければ None。"""
    names = [i["name"] for i in items or [] if i.get("required") and i.get("name")]
    if not names:
        return None
    found = sum(1 for n in dict.fromkeys(names) if n in (text or ""))
    total = len(dict.fromkeys(names))
    return {"required": total, "found": found, "recall": round(found / total, 3)}


def needles(gold_paths: list[str]) -> list[str]:
    """道具の出力から正解の資料を探す語（資料フォルダの根からの相対パス・JSON の \\u の形も）。ファイル名だけの語は使わない。"""
    out: list[str] = []
    for g in gold_paths:
        v = g.strip("/")
        out += [v, json.dumps(v)[1:-1]]
    return list(dict.fromkeys(x for x in out if x))


def _has_path(text: str, word: str) -> bool:
    """`text` に `word` がパスの区切りの位置から出るか（`x会員窓口/…` のような別の名前の一部は数えない）。"""
    at = text.find(word)
    while at >= 0:
        prev = text[at - 1] if at else ""
        if not prev or not (prev.isalnum() or prev in "._-"):
            return True
        at = text.find(word, at + 1)
    return False


# ---------------------------------------------------------------------------
# Codex の会話の記録
# ---------------------------------------------------------------------------

def first_evidence(threads, words: list[str]) -> float | None:
    """道具の成功した出力（関数の出力・MCP の結果・シェルの出力）に正解の資料のパスが初めて出た時刻（epoch）。
    一覧の道具（list_docs など）・一覧のコマンド（ls・find・tree だけ）の出力と、引数・失敗の応答は見ない。"""
    best = None
    for th in threads:
        listing: set = set()
        for ep, rec in th.events:
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            cid = payload.get("call_id")
            if payload.get("type") in ("function_call", "custom_tool_call") and cid is not None and _is_listing(payload):
                listing.add(cid)
            if payload.get("type") not in _OUTPUT_TYPES or (cid is not None and cid in listing) \
                    or (best is not None and ep >= best):
                continue
            if any(_has_path(text, w) for text in _output_texts(payload) for w in words):
                best = ep
    return best


def _output_texts(payload: dict) -> list[str]:
    """出力の本文だけ（MCP の失敗・`error` を持つ JSON の出力・一覧の道具の結果は空）。"""
    kind = payload.get("type")
    if kind == "mcp_tool_call_end":
        if ct._norm_tool(str((payload.get("invocation") or {}).get("tool") or "")) in LISTING_TOOLS:
            return []
        ok = (payload.get("result") or {}).get("Ok") if isinstance(payload.get("result"), dict) else None
        if not isinstance(ok, dict) or ok.get("isError"):
            return []
        return list(_strings(ok.get("content")))
    if kind == "exec_command_end":
        return [payload[k] for k in ("aggregated_output", "formatted_output", "stdout") if isinstance(payload.get(k), str)]
    texts = trace_commands._output_blocks(payload.get("output"))
    for t in texts:
        try:
            parsed = json.loads(t)
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get("error"):
            return []
    return texts


def _is_listing(payload: dict) -> bool:
    name = ct._norm_tool(str(payload.get("name") or ""))
    if name in LISTING_TOOLS:
        return True
    progs = set(programs(trace_commands._exec_command(payload))) if name in ct._EXEC_TOOLS else set()
    return bool(progs) and progs <= LISTING_PROGRAMS


def _strings(value, depth: int = 0):
    """入れ子の dict・list の中の文字列を、JSON に直さずにそのまま返す。"""
    if isinstance(value, str):
        yield value
    elif depth < 12 and isinstance(value, dict):
        for v in value.values():
            yield from _strings(v, depth + 1)
    elif depth < 12 and isinstance(value, list):
        for v in value:
            yield from _strings(v, depth + 1)


def is_child(th) -> bool:
    """下調べ役のスレッドか（`thread_source` が subagent か、親のスレッドの id を持つ）。"""
    return bool(th.subagent or th.parent_tid)


def rollout_marks(threads) -> dict:
    """本体のスレッドの最初の開始（task_started）・最初の道具の呼び出し・最初のモデルの文（agent_message）の時刻（epoch）。"""
    marks: dict = {"task_started": None, "first_call": None, "first_agent_message": None}

    def put(key, ep):
        if marks[key] is None or ep < marks[key]:
            marks[key] = ep
    for th in threads:
        for ep, rec in th.events:
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            kind = (rec.get("type"), payload.get("type"))
            if kind == ("event_msg", "task_started") and not is_child(th):
                put("task_started", ep)
            elif kind == ("event_msg", "agent_message") and not is_child(th):
                put("first_agent_message", ep)
    for c in ct.collect_calls(threads, 0, float("inf")):  # 数え方は `call_stats` と同じ（同じ呼び出しは 1 件・コードの実行は除き中の道具から）
        if c.name not in _CODE_TOOLS:
            put("first_call", c.ts)
    return marks


def timeline(threads) -> dict:
    """`turn_timeline.analyze` の合計（往復数・再送した入力トークン・MCP の時間）と下調べ役の数。
    モデルの応答待ちは `model_wait` で数え直す（`turn_timeline` の値は `model_wait_ms_tt`）。"""
    res = tt.analyze([{"subagent": is_child(t), "events": t.events} for t in threads])
    total = dict(res["total"])
    total["attempts"] = len(res["attempts"])
    total["max_input_tokens"] = max((a["max_input_tokens"] for a in res["attempts"]), default=0)
    total["children"] = res["children"]["threads"]
    total["model_wait_ms_tt"] = total["model_wait_ms"]
    total["model_wait_ms"] = model_wait(threads)
    total["first_input_tokens"] = first_round_input_tokens(threads)
    return {k: round(v) if isinstance(v, float) else v for k, v in total.items()}


def first_round_input_tokens(threads) -> int | None:
    """本体のスレッドの最初の往復の入力トークン（最初の token_count の last_token_usage）。"""
    for th in threads:
        if is_child(th):
            continue
        for _ep, rec in th.events:
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
                n = (payload["info"].get("last_token_usage") or {}).get("input_tokens")
                if isinstance(n, int):
                    return n
    return None


def model_wait(threads) -> float:
    """本体のスレッドのモデルの応答待ちの合計（ミリ秒・`model_intervals` の長さの和）。"""
    return sum(b - a for a, b in model_intervals(threads)) * 1000


def model_intervals(threads) -> list[tuple[float, float]]:
    """本体のスレッドで、開始か道具の出力から、次の道具の呼び出しかモデルの文（agent_message・assistant の message）までの区間（epoch）。"""
    out = []
    for th in threads:
        if is_child(th):
            continue
        last = None
        for ep, rec in th.events:
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            kind = (rec.get("type"), payload.get("type"))
            if kind == ("event_msg", "task_started") or kind[1] in ("function_call_output", "custom_tool_call_output"):
                last = ep
            elif last is not None and (kind[1] in ("function_call", "custom_tool_call")
                                       or kind == ("event_msg", "agent_message")
                                       or (kind == ("response_item", "message") and payload.get("role") == "assistant")):
                out.append((last, max(last, ep)))
                last = None
    return out


def call_intervals(calls, child: bool) -> tuple[list, list]:
    """本体（`child=False`）か下調べ役の、道具とシェルの呼び出しから出力までの区間（epoch）。"""
    tools, shell = [], []
    for c in calls:
        if (c.thread is not None and is_child(c.thread)) != child:
            continue
        end = c.end_ts if c.end_ts is not None else (c.ts + c.duration_ms / 1000 if c.duration_ms else None)
        if end is not None and c.name not in _CODE_TOOLS:  # コードの実行の区間は中の道具の区間と重なるため数えない
            (shell if c.name in ct._EXEC_TOOLS else tools).append((c.ts, max(c.ts, end)))
    return tools, shell


def union_ms(*interval_lists) -> float:
    """区間の和集合の長さ（重なりは 1 回だけ数える・ミリ秒）。"""
    total, cur = 0.0, None
    for a, b in sorted(iv for lst in interval_lists for iv in lst):
        if cur is None or a > cur[1]:
            total += (cur[1] - cur[0]) if cur else 0.0
            cur = [a, b]
        else:
            cur[1] = max(cur[1], b)
    total += (cur[1] - cur[0]) if cur else 0.0
    return total * 1000


def programs(command: str | None) -> list[str]:
    """シェルのコマンドのプログラム名（`|`・`&&`・`;` で分けた段ごと・`bash -lc` は中を見る）。読めない名前は (その他)。"""
    if not isinstance(command, str) or not command.strip():
        return []
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        words = command.split()
    out: list[str] = []
    head = True
    i = 0
    while i < len(words):
        w = words[i]
        if w in _OPS:
            head = True
        elif head and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            pass
        elif head:
            name = PurePosixPath(w).name
            if name in _SHELLS and i + 2 < len(words) and words[i + 1] in ("-c", "-lc"):
                out += programs(words[i + 2])
                i += 3
                head = False
                continue
            out.append(name if ct._PROG_RE.match(name) else OTHER_PROGRAM)
            head = False
        i += 1
    return out


def call_stats(calls) -> tuple[dict, dict]:
    """(道具ごとの {calls, ms_sum, ms_max}, シェルの {calls, ms_sum, ms_max, bytes_sum, bytes_max, programs})。"""
    tools: dict = {}
    shell = {"calls": 0, "ms_sum": 0, "ms_max": 0, "bytes_sum": 0, "bytes_max": 0, "programs": {}}
    for c in calls:
        ms = c.duration_ms or 0
        if c.name in _CODE_TOOLS:
            for p in programs(c.command):
                shell["programs"][p] = shell["programs"].get(p, 0) + 1
            continue
        if c.name in ct._EXEC_TOOLS:
            size = c.result_bytes or 0
            shell["calls"] += 1
            shell["ms_sum"] += ms
            shell["ms_max"] = max(shell["ms_max"], ms)
            shell["bytes_sum"] += size
            shell["bytes_max"] = max(shell["bytes_max"], size)
            for p in programs(c.command):
                shell["programs"][p] = shell["programs"].get(p, 0) + 1
            continue
        name = c.name if ct._PROG_RE.match(c.name or "") else OTHER_PROGRAM
        t = tools.setdefault(name, {"calls": 0, "ms_sum": 0, "ms_max": 0})
        t["calls"] += 1
        t["ms_sum"] += ms
        t["ms_max"] = max(t["ms_max"], ms)
    return tools, shell


def code_stats(calls) -> dict:
    """コードの実行（code_mode の `exec`）の {calls, ms_sum, ms_max}。シェルでも道具でもない。中から呼んだ道具は `call_stats` の道具に数える。"""
    out = {"calls": 0, "ms_sum": 0, "ms_max": 0}
    for c in calls:
        if c.name in _CODE_TOOLS:
            out["calls"] += 1
            out["ms_sum"] += c.duration_ms or 0
            out["ms_max"] = max(out["ms_max"], c.duration_ms or 0)
    return out


# ---------------------------------------------------------------------------
# 道具の呼び出しの記録（codex.log）・窓口
# ---------------------------------------------------------------------------

def parse_tool_log(text: str | Iterable[str], conversation_id: int) -> dict:
    """codex.log の `tool_call conv=<番号> …` の行（1 呼び出し 1 行）から、道具ごとの回数・時間・同じ引数の繰り返し・失敗の種類を数える。
    検索語・範囲・資料（`query=` 以降）は読まない。"""
    by_tool: dict = {}
    rows = 0
    mark = f"tool_call conv={conversation_id} "
    for line in text.splitlines() if isinstance(text, str) else text:
        if mark not in line:
            continue
        head = log_head(line)
        at = head.find(mark)
        if at < 0:
            continue
        kv = dict(_LOG_KV.findall(head[at:]))
        rows += 1
        t = by_tool.setdefault(kv.get("tool", "?"), {"calls": 0, "ms_sum": 0, "ms_max": 0, "repeats": 0,
                                                     "errors": {}, "roles": {}})
        t["calls"] += 1
        ms = int(kv["ms"]) if kv.get("ms", "").isdigit() else 0
        t["ms_sum"] += ms
        t["ms_max"] = max(t["ms_max"], ms)
        if kv.get("repeat", "").isdigit() and int(kv["repeat"]) >= 2:
            t["repeats"] += 1
        if kv.get("error"):
            t["errors"][kv["error"]] = t["errors"].get(kv["error"], 0) + 1
        role = kv.get("role", "?")
        t["roles"][role] = t["roles"].get(role, 0) + 1
    errors = [e for t in by_tool.values() for e, n in t["errors"].items() for _ in range(n)]
    return {"rows": rows, "by_tool": by_tool, "repeats": sum(t["repeats"] for t in by_tool.values()),
            "deadline": sum(1 for e in errors if "deadline" in e), "busy": sum(1 for e in errors if "busy" in e)}


def window_stats(rows: list[dict], t0: float, t1: float) -> dict:
    """窓口が受けてから返すまで（待ち＋実行）の時間のうち、[t0, t1] に受けた呼び出しの数・合計・最大（ミリ秒）。"""
    ms = [(r["t1"] - r["t0"]) * 1000 for r in rows
          if isinstance(r.get("t0"), (int, float)) and isinstance(r.get("t1"), (int, float)) and t0 <= r["t0"] <= t1]
    return {"calls": len(ms), "ms_sum": round(sum(ms)), "ms_max": round(max(ms, default=0))}


def metrics_row(row: dict | None) -> dict | None:
    """turn_metrics の 1 行から、測定に使う列だけを残す。"""
    if not row:
        return None
    return {k: row.get(k) for k in METRIC_KEYS}


def since(t_post: float, ep: float | None) -> float | None:
    """送信の時刻からの秒（小数 1 桁）。"""
    return None if ep is None else round(ep - t_post, 1)


def breakdown(wall_ms: float, model_iv: list, tool_iv: list, shell_iv: list) -> dict | None:
    """本体のスレッドの Codex の区間の割合。重なりは 1 回だけ数え、シェル → 道具 → モデル待ちの順に割り当てる（合計は 100）。"""
    if not wall_ms:
        return None
    shell = union_ms(shell_iv)
    tools = union_ms(shell_iv, tool_iv) - shell
    model = union_ms(shell_iv, tool_iv, model_iv) - shell - tools
    parts = {"model": model, "tools": tools, "shell": shell}
    parts["other"] = max(0.0, wall_ms - sum(parts.values()))
    return {k: round(v / wall_ms * 100, 1) for k, v in parts.items()}


# ---------------------------------------------------------------------------
# まとめ・表
# ---------------------------------------------------------------------------

def _stat(values, digits: int = 1) -> dict:
    v = [x for x in values if isinstance(x, (int, float)) and not isinstance(x, bool)]
    if not v:
        return {"n": 0, "median": None, "max": None}
    return {"n": len(v), "median": round(statistics.median(v), digits), "max": round(max(v), digits)}


def _get(turn: dict, *path):
    cur = turn
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


SUMMARY_FIELDS = (("final_s", ("times", "final")), ("start_s", ("times", "start")),
                  ("first_tool_s", ("times", "first_tool")), ("first_evidence_s", ("times", "first_evidence")),
                  ("first_text_s", ("times", "first_text")), ("model_pct", ("breakdown", "model")),
                  ("tools_pct", ("breakdown", "tools")), ("shell_pct", ("breakdown", "shell")),
                  ("rounds", ("timeline", "rounds")), ("input_tokens", ("timeline", "input_tokens_resent")),
                  ("tool_calls", ("tool_total",)), ("shell_calls", ("shell", "calls")), ("recall", ("gold", "recall")),
                  ("item_recall", ("items", "recall")), ("compactions", ("metrics", "compactions_total")),
                  ("repeats", ("tool_log", "repeats")), ("other_sources", ("gold", "other")),
                  ("distractors", ("gold", "distractors")))


RATIO_FIELDS = ("recall", "item_recall")


def summarize(turns: list[dict]) -> list[dict]:
    """範囲・深さごとに、ターンの数・答えた数・正解の資料に当たった数と、各値の中央値・最大。"""
    groups: dict = {}
    for t in turns:
        groups.setdefault((t["scope"], t["depth"]), []).append(t)
    out = []
    for (scope, depth), ts in sorted(groups.items()):
        row = {"scope": scope, "depth": depth, "turns": len(ts),
               "answered": sum(1 for t in ts if t.get("status") == "answer"),
               "complete": sum(1 for t in ts if t.get("completion") == "complete"),
               "hit": sum(1 for t in ts if _get(t, "gold", "hit")),
               "evidence": sum(1 for t in ts if _get(t, "times", "first_evidence") is not None),
               "states": _counts(f"{t.get('completion') or t.get('status')}/{_get(t, 'metrics', 'stop_kind') or '-'}" for t in ts)}
        for name, path in SUMMARY_FIELDS:
            row[name] = _stat((_get(t, *path) for t in ts), 3 if name in RATIO_FIELDS else 1)
        out.append(row)
    return out


def _counts(values) -> dict:
    out: dict = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return dict(sorted(out.items()))


def totals(turns: list[dict]) -> dict:
    """全ターンの道具ごと（呼び出しの記録）とシェルのプログラムごとの合計。"""
    tools: dict = {}
    progs: dict = {}
    for t in turns:
        for name, v in (_get(t, "tool_log", "by_tool") or {}).items():
            agg = tools.setdefault(name, {"calls": 0, "ms_sum": 0, "ms_max": 0, "repeats": 0, "errors": {}})
            agg["calls"] += v["calls"]
            agg["ms_sum"] += v["ms_sum"]
            agg["ms_max"] = max(agg["ms_max"], v["ms_max"])
            agg["repeats"] += v["repeats"]
            for e, n in v["errors"].items():
                agg["errors"][e] = agg["errors"].get(e, 0) + n
        for p, n in (_get(t, "shell", "programs") or {}).items():
            progs[p] = progs.get(p, 0) + n
    return {"tools": dict(sorted(tools.items(), key=lambda kv: -kv[1]["calls"])),
            "programs": dict(sorted(progs.items(), key=lambda kv: -kv[1]))}


def _s(v, fmt: str = "{:.1f}") -> str:
    return "-" if v is None else fmt.format(v)


def _mm(st: dict, fmt: str = "{:.1f}") -> str:
    return f"{_s(st['median'], fmt)}／{_s(st['max'], fmt)}"


def render_md(meta: dict, turns: list[dict], groups: list[dict], tot: dict, notes: list[str]) -> str:
    """測った値を Markdown の表にする（本文・資料名・検索語・問いの文は入れない）。"""
    out = ["## 質問から回答までの測定", ""] + [f"- {k}: {v}" for k, v in meta.items()]
    out += ["", "### 範囲・深さごと（中央値／最大・秒は送信から）", "",
            "| 範囲 | 深さ | ターン | 答えた | 完了 | 正解の出典 | 根拠に到達 | 確定 秒 | 開始 秒 | 最初の道具 秒 | 最初の根拠 秒 | "
            "モデル待ち % | 道具 % | シェル % | 往復 | 再送の入力トークン | 圧縮 | 道具 | 繰り返し | シェル | 再現率 | 網羅の再現率 | "
            "正解以外の出典 | 誤りの候補 | 完了の状態（completion/stop_kind 件数） |",
            "|---|---|---:|---:|---:|---:|---:|" + "---|" * 18]
    for g in groups:
        out.append(f"| {g['scope']} | {g['depth']} | {g['turns']} | {g['answered']} | {g['complete']} | {g['hit']} | {g['evidence']} | "
                   f"{_mm(g['final_s'])} | {_mm(g['start_s'])} | {_mm(g['first_tool_s'])} | {_mm(g['first_evidence_s'])} | "
                   f"{_mm(g['model_pct'])} | {_mm(g['tools_pct'])} | {_mm(g['shell_pct'])} | {_mm(g['rounds'], '{:.0f}')} | "
                   f"{_mm(g['input_tokens'], '{:.0f}')} | {_mm(g['compactions'], '{:.0f}')} | {_mm(g['tool_calls'], '{:.0f}')} | "
                   f"{_mm(g['repeats'], '{:.0f}')} | {_mm(g['shell_calls'], '{:.0f}')} | {_mm(g['recall'], '{:.2f}')} | "
                   f"{_mm(g['item_recall'], '{:.2f}')} | {_mm(g['other_sources'], '{:.0f}')} | {_mm(g['distractors'], '{:.0f}')} | "
                   f"{'・'.join(f'{k} {v}' for k, v in g['states'].items())} |")
    out += ["", "### ターンごと", "",
            "| 問い | 種類 | 範囲 | 深さ | 回 | 結果・完了 | 確定 | 開始 | 最初の道具 | 最初の根拠 | 最初の本文 | "
            "モデル待ち/道具/シェル % | 往復 | 道具 | 繰り返し | 期限切れ | 混雑 | シェル | 出典の当たり |",
            "|---|---|---|---|---:|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---|"]
    for t in turns:
        tm, b, g, lg = t.get("times") or {}, t.get("breakdown") or {}, t.get("gold") or {}, t.get("tool_log") or {}
        share = "／".join(_s(b.get(k), "{:.0f}") for k in ("model", "tools", "shell")) if b else "-"
        out.append(f"| {t['qid']} | {t.get('kind') or '-'} | {t['scope']} | {t['depth']} | {t['repeat']} | {t.get('status')}・{t.get('completion') or '-'} | "
                   f"{_s(tm.get('final'))} | {_s(tm.get('start'))} | {_s(tm.get('first_tool'))} | "
                   f"{_s(tm.get('first_evidence'))} | {_s(tm.get('first_text'))} | {share} | "
                   f"{_s(_get(t, 'timeline', 'rounds'), '{:.0f}')} | {_s(t.get('tool_total'), '{:.0f}')} | "
                   f"{_s(lg.get('repeats'), '{:.0f}')} | {_s(lg.get('deadline'), '{:.0f}')} | {_s(lg.get('busy'), '{:.0f}')} | "
                   f"{_s(_get(t, 'shell', 'calls'), '{:.0f}')} | {g.get('cited', '-')}/{g.get('n', '-')} |")
    out += ["", "### 道具ごと（道具の呼び出しの記録・全ターンの合計）", "",
            "| 道具 | 回数 | 合計 秒 | 最大 秒 | 同じ引数の繰り返し | 失敗の種類 |", "|---|---:|---:|---:|---:|---|"]
    for name, v in tot["tools"].items():
        errs = "・".join(f"{e} {n}" for e, n in sorted(v["errors"].items())) or "-"
        out.append(f"| {name} | {v['calls']} | {v['ms_sum'] / 1000:.1f} | {v['ms_max'] / 1000:.1f} | {v['repeats']} | {errs} |")
    out += ["", "### シェルのプログラムごと（全ターンの合計の回数）", "", "| プログラム | 回数 |", "|---|---:|"]
    out += [f"| {p} | {n} |" for p, n in tot["programs"].items()]
    if notes:
        out += ["", "### 取れなかった値・注意", ""] + [f"- {n}" for n in notes]
    return "\n".join(out) + "\n"
