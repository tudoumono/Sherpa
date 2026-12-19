"""所有者の質問・回答と調査台帳を一つの Markdown にまとめる。"""
from __future__ import annotations

import copy
import re

from . import answer_kinds, answer_shape, investigation_record_render, path_rules, scope, scope_sel
from .ingest import importance, text_kind
from .parts.read.kb_tools import base as tools_base

_GROUPS = ("回答の根拠", "その他の参考資料", "検索で見つかっただけ", "読み取れなかった資料")
_AUTH = re.compile(r"(?i)\b(?:bearer|basic)\s+\S+|(?:https?|postgres(?:ql)?)://[^/\s@]+@")
_ARGUMENT = re.compile(
    r"""(?i)(?:--[\w-]*(?:password|passwd|secret|token|api[_-]?key|cookie|authorization)[ \t]+"""
    r"""|\|[ \t]*(?:[\w-]*(?:password|passwd|secret|token|api[_-]?key|cookie|authorization)|パスワード|APIキー)[ \t]*\|[ \t]*)"""
    r"""(?:"[^"\n]*"|'[^'\n]*'|[^\n|]+)""")
_SECRET = re.compile(
    r"""(?i)(?<![\w-])(?:[\w-]*(?:password|passwd|secret|token|api[_-]?key|cookie|authorization)|パスワード|APIキー)["']?\s*[:=：]\s*"""
    r"""(?:"[^"\n]*"|'[^'\n]*'|[^\n|]+)""")


_SECRET_COLUMN = re.compile(
    r"(?i)(?:password|passwd|secret|token|api[_ -]?key|cookie|authorization|パスワード|APIキー)$")


def _redact_text(text):
    lines = text.splitlines(keepends=True)
    secret_table = False
    for i, line in enumerate(lines):
        if "|" not in line:
            secret_table = False
            continue
        if i + 1 < len(lines) and "|" in lines[i + 1] and re.fullmatch(r"[\s:|\-]+", lines[i + 1]):
            cells = line.strip().removeprefix("|").removesuffix("|").split("|")
            secret_table = any(_SECRET_COLUMN.search(col.strip(" *\t" + chr(96))) for col in cells)
        elif secret_table and not re.fullmatch(r"[\s:|\-]+", line):
            # 空セルやエスケープで列がずれても秘密値を残さない。
            lines[i] = "[REDACTED]\n"
    text = _ARGUMENT.sub("[REDACTED]", "".join(lines))
    return tools_base._redact(_SECRET.sub("[REDACTED]", _AUTH.sub("[REDACTED]", text)))


def _dict(value):
    return value if isinstance(value, dict) else {}


def _rows(values):
    return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []


def _field(name, value):
    return f"- {name}: {value if value is not None and value != '' else '未記録'}"


def _record_paths(record):
    detail = _dict(record.get("detail"))
    calls = _dict(detail.get("calls"))
    for row in _rows(calls.get("found")):
        yield row.get("doc")
    for call in _rows(calls.get("route")):
        for doc in _rows(call.get("docs")):
            yield doc.get("doc")
    for entries in _dict(detail.get("coverage")).values():
        for entry in _rows(entries):
            yield entry.get("doc")
    for item in _dict(record.get("items")).values():
        for ev in _rows(_dict(item).get("evidence")):
            yield ev.get("path")


def _visible(path, rules, selection):
    try:
        normalized = path_rules.normalize_path(path)
    except path_rules.PathRulesError:
        return False
    return (not text_kind.is_sensitive_doc_id(normalized)
            and not importance.is_importance_control_path(normalized)
            and not rules.excluded(normalized) and not rules.derived_of_excluded(normalized)
            and (selection is None or scope.in_scope(normalized, selection)))


def _sources(rows, answer, hidden):
    citations = _dict(answer.get("citations"))
    sources = _rows(citations.get("extra_sources")) + _rows(answer.get("sources"))
    stamps = {s["doc_id"]: s for s in sources if isinstance(s.get("doc_id"), str)}
    groups = {key: [] for key in _GROUPS}
    for row in rows:
        path = row.get("path")
        if not path or path in hidden:
            continue
        stamp = stamps.get(path, {})
        parts = [path, *(row.get("positions") or []), row.get("reason")]
        if stamp.get("modified_at"):
            parts.append(f"原本更新日時 {stamp['modified_at']}")
        groups.setdefault(row.get("group") or "記録不足", []).append("　".join(str(p) for p in parts if p))
    lines = ["", "## 出典", "", "保存された記録から確認できた資料です。記載のない位置や更新日時は不明です。"]
    if citations.get("record_complete") is not True:
        lines.append("取得記録の完全性は確認できません。記録のない資料の利用状況は不明です。")
    for name, count in (("取得記録", citations.get("docs_more")), ("参照資料", answer.get("referenced_docs_more")),
                        ("検索結果", answer.get("found_docs_more")), ("非表示の検索結果", answer.get("found_docs_hidden")),
                        ("確認できなかった資料", answer.get("sources_unverified_more"))):
        if type(count) is int and count > 0:
            lines.append(f"- {name}の一覧で {count} 件を省略")
    for group, docs in groups.items():
        lines.extend(["", f"### {group}（{len(docs)} 件）", ""])
        lines.extend(f"- {doc}" for doc in docs)
    return lines


