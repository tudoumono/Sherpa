"""道具の呼び出しの記録（呼び出し 1 回 = 1 行・書き込む人（プロセス）ごとに別のファイル）の書き込みと、ターンの終わりの 1 本へのまとめ。
設計: docs/design/codex.md「道具の呼び出しの記録」

- 書くのは Sherpa の道具（MCP サーバー）の入口だけ。ターンの作業フォルダの `toolcalls/` の中にプロセスごとの `calls-<プロセス番号>-<起動時刻>.jsonl` を作る。
- 資料の中身・グラフの行は書かない。秘匿名の資料も名前と範囲は書く（守るのは中身）。
- グラフの道具（`graph_resolve`・`graph_impact`）の結果の行だけは、同じ置き場の別ファイル `graph-<プロセス番号>-<起動時刻>.jsonl` へ書く（影響一覧の素材・ターンの終わりに置き場ごと消す・ログには出さない）。
- まとめる側（Sherpa のアプリ）は時刻→プロセス→通し番号の順に 1 本へ並べ、違うターンの行は取り込まず、同じ ID は 1 つにし、壊れた行・読めないファイル・通し番号の抜けは件数で残す。
- 同じ道具・同じ引数の呼び出しは、書く側が組の印（`args_key`）だけを書き、まとめる側がターンの中で何回目か（`repeat`）に直して印を外す。引数の値は書かない。
- 呼び出しの事実（`facts`: 読んだ資料・一覧にした資料・中身が届いた資料と位置（`got`）・個人ファイルの相対パス・ask_user の質問・障害の閉じたコード・打ち切りの種類）は行に入れ、資料名を落とす縮めでも残す。ログ・調査の記録へは写さない（`call_facts` だけが読む）。
"""
from __future__ import annotations

import atexit
import collections
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import time
from pathlib import Path
from typing import NamedTuple

from . import mcp_context

ENV_DIR = mcp_context.CALL_LOG_DIR_ENV
FILE_PREFIX = "calls-"
FILE_SUFFIX = ".jsonl"
GRAPH_PREFIX = "graph-"
GRAPH_TOOLS = ("graph_resolve", "graph_impact")
PERSONAL_TOOLS = ("personal_search", "personal_read")  # 個人ファイルの道具。件数と結果だけを残し、ファイルの名前と範囲は書かない
GRAPH_MAX_ROWS = 200  # 1 回の呼び出しの結果から残す影響先の行の上限（道具の返却上限と同じ）
GRAPH_BYTES_CAP = 4 * 1024 * 1024  # 1 プロセスのグラフの結果のファイルの上限（超えたら書かない）
SCHEMA_VERSION = 1

MAX_DOCS = 20  # 1 呼び出しに残す資料の上限（超えた分は `docs_omitted` の件数）
STR_MAX = 200  # 検索語・資料・範囲の 1 項目の最大文字数
DETAIL_BYTES_CAP = 1024 * 1024  # 1 プロセスのファイルがこれを超えたら、以降は引数・資料の中身を落として件数だけ残す
HARD_BYTES_CAP = 4 * DETAIL_BYTES_CAP  # これを超えたら書かない（捨てた件数は印の行で残し、通し番号の抜けとして数える）
GOT_BYTES_CAP = DETAIL_BYTES_CAP  # 1 プロセスのファイルに書く `facts.got`・`got_omitted` の分の合計の上限（上の 2 つとは別に数える・超えたら got を落として件数だけ残す）
MAX_FILE_BYTES = HARD_BYTES_CAP + DETAIL_BYTES_CAP + GOT_BYTES_CAP  # まとめるときに読む 1 ファイルの上限（超えたら読まずに欠けとして数える）
MAX_FILES = 64  # まとめるときに見るファイル数の上限（超えた分は欠けとして数える）
_FILE_NAME_RE = re.compile(r"^calls-\d+-\d+\.jsonl$")
_GRAPH_FILE_NAME_RE = re.compile(r"^graph-\d+-\d+\.jsonl$")

_TRUNC_FLAGS = ("truncated", "truncated_docs", "text_truncated", "file_truncated", "byte_clipped",
                "partial_hit", "partial_line", "candidates_truncated", "next_offset")
_COUNT_LIST_KEYS = ("hits", "impact", "candidates", "neighbors")
_COUNT_FALLBACK_LIST_KEYS = ("docs", "paths")
_ERROR_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{2,39}$")
_STUB_KEYS = ("v", "turn", "conv", "attempt", "proc", "seq", "call_id", "ts", "tool", "status", "count",
              "ms", "error_kind", "truncated", "degrade_reason", "deadline", "outer_clipped", "exception_code", "args_key",
              "facts")
DEADLINE_ERROR = "tool_deadline_exceeded"
BUSY_ERROR = "tool_busy"  # 窓口が混雑で道具を動かさなかった呼び出し（`mcp_http.limits.BUSY_ERROR` と同じ値）
POOL_FAILED_ERROR = "tool_pool_failed"  # 道具を動かす子が落ちた呼び出し（`mcp_http.limits.POOL_FAILED_ERROR` と同じ値）
ARGS_KEY_HEX = 16  # 同じ呼び出しの組の印の長さ（16 進の文字数）
_SALVAGE_RE_SEQ = re.compile(r'"seq":\s*(\d+)')
_SALVAGE_RE_PROC = re.compile(r'"proc":\s*(\d+)')


def clip(value, limit: int = STR_MAX):
    """文字列を `limit` 文字で切る。文字列でなければそのまま返す。"""
    return value[:limit] if isinstance(value, str) else value


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def args_key(name: str, args) -> str | None:
    """同じ呼び出しの組の印。道具の名前と、キーの順をそろえた引数の JSON の短いハッシュ（引数の中身は解釈しない）。直列化できない引数は None。"""
    try:
        text = json.dumps([name, args], sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:ARGS_KEY_HEX]


