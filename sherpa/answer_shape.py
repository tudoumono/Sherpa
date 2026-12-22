"""回答（`messages.answer`）の形: 本文・注記・調べた範囲・完了状態の分離。
`body`（AI の回答本文・注記で書き換えない）／`notices`（`[{kind, text}]`・根拠不足・未確認・時間切れ・停止・失敗・巻き戻しなど）／
`investigation_summary`（調べた範囲の器）／`completion`（complete・partial・stopped・failed）／`answer_schema`（形の版）。
`headline` は旧クライアント向けの投影（notices の文 + body）で、会話の `content`・検索・監査の書き出しはこの投影を読む。
旧形式の行（`body` が無い answer）は `headline` を body として読む（`body_of`）。
設計: docs/design/chat.md「回答の形」
新しい欄（`referenced_docs`・`impact_list`・`found_docs`・`how`）は任意で、無い回答（旧形式）は無いまま読む（空の表にしない）。
`investigation_summary` の中身は `investigation_summary.fill` が回答の事実（limits・investigation）から組み立てる。
`sherpa` 内の他モジュールは `investigation_summary`（葉）にだけ依存する。
"""
from __future__ import annotations

from . import answer_kinds, answer_sources, investigation_summary

ANSWER_SCHEMA = 2
COMPLETIONS = ("complete", "partial", "stopped", "failed")
# 注記の種類（`add_notice` に渡す kind）の閉じた語彙。利用統計は、これ以外を `other` にまとめる。
NOTICE_KINDS = (
    "originals_only",
    "coverage_write_failed", "created_files_failed", "evidence_gate", "files_discarded", "graph_degraded",
    "investigation_record_trimmed", "marp_failed", "no_sources", "recovered_error", "review_continuation",
    "sources_unverified", "stopped", "stopped_early", "unconfirmed_items", "wall_clock",
    "ledger_unfinished", "partial_followup", "truncated", "invalid_output", "answer_recovery", "review_reverted",
    "investigation_record_failed", "claims_omitted", "knowledge_off",
    "reconciliation_unverified", "reconciliation_more", "reconciliation_invalid", "scope_no_source",
    "no_tool_use",
    "ledger_retire_failed", "run_files_failed", "skills_unavailable", "resume_restarted",
    "session_unsaved", "personal_unreadable", "stats_unsaved", "ingest_incomplete", "mcp_http_unreachable",
    "context_window", "write_stage", "listing_failed", "history_withheld",
)

STOPPED_NOTICE = "利用者の操作で停止しました。停止までに回収した部分回答です。"

SHUTDOWN_STOPPED_NOTICE = "Slouch の停止で止まったため、ここまでの回答です。"


def stop_notice(stop_event) -> str:
    """止めた回答の注記。回答のワーカーの停止で立てた合図（`by_shutdown`）なら停止の文、それ以外（利用者の停止）は `STOPPED_NOTICE`。"""
    return SHUTDOWN_STOPPED_NOTICE if getattr(stop_event, "by_shutdown", False) else STOPPED_NOTICE

NO_TOOL_USE_NOTICE = "資料を調べずに答えています。"

STOPPED_EARLY_NOTICE = ("AI が途中経過を伝えたまま調査を終えたため、途中までの結果です。"
                        "「続きを調べる」を押すと続きから調べられます。")

# 封印前（`body` 未設定）の `headline` は本文そのもの。封印後の `headline` は notices + body の投影。


def body_of(answer) -> str:
    """回答の本文。旧形式の行は `headline` を本文として読む。"""
    if not isinstance(answer, dict):
        return ""
    body = answer.get("body")
    if isinstance(body, str):
        return body
    head = answer.get("headline")
    return head if isinstance(head, str) else ""


def notices_of(answer) -> list[dict]:
    """型の正しい注記（`kind`・`text` が文字列で text が空でない）だけを返す。旧形式の行・壊れた値は空リスト。"""
    items = answer.get("notices") if isinstance(answer, dict) else None
    if not isinstance(items, list):
        return []
    return [{"kind": n["kind"], "text": n["text"]} for n in items
            if isinstance(n, dict) and isinstance(n.get("kind"), str)
            and isinstance(n.get("text"), str) and n["text"].strip()]


