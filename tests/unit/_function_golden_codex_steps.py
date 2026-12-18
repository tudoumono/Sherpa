"""回答の実行の流れの固定のケースが使う、偽の codex に流す行と台帳の部品（中身は架空の名前・本文）。"""
from __future__ import annotations

import json

import _function_golden_codex_turn as H

DOC_SPEC = "4期/02_設計/01_基本設計/請求機能設計書.md"
DOC_TAX = "4期/02_設計/01_基本設計/税計算仕様書.md"
DOC_STD = "4期/01_標準/設計標準.md"
SRC_BILL = "4期/03_開発/01_ソース/BILLGEN.cbl"
SRC_TAX = "4期/03_開発/01_ソース/TAXCALC.cbl"
JCL = "4期/03_開発/01_ソース/NIGHTLY.jcl"


def item(etype: str, **it) -> dict:
    return {"type": etype, "item": it}


def msg(text, id="m1", etype="item.completed") -> dict:
    return item(etype, id=id, type="agent_message", text=text)


def cmd(command="ls", id="c1", status="completed", exit_code=0, etype="item.completed") -> dict:
    it = {"id": id, "type": "command_execution", "command": command, "status": status}
    if exit_code is not None:
        it["exit_code"] = exit_code
    return {"type": etype, "item": it}


def mcp(tool, args=None, id="t1", status="completed", etype="item.completed", result=None, is_error=False,
        **extra) -> dict:
    it = {"id": id, "type": "mcp_tool_call", "tool": tool, "status": status,
          "arguments": {} if args is None else args, **extra}
    if result is not None:
        it["result"] = {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
        if is_error:
            it["result"]["isError"] = True
    if id is None:
        del it["id"]
    return {"type": etype, "item": it}


def thread(tid="th-1") -> dict:
    return {"type": "thread.started", "thread_id": tid}


def usage(inp=120, cached=20, out=30, reasoning=5) -> dict:
    return {"type": "turn.completed", "usage": {"input_tokens": inp, "cached_input_tokens": cached,
                                                "output_tokens": out, "reasoning_output_tokens": reasoning}}


def claim(cid="c1", status="confirmed", text="締めは月末に動く。", refs=(SRC_BILL,), kinds=("source",), reason="",
          reason_code="", item_ids=None) -> dict:
    out = {"id": cid, "status": status, "text": text, "evidence_refs": list(refs), "reason": reason,
           "reason_code": reason_code, "evidence_kinds": list(kinds)}
    if item_ids is not None:
        out["item_ids"] = list(item_ids)
    return out


def recon(item_name="締め日", verdict="match", spec_ref=f"{DOC_SPEC}:3", source_ref=f"{SRC_BILL}:10") -> dict:
    return {"item": item_name, "spec_text": "月末に締める", "spec_ref": spec_ref, "source_text": "月末で締める",
            "source_ref": source_ref, "verdict": verdict}


def final(answer, status="final", claims=None, reconciliation=None, next_step=None) -> str:
    """出力スキーマ v2 の最終出力（照らし合わせを渡したときだけ 5 キー）。"""
    out = {"status": status, "answer": answer, "next_step": next_step, "claims": list(claims or [])}
    if reconciliation is not None:
        out["reconciliation"] = list(reconciliation)
    return json.dumps(out, ensure_ascii=False)


def final1(answer, status="final", next_step=None) -> str:
    """出力スキーマ v1 の最終出力（3 キー）。"""
    return json.dumps({"status": status, "answer": answer, "next_step": next_step}, ensure_ascii=False)


def refs_block(*docs) -> str:
    return "\n\n参照した資料:\n" + "\n".join(f"- {d}" for d in docs)


def manifest(*ids, kind="list") -> dict:
    return {"question_kind": kind, "created_at": "2026-11-01T00:00:00Z", "items": list(ids)}


def ledger_item(i, status="pending", reason="", evidence=None, owner="parent") -> dict:
    return {"id": i, "kind": "row", "subject": f"確かめる項目 {i}", "required_checks": ["source"],
            "evidence": list(evidence or []), "status": status, "reason": reason, "owner": owner}


EVIDENCE = [{"kind": "source", "path": SRC_BILL, "line": 12}]


def ok_item(i) -> dict:
    return ledger_item(i, "source_confirmed", evidence=EVIDENCE)


def review(verdict="mostly_answered", extras=(), added=(), ts=1.0, terminal_count=1) -> dict:
    return {"purpose": "依頼の目的を確かめた", "perspectives": ["締めの流れ"], "summary": "ここまでの要約",
            "added_items": list(added), "removed_items": [], "verdict": verdict,
            "extra_perspectives": list(extras), "ts": ts, "terminal_count": terminal_count}


def complete_ledger(ids=("a",), **review_kw) -> dict:
    return {"manifest": manifest(*ids), "items": {i: ok_item(i) for i in ids}, "reviews": [review(**review_kw)]}


def open_ledger(ids=("a",)) -> dict:
    return {"manifest": manifest(*ids), "items": {i: ledger_item(i) for i in ids}}


def case(*turns, **opts):
    return lambda tmp: H.run(tmp, list(turns), opts)


def turn(*steps, **spec):
    return {"steps": list(steps), **spec}


def step(*lines, **kw):
    return {"lines": list(lines), **kw}


_TURN_KEYS = ("message", "lens", "conversation_id", "codex_session_id", "scope_meta", "sources", "personal",
              "personal_facts", "history", "doc_focus", "stop_after", "close_after", "settings", "personal_only",
              "usage_prev_total", "uid")


def one(*lines, step_kw=None, **opts):
    """1 ターン・1 回の起動のケース（`opts` のうちターンの指定はターンへ渡す）。"""
    spec = {k: opts.pop(k) for k in list(opts) if k in _TURN_KEYS}
    return case(turn(step(*lines, **(step_kw or {})), **spec), **opts)


ANSWER = "締めは月末の夜間に動き、請求の明細を確定させます。"
GOOD = ANSWER + refs_block(SRC_BILL, DOC_SPEC)
CID = 7
