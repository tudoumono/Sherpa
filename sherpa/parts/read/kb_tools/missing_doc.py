"""読む道具に渡された doc_id の資料が無いとき、同じフォルダにある資料の一覧を添えた失敗の結果を作る。
設計: docs/design/codex.md「無い資料の名前」
"""
from __future__ import annotations

import json
import time
from pathlib import PurePosixPath

from .... import corpus_docs, doc_ledger, path_rules, scope_infer, scope_sel
from .... import layer as layer_mod
from .... import scope as scope_mod
from ....ingest import importance, text_kind
from . import doc_paths

INVALID_DOC_MESSAGE = "doc_id が無効、または読み取り対象外です"
# 同じフォルダの資料・下のフォルダとして返す件数の上限（それぞれ・名前の昇順）
SAME_FOLDER_MAX = 20
# `same_folder` 全体の大きさの上限（バイト）。超える分は後ろから削り、件数は総数のまま
SAME_FOLDER_MAX_BYTES = 3000
# 一覧を作るのにかける時間の上限（秒・道具の期限の方が早ければそちら）
SAME_FOLDER_SECONDS = 5.0
# 何も無いときに上のフォルダへ上がる回数の上限
SAME_FOLDER_LEVELS = 3
_NOTICE = ("文書台帳にこの名前の資料はありません。same_folder は同じフォルダ（無ければ上のフォルダ・folder が空なら資料フォルダの直下）にある資料と下のフォルダです。"
           "名前を推測せず、この一覧か一覧の道具で確かめた doc_id で読み直してください。")


def _plain_rel(doc_id: str) -> str | None:
    """資料フォルダの中を指す相対パスの形か（絶対パス・`..`・空の区切り・バックスラッシュ・NUL は None）。"""
    rel = doc_id.strip()
    if not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        return None
    parts = rel.split("/")
    return None if ".." in parts or "" in parts else rel


def _hidden(rel: str, scope, layer, rules) -> bool:
    """名前だけで読ませないと決まる資料か（秘匿名・重要度の設定・版管理の中・管理者の除外・範囲の外・層の外）。
    層を限定したときは、名前だけで層が決まらない名前（中身を読まないと分からない）も隠す。"""
    if (text_kind.is_sensitive_doc_id(rel) or importance.is_importance_control_path(rel)
            or any(scope_infer.is_vcs_dir_name(p) for p in PurePosixPath(rel).parts[:-1])
            or rules.excluded(rel) or not scope_mod.in_scope(rel, scope)):
        return True
    if layer not in ("code", "docs"):
        return False
    got = corpus_docs.classify_by_name(rel)
    return got is None or not layer_mod.in_layer_code(got[1] == "source", layer)


def _child(folder: str, rel: str) -> tuple[str, bool] | None:
    """`rel` が `folder`（`""` は直下）の中なら、`folder` の直下の名前と、それがフォルダか。外なら None。"""
    parts = PurePosixPath(rel).parts
    depth = len(PurePosixPath(folder).parts) if folder else 0
    if len(parts) <= depth or (folder and "/".join(parts[:depth]) != folder):
        return None
    return "/".join(parts[:depth + 1]), len(parts) > depth + 1


def _in_layer(row: dict, layer) -> bool:
    """台帳の行の層（台帳の `branch` だけで決める・種類が決まっていない行は層を限定したときは入れない）。"""
    if layer not in ("code", "docs"):
        return True
    return row.get("branch") is not None and layer_mod.in_layer_code(row["branch"] == "source", layer)


def _children(folder: str, rows: list, scope, layer, rules, stop: float) -> tuple[list, list] | None:
    """台帳の行のうち、`folder` の直下にある資料と下のフォルダ（範囲・管理者の除外・層・秘匿名を通した名前だけ）。期限を過ぎたら None。"""
    docs: set = set()
    folders: set = set()
    for i, r in enumerate(rows):
        if i % 64 == 0 and time.monotonic() >= stop:
            return None
        hit = _child(folder, r["name"])
        if hit is None or _hidden(r["name"], scope, None, rules) or not _in_layer(r, layer):
            continue
        (folders if hit[1] else docs).add(hit[0])
    return (sorted(docs), sorted(folders)) if time.monotonic() < stop else None


def _size(v) -> int:
    return len(json.dumps(v, ensure_ascii=False).encode("utf-8"))


