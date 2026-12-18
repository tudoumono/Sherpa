"""grep 用の OCR の平文（`{observation_dir}/ocr-text/{rel}.ocr.md`）を、DB の仕事の結果だけから書く・消す・確かめる。
正は DB（仕事の結果・公開の記録）で、平文は作り直せる派生物。見出しに原本の内容のハッシュと公開のハッシュ（`publication_hash`）を持つ。
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from . import ocr_location, text_kind
from .. import derived_suffixes, json_io
from ..canonical_json import canonical_json


TREE_NAME = "ocr-text"
SUFFIX = derived_suffixes.OCR_TEXT
NOTICE = "# OCR（画像の中の文字・誤認識がありうる・原本の確定の文字ではない）"
_FIELDS = (("source", "原本"), ("content", "内容"), ("published", "公開"), ("engine", "エンジン"), ("kind", "種別"))
_KIND_LABELS = {ocr_location.SCAN_PDF: "スキャン PDF", ocr_location.IMAGE: "単体の画像"}
_SECTION_RE = re.compile(r"^## 画像 (?P<id>\S+)（画像 (?P<sha>sha256:[0-9a-f]{64})）(?: 場所: (?P<places>.*))?$")
_PAGE_RE = re.compile(r"^ページ (\d+)")
_PLACE_SEP = " ／ "
_HEADER_MAX_LINES = len(_FIELDS) + 1


def tree_dir(observation_root: str | Path) -> Path:
    """資料フォルダの観測の置き場（`observation_dir`）の中の、OCR の平文を置く木。"""
    return Path(observation_root) / TREE_NAME


def document_path(tree: str | Path, source_rel_path: str) -> Path:
    """文書 1 件の平文の場所。"""
    root = Path(tree)
    if root.is_symlink():
        raise ValueError("ocr text tree must not be a symlink")
    rel = PurePosixPath(source_rel_path.replace("\\", "/"))
    if rel.is_absolute() or not rel.parts or any(part in {"", ".", ".."} for part in rel.parts):
        raise ValueError("source_rel_path must be relative")
    return Path(str(root.joinpath(*rel.parts)) + SUFFIX)


def publication_hash(rows: Iterable[dict[str, Any]]) -> str:
    """公開した中身のハッシュ（成功した仕事の結果のハッシュの並び）。同じ行から作り直せば同じ値になる。"""
    hashes = sorted(str(row.get("result_observation_set_hash")) for row in rows)
    return "sha256:" + hashlib.sha256(canonical_json(hashes).encode("utf-8")).hexdigest()


def list_texts(tree: str | Path) -> list[str]:
    """平文の木にある平文の原本の相対パス（名前の順）。リンクは辿らない。"""
    root = Path(tree)
    if not root.is_dir() or root.is_symlink():
        return []
    found = []
    for directory, names, files in os.walk(root, followlinks=False):
        names[:] = sorted(name for name in names if not (Path(directory) / name).is_symlink())
        for name in files:
            if name.endswith(SUFFIX):
                found.append((Path(directory) / name).relative_to(root).as_posix()[: -len(SUFFIX)])
    return sorted(found)


def place_label(location: dict[str, Any] | None) -> str | None:
    """場所の情報を、見出しに書く 1 つの言い方にする。"""
    place = location or {}
    if place.get("sheet"):
        return f"シート「{place['sheet']}」" + (f" {place['cell_range']}" if place.get("cell_range") else "")
    if isinstance(place.get("page"), int):
        return f"ページ {place['page']}" + ("（スキャン）" if place.get("scanned") else "")
    if isinstance(place.get("slide"), int):
        return f"スライド {place['slide']}"
    if place.get("paragraph"):
        return f"段落「{place['paragraph']}」付近"
    return None


def _image_of(row: dict[str, Any]) -> tuple[str, str] | None:
    """仕事の行の画像の（画像 ID, 画像のハッシュ）。ページの描画はページの番号を画像 ID にする。"""
    route = row.get("route_input") or {}
    inputs = (row.get("result_payload") or {}).get("inputs") or [{}]
    digest = route.get("asset_sha256") or inputs[0].get("asset_sha256")
    if not isinstance(digest, str):
        return None
    if route.get("input_kind") == "page_render":
        page = (route.get("page_render") or {}).get("page_1_based")
        return f"page-{page}", digest
    return str(route.get("asset_rel_path") or route.get("route_input_id")), digest


def _location_of(row: dict[str, Any]) -> dict[str, Any] | None:
    route = row.get("route_input") or {}
    if route.get("location"):
        return route["location"]
    page = (route.get("detail") or {}).get("page")
    return {"page": page} if isinstance(page, int) else None


def _lines(payload: dict[str, Any]) -> list[str]:
    """検索できる観測の行。`#` で始まる行は見出しと区別するため先頭に空白を足す。"""
    out: list[str] = []
    for item in payload.get("observations") or []:
        if not item.get("searchable", True):
            continue
        for line in str(item.get("text") or "").splitlines():
            if line.strip():
                out.append(" " + line if line.startswith("#") else line)
    return out


def _sort_key(location: dict[str, Any] | None, image_id: str) -> tuple:
    place = location or {}
    return (str(place.get("sheet") or ""), int(place.get("page") or 0), int(place.get("slide") or 0),
            str(place.get("cell_range") or ""), image_id)


def render(source_rel_path: str, *, source_content_hash: str, published_hash: str, engine_profile_hash: str,
           rows: Iterable[dict[str, Any]]) -> str | None:
    """成功した仕事の行（`route_input`・`result_payload`）から平文を作る。同じ画像で同じ文字なら本文を 1 回だけ書き、場所を並べる。
    検索できる文字が 1 行も無ければ None（平文を置かない）。"""
    sections: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}
    kind = None
    for row in sorted(rows, key=lambda item: (str((item.get("route_input") or {}).get("route_input_id")), item.get("id") or 0)):
        kind = kind or (row.get("route_input") or {}).get("document_kind")
        image = _image_of(row)
        lines = _lines(row.get("result_payload") or {})
        if image is None or not lines:
            continue
        image_id, digest = image
        location = _location_of(row)
        section = sections.setdefault((digest, tuple(lines)), {"id": image_id, "lines": lines, "places": [], "key": _sort_key(location, image_id)})
        label = place_label(location)
        if label and label not in (item[1] for item in section["places"]):
            section["places"].append((_sort_key(location, image_id), label))
        section["key"] = min(section["key"], _sort_key(location, image_id))
    header = [NOTICE, f"# 原本: {source_rel_path}", f"# 内容: {source_content_hash}", f"# 公開: {published_hash}",
              f"# エンジン: {engine_profile_hash}"]
    if kind in _KIND_LABELS:
        header.append(f"# 種別: {_KIND_LABELS[kind]}")
    body: list[str] = []
    for (digest, _text), section in sorted(sections.items(), key=lambda item: item[1]["key"]):
        labels = [label for _key, label in sorted(section["places"])]
        places = f" 場所: {_PLACE_SEP.join(labels)}" if labels else ""
        body += [f"## 画像 {section['id']}（画像 {digest}）{places}", *section["lines"]]
    return "\n".join(header + body) + "\n" if body else None


def write(tree: str | Path, source_rel_path: str, text: str | None) -> bool:
    """平文を一時ファイルへ書いて置き換える（fsync つき）。`text` が None なら消す。書いたら True。"""
    if text is None:
        remove(tree, source_rel_path)
        return False
    json_io.write_text_atomic_durable(document_path(tree, source_rel_path), text)
    return True


def remove(tree: str | Path, source_rel_path: str) -> bool:
    """平文を消す。あったら True。"""
    path = document_path(tree, source_rel_path)
    existed = path.is_file()
    path.unlink(missing_ok=True)
    return existed


def read_header(path: str | Path) -> dict[str, str] | None:
    """平文の見出しの値（`source`・`content`・`published`・`engine`・`kind`）。無い・形が違うなら None。"""
    try:
        with open(path, encoding="utf-8") as stream:
            head = [stream.readline().rstrip("\n") for _ in range(_HEADER_MAX_LINES)]
    except (OSError, UnicodeError):
        return None
    if head[0] != NOTICE:
        return None
    labels = {label: key for key, label in _FIELDS}
    values: dict[str, str] = {}
    for line in head[1:]:
        label, sep, value = line[2:].partition(": ") if line.startswith("# ") else ("", "", "")
        if sep and label in labels:
            values[labels[label]] = value
    return values if {"source", "content", "published"} <= set(values) else None


def is_current(path: str | Path, *, source_rel_path: str, source_content_hash: str, published_hash: str) -> bool:
    """平文があり、見出しが原本・内容のハッシュ・公開のハッシュと合うか。"""
    header = read_header(path)
    return header is not None and (header["source"], header["content"], header["published"]) == (
        source_rel_path, source_content_hash, published_hash)


def section_at(path: str | Path, line_no: int) -> dict[str, Any] | None:
    """平文の `line_no` 行目（1 始まり）の画像の節の見出しを読む（画像 ID・画像のハッシュ・場所・PDF のページ）。"""
    try:
        with open(path, encoding="utf-8") as stream:
            for index, line in enumerate(stream, start=1):
                if index == line_no:
                    found = _SECTION_RE.match(line.rstrip("\n"))
                    break
            else:
                return None
    except (OSError, UnicodeError):
        return None
    if found is None:
        return None
    places = found.group("places").split(_PLACE_SEP) if found.group("places") else []
    pages = sorted({int(m.group(1)) for m in (_PAGE_RE.match(p) for p in places) if m})
    return {"image_id": found.group("id"), "image_sha256": found.group("sha"), "places": places, "pages": pages}


def _expected(world: str, source_rel_path: str) -> tuple[bool, str | None, str | None]:
    """`expected_text` と、その平文を作った原本の内容のハッシュ（作らなければ None）。"""
    from ..store import ocr_documents
    state = ocr_documents.publication_state(world, source_rel_path)
    if state is None or state["published_seq"] != state["change_seq"] or not state["published_hash"]:
        return False, None, None
    material = ocr_documents.publication_material(
        world, source_rel_path, engine_profile_hash=state["engine_profile_hash"])
    if material is None or material["change_seq"] != state["change_seq"]:
        return False, None, None
    content_hash = material["source_content_hash"]
    return True, render(source_rel_path, source_content_hash=content_hash,
                        published_hash=state["published_hash"], engine_profile_hash=state["engine_profile_hash"],
                        rows=material["rows"]), content_hash


def expected_text(world: str, source_rel_path: str) -> tuple[bool, str | None]:
    """DB の公開の記録と仕事の結果だけから作る平文（推論はやり直さない）。公開が今の中身のものなら `(True, 平文か None)`、でなければ `(False, None)`。"""
    current, text, _content_hash = _expected(world, source_rel_path)
    return current, text


def rebuild(world: str, source_rel_path: str, *, observation_root: str | Path) -> str:
    """DB の公開の記録と仕事の結果から平文を作り直す。結果（`written`・`empty`・`removed`・`unpublished`）を返す。
    秘匿名の文書・公開が今の中身のものでない文書・公開中の派生の Evidence と原本の内容が合わない（無い）文書・
    検索できる文字が無い文書（`empty`）は平文を置かない。
    守ること: OCR の公開と同じ文書の lock の中で、平文を作った原本の内容のハッシュを今の Evidence と照らしてから書く。
    """
    from . import ocr_text_sync
    from ..store import ocr_documents
    tree = tree_dir(observation_root)
    if text_kind.is_sensitive_doc_id(source_rel_path):
        return "removed" if remove(tree, source_rel_path) else "unpublished"
    with ocr_documents.document_lock(world, source_rel_path):
        current, text, content_hash = _expected(world, source_rel_path)
        if not current or ocr_text_sync.current_content_hash(world, source_rel_path) != content_hash:
            return "unpublished"
        return "written" if write(tree, source_rel_path, text) else "empty"
