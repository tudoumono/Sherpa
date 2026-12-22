"""ソース候補の有無と、今回の読み取り記録を分けて示す。"""
from ... import investigation_state, scope, tool_call_log
from ...ingest import importance, text_kind


def _source(path, sp):
    return (isinstance(path, str) and scope.in_scope(path, sp)
            and not text_kind.is_sensitive_doc_id(path)
            and not importance.is_importance_control_path(path)
            and investigation_state.evidence_kind_of_doc(path) == "source")


def _records(st, sp):
    log = st.call_log
    opened = found = failed = False
    for row in log.rows if log is not None else ():
        tool = row.get("tool")
        if tool not in tool_call_log.FOUND_TOOLS and tool not in tool_call_log.OPEN_TOOLS:
            continue
        if not any(isinstance(d, dict) and _source(d.get("doc"), sp) for d in row.get("docs") or ()):
            continue
        if row.get("status") == "error":
            failed |= tool in tool_call_log.OPEN_TOOLS
        elif row.get("status") in ("ok", "truncated"):
            found |= tool in tool_call_log.FOUND_TOOLS
            opened |= tool in tool_call_log.OPEN_TOOLS
    return opened or any(_source(d, sp) for d in st._mcp_read_docs), found, failed


def source_observed(st, sp):
    if st._layer == "docs":
        return False
    opened, found, _ = _records(st, sp)
    return opened or found


def evidence_notice(st, sp):
    """読み取りの成功だけで個々の主張の根拠にはしない。"""
    if st._layer == "docs":
        return ""
    opened, found, failed = _records(st, sp)
    if opened:
        return "今回の調査でソースを開いた記録はありますが、該当する記述の根拠には挙がっていません。"
    if failed:
        return "ソースの読み取りに失敗した記録があり、開けた記録は確認できません。"
    if found:
        return "検索でソースが見つかりましたが、開いた記録は確認できません。"
    if st._scope_source_state != "present":
        return "選んだ範囲にソースがあるか確認できませんでした。"
    return "選んだ範囲にソースの候補がありますが、開いた記録は確認できません。"
