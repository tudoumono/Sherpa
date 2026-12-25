"""`rag.md`・`rag_chunks.jsonl` の読み取りと検証、断片ごとのメタの取り出し。"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .. import json_io


# rag_chunks.jsonl 読み取りの安全弁: 1 行（1 チャンク）の大きさで判定する。桁違いに大きい行は破損とみなし、ファイル全体を無効にして legacy チャンクへ縮退する（`_validate_rag_chunks` 参照）。
# ファイル全体の大きさは見ない（大きな表でも行ごとの切れを保つ）。読むときも上限＋1 文字で打ち切る
# 資料フォルダ全体の bulk 送信量は `_ES_BULK_BATCH_MAX_DOCS`／`_ES_BULK_BATCH_MAX_BYTES` が別に境界を持つ
_RAG_CHUNKS_LINE_CAP_BYTES = 1024 * 1024  # 1 行の読み取り上限（超過は無効）
# rag.md はアンカー辞書として本文を全部メモリに持つため、行数上限（下の `_RAG_CHUNKS_MAX_ROWS`）まで通る大きさにメモリとの釣り合いで上限を置く
_RAG_MD_FILE_CAP_BYTES = 256 * 1024 * 1024  # rag.md 1 ファイルの読み取り上限バイト（超過は無効）
# レコード単位チャンク（xlsx の行・docx の段落等）の正常なファイル 1 本を拒否しないよう緩めてある
_RAG_CHUNKS_MAX_ROWS = 200000  # 1 ファイルが持てるチャンク行数の上限（超過は無効）
_RAG_CHUNK_SEARCH_TEXT_MAX_CHARS = 20000  # 1 チャンクの索引本文の文字数上限（超過は無効）
_RAG_CHUNKS_KEEP_MAX_CHARS = 1024 * 1024  # 検証で読んだ行を組み立てへ渡す 1 文書の上限（JSONL の文字数）。超えた文書は読み直す


def _rag_chunk_source_exts() -> frozenset:
    """rag_chunks.jsonl を持ちうる拡張子（Office／PDF と単体の PNG・JPEG。`derived.base.OFFICE_EXT`・`RASTER_EVIDENCE_EXT` が唯一の真実源）。ソース／テキスト文書に同名の sidecar があっても対象外にする。"""
    from ..ingest.derived import base
    return base.OFFICE_EXT | base.RASTER_EVIDENCE_EXT


def _rag_chunk_es_id(doc_id: str, chunk_id: str) -> str:
    """rag チャンクの ES `_id`。`doc_id` を束ねた決定的ハッシュで名前空間化し、複製文書や stale sidecar があっても異なる文書間で上書きし合わないようにする（`chunk_id` 自体は検索結果へそのまま渡す）。"""
    return "ragchunk:" + hashlib.sha1(f"{doc_id}\x00{chunk_id}".encode("utf-8")).hexdigest()


def _safe_rag_chunks_path(derived: Path, rel: str) -> tuple:
    """`{rel}.rag_chunks.jsonl` の安全な読み取りパスを検証する。
    返値 `(path, reason)`。`(path, None)`＝読んでよい。`(None, None)`＝存在しない（通常の縮退・報告不要）。`(None, reason)`＝存在するが安全に読めない（symlink・derived root 外への脱出等・報告対象）。
    symlink は resolve 前に拒否し、resolve 後は `derived` 配下に収まることを確認する。
    """
    p = derived / (rel + ".rag_chunks.jsonl")
    if p.is_symlink():
        return None, "symlink_rejected"
    if not p.is_file():
        return None, None
    try:
        resolved = p.resolve(strict=True)
        droot = derived.resolve(strict=True)
    except OSError:
        return None, "resolve_failed"
    if not (resolved == droot or resolved.is_relative_to(droot)):
        return None, "path_confinement_failed"
    return resolved, None


def _safe_rag_md_path(derived: Path, rel: str) -> tuple:
    """`{rel}.rag.md`（RAG 正本）の安全な読み取りパスを検証する。契約・返値は `_safe_rag_chunks_path` と同じ（symlink 拒否・derived 配下への閉じ込め）。"""
    p = derived / (rel + ".rag.md")
    if p.is_symlink():
        return None, "symlink_rejected"
    if not p.is_file():
        return None, None
    try:
        resolved = p.resolve(strict=True)
        droot = derived.resolve(strict=True)
    except OSError:
        return None, "resolve_failed"
    if not (resolved == droot or resolved.is_relative_to(droot)):
        return None, "path_confinement_failed"
    return resolved, None


_RAG_MD_CHUNK_ANCHOR_RE = re.compile(r"^<!-- chunk:(\S+) -->\r?\n", re.MULTILINE)


def _parse_rag_md_chunks(markdown: str) -> tuple[dict[str, str], str | None]:
    """rag.md をアンカー（`<!-- chunk:{chunk_id} -->`）で分割し、`{chunk_id: 本文}` を返す。
    アンカーが 1 つも無ければ `({}, "rag_md_no_anchors")`、重複があれば `({}, "rag_md_duplicate_anchor")`（呼び出し側は文書全体を無効として legacy 40 行チャンクへ縮退する）。本文はアンカー行の直後から次のアンカー（無ければ末尾）までを `strip()` したもの。
    """
    matches = list(_RAG_MD_CHUNK_ANCHOR_RE.finditer(markdown))
    if not matches:
        return {}, "rag_md_no_anchors"
    bodies: dict[str, str] = {}
    for i, m in enumerate(matches):
        chunk_id = m.group(1)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(markdown)
        if chunk_id in bodies:
            return {}, "rag_md_duplicate_anchor"
        bodies[chunk_id] = markdown[start:end].strip()
    return bodies, None


_RAG_MD_CHUNK_ANCHOR_LINE_RE = re.compile(r"^<!-- chunk:(\S+) -->$")


def rag_md_anchor_chunk_id(line: str) -> str | None:
    """1 行が rag.md のチャンクアンカーなら、その chunk_id を返す（でなければ None）。`_parse_rag_md_chunks` と同じ形式を行単位の走査向けに公開する（`agentic_search` の親返しが使う）。"""
    m = _RAG_MD_CHUNK_ANCHOR_LINE_RE.match(line)
    return m.group(1) if m else None


def _chunk_locator(chunk: dict) -> dict | None:
    """rag チャンクの代表 locator（先頭 citation の locator）。無ければ None。"""
    citations = chunk.get("citations")
    if not isinstance(citations, list) or not citations:
        return None
    first = citations[0]
    locator = first.get("locator") if isinstance(first, dict) else None
    return locator if isinstance(locator, dict) else None


_CHUNK_CONTEXT_STR_KEYS = ("previous_chunk_id", "next_chunk_id", "parent_id", "logical_record_id")


def _chunk_context_meta(chunk: dict) -> dict:
    """rag チャンクの隣接キー。欠落・型不正はキーを立てないだけにし、`_validate_rag_chunks` の無効化条件には含めない。"""
    out: dict = {}
    for key in _CHUNK_CONTEXT_STR_KEYS:
        v = chunk.get(key)
        if isinstance(v, str) and v:
            out[key] = v
    sp = chunk.get("section_path")
    if isinstance(sp, list) and sp and all(isinstance(x, str) and x for x in sp):
        out["section_path"] = sp
    return out


# 構造の欄の上限（1 チャンクの欄を有界にする）。識別子の上限は生成側（`IDENTIFIER_MAX_MENTIONS_PER_CHUNK`）が持つ
_LABELS_MAX_PER_CHUNK = 32
_LABEL_MAX_CHARS = 128
_REGION_CONTEXT_MAX_CHARS = 512
_JA_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_BODY_FIELD_RE = re.compile(r"^([^:：\n]{1,64}): (.+)$")


def _str_list(value) -> list:
    return [v for v in value if isinstance(v, str) and v] if isinstance(value, list) else []


def _chunk_identifier_values(chunk: dict) -> tuple:
    """rag チャンクの識別子を `(identifier_values, record_identity_values)` で返す（`identifier_mentions` の値と、役割 `record_identity` の値。重複は除く）。"""
    mentions = [m for m in chunk.get("identifier_mentions") or []
                if isinstance(m, dict) and isinstance(m.get("value"), str) and m["value"]]
    identity = _str_list(chunk.get("record_identity_values_exact"))
    identity += [m["value"] for m in mentions if m.get("role") == "record_identity"]
    identity = list(dict.fromkeys(identity))
    return list(dict.fromkeys([m["value"] for m in mentions] + identity)), identity


def _chunk_labels(chunk: dict, identifiers: list) -> list:
    """レコード（`record_keys` を持つチャンク）の本文 `項目名: 値` の行から、識別子でない日本語の値を集める（項目名・状態など）。"""
    if not chunk.get("record_keys") or not isinstance(chunk.get("body"), str):
        return []
    skip = set(identifiers)
    out: list = []
    for line in chunk["body"].split("\n"):
        m = _BODY_FIELD_RE.match(line)
        if m is None or "のExcel" in m.group(1):
            continue
        value = m.group(2).strip()
        if value and len(value) <= _LABEL_MAX_CHARS and value not in skip and _JA_CHAR_RE.search(value):
            out.append(value)
    return list(dict.fromkeys(out))[:_LABELS_MAX_PER_CHUNK]


def _chunk_region_text(chunk: dict) -> str:
    """所属領域の見出しとシート名（`region_context` の title／sheet）を 1 本の文字列にする。無ければ空。"""
    rc = chunk.get("region_context")
    if not isinstance(rc, dict):
        return ""
    parts = [rc.get(k) for k in ("title", "sheet") if isinstance(rc.get(k), str) and rc.get(k)]
    parts += _str_list(rc.get("section_path"))
    return " ".join(dict.fromkeys(parts))[:_REGION_CONTEXT_MAX_CHARS]


def _chunk_structure_meta(chunk: dict) -> dict:
    """rag チャンクの構造の欄（`identifier_values`／`record_identity_values`／`labels`／`region_context`）。値が無い欄はキーを立てない。"""
    identifiers, identity = _chunk_identifier_values(chunk)
    out: dict = {}
    if identifiers:
        out["identifier_values"] = identifiers
    if identity:
        out["record_identity_values"] = identity
    labels = _chunk_labels(chunk, identifiers)
    if labels:
        out["labels"] = labels
    region = _chunk_region_text(chunk)
    if region:
        out["region_context"] = region
    return out


def _load_rag_md_anchors(md_path: Path | None) -> tuple:
    """`{rel}.rag.md`（RAG 正本）を読み、アンカー辞書 `(anchors, reason)` を返す。`reason` が付けば `anchors` は None。"""
    if md_path is None:
        return None, "rag_md_missing"
    try:
        if md_path.stat().st_size > _RAG_MD_FILE_CAP_BYTES:
            return None, "rag_md_too_large"
    except OSError:
        return None, "rag_md_stat_failed"
    try:
        markdown = md_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None, "rag_md_invalid_utf8"
    except OSError:
        return None, "rag_md_read_failed"
    anchors, anchor_reason = _parse_rag_md_chunks(markdown)
    if anchor_reason is not None:
        return None, anchor_reason
    return anchors, None


class RagChunkLineTooLarge(Exception):
    """rag_chunks.jsonl／rag.md の 1 行が `_RAG_CHUNKS_LINE_CAP_BYTES` を超えた。"""


def iter_capped_lines(f):
    """開いたテキストファイルを 1 行ずつ yield する。1 行が `_RAG_CHUNKS_LINE_CAP_BYTES` を超えたら `RagChunkLineTooLarge`（上限＋1 文字までしか読まない）。"""
    cap = _RAG_CHUNKS_LINE_CAP_BYTES
    while True:
        line = f.readline(cap + 1)
        if not line:
            return
        if len(line) > cap and not line.endswith("\n"):
            raise RagChunkLineTooLarge()
        yield line


def _rag_chunks_validate(rag_path: Path, anchors: dict, rel: str, keep: list | None = None) -> tuple:
    """`{rel}.rag_chunks.jsonl` を検証のみ行う（本文／メタは保持せず、`chunk_id` の集合だけを持つ）。
    `keep`（空のリスト・省略可）を渡すと、読んだ行を全部入れて返す。合計が `_RAG_CHUNKS_KEEP_MAX_CHARS` を超える文書では空に戻す（一部だけは残さない）。無効のときの中身は使わない。
    有効なら `(seen_chunk_ids, None)`（0 件なら空集合）、無効なら `(None, reason)`。`reason` の語彙は `_validate_rag_chunks` 参照（rag.md 側の `rag_md_*` は `_load_rag_md_anchors` が担当）。
    """
    try:
        rag_path.stat()
    except OSError:
        return None, "stat_failed"
    seen_chunk_ids: set = set()
    kept_chars = 0
    try:
        with json_io.open_text_maybe_gzip(rag_path) as f:
            for lineno, raw_line in enumerate(iter_capped_lines(f), start=1):
                if lineno > _RAG_CHUNKS_MAX_ROWS:
                    return None, "too_many_rows"
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    return None, "invalid_json"
                if not isinstance(row, dict):
                    return None, "row_not_object"
                cid = row.get("chunk_id")
                if not (isinstance(cid, str) and cid):
                    return None, "missing_chunk_id"
                if row.get("source_rel_path") != rel:
                    return None, "source_rel_path_mismatch"
                if cid in seen_chunk_ids:
                    return None, "duplicate_chunk_id"
                seen_chunk_ids.add(cid)
                text = anchors.get(cid)
                if not (isinstance(text, str) and text.strip()):
                    return None, "rag_md_anchor_missing"
                if len(text) > _RAG_CHUNK_SEARCH_TEXT_MAX_CHARS:
                    return None, "search_text_too_long"
                if keep is not None:
                    kept_chars += len(line)
                    if kept_chars > _RAG_CHUNKS_KEEP_MAX_CHARS:
                        keep.clear()
                        keep = None
                    else:
                        keep.append(row)
    except RagChunkLineTooLarge:
        return None, "line_too_large"
    except UnicodeDecodeError:
        return None, "invalid_utf8"
    except (OSError, *json_io.GZIP_READ_ERRORS):
        return None, "read_failed"
    if set(anchors) - seen_chunk_ids:
        return None, "rag_md_anchor_surplus"
    return seen_chunk_ids, None


def _iter_rows(rag_path: Path):
    """検証済みの `rag_path` を 1 行ずつ読み直して dict で返す。"""
    with json_io.open_text_maybe_gzip(rag_path) as f:
        for raw_line in iter_capped_lines(f):
            line = raw_line.strip()
            if line:
                yield json.loads(line)
