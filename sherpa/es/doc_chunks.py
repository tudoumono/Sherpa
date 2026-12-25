"""1 文書ぶんの断片の組み立て（行で切る経路と rag の経路）。"""
from __future__ import annotations

from pathlib import Path

from .. import doc_text, json_io, scope_infer
from ..ingest import importance, text_kind
from . import rag_chunks, row_groups


# チャンク粒度（行・read_around と整合）。legacy チャンク経路のみ効く。値を変えると索引の中身が変わるため、`needs_reindex` が `_meta` の `chunk_lines` で drift を検知する
_CHUNK_LINES = 40
# `chunk_lines` が無い旧索引は既定 40 として扱う（`index_world` は既定値のとき meta に書かない）
_CHUNK_LINES_DEFAULT = 40


def _scopes(rel: str) -> list:
    return scope_infer.ancestor_scopes(rel)  # 祖先 prefix（導出は scope_infer に集約）


def _provenance_meta(d: dict) -> dict:
    """派生 MD の来歴サイドカー（`{md}.meta.json`）から検索表示用のチャンクメタを取り出す。
    返値（あれば）: `extraction_method`・`confidence`（0.0〜1.0）・`has_conflicts`（決定的マージで conflicts が出た文書）。無ければ省略し、ソース文書（`md_path` 無し）や meta.json 欠落は `{}`。検索スコアには反映しない（表示のみ）。読取失敗・型不正は無視する。
    """
    mp = d.get("md_path")
    if not mp:
        return {}
    raw = json_io.read_json(Path(str(mp) + ".meta.json"))  # 無い／壊れは None
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    method = raw.get("method")
    if isinstance(method, str) and method:
        out["extraction_method"] = method
    conf = raw.get("confidence")
    if isinstance(conf, (int, float)) and not isinstance(conf, bool):
        out["confidence"] = float(conf)
    if "conflicts" in raw:  # マージが走った文書だけ has_conflicts を立てる
        out["has_conflicts"] = bool(raw.get("conflicts"))
    return out


def _is_source_doc(d: dict) -> bool:
    """ES に入れない文書か。登録コード（`branch=="source"`）と汎用コード（`ingest.text_kind` の第 1 段）。第 2 段（csv・log などのテキスト資料）は入れる。"""
    return d.get("branch") == "source" or d.get("doctype") == text_kind.CODE_DOCTYPE_LABEL


def _iter_doc_chunk_records(world: str, d: dict, derived: Path | None, rag_exts: frozenset,
                            res_map: dict | None = None) -> tuple:
    """1 文書分のチャンクを `(id, body, text, no_embed)` を 1 件ずつ返すジェネレータへ組み立てる（巨大な 1 文書でも 1 件ごとに flush 判定できるようにする）。
    rag_chunks 経路は yield を始める前に `_rag_chunks_validate()` で jsonl 全体を検証し終える。失敗なら 1 件も yield せず legacy 40 行チャンクへ縮退する（doc 単位の原子性）。検証成功後に `_iter_rag_chunk_entries` で yield する（小さな文書は検証で読んだ行を使い、大きな文書はファイルを開き直す）。
    `res_map`（省略可）: `importance.resolve_for_world()` の結果。あれば `importance`／`importance_reason` を全チャンクの body へ条件付きで焼き込む。
    返値 `(chunk_iter, degraded_entry)`。
    - `chunk_iter`＝None: この文書はスキップ（unreadable／ソース（登録コードと汎用コード）＝ES に入れない／本文の読み取り失敗＝reason="text_read_failed"／本文が空白のみ＝reason="empty_text"）。
    - `chunk_iter`＝`(id, body, text, no_embed)` を yield するジェネレータ（0 件もありうる）。
    - `degraded_entry`＝None または {"doc": rel, "reason": ...}（rag_chunks はあるが使えなかった場合のみ。yield を始める前に確定する）。
    """
    if d.get("state") == "unreadable":  # 分類を唯一のゲートにする（再読が成功しても索引しない）
        return None, None
    rel = d["name"]
    ext = Path(rel).suffix.lower()
    if _is_source_doc(d):
        # ソース原文は ES に入れない（同じ識別子が何十回も出てキーワードの順位を占め、設計書を押し出すため）。探すのは ripgrep_search
        return None, None
    # テキスト資料（軽量テキスト枠の第 2 段）は「ベクトル・グラフ・LLM を一切通さない」ため、BM25 だけで索引する（`no_embed`）
    no_embed = d.get("doctype") == text_kind.DOCUMENT_DOCTYPE_LABEL
    meta = {"doc_id": rel, "ext": ext, "branch": d.get("branch"),
            "top_scope": d.get("top_scope"), "scopes": _scopes(rel)}
    meta.update(_provenance_meta(d))  # 抽出来歴を搬送（無ければ省略）
    if res_map:  # importance／importance_reason（無ければ省略）
        meta.update(importance.public_fields(res_map.get(rel)))
    degraded_entry = None
    if derived is not None and meta["ext"] in rag_exts:
        rag_path, path_reason = rag_chunks._safe_rag_chunks_path(derived, rel)
        if path_reason is not None:
            degraded_entry = {"doc": rel, "reason": path_reason}
        elif rag_path is not None:
            # rag.md（正本）が jsonl（証跡サイドカー）と対になっているかを先に見る
            md_path, md_path_reason = rag_chunks._safe_rag_md_path(derived, rel)
            if md_path_reason is not None:
                degraded_entry = {"doc": rel, "reason": md_path_reason}
            elif md_path is None:
                degraded_entry = {"doc": rel, "reason": "rag_md_missing"}
            else:
                anchors, reason = rag_chunks._load_rag_md_anchors(md_path)
                seen, rows = None, []
                if reason is None:
                    seen, reason = rag_chunks._rag_chunks_validate(rag_path, anchors, rel, keep=rows)
                if reason is None and seen:  # 有効かつ 1 件以上
                    def _rag_chunk_iter(rag_path=rag_path, anchors=anchors, meta=meta, no_embed=no_embed, rows=rows or None):
                        for cid_key, body, text, skip in row_groups._iter_rag_chunk_entries(rag_path, rel, anchors, meta, rows):
                            yield cid_key, body, text, no_embed or skip
                    return _rag_chunk_iter(), None
                if reason is not None:
                    degraded_entry = {"doc": rel, "reason": reason}
                # 検証成功で 0 件チャンク（正しく空）の場合は degraded にせず legacy 縮退へ続ける
    text = doc_text.read_world_doc_text(world, d)  # ソース／テキスト、または rag_chunks の無い／無効な Office／PDF
    if text is None:
        # 本文を読めず索引から外す文書（rag_chunks が使えなかった理由があっても、外れたことを優先して報告する）
        return None, {"doc": rel, "reason": "text_read_failed"}
    if text.strip() == "":
        # 本文が空白のみ（空ファイル／空派生 MD）は「処理対象外」に分類する（空文書だけの資料フォルダが `index_world()` の no_chunks ガードに恒常的に該当しないように）
        return None, {"doc": rel, "reason": "empty_text"}

    def _legacy_chunk_iter(text=text, meta=meta, no_embed=no_embed):
        rows = text.splitlines()
        for s in range(0, max(1, len(rows)), _CHUNK_LINES):
            chunk = "\n".join(rows[s:s + _CHUNK_LINES]).strip()
            if not chunk:
                continue
            yield f"{rel}#{s + 1}", {**meta, "line": s + 1, "text": chunk}, chunk, no_embed

    return _legacy_chunk_iter(), degraded_entry
