"""共有用の写しに残す回答を許可した項目だけで再構築する。"""
from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

from ... import answer_kinds, answer_shape
from ... import stop_kind as stop_kind_mod
from ..usage_agg import vocab
from . import read

# sanitized share snapshot（個人部分を除いた共有）: allowlist 再構築＋ターンごとの個人フラグで作る。個人ターン（messages.personal）は Q/A とも伏字。
_REDACTED_TEXT = "（個人ファイルを参照した回答のため、共有では非表示にしています）"
# ファイルを作成したターンは作成物（個人の作業領域）を含み得るため伏せる。理由が個人ファイルの参照とは別なので文言を分ける。
_REDACTED_FILES_TEXT = "（ファイルを作成した回答のため、共有では非表示にしています）"
_REDACTED_TEXTS = (_REDACTED_TEXT, _REDACTED_FILES_TEXT)
_SANITIZED_TITLE = "共有用（サニタイズ済み会話）"
_SHARE_SAFE_LENS = answer_kinds.names(
    "shareable", order=("investigate", "qa", "impact", "troubleshoot", "chat", "clarify", "author"))


# 項目名（AI が書いた自由な文を含む）は共有の複製に載せず、件数だけにする。
_SHARE_COUNT_ONLY_LABELS = ("確認できなかった項目", "壊れていた項目")


def _share_summary(summary: dict) -> dict:
    """調べた範囲を共有向けにする。確認できなかった項目・壊れた項目は名前を出さず件数だけ。"""
    import re
    items, counts = [], {}
    for it in summary["items"]:
        label, text = it["label"], it["text"]
        if label not in _SHARE_COUNT_ONLY_LABELS:
            items.append(it)
            continue
        m = re.match(r"^(?:ほか |名前を表示できない項目 )?(\d+) 件", text)
        if label == "壊れていた項目":
            n = int(m.group(1)) if m else 1
        elif m and text.startswith(("ほか ", "名前を表示できない項目 ")):
            n = int(m.group(1))
        else:
            n = 1
        counts[label] = counts.get(label, 0) + n
    for label, n in counts.items():
        items.append({"label": label, "text": f"{n} 件（項目名は共有では表示しません）"})
    return {"v": summary["v"], "items": items}


def _share_sources_unverified(answer: dict) -> dict:
    """確認できなかった資料を共有向けに写す。型の正しい行だけ写し、それ以外は件数に回す。"""
    rows = answer.get("sources_unverified")
    if not isinstance(rows, list):
        return {}
    kept, hidden = [], 0
    for r in rows:
        if isinstance(r, dict) and isinstance(r.get("path"), str) and isinstance(r.get("reason"), str):
            kept.append({"path": r["path"], "reason": r["reason"]})
        else:
            hidden += 1
    for key in ("sources_unverified_hidden",):
        v = answer.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            hidden += v
    out: dict = {"sources_unverified": kept}
    if hidden:
        out["sources_unverified_hidden"] = hidden
    more = answer.get("sources_unverified_more")
    if isinstance(more, int) and not isinstance(more, bool) and more > 0:
        out["sources_unverified_more"] = more
    return out


def _safe_download_url(url, doc_id, world) -> str | None:
    """出典の原本ダウンロードリンクを、`/documents/download?world=…&rel=<doc_id>` の形に限って通す（それ以外の URL・別資料を指すリンクは落とす）。取得側のエンドポイントが利用者ごとに権限・秘匿を再判定する。リンクの world は回答の `scope.world` と一致するものだけ（別の資料フォルダの文書を指すリンク・world 不明は落とす）。"""
    if not isinstance(url, str) or not isinstance(doc_id, str) or not isinstance(world, str) or not world:
        return None
    parts = urlsplit(url)
    if parts.scheme or parts.netloc or parts.path != "/documents/download":
        return None
    q = parse_qs(parts.query, keep_blank_values=True)
    if set(q) - {"world", "rel"} or q.get("rel") != [doc_id] or q.get("world") != [world]:
        return None
    return url


_RETRY_LABEL_MAX = 200


def _safe_retry_hint(h) -> dict | None:
    """続きのボタン 1 件（`chat_finalize._retry_hints`／resume が作る既知の 4 種）を、種類ごとの既知の形だけで再構築する。形が合わなければ None（古い回答の深さの案内も）。"""
    if not isinstance(h, dict) or not isinstance(h.get("label"), str) or not h["label"].strip():
        return None
    kind, act = h.get("kind"), h.get("action")
    if not isinstance(act, dict):
        return None
    if kind == "scope" and act == {"scope_all": True}:
        action = {"scope_all": True}
    elif kind == "layer" and set(act) == {"layer"} and act["layer"] in ("both", "docs", "code"):
        action = {"layer": act["layer"]}
    elif (kind == "tools" and set(act) == {"tools"} and isinstance(act["tools"], dict)
          and all(isinstance(k, str) and isinstance(v, bool) for k, v in act["tools"].items())):
        action = {"tools": dict(act["tools"])}
    elif kind == "resume" and act == {"message": "続きを調べて"}:
        action = {"message": "続きを調べて"}
    else:
        return None
    return {"kind": kind, "label": h["label"][:_RETRY_LABEL_MAX], "action": action}


# 打ち切りの旗（利用統計の 12 項目＋調べた範囲の組み立てが読む 3 項目）。値は非負整数か真偽だけ通す。
_SHARE_LIMIT_KEYS = frozenset(vocab._USAGE_LIMIT_INT_FIELDS + vocab._USAGE_LIMIT_BOOL_FIELDS
                              + ("wall_clock_hit", "ledger_incomplete", "claims_unmatched"))