def _number_repeats(rows: list[dict]) -> None:
    """並べた行の順に、同じ組（`args_key`）の何回目かを `repeat` に入れ、印は行から外す。印の無い行と、混雑で道具を動かさなかった行・道具を動かす子が落ちた行には付けず、数にも入れない。"""
    counts: collections.Counter = collections.Counter()
    for r in rows:
        key = r.pop("args_key", None)
        if (isinstance(key, str) and key and r.get("error_kind") != BUSY_ERROR
                and r.get("exception_code") != POOL_FAILED_ERROR):
            counts[key] += 1
            r["repeat"] = counts[key]


def summarize_result(name: str, args, result, is_error: bool, detail: dict, scores: list | None = None,
                     ranks: list | None = None) -> dict:
    """道具の結果から、記録に残す要点（結果・件数・返した資料と行の範囲・切り詰め・エラーの種類）を取り出す。
    `detail` は `mcp_server._coverage_detail` の戻り値（doc・range。秘匿名の資料も名前は入れる）。本文・グラフの行は入れない。
    結果の印（縮退の理由・期限）は `_result_marks`。
    検索（`ripgrep_search`・`es_search`）の資料には順位 `rank`、`es_search` にはあれば点数 `score`・当たり方 `via`、行に検索の形 `mode` を足す。
    `scores` は `es_search` の結果の `hits` と同じ並びの点数、`ranks` は検索の結果の `hits` と同じ並びの元の順位（結果には出さない）。
    """
    out: dict = {}
    res = result if isinstance(result, dict) else None
    truncated = False
    if res is not None:
        truncated = any(res.get(k) for k in _TRUNC_FLAGS)
        cov = res.get("coverage")
        if isinstance(cov, dict) and cov.get("complete") is False:
            truncated = True
    out["status"] = "error" if is_error else ("truncated" if truncated else "ok")
    out["truncated"] = bool(truncated)
    if is_error:
        kind = "other"
        if res is not None:
            err = res.get("error")
            code = res.get("error_code")
            if isinstance(code, str) and _ERROR_KIND_RE.match(code):
                kind = code
            elif isinstance(err, str) and _ERROR_KIND_RE.match(err):
                kind = err
        out["error_kind"] = kind
    if res is None:
        return out
    out.update(_result_marks(res, out.get("error_kind")))
    count = None
    if name == "name_lookup":  # `count` は総数。ページごとに数えると全ページの合計が水増しされるので、返した件数を数える
        count = len(res.get("matches") or res.get("candidates") or [])
    elif name == "glob_search" and isinstance(res.get("paths"), list):
        count = len(res["paths"])  # 同上（`count` は一致の総数）
    elif name == "pdf_page_ocr" and _is_int(res.get("line_count")):
        count = res["line_count"]  # 返した文字の行の数
    else:
        for key in _COUNT_LIST_KEYS:
            if isinstance(res.get(key), list):
                count = len(res[key])
                break
    if count is None and _is_int(res.get("count")):
        count = res["count"]
    if count is None:
        for key in _COUNT_FALLBACK_LIST_KEYS:
            if isinstance(res.get(key), list):
                count = len(res[key])
                break
    if count is not None:
        out["count"] = count
    if name in PERSONAL_TOOLS:
        return out
    docs: list[dict] = []
    hits = res.get("hits")
    if isinstance(hits, list):
        is_search = name in ("ripgrep_search", "es_search")
        is_es = name == "es_search"
        mode = res.get("mode_used")
        if is_es and mode in ("hybrid", "keyword", "vector"):
            out["mode"] = mode
        use_scores = is_es and isinstance(scores, list) and len(scores) == len(hits)
        use_ranks = is_search and isinstance(ranks, list) and len(ranks) == len(hits)
        for i, h in enumerate(hits):
            if not isinstance(h, dict) or not isinstance(h.get("doc_id"), str):
                continue
            row = {"doc": clip(h["doc_id"])}
            if _is_int(h.get("line")):
                row["range"] = str(h["line"])
            if use_ranks and _is_int(ranks[i]):
                row["rank"] = ranks[i]
            if use_scores and isinstance(scores[i], (int, float)) and not isinstance(scores[i], bool):
                row["score"] = round(float(scores[i]), 4)
            if is_es:
                via = _hit_via(mode, h.get("keyword_match"))
                if via:
                    row["via"] = via
            docs.append(row)
    elif name == "compare_documents":
        docs.extend(_compare_rows(args, res))
    elif detail.get("doc"):
        names = [d for d in str(detail["doc"]).split(" ⇔ ") if d]
        rng = None
        if len(names) == 1:
            s, e = res.get("start_line"), res.get("end_line")
            rng = f"{s}-{e}" if _is_int(s) and _is_int(e) else detail.get("range")
            if rng and _is_int(res.get("next_char")):
                rng += "（行の途中まで）"
        for n in names:
            row = {"doc": clip(n)}
            if rng:
                row["range"] = clip(str(rng))
            docs.append(row)
    if docs:
        out["docs"] = docs[:MAX_DOCS]
        if len(docs) > MAX_DOCS:
            out["docs_omitted"] = len(docs) - MAX_DOCS
    return out


def _compare_rows(args, res: dict) -> list[dict]:
    """比べられた `compare_documents` が読んだ資料の行（比べられなかった呼び出しは空）。"""
    if res.get("status") != "comparable":
        return []
    from .mcp_server import compare_read_doc_ids
    return [{"doc": clip(n)} for n in compare_read_doc_ids(args if isinstance(args, dict) else {}, res)]


