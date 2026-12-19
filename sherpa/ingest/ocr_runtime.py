"""OCR ワーカーが参照する原本と派生データの解決。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import derived_generation, evidence_ir, ocr_input, ocr_publish
from .ocr_errors import OCRBindingError, OCRWorkerError


def _safe_world_file(root: Path, relative: str) -> Path:
    resolved_root = root.resolve()
    relative_path = Path(relative)
    if relative_path.is_absolute() or any(part in {"", ".", ".."} for part in relative_path.parts):
        raise OCRBindingError("world source path must be relative")
    candidate = resolved_root.joinpath(*relative_path.parts)
    resolved = ocr_input._resolve_inside_root(resolved_root, candidate, "world source")
    if not resolved.is_file():
        raise OCRBindingError("world source path is not a regular non-symlink file")
    return resolved


def _runtime_callbacks():
    """製品 worker CLI 用の、資料フォルダと公開中の派生の場所を解決する関数の組。絶対 path を job payload へ保存しない。"""
    from .. import worlds

    # Direct CLI 起動でも start.sh の mount 検査に依存しない。次のいずれかのときは起動を拒否する（DB 障害を空 registry に縮退しない）:
    # writable observation root が Canonical または全登録 World source と重なる／明示した read-only source root が全登録 World を包含しない
    worlds.observation_dir("ocr-worker-validation", validate_registered=True)
    allowed_ocr_root = worlds.validate_ocr_registered_sources()

    def generation_is_current(world: str, generation_id: str) -> bool:
        return derived_generation.active_generation_id(worlds.derived_dir(world)) == generation_id

    def generation_root(world: str, generation_id: str) -> Path:
        # `.ocr_route.json`/`.evidence.json` はいずれも ir 層に置く
        derived_root = worlds.derived_dir(world)
        if derived_generation.active_generation_id(derived_root) != generation_id:
            raise OCRBindingError("Canonical generation is no longer active")
        return derived_generation.active_ir_dir(derived_root)

    def load_ir(job: dict[str, Any]) -> evidence_ir.EvidenceIR:
        root = derived_generation.active_ir_dir(worlds.derived_dir(job["world"]))
        return ocr_input.read_evidence_cached(root.joinpath(*Path(job["source_rel_path"] + ".evidence.json").parts))

    def tree_settled(job: dict[str, Any]) -> bool:
        # 公開中の派生の木がそろい（世代の印・ir 層がある）、層の差し替え（退避の `.retired`）も 1 文書の差し替え（控え）も途中でなく、証跡がまだ無い
        from . import derived_swap
        from .derived import publish as derived_publish
        derived_root = worlds.derived_dir(job["world"])
        ir_dir = derived_generation.active_ir_dir(derived_root)
        evidence = ir_dir.joinpath(*Path(job["source_rel_path"] + ".evidence.json").parts)
        return (derived_generation.active_generation_id(derived_root) is not None and ir_dir.is_dir()
                and not ir_dir.with_name(ir_dir.name + derived_swap._RETIRED_SUFFIX).exists()
                and not evidence.with_name(evidence.name + derived_publish._RECONVERT_BACKUP_SUFFIX).exists()
                and not evidence.exists())

    def job_is_current(job: dict[str, Any]) -> bool:
        # 公開中の証跡が壊れている・公開中の木がそろっているのに証跡が無い（文書が消えた）ときは古い扱い。
        # それ以外で読めない（OSError）ときは再試行できる失敗（`OCRWorkerError`）
        try:
            return load_ir(job).source.content_hash == job["source_content_hash"]
        except FileNotFoundError as exc:
            if tree_settled(job):
                return False
            raise OCRWorkerError("公開中の証跡を読めません") from exc
        except OSError as exc:
            raise OCRWorkerError("公開中の証跡を読めません") from exc
        except ValueError:
            return False

    def resolve_source(job: dict[str, Any]) -> Path:
        root = worlds.world_dir(job["world"])
        if root is None:
            raise OCRBindingError("World source is unavailable")
        # 起動後の register/rebind や DB job 改変に備え、job の実読込の直前に再検証する
        try:
            worlds.validate_ocr_source_root(root, allowed_root=allowed_ocr_root)
        except ValueError as exc:
            raise OCRBindingError("World source is outside the configured OCR root") from exc
        return _safe_world_file(Path(root), job["source_rel_path"])

    def resolve_assets(job: dict[str, Any]) -> Path:
        rag_root = derived_generation.active_rag_dir(worlds.derived_dir(job["world"]))
        return rag_root.joinpath(*Path(job["source_rel_path"] + ".assets").parts)

    def publish(document: dict[str, Any]) -> None:
        # ocr_worker は ES・グラフ・rag.md・human_md マーカーにも更新の予約にも触れない（grep 用の平文と公開の記録だけ）
        ocr_publish.publish_document(
            document, observation_root=Path(worlds.observation_dir(document["world"])), load_ir=load_ir,
        )

    return generation_is_current, job_is_current, load_ir, resolve_source, resolve_assets, generation_root, publish