def _bounded(folder: str, docs: list, folders: list) -> dict:
    """`same_folder` を件数とバイトの上限に収める（後ろから削る・件数は台帳の行の数のまま・削ったら `truncated`）。
    守ること: 名前は途中で切らない。フォルダの名前だけで上限を超えるときは `folder` を外して `folder_omitted` を付ける。"""
    def build(n_docs: int, n_folders: int, with_folder: bool = True) -> dict:
        out = {"folder": folder} if with_folder else {"folder_omitted": True}
        out.update({"docs": docs[:n_docs], "count": len(docs), "folders": folders[:n_folders], "folder_count": len(folders)})
        if n_docs < len(docs) or n_folders < len(folders):
            out["truncated"] = True
        return out

    n_docs, n_folders = min(len(docs), SAME_FOLDER_MAX), min(len(folders), SAME_FOLDER_MAX)
    out = build(n_docs, n_folders)
    while _size(out) > SAME_FOLDER_MAX_BYTES and (n_docs or n_folders):
        if n_docs >= n_folders:
            n_docs -= 1
        else:
            n_folders -= 1
        out = build(n_docs, n_folders)
    return out if _size(out) <= SAME_FOLDER_MAX_BYTES else build(0, 0, with_folder=False)


def _parent(folder: str) -> str:
    p = str(PurePosixPath(folder).parent)
    return "" if p == "." else p


def invalid_doc_result(world: str, doc_id: str, sp, layer, *, deadline: float | None) -> dict:
    """読めない doc_id の失敗の結果。範囲の中で名前を読ませてよく、その名前が台帳に無いときだけ `same_folder` を添える。
    ① 名前だけで隠すもの（秘匿名・重要度の設定・版管理の中・除外・範囲の外・層の外・層を限定したときに名前で層が決まらないもの）は通常の結果
    ② 同じフォルダの台帳の行を読み、その名前が台帳にあれば通常の結果 ③ 直下に何も無ければ上のフォルダへ（範囲の境まで・`SAME_FOLDER_LEVELS` 回まで）。
    守ること: 台帳の行だけから作る（原本を読まない・資料フォルダを歩かない）。台帳を取れない・期限までに作れないときは通常の結果。"""
    result: dict = {"error": INVALID_DOC_MESSAGE}
    rel = _plain_rel(str(doc_id or ""))
    if rel is None:
        return result
    origin = doc_paths._ocr_origin(rel) or rel
    rules = path_rules.rules_for(world)
    scope = rules.extend_scope(sp)
    if _hidden(origin, scope, layer, rules):
        return result
    stop = time.monotonic() + SAME_FOLDER_SECONDS
    stop = min(stop, deadline) if deadline is not None else stop
    folder = _parent(origin)
    if not scope_mod.in_scope(folder, scope):
        return result   # 選んだ範囲の外のフォルダの台帳は引かない
    for level in range(SAME_FOLDER_LEVELS + 1):
        rows = doc_ledger.ledger_rows(world, deadline=stop,
                                      prefixes=[folder] if folder else scope_sel.prefixes_or_none(scope))
        if rows is None or time.monotonic() >= stop:
            return result
        if level == 0 and any(r["name"] == origin for r in rows):
            return result   # その名前は台帳にある（無いのではなく読めない）
        got = _children(folder, rows, scope, layer, rules, stop)
        if got is None:
            return result
        docs, folders = got
        if (docs or folders or not folder or level == SAME_FOLDER_LEVELS
                or not scope_mod.in_scope(_parent(folder), scope)):
            break   # 最後に集計したフォルダを返す（集計していない親へ進まない）
        folder = _parent(folder)
    same = _bounded(folder, docs, folders)
    if time.monotonic() >= stop:
        return result
    result["same_folder"] = same
    result["notice"] = _NOTICE
    return result


def explain(err, world: str, doc_id: str, sp, layer, *, deadline: float | None):
    """読む道具の失敗の結果が「無効、または読み取り対象外」なら `invalid_doc_result` に置き換える（ほかの失敗はそのまま）。"""
    if err != {"error": INVALID_DOC_MESSAGE}:
        return err
    readers = {".docx": ("docx_paragraphs", doc_paths._DOCX_KINDS),
               ".xlsx": ("xlsx_sheets", doc_paths._XLSX_KINDS),
               ".pptx": ("pptx_slides", doc_paths._PPTX_KINDS),
               ".pdf": ("pdf_pages", doc_paths._PDF_KINDS)}
    reader = readers.get(PurePosixPath(doc_id).suffix.lower())
    if (reader and layer != "code" and (deadline is None or time.monotonic() < deadline)
            and doc_paths._safe_original_path(world, doc_id, sp, kinds=reader[1])):
        return {"error": "変換済みの本文を開けません。原本のパスは確認できました。",
                "error_code": "derived_unavailable",
                "notice": f"同じ doc_id で {reader[0]} を使って原本を確認してください。"}
    return invalid_doc_result(world, doc_id, sp, layer, deadline=deadline)
