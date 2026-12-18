"""Sherpa の道具（MCP サーバ『sherpa』）の名前の書き方。
Codex(Ollama) ではモデルに見える名前が `mcp__sherpa.<名前>`、Codex(OpenAI) では素の名前。依頼文・AGENTS.md・スキル・道具の説明の
名前は、すべてここの `tool_ref`／`qualify_tool_names` で書く。
守ること: 道具を足したら `PUBLISHED_TOOLS` にも足す（試験が公開する道具の全部と照らす）。
"""
from __future__ import annotations

import re

MCP_ENV = "SHERPA_MCP_TOOL_PREFIXED"
PREFIX = "mcp__sherpa."

PUBLISHED_TOOLS = (
    "list_docs", "folder_tree", "name_lookup", "ripgrep_search", "es_search", "glob_search", "doc_outline",
    "read_doc", "read_around", "compare_documents", "file_head", "xlsx_sheets", "xlsx_range", "docx_paragraphs",
    "pptx_slides", "pdf_pages", "pdf_bookmarks", "pdf_thumbnails", "pdf_page_image", "pdf_page_ocr",
    "graph_neighbors", "graph_resolve", "graph_impact", "ask_user", "personal_search", "personal_read",
)
_BARE = re.compile(r"(?<![\w.])(" + "|".join(sorted(PUBLISHED_TOOLS, key=len, reverse=True)) + r")(?!\w|\.\w)")


def tool_ref(name: str, ollama: bool) -> str:
    return PREFIX + name if ollama else name


def qualify_tool_names(text: str, ollama: bool) -> str:
    """文中の素の道具名を `tool_ref` の形へ書き直す（Ollama のときだけ。書き直し済みの名前は触らない）。"""
    return _BARE.sub(lambda m: tool_ref(m.group(1), True), text) if ollama else text


def qualify_descriptions(node, ollama: bool):
    """道具の定義（入れ子の dict・list）の中の `description` の道具名を `qualify_tool_names` で書き直した写しを返す。"""
    if not ollama:
        return node
    if isinstance(node, dict):
        return {k: (qualify_tool_names(v, True) if k == "description" and isinstance(v, str)
                    else qualify_descriptions(v, True)) for k, v in node.items()}
    if isinstance(node, list):
        return [qualify_descriptions(v, True) for v in node]
    return node


def mcp_env(ollama: bool) -> dict:
    return {MCP_ENV: "1"} if ollama else {}


def mcp_prefixed() -> bool:
    """MCP の子の側の判定。道具の説明の中の道具名を `mcp__sherpa.` つきで書くか。"""
    from . import mcp_context
    return mcp_context.current().get(MCP_ENV) == "1"