def _execution(turn, answer):
    lines = ["", "## 実行経過", ""]
    for i, node in enumerate(_rows(turn.get("trace")), 1):
        parts = [node.get("label"), node.get("status")]
        omitted = _dict(node.get("metrics")).get("omitted_count")
        if omitted:
            parts.append(f"{omitted} 件を集約")
        lines.append(f"{i}. " + "　".join(s for s in parts if isinstance(s, str)))
    if not turn.get("trace"):
        lines.append("実行経過の記録なし")
    agents = _rows(_dict(answer.get("activity")).get("agents"))
    usage = _dict(answer.get("usage"))
    lines.extend(["", "## 実行情報", ""])
    for key, name in (("input_tokens", "入力トークン"), ("cached_input_tokens", "キャッシュ入力"),
                      ("cache_write_tokens", "キャッシュ書き込み"), ("output_tokens", "出力トークン"),
                      ("reasoning_output_tokens", "推論トークン")):
        amounts = [_dict(a.get("tokens")).get(key) for a in agents]
        lines.append(_field(name, sum(amounts) if amounts and all(type(n) is int for n in amounts) else usage.get(key)))
    counts = [a.get("compactions") for a in agents]
    compactions = sum(map(len, counts)) if counts and all(isinstance(c, list) for c in counts) else None
    lines.append(_field("コンテキスト圧縮回数", compactions))
    lines.append(_field("終了状態", answer.get("completion")))
    lines.append(_field("終了理由", answer.get("stop_kind") or answer.get("agentic_failure")))
    if answer.get("codex_error_code"):
        lines.append(_field("エラー", answer["codex_error_code"]))
    return lines


def _omit_hidden(record, hidden):
    if not hidden:
        return record
    cleaned = copy.deepcopy(record)
    detail = _dict(cleaned.get("detail"))
    calls = _dict(detail.get("calls"))
    calls["found"] = [r for r in _rows(calls.get("found")) if r.get("doc") not in hidden]
    for call in _rows(calls.get("route")):
        docs = _rows(call.get("docs"))
        shown = [d for d in docs if d.get("doc") not in hidden]
        if len(shown) != len(docs):
            safe = {k: call[k] for k in ("tool", "status", "exception_code", "elapsed_ms") if k in call}
            call.clear()
            call.update(safe, docs=shown, docs_hidden=len(docs) - len(shown), detail_dropped=True)
    for key, rows in _dict(detail.get("coverage")).items():
        if isinstance(rows, list):
            detail["coverage"][key] = [d for d in rows if _dict(d).get("doc") not in hidden]
    for item in _dict(cleaned.get("items")).values():
        if isinstance(item, dict) and "evidence" in item:
            item["evidence"] = [e for e in _rows(item["evidence"]) if e.get("path") not in hidden]
    return cleaned


def turn_markdown(record, turn, rows, rules):
    """依頼時点の保存値と今の除外設定を使う。原本や接続設定は読み直さない。"""
    answer = _dict(turn.get("answer"))
    sm = _dict(answer.get("scope"))
    selection = rules.extend_scope(scope_sel.from_meta(sm)) if sm else None
    paths = [r.get("path") for r in rows if not r.get("anonymous")] + list(_record_paths(record))
    hidden = {p for p in paths if isinstance(p, str) and p and not _visible(p, rules, selection)}
    method = _dict(answer.get("method"))
    usage = _dict(answer.get("usage"))
    lens = answer.get("lens") or turn.get("lens")
    web = sm.get("web_search", answer.get("web_search"))
    selected = {"all": "全体", "none": "未選択"}.get(sm.get("source"))
    if not selected:
        selected = "、".join(scope_sel.normalize(sm.get("scope_paths")))
    lines = ["# 調査の記録", "", "## 基本情報", "",
             _field("会話ID", turn.get("conversation_id")), _field("回答ID", turn.get("id")),
             _field("会話タイトル", turn.get("title")), _field("質問日時", turn.get("question_at")),
             _field("回答日時", turn.get("created_at")), _field("所要時間 (ms)", answer.get("duration_ms")),
             _field("Slouch バージョン", _dict(answer.get("activity")).get("app_version") or answer.get("version")),
             _field("調べ方", method.get("label")), _field("モデル", usage.get("model") or method.get("model")),
             _field("接続先", method.get("provider") or usage.get("provider")),
             _field("やりたいこと", answer_kinds.kind(lens).label or lens),
             _field("資料フォルダ", sm.get("world") or turn.get("world")), _field("検索範囲", selected),
             _field("Web検索", ("オン" if web else "オフ") if isinstance(web, bool) else None),
             "", "## 質問", "", turn.get("question") or "質問の記録なし",
             "", "## 回答", "", turn.get("content") or answer_shape.body_of(answer) or "回答の記録なし"]
    if turn.get("personal"):
        lines.extend(["", "- 個人資料または個人領域を使用"])
    for file in _rows(answer.get("created_files")):
        lines.append(_field("作成したファイル", file.get("name")))
    for src in _rows(answer.get("personal_sources")):
        if _visible(src.get("doc_id"), path_rules.EMPTY, None):
            lines.append(_field("個人資料", src["doc_id"]))
    lines += _sources(rows, answer, hidden)
    lines += _execution(turn, answer)
    detail = _dict(record.get("detail"))
    lines += ["", "## 調査内容", ""]
    if not detail.get("calls"):
        lines.append("道具の呼び出しの詳細は記録されていません。")
    if record.get("truncated"):
        note = investigation_record_render.describe_dropped(detail.get("dropped"))
        lines[1:1] = ["", note or "一部の記録が省略されています。"]
    lines.append(investigation_record_render.render_markdown(_omit_hidden(record, hidden)).partition("\n")[2])
    md = "\n".join(lines)
    if hidden:
        for path in sorted(hidden, key=len, reverse=True):
            md = md.replace(path, "（非表示）").replace(path.replace("|", "\\|"), "（非表示）")
        md += "\n範囲外または表示できない資料の情報を省略しています。\n"
    return _redact_text(md)