def _safe_share_limits(limits) -> dict | None:
    if not isinstance(limits, dict):
        return None
    out = {k: v for k, v in limits.items()
           if k in _SHARE_LIMIT_KEYS and (isinstance(v, bool) or (isinstance(v, int) and v >= 0))}
    return out or None


def _safe_created_files(files) -> list[dict] | None:
    """作成したファイルは名前だけ残す（中身・ダウンロードリンクは出さない）。"""
    if not isinstance(files, list):
        return None
    out = [{"name": f["name"]} for f in files
           if isinstance(f, dict) and isinstance(f.get("name"), str) and f["name"]]
    return out or None


def _redaction_text(answer) -> str:
    """個人由来のターンを伏せるときの文言。個人ファイルの参照が無く、ファイルの作成だけが理由のターンは専用の文言にする。"""
    if (isinstance(answer, dict) and answer.get("codex_wrote_files")
            and not (answer.get("personal_sources") or answer.get("_personal_facts"))):
        return _REDACTED_FILES_TEXT
    return _REDACTED_TEXT


def _safe_share_answer(answer):
    """非個人ターンの answer を allowlist で再構築する（未知キー・個人由来・route/trace を持ち込まない）。共有できるのは KB 由来の headline/data/summary/scope と、個人ヒットを除いた sources のみ。
    確認カード（lens=clarify）は `{"lens":"clarify"}` の最小形だけを返す。`_SHARE_SAFE_LENS` に clarify を含めるのは、複製する `messages.lens` を NULL に落とさないため。
    """
    if not isinstance(answer, dict):
        return None
    if answer.get("lens") == "clarify":
        return {"lens": "clarify"}
    out = {}
    if isinstance(answer.get("headline"), str):
        out["headline"] = answer["headline"]
    # 本文・注記・完了状態・調べた範囲は型を確かめて写す（旧形式の行は headline だけが残る）。
    if isinstance(answer.get("body"), str):
        out["body"] = answer["body"]
        out["notices"] = answer_shape.notices_of(answer)
    if answer.get("completion") in answer_shape.COMPLETIONS:
        out["completion"] = answer["completion"]
    if isinstance(answer.get("answer_schema"), int) and not isinstance(answer["answer_schema"], bool):
        out["answer_schema"] = answer["answer_schema"]
    summary = answer_shape.investigation_summary_of(answer)
    if summary is not None:
        out["investigation_summary"] = _share_summary(summary)
    unverified = _share_sources_unverified(answer)
    out.update(unverified)
    out.update(read._share_new_shape_fields(answer))
    if answer.get("lens") in _SHARE_SAFE_LENS:
        out["lens"] = answer["lens"]
    srcs = answer.get("sources")
    if isinstance(srcs, list):  # 共有 KB citation のみ（個人ヒット除去＋既知キーだけ）。
        non_personal = [s for s in srcs if isinstance(s, dict) and s.get("source") != "個人ファイル内ヒット"]
        # 重要度設定ファイル自体は共有 snapshot の出典にも出さない（`_strip_shared_message` と共有する実装）。
        importance_filtered = read._filter_importance_from_citations(non_personal)
        out["sources"] = [{k: s[k] for k in ("doc_id", "quote", "source", "title", "path") if k in s}
                          for s in importance_filtered]
        for row, src in zip(out["sources"], importance_filtered):  # 世代（トップフォルダ）と原本の更新時刻は文字列のときだけ通す
            for k in ("generation", "modified_at", "note"):  # note＝範囲の外の注記
                if isinstance(src.get(k), str) and src[k]:
                    row[k] = src[k]
        for row, src in zip(out["sources"], importance_filtered):
            url = _safe_download_url(src.get("download_url"), src.get("doc_id"),
                                      (answer.get("scope") or {}).get("world") if isinstance(answer.get("scope"), dict) else None)
            if url:
                row["download_url"] = url
    # 出典の2区分表示（根拠/参考）に使う doc_id 集合。実際に残った `out["sources"]` の doc_id 集合と必ず交差させる。
    sv = answer.get("sources_verified")
    if isinstance(sv, list):
        out["sources_verified"] = read._intersect_sources_verified(sv, out.get("sources", []))
    # 停止／途中・続きのボタン・打ち切り・作成したファイル（名前のみ）は既知の安全な形だけ写す。
    if answer.get("codex_stopped_early") is True:
        out["codex_stopped_early"] = True
    if answer.get("stop_kind") in stop_kind_mod.STOP_KINDS:
        out["stop_kind"] = answer["stop_kind"]
    if isinstance(answer.get("retry_hints"), list):
        hints = [h for h in (_safe_retry_hint(x) for x in answer["retry_hints"]) if h is not None]
        if hints:
            out["retry_hints"] = hints
    limits = _safe_share_limits(answer.get("limits"))
    if limits is not None:
        out["limits"] = limits
    created = _safe_created_files(answer.get("created_files"))
    if created is not None:
        out["created_files"] = created
    if isinstance(answer.get("summary"), dict):
        out["summary"] = answer["summary"]
    if answer.get("data") is not None:  # 非個人ターンの影響カード等（KB 由来）。
        data = answer["data"]
        # `data.citations[].doc_id`・Evidence Packet の `source_path`/`matched_doc_ids` からも重要度設定ファイルを除外する。
        out["data"] = read._redact_importance_from_answer_data(data) if isinstance(data, dict) else data
    if isinstance(answer.get("scope"), dict):
        out["scope"] = answer["scope"]
    return out
