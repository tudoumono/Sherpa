"""OCR の文書ごとの公開: その文書の成功した仕事の結果を今の証跡で確かめ、grep 用の平文を書き、公開を記録する。
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from . import ai_observation, evidence_ir, ocr_text, text_kind
from ..canonical_json import canonical_json
from ..store import ocr_documents, ocr_jobs


_log = logging.getLogger("sherpa")


def _observation_sets(rows: list[dict[str, Any]], ir: evidence_ir.EvidenceIR) -> list[ai_observation.AIObservationSet]:
    """成功した行の結果を、今の証跡に拘束した Observation Set に戻す（行の結果のハッシュと合わなければ止める）。"""
    sets = []
    for row in rows:
        payload = row.get("result_payload")
        if not isinstance(payload, dict):
            raise ValueError("succeeded OCR job has no Observation Set payload")
        observation_set = ai_observation.from_json_str(canonical_json(payload), ir=ir)
        if observation_set.observation_set_hash != row.get("result_observation_set_hash"):
            raise ValueError("OCR result hash does not match Observation Set payload")
        sets.append(observation_set)
    return sorted(sets, key=lambda item: item.observation_set_hash)


def _publication_hash(
    document: dict[str, Any], material: dict[str, Any],
    load_ir: Callable[[dict[str, Any]], evidence_ir.EvidenceIR],
) -> str | None:
    """公開する結果を今の証跡で確かめ、公開のハッシュ（`ocr_text.publication_hash`）を返す。証跡が無い・中身のハッシュが合わなければ None。
    秘匿名の文書は証跡を読まない。
    """
    rel = str(document["source_rel_path"])
    if text_kind.is_sensitive_doc_id(rel):
        _log.warning("ocr publish: 秘匿名のため平文を置かずに公開を記録しました（ext=%s）", Path(rel).suffix.lower())
        return ocr_text.publication_hash(material["rows"])
    try:
        ir = load_ir(document)
    except FileNotFoundError:
        return None
    if ir.source.content_hash != material["source_content_hash"]:
        return None
    _observation_sets(material["rows"], ir)
    return ocr_text.publication_hash(material["rows"])


def _write_text(document: dict[str, Any], material: dict[str, Any], observation_root: str | Path,
                published_hash: str) -> None:
    """公開する中身の grep 用の平文を書く（秘匿名の文書は置かない・あれば消す）。書けなければ例外のまま返す。"""
    rel = str(document["source_rel_path"])
    tree = ocr_text.tree_dir(observation_root)
    if text_kind.is_sensitive_doc_id(rel):
        ocr_text.remove(tree, rel)
        return
    ocr_text.write(tree, rel, ocr_text.render(
        rel, source_content_hash=material["source_content_hash"], published_hash=published_hash,
        engine_profile_hash=str(document["engine_profile_hash"]), rows=material["rows"]))


def _text_needs_rewrite(document: dict[str, Any], material: dict[str, Any], observation_root: str | Path) -> bool:
    """公開済みの文書の平文が無い・見出しが公開の記録と合わない（秘匿名の文書は平文が残っている）なら True。"""
    rel = str(document["source_rel_path"])
    path = ocr_text.document_path(ocr_text.tree_dir(observation_root), rel)
    if text_kind.is_sensitive_doc_id(rel):
        return path.exists()
    return not ocr_text.is_current(path, source_rel_path=rel, source_content_hash=str(material["source_content_hash"]),
                                   published_hash=str(material["published_hash"]))


def drop_stale_text(world: str, source_rel_path: str, source_content_hash: str, *, observation_root: str | Path) -> bool:
    """原本の中身が変わった文書の古い平文を消す（見出しの内容のハッシュが `source_content_hash` と違うとき）。消したら True。"""
    path = ocr_text.document_path(ocr_text.tree_dir(observation_root), source_rel_path)
    header = ocr_text.read_header(path)
    if header is None or header["content"] == source_content_hash:
        return False
    with ocr_documents.document_lock(world, source_rel_path):
        header = ocr_text.read_header(path)
        if header is None or header["content"] == source_content_hash:
            return False
        return ocr_text.remove(ocr_text.tree_dir(observation_root), source_rel_path)


def publish_document(
    document: dict[str, Any], *, observation_root: str | Path,
    load_ir: Callable[[dict[str, Any]], evidence_ir.EvidenceIR],
) -> str:
    """文書 1 件を公開し、結果（`published`・`superseded`・`current`・`stale`）を返す。

    `document` は `world`・`source_rel_path`・`engine_profile_hash` を持つ。
    """
    # ① 文書の lock を取る ② 材料を読む（公開済みなら、平文が無い・合わないときだけ、今の証跡で確かめてから作り直して終える）
    # ③ 結果を確かめて平文を書く（合わない・失敗は記録せず updated_at だけ進める＝後の拾い直しで再試行）
    # ④ 公開を記録する ⑤ 記録できたら古い終端の行を消す
    # 守ること: 平文は lock の中で今の証跡と合うと確かめてから書く（公開済みの作り直しも同じ）
    world, rel = str(document["world"]), str(document["source_rel_path"])
    with ocr_documents.document_lock(world, rel):
        material = ocr_documents.publication_material(
            world, rel, engine_profile_hash=str(document["engine_profile_hash"]),
        )
        if material is None:
            return "current"
        if material["published_seq"] == material["change_seq"]:
            if material["published_hash"] and _text_needs_rewrite(document, material, observation_root):
                try:
                    if text_kind.is_sensitive_doc_id(rel) or _publication_hash(document, material, load_ir) is not None:
                        _write_text(document, material, observation_root, str(material["published_hash"]))
                except (OSError, ValueError):
                    _log.warning("ocr publish: grep 用の平文を作り直せませんでした（次の公開で再試行）", exc_info=True)
            return "current"
        try:
            digest = _publication_hash(document, material, load_ir)
            if digest is not None:
                _write_text(document, material, observation_root, digest)
        except Exception:
            ocr_documents.touch_document(world, rel)
            raise
        if digest is None:
            ocr_documents.touch_document(world, rel)
            return "stale"
        recorded = ocr_documents.record_publication(
            world, rel, change_seq=material["change_seq"], published_hash=digest,
            failed_inputs=material["failed_inputs"],
        )
        if recorded and material["source_content_hash"]:
            ocr_jobs.delete_outdated_terminal_jobs(world, rel, material["source_content_hash"])
    return "published" if recorded else "superseded"