def _result_marks(res: dict, error_kind) -> dict:
    """結果の欄にある縮退の理由（`degrade_reason`）・再ランキングの実行結果（`rerank`）・期限の印（`deadline`: 途中まで返した `partial`／期限で止まった `stopped`）。"""
    out: dict = {"rerank": dict(res["rerank"])} if isinstance(res.get("rerank"), dict) else {}
    reason = res.get("degrade_reason")
    if isinstance(reason, str) and _ERROR_KIND_RE.match(reason):
        out["degrade_reason"] = reason
    if error_kind == DEADLINE_ERROR:
        out["deadline"] = "stopped"
    elif res.get("deadline_exceeded") is True:
        out["deadline"] = "partial"
    return out


def call_marks(outer_clipped: bool, raised: BaseException | None) -> dict:
    """窓口が知る印: 窓口の外側の切り詰めが結果を切ったか（`outer_clipped`）と、例外の閉じたコード（`exception_code`）。"""
    out: dict = {}
    if outer_clipped:
        out["outer_clipped"] = True
    code = getattr(raised, "error_code", None) if raised is not None else None
    if isinstance(code, str) and _ERROR_KIND_RE.match(code):
        out["exception_code"] = code
    return out


def _hit_via(mode, keyword_match) -> str | None:
    """ES のヒットの当たり方。言葉の一致だけで検索したなら `keyword_only_search`、hybrid なら言葉の一致の節に当たったか（`keyword`／`vector`）。"""
    if mode == "keyword":
        return "keyword_only_search"
    if keyword_match is True:
        return "keyword"
    if keyword_match is False or mode == "vector":
        return "vector"
    return None


def _graph_limits(cov) -> list[dict]:
    out = []
    for lim in (cov.get("limits") if isinstance(cov, dict) and isinstance(cov.get("limits"), list) else []):
        if isinstance(lim, dict) and isinstance(lim.get("kind"), str):
            item = {"kind": lim["kind"]}
            for k in ("stage", "plugin"):
                if isinstance(lim.get(k), str):
                    item[k] = clip(lim[k])
            if _is_int(lim.get("count")):
                item["count"] = lim["count"]
            out.append(item)
    return out


def graph_view(name: str, result) -> dict | None:
    """`graph_resolve`／`graph_impact` の結果から、影響一覧の素材（起点・返った行・coverage・未解決の件数・エラー）を取り出す。道具が違う・結果が辞書でないときは None。"""
    if name not in GRAPH_TOOLS or not isinstance(result, dict):
        return None
    out: dict = {}
    err = result.get("error_code") or result.get("error")
    if isinstance(err, str) and _ERROR_KIND_RE.match(err):
        out["error"] = err
    cov = result.get("coverage")
    out["complete"] = (isinstance(cov, dict) and cov.get("complete") is True
                       and result.get("truncated") is not True and cov.get("truncated") is not True)
    out["limits"] = _graph_limits(cov)
    if name == "graph_resolve":
        cands = result.get("candidates")
        out["count"] = len(cands) if isinstance(cands, list) else None
        return out

    def row(n) -> dict | None:
        if not isinstance(n, dict) or not isinstance(n.get("name"), str) or not n["name"].strip():
            return None
        path = n.get("path") if isinstance(n.get("path"), str) else ""
        r = {"name": clip(n["name"]), "path": clip(path, 400)}
        if isinstance(n.get("canonical_id"), str):
            r["cid"] = clip(n["canonical_id"], 400)
        if isinstance(n.get("kind"), str):
            r["kind"] = clip(n["kind"], 40)
        if _is_int(n.get("distance")):
            r["distance"] = n["distance"]
        return r

    start = row(result.get("start"))
    if start is not None:
        out["start"] = start
    items = result.get("impact")
    rows = [r for r in (row(n) for n in (items if isinstance(items, list) else [])) if r is not None]
    out["rows"] = rows[:GRAPH_MAX_ROWS]
    out["count"] = result["count"] if _is_int(result.get("count")) else None
    if isinstance(cov, dict) and isinstance(cov.get("depth"), dict):
        out["depth_truncated"] = cov["depth"].get("truncated")
    tr = result.get("transfer")
    if isinstance(tr, dict) and tr.get("part") in ("impact", "flow", "related_documents"):
        # ページ送りの記録。`rows` はモデルが実際に受け取ったページ、`total` はサーバだけが知る総数（別に残す）
        out["page"] = {"part": tr["part"], **{k: tr[k] for k in ("offset", "returned", "total", "next_offset")
                                              if _is_int(tr.get(k)) or (k == "next_offset" and tr.get(k) is None)},
                       "has_more": tr.get("has_more") is True}
        gen = result.get("generation")
        if isinstance(gen, str):
            out["generation"] = clip(gen, 80)
        expl = result.get("exploration")
        if isinstance(expl, dict) and isinstance(expl.get("complete"), bool):
            out["exploration_complete"] = expl["complete"]
        cov_depth = cov.get("depth") if isinstance(cov, dict) and isinstance(cov.get("depth"), dict) else {}
        cov_flow = cov.get("flow") if isinstance(cov, dict) and isinstance(cov.get("flow"), dict) else {}
        if start is not None:
            out["qkey"] = f"{start.get('cid', '')}|{cov_depth.get('requested')}|{cov_flow.get('requested')}"
    un = result.get("unresolved")
    if isinstance(un, dict) and isinstance(un.get("items"), list):
        out["unresolved"] = len(un["items"]) + (un["omitted"] if _is_int(un.get("omitted")) and un["omitted"] > 0 else 0)
    return out


_TRANSFER_STAGES = ("impact", "flow", "docs")


def _is_transfer_limit(lim: dict) -> bool:
    """続きのページが残るだけの印（`result_cap` の stage が影響先・流れの候補・関連資料）。探索の未完了ではない。"""
    return lim.get("kind") == "result_cap" and lim.get("stage") in _TRANSFER_STAGES


