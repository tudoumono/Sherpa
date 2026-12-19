#!/usr/bin/env python3
"""Codex の会話記録（rollout JSONL）から、本文を含まない匿名の計測情報を取り出す（読み取りだけ・標準ライブラリだけ・DB 不要）。

使い方:
  python3 scripts/bench/turn_metrics_anon.py <users_dir>/<uid>/workspace/.codex-sessions/<conversation_id> [--table] [--show-ids]
  python3 scripts/bench/turn_metrics_anon.py --all <users_dir> --since 2026-12-15T09:00 [--table]
単位: 会話（記録の置き場 1 つ）の中を、親スレッドの `task_started` ごとの実行（attempt）に分けて数える。
継続（continuation）は、実行の最初の依頼文が Sherpa の継続の定型の書き出しで始まるか（依頼文が無い記録は 2 つ目以降）で決める。
モデル待ちは「開始か道具の出力から、次の道具の呼び出しかモデルの文まで」（`bench/answer_eval_metrics.py` と同じ・親スレッドだけ）。
守ること: 出力に入る文字列は固定の見出し・許可した値（道具名・プログラム名・記録の type の種類・公開のモデル名・版）・ハッシュだけ。
質問・資料名・回答・検索語・引数・パス・会話 ID は出さない（会話 ID は `--show-ids` のときだけ。ハッシュは実行ごとの一時ソルト付き）。
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

GAP_S = 30.0
OTHER = "other"
SHELL_TOOLS = frozenset({"exec", "exec_command", "shell", "local_shell"})
CODE_TOOLS = frozenset({"exec"})  # コードの実行（code_mode）。シェルではなく、中から呼んだ道具は item_completed に出る
SHERPA_TOOLS = frozenset({
    "ripgrep_search", "es_search", "read_doc", "read_around", "file_head", "doc_outline", "compare_documents",
    "xlsx_sheets", "xlsx_range", "docx_paragraphs", "pptx_slides", "pdf_pages", "pdf_page_image", "pdf_page_ocr",
    "pdf_bookmarks", "pdf_thumbnails", "list_docs", "glob_search", "folder_tree", "name_lookup", "graph_resolve",
    "graph_impact", "graph_neighbors", "personal_search", "personal_read", "ask_user", "ledger_item_put",
    "ledger_manifest_set", "ledger_review_put", "ledger_status"})
CODEX_TOOLS = frozenset(SHELL_TOOLS | {
    "apply_patch", "view_image", "update_plan", "write_stdin", "list_mcp_resources", "list_mcp_resource_templates",
    "read_mcp_resource", "spawn_agent", "send_input", "wait_agent", "close_agent", "resume_agent", "web_search"})
TOOL_NAMES = SHERPA_TOOLS | CODEX_TOOLS
PROGRAMS = frozenset({
    "rg", "grep", "egrep", "fgrep", "cat", "sed", "awk", "head", "tail", "ls", "find", "tree", "wc", "sort", "uniq",
    "cut", "tr", "xargs", "jq", "python", "python3", "nl", "file", "strings", "unzip", "git", "cd", "echo", "less",
    "bash", "sh", "zsh", "perl", "node", "curl", "stat", "diff", "tee"})
ERROR_KINDS = {"error": "error", "stream_error": "stream_error", "turn_aborted": "turn_aborted",
               "task_aborted": "turn_aborted", "context_window_exceeded": "error", "warning": "warning"}
EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
CONTINUE_PREFIXES = ("回答を確定する前の点検", "調査台帳を ledger_manifest_set", "調査台帳に未完了の項目があります。",
                     "manifest.json が規約", "続けてください。", "資料とソースを調べてから答えてください。")
OPENAI_PUBLIC_MODELS = frozenset({
    "gpt-3.5-turbo", "gpt-4", "gpt-4-turbo", "gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4.1-mini",
    "gpt-4.1-nano", "gpt-4.5-preview", "gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-5-codex", "gpt-5.1",
    "gpt-5.1-codex", "gpt-5.1-codex-mini", "gpt-5.1-codex-max", "gpt-5.2", "gpt-5.2-codex", "gpt-5.3-codex",
    "gpt-5.4", "gpt-5.4-mini", "gpt-5.5", "gpt-5.6", "gpt-5.6-luna", "gpt-5.6-sol", "gpt-6-astra",
    "gpt-6-luna", "o1", "o1-mini", "o1-pro", "o3", "o3-mini", "o3-pro", "o4-mini", "codex-mini-latest",
    "gpt-oss-20b", "gpt-oss-120b", "text-embedding-3-small", "text-embedding-3-large",
    "text-embedding-ada-002",
    "gpt-4o-2024-05-13", "gpt-4o-2024-08-06", "gpt-4o-2024-11-20", "gpt-4o-mini-2024-07-18",
    "gpt-4-turbo-2024-04-09", "gpt-4.1-2025-04-14", "gpt-4.1-mini-2025-04-14", "gpt-4.1-nano-2025-04-14",
    "o1-2024-12-17", "o1-mini-2024-09-12", "o3-2025-04-16", "o3-mini-2025-01-31", "o4-mini-2025-04-16",
    "gpt-5-2025-08-07", "gpt-5-mini-2025-08-07", "gpt-5-nano-2025-08-07",
})
OLLAMA_TAGS = frozenset({"latest", "0.5b", "1b", "1.5b", "2b", "3b", "4b", "7b", "8b", "9b", "12b", "13b",
                          "14b", "20b", "27b", "32b", "34b", "70b", "72b", "120b", "235b", "671b"})
OLLAMA_PUBLIC = frozenset({"llama3", "llama3.1", "llama3.2", "llama3.3", "llama4", "qwen2.5", "qwen2.5-coder", "qwen3",
                  "qwen3-coder", "gemma2", "gemma3", "mistral", "mistral-nemo", "mixtral", "phi3", "phi4",
                  "deepseek-r1", "deepseek-coder-v2", "codellama", "command-r", "granite3.3", "nomic-embed-text",
                  "mxbai-embed-large", "bge-m3", "gpt-oss"})
# 伏せ字でもそのまま付けてよい拡張子（小文字で比べる）。
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)(?:\.\d+)?)?")
_ID_RE = re.compile(r"[0-9A-Za-z_\-]{1,64}")
_ENV_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.S)
_EXEC_CMD_RE = re.compile(r'"cmd"\s*:\s*("(?:[^"\\]|\\.)*")')
_OPS = frozenset({"|", "||", "&&", ";", "&", "|&", "(", ")"})
_SHELLS = frozenset({"bash", "sh", "zsh"})
_SALT = os.urandom(16)


# ---------------------------------------------------------------------------
# 出力に入れてよい値を作る関数（任意の文字列はここを通らない限り出力に入らない）
# ---------------------------------------------------------------------------

def _hash(kind: str, value: str) -> str:
    """実行ごとの一時ソルト付きの HMAC（会話・利用者の識別に使う・逆算できない）。"""
    return hmac.new(_SALT, f"{kind}\0{value}".encode("utf-8", errors="replace"), hashlib.sha256).hexdigest()[:8]


def _tool_name(name) -> str:
    n = name if isinstance(name, str) else ""
    for pre in ("mcp__sherpa__", "sherpa__", "sherpa."):
        if n.startswith(pre):
            n = n[len(pre):]
    return n if n in TOOL_NAMES else OTHER


def _programs(command, depth: int = 0) -> list[str]:
    """シェルのコマンドのプログラム名（`|`・`&&`・`;` で分けた段ごと・`bash -c` は中を見る）。許可した一覧に無い名前は other。"""
    if isinstance(command, list):
        shells = len(command) >= 3 and PurePosixPath(str(command[0])).name in _SHELLS and command[1] in ("-c", "-lc")
        command = str(command[2]) if shells else " ".join(str(c) for c in command)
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
        elif head and _ENV_RE.fullmatch(w):
            pass
        elif head:
            name = PurePosixPath(w).name
            if name in _SHELLS and depth < 3 and i + 2 < len(words) and words[i + 1] in ("-c", "-lc"):
                out += _programs(words[i + 2], depth + 1)
                i += 3
                head = False
                continue
            out.append(name if name in PROGRAMS else OTHER)
            head = False
        i += 1
    return out


def _public_model(value: str) -> bool:
    if value in OPENAI_PUBLIC_MODELS:
        return True
    name, sep, tag = value.partition(":")
    return name in OLLAMA_PUBLIC and (not sep or tag in OLLAMA_TAGS)


def _meta_value(value, kind: str) -> str | None:
    if not isinstance(value, str):
        return None
    if kind == "effort":
        return value if value in EFFORTS else None
    if kind == "version":
        return value if _VERSION_RE.fullmatch(value) else None
    return value if _public_model(value) else OTHER


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v if math.isfinite(v) else None


def _cid(v) -> str | None:
    return v if isinstance(v, str) and v else None


# ---------------------------------------------------------------------------
# 読み込み
# ---------------------------------------------------------------------------

def _epoch(ts) -> float | None:
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _has_parent(meta, depth: int = 0) -> bool:
    if depth > 6 or not isinstance(meta, dict):
        return False
    if meta.get("parent_thread_id"):
        return True
    return any(_has_parent(v, depth + 1) for v in meta.values() if isinstance(v, dict))


def _is_child(meta: dict) -> bool:
    return meta.get("thread_source") == "subagent" or isinstance(meta.get("source"), dict) or _has_parent(meta)


def _read_threads(conv_dir: Path) -> list[dict]:
    threads = []
    try:
        files = sorted(conv_dir.glob("sessions/**/*.jsonl"))
    except OSError:
        return []
    for p in files:
        try:
            lines = p.read_bytes().decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        recs = []
        for raw in lines:
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if isinstance(rec, dict):
                recs.append(rec)
        if not recs or recs[0].get("type") != "session_meta":
            continue
        meta = recs[0].get("payload") if isinstance(recs[0].get("payload"), dict) else {}
        events = [(ep, r) for r in recs[1:] if (ep := _epoch(r.get("timestamp"))) is not None]
        threads.append({"sub": _is_child(meta), "version": meta.get("cli_version"), "events": events})
    return threads


def _pl(rec: dict) -> dict:
    return rec["payload"] if isinstance(rec.get("payload"), dict) else {}


def _text_len(blocks) -> int:
    """出力・本文の大きさ（バイト数）。中身は返さない。"""
    if isinstance(blocks, str):
        return len(blocks.encode("utf-8", errors="replace"))
    if isinstance(blocks, list):
        return sum(_text_len(b.get("text") if isinstance(b, dict) else b) for b in blocks)
    return 0


def _chars(blocks) -> int:
    if isinstance(blocks, str):
        return len(blocks)
    if isinstance(blocks, list):
        return sum(_chars(b.get("text") if isinstance(b, dict) else b) for b in blocks)
    return 0


def _texts(blocks) -> list[str]:
    if isinstance(blocks, str):
        return [blocks]
    if isinstance(blocks, list):
        return [t for b in blocks for t in _texts(b.get("text") if isinstance(b, dict) else b)]
    return []


def _raw_args(payload: dict):
    return payload.get("arguments", payload.get("input"))


def _command_of(payload: dict):
    """シェルの呼び出しの引数からコマンド（`cmd`・`command`）を取る。コードモードの `input`（JS の文字列）は `"cmd"` を探す。"""
    raw = _raw_args(payload)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            m = _EXEC_CMD_RE.search(raw)
            try:
                return json.loads(m.group(1)) if m else None
            except ValueError:
                return None
    if isinstance(raw, dict):
        return raw.get("cmd", raw.get("command"))
    return None


def _args_hash(name, args) -> str:
    """同じ道具を同じ引数で呼んだかの比較用（引数の JSON はキー順をそろえる・出力には入れない）。"""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            pass
    text = json.dumps(args, sort_keys=True, default=str) if not isinstance(args, str) else args
    return hashlib.sha1(f"{name}\0{text}".encode("utf-8", errors="replace")).hexdigest()


def _duration_ms(d) -> float | None:
    if not isinstance(d, dict):
        return None
    secs, nanos = _num(d.get("secs")), _num(d.get("nanos"))
    if secs is None and nanos is None:
        return None
    ms = (secs or 0) * 1000 + (nanos or 0) / 1e6
    return ms if math.isfinite(ms) and ms >= 0 else None


# ---------------------------------------------------------------------------
# 1 回の実行（attempt）の集計
# ---------------------------------------------------------------------------

def _close(s: dict, ep: float, last):
    """待ちの区間（開始か道具の出力から今まで）を 1 往復として確定する。"""
    if last is not None:
        s["rounds"].append({"wait": max(0.0, ep - last), "u": None})
    return None


def _on_call(s: dict, pl: dict, ep: float) -> None:
    name = _tool_name(pl.get("name"))
    code = name in CODE_TOOLS
    shell = name in SHELL_TOOLS and not code
    cid = _cid(pl.get("call_id"))
    e = s["by_cid"].get(cid) if cid else None  # 完了記録が先に並んでも同じ呼び出しは 1 件
    new = e is None
    if new:
        e = {"ms": 0.0, "bytes": 0}
    e.update({"name": name, "t0": ep, "shell": shell, "code": code, "via": "call",
              "hash": _args_hash(pl.get("name"), _raw_args(pl)),
              "progs": _programs(_command_of(pl)) if shell or code else []})
    if new:
        s["entries"].append(e)
        if cid:
            s["by_cid"][cid] = e


def _on_output(s: dict, pl: dict, ep: float) -> None:
    e = s["by_cid"].get(_cid(pl.get("call_id")))
    if e is not None:
        if not e.get("dur"):  # MCP の duration があればそれを優先し、出力の到着からの計算は未取得のときだけ
            e["ms"] = max(e["ms"], (ep - e["t0"]) * 1000)
        e["bytes"] = _text_len(pl.get("output"))


def _mcp_event(s: dict, pl: dict, pt: str, ep: float) -> None:
    """イベントだけで記録された MCP の呼び出しを数える（往復の待ちは動かさない）。"""
    cid = _cid(pl.get("call_id"))
    inv = pl.get("invocation") if isinstance(pl.get("invocation"), dict) else {}
    e = s["by_cid"].get(cid) if cid else None
    if e is None:
        dur0 = _duration_ms(pl.get("duration")) if pt == "mcp_tool_call_end" else None
        e = {"name": _tool_name(inv.get("tool")), "t0": ep - (dur0 or 0.0) / 1000, "ms": 0.0, "bytes": 0, "shell": False, "code": False, "via": "event",
             "hash": _args_hash(inv.get("tool"), inv.get("arguments")), "progs": []}
        s["entries"].append(e)
        if cid:
            s["by_cid"][cid] = e
    if pt == "mcp_tool_call_end":
        dur = _duration_ms(pl.get("duration"))
        e["ms"] = dur if dur is not None else max(e["ms"], (ep - e["t0"]) * 1000)
        e["dur"] = e.get("dur") or dur is not None
        if not e["bytes"] and "result" in pl:
            e["bytes"] = len(json.dumps(pl.get("result"), ensure_ascii=False, default=str).encode("utf-8", errors="replace"))


def _mcp_end_of_item(item: dict) -> dict:
    """`item_completed` の McpToolCall を `mcp_tool_call_end` の形へ（コードの実行の中の呼び出しはこちらにしか出ない）。
    `sherpa/providers/codex/activity.py::mcp_end_from_item` と同じ写し（このスクリプトは標準ライブラリだけで動かすため取り込まない）。"""
    return {"call_id": item.get("id"), "invocation": {"tool": item.get("tool"), "arguments": item.get("arguments")},
            "duration": item.get("duration"), "result": item.get("result")}


def _token(s: dict, pl: dict, carry: dict) -> None:
    """token_count を、直前の往復にまだ使用量が無ければそこへ、無ければ待ちなしの往復として足す。"""
    info = pl.get("info") if isinstance(pl.get("info"), dict) else {}
    total, u = info.get("total_token_usage"), info.get("last_token_usage")
    if not isinstance(u, dict) or _num(u.get("input_tokens")) is None or (total is not None and total == carry.get("last_total")):
        return
    carry["last_total"] = total
    row = {"input_tokens": _num(u.get("input_tokens")), "cached_input_tokens": _num(u.get("cached_input_tokens")),
           "output_tokens": _num(u.get("output_tokens")), "reasoning_tokens": _num(u.get("reasoning_output_tokens"))}
    if s["rounds"] and s["rounds"][-1]["u"] is None:
        s["rounds"][-1]["u"] = row
    else:
        s["rounds"].append({"wait": None, "u": row})
    for c in s["compactions"]:
        if "after" not in c:
            c["after"] = row["input_tokens"]


def _user_texts(rec: dict, pl: dict, pt) -> list[str]:
    if rec.get("type") == "response_item" and pt == "message" and pl.get("role") == "user":
        return _texts(pl.get("content"))
    if rec.get("type") == "event_msg" and pt == "user_message":
        return _texts(pl.get("message"))
    return []


def _scan(evs: list, carry: dict) -> dict:
    """親スレッドの 1 回分の記録を 1 回なでて、呼び出し・往復の待ち・トークン・圧縮・エラー・最後の答えを集める。"""
    s: dict = {"entries": [], "by_cid": {}, "rounds": [], "compactions": [], "errors": {}, "user_texts": [],
               "first_tool": None, "first_text": None, "final_t": None, "final_chars": None}
    last = None
    for ep, rec in evs:
        pl = _pl(rec)
        rt, pt = rec.get("type"), pl.get("type")
        s["user_texts"] += _user_texts(rec, pl, pt)
        if rt == "event_msg" and pt == "task_started":
            last = ep
        elif rt == "response_item" and pt in ("function_call", "custom_tool_call"):
            _on_call(s, pl, ep)
            last = _close(s, ep, last)
        elif rt == "response_item" and pt in ("function_call_output", "custom_tool_call_output"):
            _on_output(s, pl, ep)
            last = ep
        elif rt == "event_msg" and pt in ("mcp_tool_call_begin", "mcp_tool_call_end"):
            _mcp_event(s, pl, pt, ep)
        elif rt == "event_msg" and pt == "item_completed" and isinstance(pl.get("item"), dict) \
                and pl["item"].get("type") == "McpToolCall":
            _mcp_event(s, _mcp_end_of_item(pl["item"]), "mcp_tool_call_end", ep)
        elif (rt == "event_msg" and pt == "agent_message") or \
                (rt == "response_item" and pt == "message" and pl.get("role") == "assistant"):
            s["first_text"] = ep if s["first_text"] is None else s["first_text"]
            s["final_t"] = ep
            s["final_chars"] = _chars(pl.get("message") if pt == "agent_message" else pl.get("content"))
            last = _close(s, ep, last)
        elif rt == "event_msg" and pt == "token_count":
            _token(s, pl, carry)
        elif rt == "compacted" or (rt == "event_msg" and pt in ("context_compacted", "compacted")):
            used = [r["u"] for r in s["rounds"] if r["u"]]
            s["compactions"].append({"ep": ep, "before": used[-1]["input_tokens"] if used else None})
        elif rt == "event_msg" and pt == "task_complete" and s["final_chars"] is None:
            msg = pl.get("last_agent_message")
            s["final_chars"] = len(msg) if isinstance(msg, str) else None
        if rt == "event_msg" and isinstance(pt, str):
            kind = "timeout" if "timeout" in pt else ERROR_KINDS.get(pt)
            if kind:
                s["errors"][kind] = s["errors"].get(kind, 0) + 1
    s["first_tool"] = min((e["t0"] for e in s["entries"] if not e["code"]), default=None)  # 中の道具の最初の開始
    return s


def _rounds(raw: list) -> list[dict]:
    out = []
    for r in raw:
        u = r["u"] or {}
        out.append({"wait_s": None if r["wait"] is None else round(r["wait"], 3),
                    "input_tokens": u.get("input_tokens"), "cached_input_tokens": u.get("cached_input_tokens"),
                    "output_tokens": u.get("output_tokens"), "reasoning_tokens": u.get("reasoning_tokens")})
    return out


def _cache_drops(rounds: list) -> int:
    n = 0
    for a, b in zip(rounds, rounds[1:]):
        if None in (a["input_tokens"], b["input_tokens"], a["cached_input_tokens"], b["cached_input_tokens"]):
            continue
        if b["input_tokens"] > a["input_tokens"] and a["cached_input_tokens"] > 0 \
                and b["cached_input_tokens"] < a["cached_input_tokens"] * 0.5:
            n += 1
    return n


def _gaps(times: list) -> dict:
    ts = sorted(times)
    gaps = [b - a for a, b in zip(ts, ts[1:]) if b - a >= GAP_S]
    return {"count": len(gaps), "sum_s": round(sum(gaps), 3)}


def _attempt(evs: list, other_times: list, carry: dict) -> dict:
    s = _scan(evs, carry)
    start = evs[0][0]
    end = max(ep for ep, _ in evs)
    tools: dict = {}
    repeats: dict = {}
    progs: dict = {}
    entries = [e for e in s["entries"] if not e["code"]]
    for e in s["entries"]:
        if not e["code"]:
            tools[e["name"]] = tools.get(e["name"], 0) + 1
            repeats[e["hash"]] = repeats.get(e["hash"], 0) + 1
        for p in e["progs"]:
            progs[p] = progs.get(p, 0) + 1
    plain = [e for e in entries if not e["shell"]]
    shell = [e for e in entries if e["shell"]]
    code = [e for e in s["entries"] if e["code"]]
    rounds = _rounds(s["rounds"])

    def rel(t):
        return None if t is None else round(t - start, 3)

    return {
        "start_at": datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "continuation": False, "wall_s": round(end - start, 3), "first_tool_s": rel(s["first_tool"]),
        "first_text_s": rel(s["first_text"]), "final_s": rel(s["final_t"]),
        "model_wait_s": round(sum(r["wait"] for r in s["rounds"] if r["wait"] is not None), 3),
        "round_count": len(rounds), "rounds": rounds,
        "tool_calls": tools, "tool_call_total": len(entries), "repeat_calls": sum(n - 1 for n in repeats.values()),
        "tool_ms_sum": round(sum(e["ms"] for e in plain)), "tool_ms_max": round(max((e["ms"] for e in plain), default=0)),
        "tool_bytes_sum": sum(e["bytes"] for e in s["entries"]),
        "tool_bytes_max": max((e["bytes"] for e in s["entries"]), default=0),
        "shell": {"calls": len(shell), "ms": round(sum(e["ms"] for e in shell)), "programs": progs},
        "code": {"calls": len(code), "ms": round(sum(e["ms"] for e in code))},
        "compactions": [{"at_s": rel(c["ep"]), "input_before": c["before"], "input_after": c.get("after")}
                        for c in s["compactions"]],
        "cache_invalidations": _cache_drops(rounds), "errors": s["errors"],
        "final_answer": {"present": s["final_chars"] is not None, "chars": s["final_chars"]},
        "gaps": _gaps([ep for ep, _ in evs] + other_times),
        "_start": start, "_user_texts": s["user_texts"],
    }


def _meta(threads: list) -> dict:
    out = {"cli_version": None, "model": None, "effort": None}
    for t in (t for t in threads if not t["sub"]):
        out["cli_version"] = out["cli_version"] or _meta_value(t["version"], "version")
        for _, rec in t["events"]:
            if rec.get("type") == "turn_context":
                pl = _pl(rec)
                out["model"] = out["model"] or _meta_value(pl.get("model"), "model")
                out["effort"] = out["effort"] or _meta_value(pl.get("effort"), "effort")
    return out


def _mark_continuations(attempts: list) -> None:
    """開始時刻順に並べ、依頼文が継続の定型の書き出しで始まれば continuation（依頼文が無い記録は 2 つ目以降）。"""
    attempts.sort(key=lambda a: a["_start"])
    for i, a in enumerate(attempts):
        texts = a.pop("_user_texts")
        a.pop("_start")
        a["continuation"] = i > 0 and (not texts or any(t.lstrip().startswith(CONTINUE_PREFIXES) for t in texts))


def analyze_conversation(conv_dir: Path) -> dict:
    """会話 1 つの計測。親スレッドの `task_started` ごとに attempt を作る。"""
    threads = _read_threads(Path(conv_dir))
    attempts = []
    child_times = sorted(ep for t in threads if t["sub"] for ep, _ in t["events"])
    for t in (t for t in threads if not t["sub"]):
        evs = t["events"]
        carry: dict = {}
        marks = [i for i, (_, r) in enumerate(evs) if r.get("type") == "event_msg" and _pl(r).get("type") == "task_started"]
        for k, i in enumerate(marks):
            chunk = evs[i:(marks[k + 1] if k + 1 < len(marks) else len(evs))]
            lo, hi = chunk[0][0], chunk[-1][0]
            attempts.append(_attempt(chunk, [x for x in child_times if lo <= x <= hi], carry))
    _mark_continuations(attempts)
    children = [t for t in threads if t["sub"]]
    child_entries = [e for t in children for e in _scan(t["events"], {})["entries"]]  # 親と同じ数え方（同じ ID は 1 件・exec は別）
    return {"meta": _meta(threads), "attempts": attempts,
            "children": {"threads": len(children), "tool_calls": sum(1 for e in child_entries if not e["code"]),
                         "code_calls": sum(1 for e in child_entries if e["code"])}}


# ---------------------------------------------------------------------------
# 出力
# ---------------------------------------------------------------------------

def _since(value: str | None) -> float | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return (dt.astimezone() if dt.tzinfo is None else dt).timestamp()


def collect(paths: list[Path], since: float | None, show_ids: bool, users: dict | None = None) -> list[dict]:
    out = []
    for p in paths:
        res = analyze_conversation(p)
        if since is not None:
            res["attempts"] = [a for a in res["attempts"]
                               if (_epoch(a["start_at"]) or 0) >= since]
            if not res["attempts"]:
                continue
        res["conversation_hash"] = _hash("conv", p.name)
        if users is not None:
            res["user_hash"] = users[p]
        if show_ids and _ID_RE.fullmatch(p.name):
            res["conversation_id"] = p.name
        out.append(res)
    return out


def _find_all(users_dir: Path) -> tuple[list[Path], dict]:
    paths, users = [], {}
    try:
        found = sorted(users_dir.glob("*/workspace/.codex-sessions/*"))
    except OSError:
        return [], {}
    for d in found:
        try:
            ok = d.is_dir()
        except OSError:
            continue
        if ok:
            paths.append(d)
            users[d] = _hash("user", d.parents[2].name)
    return paths, users


def _f(v, fmt: str = "{:.1f}") -> str:
    return "-" if v is None else fmt.format(v)


def _kv(d: dict) -> str:
    return " ".join(f"{k}={v}" for k, v in sorted(d.items(), key=lambda kv: -kv[1])) or "-"


def render_table(convs: list[dict]) -> str:
    out = []
    for c in convs:
        m = c["meta"]
        out.append(f"conv {c['conversation_hash']}" + (f" id={c['conversation_id']}" if "conversation_id" in c else "")
                   + (f" user {c['user_hash']}" if "user_hash" in c else "")
                   + f" version={_f(m['cli_version'], '{}')} model={_f(m['model'], '{}')} effort={_f(m['effort'], '{}')}"
                   + f" children={c['children']['threads']}")
        for i, a in enumerate(c["attempts"], 1):
            out.append(f"  [{i}] {a['start_at']}{' cont' if a['continuation'] else ''} wall={_f(a['wall_s'])}s "
                       f"first_tool={_f(a['first_tool_s'])}s first_text={_f(a['first_text_s'])}s final={_f(a['final_s'])}s "
                       f"model_wait={_f(a['model_wait_s'])}s rounds={a['round_count']} calls={a['tool_call_total']} "
                       f"repeat={a['repeat_calls']} tool_ms={a['tool_ms_sum']} max={a['tool_ms_max']} "
                       f"bytes={a['tool_bytes_sum']} max={a['tool_bytes_max']}")
            out.append(f"      tools: {_kv(a['tool_calls'])}")
            out.append(f"      shell: calls={a['shell']['calls']} ms={a['shell']['ms']} programs: {_kv(a['shell']['programs'])}")
            out.append(f"      compactions={len(a['compactions'])} cache_invalidations={a['cache_invalidations']} "
                       f"errors: {_kv(a['errors'])} final_answer={a['final_answer']['present']} chars={_f(a['final_answer']['chars'], '{}')} "
                       f"gaps={a['gaps']['count']} gap_s={_f(a['gaps']['sum_s'])}")
            for j, r in enumerate(a["rounds"], 1):
                out.append(f"      r{j} wait={_f(r['wait_s'])}s in={_f(r['input_tokens'], '{}')} cached={_f(r['cached_input_tokens'], '{}')} "
                           f"out={_f(r['output_tokens'], '{}')} reasoning={_f(r['reasoning_tokens'], '{}')}")
            for j, k in enumerate(a["compactions"], 1):
                out.append(f"      compaction{j} at={_f(k['at_s'])}s in_before={_f(k['input_before'], '{}')} in_after={_f(k['input_after'], '{}')}")
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="本文を含まない匿名の計測情報を出す")
    ap.add_argument("conv_dir", nargs="?")
    ap.add_argument("--all", metavar="USERS_DIR")
    ap.add_argument("--since")
    ap.add_argument("--table", action="store_true")
    ap.add_argument("--show-ids", action="store_true")
    a = ap.parse_args()
    if bool(a.conv_dir) == bool(a.all):
        ap.error("会話の置き場か --all のどちらか一方を指定する")
    if a.all:
        paths, users = _find_all(Path(a.all))
    else:
        paths, users = [Path(a.conv_dir)], None
    convs = collect(paths, _since(a.since), a.show_ids, users)
    sys.stdout.write(render_table(convs) if a.table else json.dumps({"conversations": convs}, ensure_ascii=False, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
