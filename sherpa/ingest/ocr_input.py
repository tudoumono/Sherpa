"""OCR にかける入力の用意（原本の確かめ・ハッシュ・PDF のページの画像化）と、
読んだ結果の観測（Observation Set）の組み立て。

設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import atexit
import hashlib
import io
import logging
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, Callable

from . import ai_observation, evidence_ir, ocr_engine, ocr_router
from .ocr_errors import (
    OCRBindingError, OCRInputEscapedError, OCRInputNotFoundError, OCRInputSymlinkError, OCRInputTooLargeError,
    OCRUnavailableError, OCRUnsupportedImageError,
)
from ..canonical_json import canonical_json


_log = logging.getLogger("sherpa")


@dataclass(frozen=True)
class PreparedOCRInput:
    image_bytes: bytes
    asset_sha256: str
    media_type: str
    pixel_size: list[int]
    input_kind: str
    render_profile: dict[str, Any] | None


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


_SOURCE_HASH_CACHE_LIMIT = 64
_SOURCE_HASH_CACHE: OrderedDict[tuple[str, int, int, int, int, int, str], str] = OrderedDict()
_SOURCE_HASH_CACHE_LOCK = Lock()


def _source_identity(path: Path) -> tuple[Path, tuple[str, int, int, int, int, int]]:
    try:
        resolved = path.resolve(strict=True)
        stat = resolved.stat()
    except OSError as exc:
        raise OCRBindingError("source file is unavailable") from exc
    if not resolved.is_file():
        raise OCRBindingError("source path is not a regular file")
    return resolved, (
        str(resolved), int(stat.st_dev), int(stat.st_ino), int(stat.st_size),
        int(stat.st_mtime_ns), int(stat.st_ctime_ns),
    )


def _source_hash_uncached(path: Path, *, on_progress: Callable[[], None] | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            if on_progress is not None:
                on_progress()
    return "sha256:" + digest.hexdigest()


def _source_hash(
    path: Path,
    *,
    expected_hash: str | None = None,
    on_progress: Callable[[], None] | None = None,
) -> str:
    """同じ read-only 原本を job ごとに全量再読しない、有界かつ stat 拘束済みの hash。"""
    resolved, identity = _source_identity(path)
    cache_key = (*identity, expected_hash or "")
    with _SOURCE_HASH_CACHE_LOCK:
        cached = _SOURCE_HASH_CACHE.get(cache_key)
        if cached is not None:
            _SOURCE_HASH_CACHE.move_to_end(cache_key)
    if cached is not None:
        _resolved_after, identity_after = _source_identity(resolved)
        if identity_after == identity:
            return cached
        raise OCRBindingError("source file changed while validating cached hash")

    actual = _source_hash_uncached(resolved, on_progress=on_progress)
    _resolved_after, identity_after = _source_identity(resolved)
    if identity_after != identity:
        raise OCRBindingError("source file changed while hashing")
    with _SOURCE_HASH_CACHE_LOCK:
        _SOURCE_HASH_CACHE[cache_key] = actual
        _SOURCE_HASH_CACHE.move_to_end(cache_key)
        while len(_SOURCE_HASH_CACHE) > _SOURCE_HASH_CACHE_LIMIT:
            _SOURCE_HASH_CACHE.popitem(last=False)
    return actual


def _clear_read_caches() -> None:
    """原本のハッシュと証跡の取り置きを消す（test/process lifecycle 用。通常の worker は LRU eviction に任せる）。"""
    with _SOURCE_HASH_CACHE_LOCK:
        _SOURCE_HASH_CACHE.clear()
    with _EVIDENCE_CACHE_LOCK:
        _EVIDENCE_CACHE.clear()


_EVIDENCE_CACHE: dict[tuple[str, int, int, int, int], evidence_ir.EvidenceIR] = {}
_EVIDENCE_CACHE_LOCK = Lock()


def _evidence_stat_key(path: Path) -> tuple[str, int, int, int, int]:
    stat = path.stat()
    return str(path), int(stat.st_dev), int(stat.st_ino), int(stat.st_size), int(stat.st_mtime_ns)


def read_evidence_cached(path: Path) -> evidence_ir.EvidenceIR:
    """証跡を読む。直前に読んだ 1 文書分は、ファイルの stat（inode・大きさ・更新時刻）が同じ間だけ読み直さない。"""
    key = _evidence_stat_key(path)
    with _EVIDENCE_CACHE_LOCK:
        cached = _EVIDENCE_CACHE.get(key)
    if cached is not None:
        return cached
    ir = evidence_ir.read_json_file(path)
    if _evidence_stat_key(path) == key:
        with _EVIDENCE_CACHE_LOCK:
            _EVIDENCE_CACHE.clear()
            _EVIDENCE_CACHE[key] = ir
    return ir


def _read_bytes(path: Path, *, on_progress: Callable[[], None] | None = None) -> bytes:
    payload = bytearray()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            payload.extend(block)
            if on_progress is not None:
                on_progress()
    return bytes(payload)


_EXIF_ORIENTATION_TAG = 0x0112


def _image_size(raw: bytes) -> list[int]:
    """EXIF の向きを反映した画像の大きさ。観測の bbox（向き補正後の座標）と同じ座標系。"""
    from PIL import Image, UnidentifiedImageError
    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.getexif().get(_EXIF_ORIENTATION_TAG) in (5, 6, 7, 8):
                return [image.height, image.width]
            return [image.width, image.height]
    except UnidentifiedImageError as exc:
        raise OCRUnsupportedImageError("image format is not readable") from exc


def _resolve_inside_root(root: Path, candidate: Path, subject: str) -> Path:
    """`candidate` を実在確認つきで解決し、root の外・symlink・不在を別の理由で拒否する。

    `root` は解決済みであること。外を指すものは symlink より先に「外」として拒否する。
    """
    try:
        resolved = candidate.resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError) as exc:
        if _has_symlink(root, candidate):
            raise OCRInputSymlinkError(f"{subject} path contains symlink") from exc
        raise OCRInputNotFoundError(f"{subject} not found") from exc
    except (OSError, RuntimeError) as exc:  # symlink の循環は Python の版で RuntimeError/OSError(ELOOP)
        if _has_symlink(root, candidate):
            raise OCRInputSymlinkError(f"{subject} path contains symlink") from exc
        raise OCRBindingError(f"{subject} path cannot be resolved ({exc.__class__.__name__})") from exc
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise OCRInputEscapedError(f"{subject} path is outside the root") from exc
    if _has_symlink(root, candidate):
        raise OCRInputSymlinkError(f"{subject} path contains symlink")
    return resolved


def _has_symlink(root: Path, candidate: Path) -> bool:
    current = candidate
    while current != root and root in current.parents:
        if current.is_symlink():
            return True
        current = current.parent
    return False


def _safe_asset(asset_root: Path, relative_path: str) -> Path:
    root = asset_root.resolve()
    candidate = root.joinpath(*Path(relative_path).parts)
    resolved = _resolve_inside_root(root, candidate, "asset")
    if not resolved.is_file():
        raise OCRBindingError("asset is not a file")
    return resolved


_PDF_DOCUMENT_CACHE_LOCK = Lock()
_PDF_DOCUMENT_CACHE_KEY: tuple[str, int, int, int, int, int] | None = None
_PDF_DOCUMENT_CACHE: Any | None = None


def _open_pdf_document(path: Path):
    try:
        import pypdfium2
    except ImportError as exc:
        raise OCRUnavailableError("pypdfium2 is unavailable in OCR worker") from exc
    return pypdfium2.PdfDocument(str(path))


def _clear_pdf_document_cache() -> None:
    global _PDF_DOCUMENT_CACHE, _PDF_DOCUMENT_CACHE_KEY
    with _PDF_DOCUMENT_CACHE_LOCK:
        if _PDF_DOCUMENT_CACHE is not None:
            try:
                _PDF_DOCUMENT_CACHE.close()
            except Exception:
                pass
        _PDF_DOCUMENT_CACHE = None
        _PDF_DOCUMENT_CACHE_KEY = None


atexit.register(_clear_pdf_document_cache)


def _check_input_bytes(size: int) -> None:
    if size > ocr_engine.PADDLE_CPU_PROFILE.max_input_bytes:
        raise OCRInputTooLargeError(
            f"input is {size} bytes (limit {ocr_engine.PADDLE_CPU_PROFILE.max_input_bytes}; SHERPA_OCR_MAX_INPUT_BYTES)")


def _check_input_pixels(width: int, height: int) -> None:
    if width * height > ocr_engine.PADDLE_CPU_PROFILE.max_input_pixels:
        raise OCRInputTooLargeError(
            f"input is {width * height} pixels (limit {ocr_engine.PADDLE_CPU_PROFILE.max_input_pixels}; SHERPA_OCR_MAX_PIXELS)")


def _render_pdf_page(source_path: Path, render_profile: dict[str, Any]) -> bytes:
    global _PDF_DOCUMENT_CACHE, _PDF_DOCUMENT_CACHE_KEY
    if render_profile != {**ocr_router.PAGE_RENDER_PROFILE, "page_1_based": render_profile.get("page_1_based")}:
        raise OCRBindingError("unsupported PDF page render profile")
    page_number = render_profile.get("page_1_based")
    if not isinstance(page_number, int) or page_number <= 0:
        raise OCRBindingError("invalid PDF page number")
    resolved, identity = _source_identity(source_path)
    # lock 内で page/bitmap まで閉じる（並行呼出しにも備える）
    with _PDF_DOCUMENT_CACHE_LOCK:
        if _PDF_DOCUMENT_CACHE_KEY != identity:
            if _PDF_DOCUMENT_CACHE is not None:
                _PDF_DOCUMENT_CACHE.close()
            _PDF_DOCUMENT_CACHE = _open_pdf_document(resolved)
            _PDF_DOCUMENT_CACHE_KEY = identity
        document = _PDF_DOCUMENT_CACHE
        if page_number > len(document):
            raise OCRBindingError("PDF page no longer exists")
        page = document[page_number - 1]
        try:
            scale = float(render_profile["dpi"]) / 72.0
            width_pt, height_pt = page.get_size()
            _check_input_pixels(int(width_pt * scale + 1), int(height_pt * scale + 1))
            bitmap = page.render(scale=scale)
            try:
                image = bitmap.to_pil().convert("RGB")
                buffer = io.BytesIO()
                image.save(buffer, format="PNG", optimize=False)
                raw = buffer.getvalue()
                _check_input_bytes(len(raw))
            finally:
                bitmap.close()
        finally:
            page.close()
        _resolved_after, identity_after = _source_identity(resolved)
        if identity_after != identity:
            _PDF_DOCUMENT_CACHE.close()
            _PDF_DOCUMENT_CACHE = None
            _PDF_DOCUMENT_CACHE_KEY = None
            raise OCRBindingError("PDF source changed while rendering")
        return raw


def prepare_input(
    job: dict[str, Any],
    decision: ocr_router.OCRRouteDecision,
    *,
    source_path: Path,
    asset_root: Path,
    on_progress: Callable[[], None] | None = None,
) -> PreparedOCRInput:
    """source/asset を read-only で再 hash し、worker へ渡す画素 bytes を固定する。"""
    expected_source_hash = str(job["source_content_hash"])
    if _source_hash(
        source_path, expected_hash=expected_source_hash, on_progress=on_progress,
    ) != expected_source_hash:
        raise OCRBindingError("source content hash changed")
    if decision.input_kind == "asset":
        if not decision.asset_rel_path or not decision.asset_sha256 or not decision.media_type:
            raise OCRBindingError("asset route is incomplete")
        asset_path = _safe_asset(asset_root, decision.asset_rel_path)
        _check_input_bytes(asset_path.stat().st_size)
        if decision.pixel_size:
            _check_input_pixels(int(decision.pixel_size[0]), int(decision.pixel_size[1]))
        raw = _read_bytes(asset_path, on_progress=on_progress)
        if _sha256_bytes(raw) != decision.asset_sha256:
            raise OCRBindingError("asset hash mismatch")
        if ocr_router.raster_media_type(raw[:16]) is None:
            raise OCRUnsupportedImageError("image format is not readable")
        pixel_size = _image_size(raw)
        _check_input_pixels(int(pixel_size[0]), int(pixel_size[1]))
        return PreparedOCRInput(
            image_bytes=raw, asset_sha256=decision.asset_sha256, media_type=decision.media_type,
            pixel_size=pixel_size, input_kind="asset", render_profile=None,
        )
    if decision.input_kind == "page_render" and decision.page_render is not None:
        if source_path.suffix.lower() != ".pdf":
            raise OCRBindingError("page render source must be PDF")
        raw = _render_pdf_page(source_path, decision.page_render)
        if on_progress is not None:
            on_progress()
        return PreparedOCRInput(
            image_bytes=raw, asset_sha256=_sha256_bytes(raw), media_type="image/png",
            pixel_size=_image_size(raw), input_kind="page_render", render_profile=decision.page_render,
        )
    raise OCRBindingError("unsupported OCR route input")


def build_observation_set(
    *,
    ir: evidence_ir.EvidenceIR,
    decision: ocr_router.OCRRouteDecision,
    prepared: PreparedOCRInput,
    prediction: ocr_engine.OCRPrediction,
    engine: ocr_engine.OCREngine,
) -> ai_observation.AIObservationSet:
    """Paddle の行を `ocr_text` の検索可能な Observation Set に固定する。

    `use_for_answer` は、行ごとの実測 confidence が `ai_observation.MIN_ANSWER_CONFIDENCE`（VLM と同じ閾値）以上のとき True にする。
    """
    payload = prediction.to_payload()
    return ai_observation.build(
        ir=ir, provider="paddleocr", model=(
            f"{ocr_engine.PADDLE_CPU_PROFILE.detection_model}+{ocr_engine.PADDLE_CPU_PROFILE.recognition_model}"
        ), model_revision=engine.model_revision, execution_mode="local",
        prompt_schema_version=ocr_engine.OCR_PROMPT_SCHEMA_VERSION,
        preprocessing_profile=(prepared.render_profile or {}).get("profile", "embedded-asset-original-v1"),
        engine_profile_hash=engine.engine_profile_hash,
        raw_response=canonical_json(payload),
        inputs=[{
            "input_id": decision.route_input_id,
            "target_evidence_id": decision.target_evidence_id,
            "asset_sha256": prepared.asset_sha256,
            "media_type": prepared.media_type,
            "pixel_size": prepared.pixel_size,
            "input_kind": prepared.input_kind,
            "render_profile": prepared.render_profile,
            "parent_asset_sha256": (decision.detail or {}).get("parent_asset_sha256"),
        }],
        observations=[{
            "input_id": decision.route_input_id,
            "kind": "ocr_text",
            "text": line.text,
            "confidence": line.confidence,
            "pixel_bbox": line.bbox,
            "searchable": True,
            "use_for_answer": bool(line.confidence >= ai_observation.MIN_ANSWER_CONFIDENCE),
            "numeric_verified": False,
            "attributes": {
                "line_id": line.line_id,
                "engine": "paddleocr",
                "engine_profile_hash": engine.engine_profile_hash,
                "text_normalized": False,
            },
        } for line in prediction.observations],
    )