def merge_impact_pages(graph: list) -> list:
    """`graph_impact` のページ送りの結果を、同じ結果（同じ起点・深さ・流れの段数・世代）ごとに 1 つへ合わせる。
    ページ情報の無い結果（旧形式・エラー）はそのまま通す。影響先でない一覧（流れの候補・関連資料）のページは入れない。
    `rows` はモデルが実際に受け取ったページの行の和、`total` はサーバだけが知る総数、`received` は受け取った行数。
    先頭から総数まで途切れなく受け取れたときだけ `transfer_complete`（続きの印は消える）。世代が変わったら古い世代の分は捨てて取り直した分を使う。"""
    out: list = []
    groups: dict = {}
    for g in graph:
        page = g.get("page") if isinstance(g, dict) else None
        if not isinstance(page, dict) or g.get("tool") != "graph_impact" or g.get("error"):
            out.append(g)
            continue
        if page.get("part") != "impact":
            continue
        key = g.get("qkey")
        cur = groups.get(key)
        if cur is not None and cur["generation"] != g.get("generation"):
            idx = out.index(cur["entry"])
            entry = _new_page_group(g)
            out[idx] = entry
            groups[key] = {"entry": entry, "generation": g.get("generation"), "spans": [], "ids": set(), "pages": []}
            cur = groups[key]
            entry["generation_changes"] = 1 + (entry.get("generation_changes") or 0)
        elif cur is None:
            entry = _new_page_group(g)
            out.append(entry)
            cur = groups[key] = {"entry": entry, "generation": g.get("generation"), "spans": [], "ids": set(), "pages": []}
        entry = cur["entry"]
        for r in g.get("rows") or []:
            rid = r.get("cid") or (r.get("name"), r.get("path"))
            if rid not in cur["ids"]:
                cur["ids"].add(rid)
                entry["rows"].append(r)
        off, ret, total = page.get("offset"), page.get("returned"), page.get("total")
        if _is_int(off) and _is_int(ret):
            cur["spans"].append((off, off + ret))
        cur["pages"].append(g)
        if _is_int(total):
            entry["total"] = total
        for k in ("unresolved",):
            if _is_int(g.get(k)):
                entry[k] = max(entry.get(k) or 0, g[k])
    for cur in groups.values():
        entry = cur["entry"]
        total = entry.get("total")
        covered = 0
        for a, b in sorted(cur["spans"]):
            if a <= covered:
                covered = max(covered, b)
        done = _is_int(total) and covered >= total
        explore = [lim for p in cur["pages"] for lim in (p.get("limits") or []) if not _is_transfer_limit(lim)]
        limits = []
        for lim in explore:
            if lim not in limits:
                limits.append(lim)
        if not done:
            limits.append({"kind": "result_cap", "stage": "impact"})
        depths = [p["depth_truncated"] for p in cur["pages"] if "depth_truncated" in p]
        if depths:
            entry["depth_truncated"] = True if True in depths else (None if None in depths else False)
        entry["limits"] = limits
        entry["count"] = total if _is_int(total) else entry.get("count")
        entry["received"] = len(entry["rows"])
        entry["transfer_complete"] = bool(done)
        entry["pages_received"] = len(cur["pages"])
        entry["complete"] = bool(done) and not limits and all(
            p.get("exploration_complete", p.get("complete")) is True for p in cur["pages"])
    return out


def _new_page_group(g: dict) -> dict:
    entry = {k: v for k, v in g.items() if k not in ("rows", "page")}
    entry["rows"] = []
    return entry


_RECORD_FACT_KEYS = ("got", "got_omitted", "found", "found_omitted")  # 出典の記録の事実（既存の記録の容量とは別に数える）