def investigation_summary_of(answer) -> dict | None:
    """調べた範囲の器を型の正しい形（`{v, items:[{label, text}]}`）だけで返す。無い・壊れていれば None。"""
    s = answer.get("investigation_summary") if isinstance(answer, dict) else None
    if not isinstance(s, dict) or not isinstance(s.get("items"), list):
        return None
    items = [{"label": i["label"], "text": i["text"]} for i in s["items"]
             if isinstance(i, dict) and isinstance(i.get("label"), str) and isinstance(i.get("text"), str)]
    return {"v": s["v"] if isinstance(s.get("v"), int) and not isinstance(s.get("v"), bool) else 1,
            "items": items}


HOW_MODES = answer_kinds.names("button")
IMPACT_ROLES = ("origin", "affected")
IMPACT_STATES = ("candidate", "inspected", "used", "unmapped")


def _is_count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def count_of(answer, key: str) -> int:
    """件数の欄（`referenced_docs_more` など）。正の整数以外は 0。"""
    v = answer.get(key) if isinstance(answer, dict) else None
    return v if _is_count(v) else 0


def _is_line(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def referenced_docs_of(answer) -> list[dict]:
    """参照した資料 `[{path, ranges:[[開始行, 終了行]], unopened, ranges_more?, mentioned_only?}]` を型の正しい形だけで返す。`unopened` は読み取り道具でしか読めない資料で開いた記録が無いもの・`ranges_more` は範囲の上限で省いた個数・`mentioned_only` は本文に名前が出ただけで「参照した資料:」の記載が無い資料。無い・壊れていれば空リスト。"""
    rows = answer.get("referenced_docs") if isinstance(answer, dict) else None
    if not isinstance(rows, list):
        return []
    out = []
    for r in rows:
        if not (isinstance(r, dict) and isinstance(r.get("path"), str) and r["path"].strip()):
            continue
        ranges = [[x[0], x[1]] for x in (r.get("ranges") if isinstance(r.get("ranges"), list) else [])
                  if isinstance(x, (list, tuple)) and len(x) == 2 and _is_line(x[0]) and _is_line(x[1]) and x[1] >= x[0]]
        row = {"path": r["path"], "ranges": ranges, "unopened": r.get("unopened") is True}
        if _is_count(r.get("ranges_more")):
            row["ranges_more"] = r["ranges_more"]
        if r.get("mentioned_only") is True:
            row["mentioned_only"] = True
        out.append(row)
    return out


def impact_list_of(answer) -> dict | None:
    """影響一覧 `{v, traced, rows:[{name, path, role, state, reason}], reasons:[文], more}` を型の正しい形だけで返す。無い・壊れていれば None（空の表や「影響なし」に変えない）。`traced` が False は「影響をたどっていません」。"""
    s = answer.get("impact_list") if isinstance(answer, dict) else None
    if not isinstance(s, dict) or not isinstance(s.get("traced"), bool):
        return None
    rows = []
    for r in (s.get("rows") if isinstance(s.get("rows"), list) else []):
        if isinstance(r, dict) and isinstance(r.get("name"), str) and r["name"].strip() and r.get("state") in IMPACT_STATES:
            rows.append({"name": r["name"], "path": r["path"] if isinstance(r.get("path"), str) else "",
                         "role": r["role"] if r.get("role") in IMPACT_ROLES else "affected",
                         "state": r["state"], "reason": r["reason"] if isinstance(r.get("reason"), str) else ""})
    reasons = [x for x in (s.get("reasons") if isinstance(s.get("reasons"), list) else []) if isinstance(x, str) and x.strip()]
    return {"v": s["v"] if _is_count(s.get("v")) else 1, "traced": s["traced"], "rows": rows,
            "reasons": reasons, "more": s["more"] if _is_count(s.get("more")) else 0}


def found_docs_of(answer) -> list[dict]:
    """ほかに見つかった資料（読み取り機能で開いた記録なし）`[{path}]` を型の正しい形だけで返す。省いた件数は `found_docs_more`。"""
    rows = answer.get("found_docs") if isinstance(answer, dict) else None
    if not isinstance(rows, list):
        return []
    return [{"path": r["path"]} for r in rows
            if isinstance(r, dict) and isinstance(r.get("path"), str) and r["path"].strip()]


def how_of(answer) -> dict | None:
    """調べ方の表示 `{mode: investigate|author, doc_focus}`。無い・壊れていれば None（古い回答は `lens` で読む）。"""
    h = answer.get("how") if isinstance(answer, dict) else None
    if not isinstance(h, dict) or h.get("mode") not in HOW_MODES:
        return None
    return {"mode": h["mode"], "doc_focus": h.get("doc_focus") is True}


INTERNAL_ANSWER_KEYS = ("citations",)  # 会話の持ち主だけの内部の欄（DB には残し、回答のイベント・履歴の応答・共有には出さない）


def drop_internal_answer(m: dict) -> dict:
    """回答のイベントと履歴の応答に出典の分類を付けて内部の欄を外す。"""
    a = m.get("answer") if isinstance(m, dict) else None
    if not isinstance(a, dict):
        return m
    rows = answer_sources.source_rows(a)
    if not rows and not any(k in a for k in INTERNAL_ANSWER_KEYS):
        return m
    out = {k: v for k, v in a.items() if k not in INTERNAL_ANSWER_KEYS}
    if rows:
        out["source_rows"] = rows
        cit = a.get("citations")
        if isinstance(cit, dict):
            if cit.get("docs_more") or cit.get("marks_more"):
                out["source_rows_incomplete"] = True
            if isinstance(cit.get("extra_sources"), list):
                out["sources"] = [*(a.get("sources") or []), *cit["extra_sources"]]
    return {**m, "answer": out}


NEW_SHAPE_KEYS = ("referenced_docs", "referenced_docs_hidden", "referenced_docs_more", "impact_list", "found_docs",
                   "found_docs_hidden", "found_docs_more", "how")


def safe_new_fields(answer) -> dict:
    """新しい欄を型の正しい形だけで返す（資料の名前・パスは出す。守るのは本文の中身）。主の配列が無くても正の件数の欄は写す。"""
    if not isinstance(answer, dict):
        return {}
    out: dict = {}
    for key, rows_of in (("referenced_docs", referenced_docs_of), ("found_docs", found_docs_of)):
        rows = rows_of(answer)
        if isinstance(answer.get(key), list):
            out[key] = rows
        for suffix in ("_hidden", "_more"):
            n = count_of(answer, key + suffix)
            if n:
                out[key + suffix] = n
    il = impact_list_of(answer)
    if il is not None:
        out["impact_list"] = il
        hidden = count_of(answer.get("impact_list"), "hidden")
        if hidden:
            out["impact_list"]["hidden"] = hidden
    how = how_of(answer)
    if how is not None:
        out["how"] = how
    return out


def project_headline(notices: list[dict], body: str) -> str:
    """notices の文を本文の前に並べた旧クライアント向けの文字列。"""
    parts = [n["text"].strip() for n in notices]
    if body and body.strip():
        parts.append(body)
    return "\n\n".join(parts)


def add_notice(env: dict, kind: str, text: str) -> None:
    """注記を足す（同じ kind と文は 1 件）。本文は書き換えない。封印済みなら headline も投影し直す。"""
    text = (text or "").strip()
    if not text:
        return
    items = env.setdefault("notices", [])
    if any(n.get("kind") == kind and n.get("text") == text for n in items):
        return
    items.append({"kind": kind, "text": text})
    if isinstance(env.get("body"), str):
        env["headline"] = project_headline(notices_of(env), env["body"])


def set_body(env: dict, text: str) -> None:
    """本文を置き換える（本文が AI の回答でない定型文のとき・封印済みなら headline も投影し直す）。"""
    if isinstance(env.get("body"), str):
        env["body"] = text
        env["headline"] = project_headline(notices_of(env), text)
    else:
        env["headline"] = text


def seal(env: dict) -> dict:
    """本文・注記・調べた範囲（`investigation_summary.fill`）・版を確定し、headline を投影にする。何度呼んでも同じ結果（封印後の注記追加は `add_notice` が投影し直す）。"""
    body = env["body"] if isinstance(env.get("body"), str) else (env.get("headline") or "")
    env["body"] = body
    env["notices"] = notices_of(env)
    env["answer_schema"] = ANSWER_SCHEMA
    if any(k in env for k in NEW_SHAPE_KEYS):
        safe = safe_new_fields(env)
        for k in NEW_SHAPE_KEYS:
            env.pop(k, None)
        env.update(safe)
    investigation_summary.fill(env)
    env["headline"] = project_headline(env["notices"], body)
    return env