def _line_bytes(entry: dict) -> bytes:
    """記録の 1 行（JSON と改行）のバイト列。"""
    return (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")


class CallLogWriter:
    """1 つの MCP サーバープロセスが自分専用のファイルへ 1 行ずつ追記する。書けなくても道具の呼び出しは失敗させない（False を返す）。"""

    def __init__(self, directory: str | os.PathLike, *, pid: int | None = None, turn: str | None = None,
                 flush_at_exit: bool = True):
        self.directory = Path(directory)
        self.pid = os.getpid() if pid is None else pid
        self._turn = turn
        stamp = time.time_ns()
        self._path = self.directory / f"{FILE_PREFIX}{self.pid}-{stamp}{FILE_SUFFIX}"
        self._graph_path = self.directory / f"{GRAPH_PREFIX}{self.pid}-{stamp}{FILE_SUFFIX}"
        self._graph_bytes = 0
        self._seq = 0
        self._bytes = 0  # `facts.got` を除いた行の大きさの合計
        self._got_bytes = 0
        self._marker_dirty = False
        if flush_at_exit:
            atexit.register(self.flush_marker)

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def append(self, entry: dict) -> bool:
        ok = self._append(entry)
        if ok:
            if self._marker_dirty:
                self.flush_marker()
        else:
            self._marker_dirty = True  # 捨てた呼び出しは、次に書けるときかプロセスの終わりに印の行（最後の通し番号）で残す
        return ok

    def flush_marker(self) -> None:
        """最後の通し番号だけの小さい行を書く。まとめる側は、この番号までの抜けを「記録の欠け」に数える。"""
        if not self._marker_dirty:
            return
        if self._write_line({"v": SCHEMA_VERSION, "kind": "seq_marker", "turn": mcp_context.current().turn_id if self._turn is None else self._turn,
                             "proc": self.pid, "last_seq": self._seq, "ts": time.time()}):
            self._marker_dirty = False

    def _append(self, entry: dict) -> bool:
        if self._bytes >= HARD_BYTES_CAP:
            return False
        if self._bytes >= DETAIL_BYTES_CAP:
            entry = {k: entry[k] for k in _STUB_KEYS if k in entry} | {"detail_dropped": True}
        entry, base_len = self._fit_got(entry)
        return self._write_line(entry, base_len=base_len)

    def _fit_got(self, entry: dict) -> tuple[dict, int | None]:
        """出典の記録の事実（`facts.got`・`facts.found` と省いた件数）を自分の上限（`GOT_BYTES_CAP`）の中で数える。超えるなら落として件数を
        `got_omitted`・`found_omitted` に足す。戻り値は (行, 既存の容量に数える大きさ＝それらを除いた行を直列化した大きさ。無ければ None＝行の大きさ)。"""
        facts = entry.get("facts")
        if not isinstance(facts, dict) or not any(facts.get(k) for k in _RECORD_FACT_KEYS):
            return entry, None
        base_facts = {k: v for k, v in facts.items() if k not in _RECORD_FACT_KEYS}
        base = {**entry, "facts": base_facts} if base_facts else {k: v for k, v in entry.items() if k != "facts"}
        base_len = len(_line_bytes(base))
        if self._got_bytes + len(_line_bytes(entry)) - base_len > GOT_BYTES_CAP:
            kept = dict(base_facts)
            for key in ("got", "found"):
                dropped = len(facts.get(key) or []) + (facts.get(f"{key}_omitted") or 0)
                if dropped:
                    kept[f"{key}_omitted"] = dropped
            entry = {**entry, "facts": kept}
        return entry, base_len

    def append_graph(self, entry: dict) -> bool:
        """グラフの道具の結果（`graph_view`）の行を、グラフ専用のファイルへ足す。上限を超えたら書かない（False）。"""
        if self._graph_bytes >= GRAPH_BYTES_CAP:
            return False
        return self._write_line(entry, self._graph_path, cap=GRAPH_BYTES_CAP)

    def _write_line(self, entry: dict, path: Path | None = None, cap: int | None = None, base_len: int | None = None) -> bool:
        line = _line_bytes(entry)
        graph = path is not None
        if cap is not None and self._graph_bytes + len(line) > cap:
            return False
        path = path or self._path
        try:
            if self.directory.is_symlink():
                return False
            self.directory.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return False
                os.write(fd, line)
            finally:
                os.close(fd)
        except OSError:
            return False
        if graph:
            self._graph_bytes += len(line)
        else:
            counted = len(line) if base_len is None else base_len
            self._bytes += counted
            self._got_bytes += len(line) - counted
        return True


def remove_dir(directory) -> None:
    """ターンの終わりに記録の置き場を消す（読めなくても例外は投げない）。"""
    if directory is not None:
        shutil.rmtree(directory, ignore_errors=True)


class MergedCallLog:
    """ターンの終わりにまとめた記録。`rows` は時刻→プロセス→通し番号の順。欠けは `missing`（壊れた行・読めないファイル・通し番号の抜け）。"""
    __slots__ = ("rows", "broken_lines", "unreadable_files", "seq_gaps", "foreign_rows", "duplicate_rows",
                 "detail_dropped_rows", "parent_shortfall", "graph", "graph_broken")

    def __init__(self):
        self.rows: list[dict] = []
        self.broken_lines = 0
        self.unreadable_files = 0
        self.seq_gaps = 0
        self.foreign_rows = 0
        self.duplicate_rows = 0
        self.detail_dropped_rows = 0
        self.parent_shortfall = 0
        self.graph: list[dict] = []  # グラフの道具の結果（`graph_view` ＋ call_id・tool・role）。時刻の順
        self.graph_broken = 0  # グラフの結果のファイルで読めなかった行・ファイルの数（影響一覧の「記録の欠け」）

    @property
    def missing(self) -> int:
        """「記録の欠け N 行」の N。"""
        return self.broken_lines + self.unreadable_files + self.seq_gaps + self.parent_shortfall


def _valid_row(row) -> bool:
    return (isinstance(row, dict) and isinstance(row.get("turn"), str) and isinstance(row.get("call_id"), str)
            and _is_int(row.get("seq")) and _is_int(row.get("proc")) and isinstance(row.get("tool"), str)
            and isinstance(row.get("ts"), (int, float)) and not isinstance(row.get("ts"), bool))


def merge_call_logs(directory: str | os.PathLike | None, turn_id: str) -> MergedCallLog:
    """`directory` の `calls-*.jsonl` を 1 本にまとめる。違うターンの行は取り込まず、同じ呼び出し ID は 1 つにする。例外は投げない。"""
    return _merge(directory, turn_id)[0]


def _merge(directory: str | os.PathLike | None, turn_id: str, *, max_files: int | None = MAX_FILES,
           max_bytes: int | None = None) -> tuple[MergedCallLog, int]:
    """`merge_call_logs` の本体。`max_files`・`max_bytes`（読んだ合計）を超えた分は読まずに欠けとして数える（None は上限なし）。
    戻り値は `(まとめた記録, 合計のバイトの上限で読まなかったファイルの数)`。"""
    merged = MergedCallLog()
    if directory is None:
        return merged, 0
    directory = Path(directory)
    if directory.is_symlink():
        merged.unreadable_files += 1
        return merged, 0
    try:
        files = sorted(p for p in directory.iterdir() if _FILE_NAME_RE.match(p.name))
    except FileNotFoundError:
        return merged, 0
    except OSError:
        merged.unreadable_files += 1
        return merged, 0
    if max_files is not None and len(files) > max_files:
        merged.unreadable_files += len(files) - max_files
        files = files[:max_files]
    read_bytes = 0
    capped = 0
    seen: set[str] = set()
    present: dict[int, set[int]] = {}
    last_seq: dict[int, int] = {}
    turn_token = f'"turn": {json.dumps(turn_id)}'
    for path in files:
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
                raise OSError("not a regular file or too large")
            if max_bytes is not None and read_bytes + st.st_size > max_bytes:
                capped += 1
                raise OSError("over the read cap")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                data = os.read(fd, MAX_FILE_BYTES + 1)
            finally:
                os.close(fd)
            if len(data) > MAX_FILE_BYTES:
                raise OSError("too large")
        except OSError:
            merged.unreadable_files += 1
            continue
        read_bytes += len(data)
        for raw in data.split(b"\n"):
            if not raw.strip():
                continue
            try:
                text = raw.decode("utf-8")
                row = json.loads(text)
            except ValueError:
                text = raw.decode("utf-8", errors="replace")
                row = None
            if (isinstance(row, dict) and row.get("kind") == "seq_marker" and row.get("turn") == turn_id
                    and _is_int(row.get("proc")) and _is_int(row.get("last_seq"))):
                last_seq[row["proc"]] = max(last_seq.get(row["proc"], 0), row["last_seq"])
                continue
            if not _valid_row(row):
                if isinstance(row, dict) and isinstance(row.get("turn"), str) and row["turn"] != turn_id:
                    merged.foreign_rows += 1
                    continue
                if turn_token in text:
                    m_seq, m_proc = _SALVAGE_RE_SEQ.search(text), _SALVAGE_RE_PROC.search(text)
                    if m_seq and m_proc:
                        present.setdefault(int(m_proc.group(1)), set()).add(int(m_seq.group(1)))
                merged.broken_lines += 1
                continue
            if row["turn"] != turn_id:
                merged.foreign_rows += 1
                continue
            if row["call_id"] in seen:
                merged.duplicate_rows += 1
                continue
            seen.add(row["call_id"])
            present.setdefault(row["proc"], set()).add(row["seq"])
            if row.get("detail_dropped"):
                merged.detail_dropped_rows += 1
            merged.rows.append(row)
    merged.rows.sort(key=lambda r: (r["ts"], r["proc"], r["seq"]))
    _number_repeats(merged.rows)
    for proc in set(present) | set(last_seq):
        seqs = present.get(proc, set())
        merged.seq_gaps += max(max(seqs, default=0), last_seq.get(proc, 0)) - len(seqs)
    return merged, capped


FACT_LIMITS = ("tool_result_clipped", "search_truncated", "coverage_write_failed", "write_stage_refused")  # 最後の語は research_deadline.REFUSED_CODE
FACTS_MAX_BYTES = 256 * 1024 * 1024  # 事実を集めるときに読む合計の上限（ファイルの本数では落とさない）
_facts_capped_turns: "collections.OrderedDict[str, None]" = collections.OrderedDict()  # 上限の警告を出したターン（ターンごとに 1 回）


class CallFacts(NamedTuple):
    """まとめた記録の事実。`reads`・`listed` は出現順（重なりも残す）、`ask` は最初の質問、`faults` は重ならない出現順、`limits` は種類ごとの件数。"""
    reads: list
    listed: list
    ask: dict | None
    faults: list
    limits: dict


def _end_key(row: dict) -> tuple:
    ms = row.get("ms")
    return (row["ts"] + (ms / 1000 if _is_int(ms) and ms > 0 else 0), row["proc"], row["seq"])


def _fact_strs(facts: dict, key: str) -> list[str]:
    v = facts.get(key)
    return [x for x in v if isinstance(x, str) and x] if isinstance(v, list) else []


def call_facts(directory: str | os.PathLike | None, turn_id: str, skip_ask_attempts=frozenset()) -> CallFacts:
    """`directory` の記録から、各行の事実（`facts`）を呼び出しが終わった順に集める。違うターンの行は取り込まない。読めなければ空。例外は投げない。
    ファイルの本数の上限（`MAX_FILES`）では落とさない。読む合計が `FACTS_MAX_BYTES` を超えた分は読まず、ターンごとに 1 回警告する。
    `skip_ask_attempts`: 利用者への質問を取り込まない実行の番号。"""
    reads: list = []
    listed: list = []
    faults: list = []
    ask = None
    limits = dict.fromkeys(FACT_LIMITS, 0)
    merged, capped = _merge(directory, turn_id, max_files=None, max_bytes=FACTS_MAX_BYTES)
    if capped and turn_id not in _facts_capped_turns:
        _facts_capped_turns[turn_id] = None
        if len(_facts_capped_turns) > 64:
            _facts_capped_turns.popitem(last=False)
        logging.getLogger("sherpa").warning("tool call facts read cap reached: turn=%s skipped_files=%s", turn_id, capped)
    for r in sorted(merged.rows, key=_end_key):
        facts = r.get("facts")
        if not isinstance(facts, dict):
            continue
        reads += _fact_strs(facts, "read")
        listed += _fact_strs(facts, "listed")
        if ask is None and isinstance(facts.get("ask"), dict) and not (
                _is_int(r.get("attempt")) and r["attempt"] in skip_ask_attempts):
            ask = facts["ask"]
        code = facts.get("fault")
        if isinstance(code, str) and code and code not in faults:
            faults.append(code)
        for field in _fact_strs(facts, "limits"):
            if field in limits:
                limits[field] += 1
    return CallFacts(reads, listed, ask, faults, limits)


def assign_roles(merged: MergedCallLog, parent_tools_by_attempt: dict[int, list[str]]) -> None:
    """各行に `role`（parent / undetermined）を付ける。
    ① 同じ実行（attempt）の中でプロセスごとの道具の名前の並びを作る
    ② 親の `--json` の mcp_tool_call の並びと完全に一致するプロセスを探す（一致が無ければ、並列呼び出しの入れ替わりを許して名前の集まりで比べる）
    ③ 一致が 1 つならそのプロセスを親・それ以外は全部判定不能
    """
    by_attempt: dict = {}
    for r in merged.rows:
        by_attempt.setdefault(r.get("attempt") if _is_int(r.get("attempt")) else None, {}).setdefault(r["proc"], []).append(r["tool"])
    roles: dict[tuple, str] = {}
    for attempt, procs in by_attempt.items():
        parent_seq = list(parent_tools_by_attempt.get(attempt, [])) if attempt is not None else []
        matches = [p for p, seq in procs.items() if parent_seq and seq == parent_seq]
        if not matches:
            matches = [p for p, seq in procs.items() if parent_seq and sorted(seq) == sorted(parent_seq)]
        for proc in procs:
            roles[(attempt, proc)] = "parent" if matches == [proc] else "undetermined"
    for r in merged.rows:
        key = (r.get("attempt") if _is_int(r.get("attempt")) else None, r["proc"])
        r["role"] = roles.get(key, "undetermined")


def count_parent_shortfall(merged: MergedCallLog, parent_tools_by_attempt: dict[int, list[str]]) -> None:
    """実行（attempt）ごとに、親の `--json` で見えた Sherpa の道具の呼び出し（`ask_user` を除く）の数が、その実行のまとめた行の数より多い分を記録の欠けに数える。
    親の呼び出しかの判定に頼らない（判定不能の行を欠けと数えない）。親の呼び出しの数が取れない構成（空）では何もしない。
    """
    rows_by_attempt: dict = {}
    for r in merged.rows:
        if _is_int(r.get("attempt")) and r.get("tool") != "ask_user":
            rows_by_attempt[r["attempt"]] = rows_by_attempt.get(r["attempt"], 0) + 1
    merged.parent_shortfall = sum(
        max(0, sum(1 for t in tools if t != "ask_user") - rows_by_attempt.get(attempt, 0))
        for attempt, tools in parent_tools_by_attempt.items())


# ===== ターンの終わりにまとめた記録からの要約（調査の記録・回答の見つかった資料・利用統計の累計） =====

FOUND_TOOLS = ("ripgrep_search", "es_search")  # 見つかった資料の対象（grep と全文検索）。一覧（list_docs・glob_search・folder_tree）は名前を並べただけなので対象外
OPEN_TOOLS = ("read_doc", "read_around", "doc_outline", "xlsx_range", "docx_paragraphs", "pptx_slides", "pdf_pages",
              "pdf_page_image", "pdf_page_ocr", "file_head", "compare_documents")  # 資料を開いた記録になる道具（シート名の一覧 `xlsx_sheets` は開いた扱いにしない）
ROUTE_MAX_ROWS = 2000  # 調査の記録に残す呼び出しの行の上限（超えた分は `omitted` の件数）
FOUND_RECORD_MAX = 200  # 調査の記録に残す見つかった資料の上限（超えた分は `more` の件数）
FOUND_ANSWER_MAX = 20  # 回答の `found_docs` に出す資料の上限（超えた分は `found_docs_more`）
FOUND_LINES_MAX = 5  # 1 資料に残す行・検索語の上限
ROLES = ("parent", "undetermined")


def _visible_docs(row: dict) -> tuple[list[dict], int]:
    """行の資料のうち名前の正しいものと、過去の記録が持つ伏せた件数。"""
    out, hidden = [], _count(row.get("docs_hidden"))
    for d in row.get("docs") or []:
        name = d.get("doc") if isinstance(d, dict) else None
        if not isinstance(name, str) or not name:
            continue
        out.append(d)
    return out, hidden


def _count(v) -> int:
    return v if _is_int(v) and v > 0 else 0


def route_rows(merged: MergedCallLog) -> tuple[list[dict], int]:
    """調べた経路: 全部の呼び出しの 1 行（道具・検索語・件数・読んだ資料と行の範囲・時間・台帳の項目・親の呼び出しか・同じ呼び出しの 2 回目以降はその回数）。戻り値は `(行, 上限で省いた件数)`。資料の中身・グラフの行は持たない。"""
    rows = []
    for r in merged.rows[:ROUTE_MAX_ROWS]:
        args = r.get("args") if isinstance(r.get("args"), dict) else {}
        docs, hidden = _visible_docs(r)
        out = {"call": r["call_id"], "attempt": r.get("attempt"), "role": r.get("role", "undetermined"),
               "tool": r["tool"], "status": r.get("status"), "count": r.get("count"), "ms": r.get("ms")}
        if r.get("error_kind"):
            out["error"] = r["error_kind"]
        for key in ("query", "range", "item"):
            if args.get(key) not in (None, ""):
                out[key] = args[key]
        if docs:
            out["docs"] = [{k: d[k] for k in ("doc", "range", "rank", "score", "via") if k in d} for d in docs]
        if r.get("mode") in ("hybrid", "keyword", "vector"):
            out["mode"] = r["mode"]
        if _is_int(r.get("repeat")) and r["repeat"] > 1:
            out["repeat"] = r["repeat"]
        if _count(r.get("docs_omitted")):
            out["docs_omitted"] = r["docs_omitted"]
        if hidden:
            out["docs_hidden"] = hidden
        if r.get("detail_dropped"):
            out["detail_dropped"] = True
        out.update(route_marks(r))
        rows.append({k: v for k, v in out.items() if v is not None})
    return rows, max(0, len(merged.rows) - ROUTE_MAX_ROWS)


def route_marks(row: dict) -> dict:
    """記録の行の結果の印（縮退の理由・再ランキングの実行結果・期限・外側の切り詰め・例外のコード）のうち、閉じた値のものだけ。"""
    out: dict = {"rerank": row["rerank"]} if isinstance(row.get("rerank"), dict) else {}
    reason = row.get("degrade_reason")
    if isinstance(reason, str) and _ERROR_KIND_RE.match(reason):
        out["degrade_reason"] = reason
    if row.get("deadline") in ("partial", "stopped"):
        out["deadline"] = row["deadline"]
    if row.get("outer_clipped") is True:
        out["outer_clipped"] = True
    code = row.get("exception_code")
    if isinstance(code, str) and _ERROR_KIND_RE.match(code):
        out["exception_code"] = code
    return out


def repeated_calls(merged: MergedCallLog) -> int:
    """同じ道具を同じ引数でもう一度呼んだ回数（`repeat` が 2 以上の行の数）。"""
    return sum(1 for r in merged.rows if _is_int(r.get("repeat")) and r["repeat"] >= 2)


def opened_docs(merged: MergedCallLog) -> set[str]:
    """資料を開く道具（本文の読み取り・見出し・比べ読み）で成功して読んだ資料（親・子とも）。"""
    out: set[str] = set()
    for r in merged.rows:
        if r["tool"] in OPEN_TOOLS and r.get("status") != "error":
            for d in r.get("docs") or []:
                if isinstance(d, dict) and isinstance(d.get("doc"), str):
                    out.add(d["doc"])
    return out


def opened_incomplete(merged: MergedCallLog) -> bool:
    """開いた資料の記録が完全でない（資料名を落とした読み取り系の行か、記録の欠けがある）。"""
    return bool(merged.missing) or any(r.get("detail_dropped") and r.get("tool") in OPEN_TOOLS for r in merged.rows)


def found_docs(merged: MergedCallLog, opened: set[str]) -> tuple[list[dict], int, int]:
    """検索の道具（`FOUND_TOOLS`）が返した資料を資料ごとにまとめる。戻り値は `(行, 秘匿で伏せた件数, 呼び出しの上限で取り込めなかったヒット数)`。
    行は `{doc, hits, lines, queries, opened}`（本文は持たない）。並びは、見つかった検索語の種類が多い順 → ヒット数が多い順 → 最初に見つかった順。
    """
    acc: dict[str, dict] = {}
    hidden = 0
    omitted = 0
    for r in merged.rows:
        if r["tool"] not in FOUND_TOOLS or r.get("status") == "error":
            continue
        docs, h = _visible_docs(r)
        hidden += h
        omitted += _count(r.get("docs_omitted"))
        query = (r.get("args") or {}).get("query") if isinstance(r.get("args"), dict) else None
        for d in docs:
            e = acc.setdefault(d["doc"], {"doc": d["doc"], "hits": 0, "lines": [], "queries": [], "first": len(acc)})
            e["hits"] += 1
            line = d.get("range")
            if isinstance(line, str) and line.isdigit() and int(line) not in e["lines"]:
                e["lines"].append(int(line))
            if isinstance(query, str) and query and query not in e["queries"]:
                e["queries"].append(query)
    rows = sorted(acc.values(), key=lambda e: (-len(e["queries"]), -e["hits"], e["first"]))
    for e in rows:
        e["lines"] = sorted(e["lines"])[:FOUND_LINES_MAX]
        e["queries"] = e["queries"][:FOUND_LINES_MAX]
        e["opened"] = e["doc"] in opened
        del e["first"]
    return rows, hidden, omitted


def tool_totals(merged: MergedCallLog) -> list[dict]:
    """道具×親/判定不能ごとの累計 `{tool, role, calls, found, ms, errors, truncated}`（中身は持たない）。`found` は件数が分かった呼び出しの件数の合計。"""
    acc: dict[tuple, dict] = {}
    for r in merged.rows:
        key = (r["tool"], r.get("role") if r.get("role") in ROLES else "undetermined")
        e = acc.setdefault(key, {"tool": key[0], "role": key[1], "calls": 0, "found": 0, "ms": 0, "errors": 0, "truncated": 0})
        e["calls"] += 1
        e["found"] += _count(r.get("count"))
        e["ms"] += _count(r.get("ms"))
        e["errors"] += 1 if r.get("status") == "error" else 0
        e["truncated"] += 1 if r.get("status") == "truncated" else 0
    return [acc[k] for k in sorted(acc)]


def merge_graph_results(directory: str | os.PathLike | None, turn_id: str, merged: MergedCallLog) -> None:
    """`directory` の `graph-*.jsonl`（グラフの道具の結果）を読み、`merged.graph` に時刻の順で入れる（`role` は `merged.rows` の同じ call_id から。無ければ判定不能）。
    違うターンの行は取り込まず、同じ call_id は 1 つにする。壊れた行・読めないファイルは `merged.graph_broken` に数える。例外は投げない。
    """
    if directory is None:
        return
    directory = Path(directory)
    if directory.is_symlink():
        merged.graph_broken += 1
        return
    try:
        files = sorted(p for p in directory.iterdir() if _GRAPH_FILE_NAME_RE.match(p.name))
    except FileNotFoundError:
        return
    except OSError:
        merged.graph_broken += 1
        return
    if len(files) > MAX_FILES:
        merged.graph_broken += len(files) - MAX_FILES
        files = files[:MAX_FILES]
    roles = {r["call_id"]: r.get("role", "undetermined") for r in merged.rows}
    seen: set[str] = set()
    out: list[dict] = []
    for path in files:
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > GRAPH_BYTES_CAP + DETAIL_BYTES_CAP:
                raise OSError("not a regular file or too large")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                data = os.read(fd, GRAPH_BYTES_CAP + DETAIL_BYTES_CAP + 1)
            finally:
                os.close(fd)
            if len(data) > GRAPH_BYTES_CAP + DETAIL_BYTES_CAP:
                raise OSError("too large")
        except OSError:
            merged.graph_broken += 1
            continue
        for raw in data.split(b"\n"):
            if not raw.strip():
                continue
            try:
                row = json.loads(raw.decode("utf-8"))
            except ValueError:
                merged.graph_broken += 1
                continue
            if not (isinstance(row, dict) and isinstance(row.get("call_id"), str) and isinstance(row.get("tool"), str)
                    and row["tool"] in GRAPH_TOOLS and isinstance(row.get("ts"), (int, float))):
                merged.graph_broken += 1
                continue
            if row.get("turn") != turn_id or row["call_id"] in seen:
                continue
            seen.add(row["call_id"])
            row["role"] = roles.get(row["call_id"], "undetermined")
            out.append(row)
    out.sort(key=lambda r: (r["ts"], r["call_id"]))
    merged.graph = out
