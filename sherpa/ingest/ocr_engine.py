"""PaddleOCR のエンジン（固定 CPU profile・offline cache の検査）と、推論の子プロセスの見張り。

設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import logging
import multiprocessing
import os
import queue
import shutil
import signal
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Protocol

from . import ocr_image, ocr_settings, ocr_workdir
from .ocr_errors import OCRInferenceProcessError, OCRResourceExhaustedError, OCRStartupError, OCRUnavailableError, OCRWorkerError
from ..canonical_json import canonical_json


_log = logging.getLogger("sherpa")


OCR_ENGINE_RESULT_SCHEMA = "ocr-engine-lines-v1"
OCR_PROMPT_SCHEMA_VERSION = "ocr-text-lines-v1"


@dataclass(frozen=True)
class PaddleCPUProfile:
    engine: str = "paddleocr"
    paddleocr_version: str = "3.7.0"
    paddlepaddle_version: str = "3.3.0"
    pypdfium2_version: str = "5.11.0"
    pillow_version: str = "12.3.0"
    device: str = "cpu"
    # モデル・oneDNN も profile の一部＝変えると engine_profile_hash が変わり、同じ画像を読み直せる
    enable_mkldnn: bool = field(default_factory=ocr_settings.onednn)
    detection_model: str = field(default_factory=lambda: ocr_settings.model_set().detection)
    detection_model_tree_sha256: str = field(default_factory=lambda: ocr_settings.model_set().detection_tree_sha256)
    recognition_model: str = field(default_factory=lambda: ocr_settings.model_set().recognition)
    recognition_model_tree_sha256: str = field(default_factory=lambda: ocr_settings.model_set().recognition_tree_sha256)
    runtime_model_download: bool = False
    max_input_seconds: int = 600
    # 縮小・検出の資源の設定も profile の一部＝変えると engine_profile_hash が変わり、同じ画像を読み直せる
    max_image_side: int = field(default_factory=ocr_settings.max_image_side)
    max_image_pixels: int = field(default_factory=ocr_settings.max_image_pixels)
    text_det_limit_type: str = field(default_factory=ocr_settings.det_limit_type)
    text_det_limit_side_len: int = field(default_factory=ocr_settings.det_limit_side_len)
    text_recognition_batch_size: int = field(default_factory=ocr_settings.rec_batch_size)
    # 入力の上限。結果は変えないが、超過で失敗した入力を上限の変更で読み直せるよう profile に含める
    max_input_pixels: int = field(default_factory=ocr_settings.max_input_pixels)
    max_input_bytes: int = field(default_factory=ocr_settings.max_input_bytes)

    def inference_kwargs(self) -> dict[str, Any]:
        """`PaddleOCR(...)` へ渡す検出・認識の資源の引数。"""
        return {
            "text_det_limit_type": self.text_det_limit_type,
            "text_det_limit_side_len": self.text_det_limit_side_len,
            "text_recognition_batch_size": self.text_recognition_batch_size,
        }


PADDLE_CPU_PROFILE = PaddleCPUProfile()


def profile_hash(profile: PaddleCPUProfile = PADDLE_CPU_PROFILE) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(asdict(profile)).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class OCRAvailability:
    available: bool
    unavailable_reason: str | None
    model_hashes_valid: bool
    cache_home: str
    paddleocr_version: str | None
    paddlepaddle_version: str | None
    pypdfium2_version: str | None
    pillow_version: str | None
    model_hashes: dict[str, str]
    engine_profile_hash: str


def _default_cache_home() -> Path:
    configured = os.environ.get("PADDLE_PDX_CACHE_HOME")
    return Path(configured) if configured else Path.home() / ".paddlex"


# downloader が書く取得メタデータ（取得時刻・etag・lock）は取得のたびに変わるため、tree hash には含めず model 本体だけを対象にする
_VOLATILE_CACHE_DIRS = frozenset({".cache"})


def _tree_digest(path: Path) -> str:
    digest = hashlib.sha256()
    for item in sorted(path.rglob("*"), key=lambda candidate: candidate.relative_to(path).as_posix()):
        if _VOLATILE_CACHE_DIRS & set(item.relative_to(path).parts):
            continue
        if item.is_symlink():
            raise ValueError("model cache contains symlink")
        if not item.is_file():
            continue
        relative = item.relative_to(path).as_posix().encode("utf-8")
        file_digest = hashlib.sha256()
        with item.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                file_digest.update(block)
        encoded_hash = file_digest.hexdigest().encode("ascii")
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        digest.update(encoded_hash)
    return digest.hexdigest()


def _installed_version(distribution: str) -> str | None:
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None


@lru_cache(maxsize=8)
def _paddle_availability_cached(cache_home_value: str) -> OCRAvailability:
    cache_home = Path(cache_home_value)
    paddleocr_version = _installed_version("paddleocr")
    paddlepaddle_version = _installed_version("paddlepaddle")
    pypdfium2_version = _installed_version("pypdfium2")
    pillow_version = _installed_version("Pillow")
    versions_valid = (
        paddleocr_version == PADDLE_CPU_PROFILE.paddleocr_version
        and paddlepaddle_version == PADDLE_CPU_PROFILE.paddlepaddle_version
        and pypdfium2_version == PADDLE_CPU_PROFILE.pypdfium2_version
        and pillow_version == PADDLE_CPU_PROFILE.pillow_version
    )
    model_root = cache_home / "official_models"
    expected = {
        PADDLE_CPU_PROFILE.detection_model: PADDLE_CPU_PROFILE.detection_model_tree_sha256,
        PADDLE_CPU_PROFILE.recognition_model: PADDLE_CPU_PROFILE.recognition_model_tree_sha256,
    }
    actual: dict[str, str] = {}
    missing = False
    invalid_cache = False
    for name in sorted(expected):
        directory = model_root / name
        if not directory.is_dir() or directory.is_symlink():
            missing = True
            continue
        try:
            actual[name] = _tree_digest(directory)
        except (OSError, ValueError):
            invalid_cache = True
    hashes_valid = not missing and not invalid_cache and actual == expected
    if None in {paddleocr_version, paddlepaddle_version, pypdfium2_version, pillow_version}:
        reason = "dependency_missing"
    elif not versions_valid:
        reason = "version_mismatch"
    elif missing:
        reason = "offline_model_missing"
    elif invalid_cache:
        reason = "model_cache_invalid"
    elif not hashes_valid:
        reason = "model_hash_mismatch"
    else:
        reason = None
    return OCRAvailability(
        available=reason is None,
        unavailable_reason=reason,
        model_hashes_valid=hashes_valid,
        cache_home=str(cache_home),
        paddleocr_version=paddleocr_version,
        paddlepaddle_version=paddlepaddle_version,
        pypdfium2_version=pypdfium2_version,
        pillow_version=pillow_version,
        model_hashes=actual,
        engine_profile_hash=profile_hash(),
    )


def paddle_availability(cache_home: Path | None = None) -> OCRAvailability:
    """依存 version と offline model hash を検査する（model は download しない）。"""
    selected = (cache_home or _default_cache_home()).expanduser().resolve()
    return _paddle_availability_cached(str(selected))


@dataclass(frozen=True)
class EngineLine:
    text: str
    confidence: float
    bbox: list[int | float]
    line_id: str


@dataclass(frozen=True)
class OCRPrediction:
    observations: list[EngineLine]

    def to_payload(self) -> dict[str, Any]:
        return {"schema": OCR_ENGINE_RESULT_SCHEMA, "observations": [asdict(item) for item in self.observations]}

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "OCRPrediction":
        if payload.get("schema") != OCR_ENGINE_RESULT_SCHEMA or not isinstance(payload.get("observations"), list):
            raise ValueError("invalid OCR engine result")
        observations = [EngineLine(**item) for item in payload["observations"]]
        for item in observations:
            if (not item.text.strip() or not 0 <= item.confidence <= 1 or len(item.bbox) != 4
                    or item.bbox[2] <= item.bbox[0] or item.bbox[3] <= item.bbox[1]):
                raise ValueError("invalid OCR engine observation")
        return cls(observations=observations)


class OCREngine(Protocol):
    engine_profile_hash: str
    model_revision: str

    def predict(self, image_bytes: bytes, *, media_type: str) -> OCRPrediction: ...


def _never_stop() -> bool:
    return False


def _paddle_bbox(box: Any) -> list[float]:
    if len(box) == 4 and not isinstance(box[0], (list, tuple)):
        result = [float(value) for value in box]
    else:
        xs = [float(point[0]) for point in box]
        ys = [float(point[1]) for point in box]
        result = [min(xs), min(ys), max(xs), max(ys)]
    if result[2] <= result[0] or result[3] <= result[1]:
        raise ValueError("PaddleOCR returned invalid bbox")
    return result



# PaddleOCR は入力ファイルの拡張子で形式を判定する。一時ファイルの拡張子は media_type から Paddle が受理するものへ写像し、未知は `.png` にする
_PADDLE_SUFFIX_BY_MEDIA_TYPE = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/bmp": ".bmp", "image/x-ms-bmp": ".bmp",
    "image/webp": ".webp", "image/tiff": ".tiff", "image/x-portable-bitmap": ".pbm",
    "image/x-portable-graymap": ".pgm", "image/x-portable-pixmap": ".ppm",
    "image/x-portable-anymap": ".pnm", "image/x-cmu-raster": ".ras", "application/pdf": ".pdf",
}


def _paddle_input_suffix(media_type: str) -> str:
    return _PADDLE_SUFFIX_BY_MEDIA_TYPE.get((media_type or "").split(";")[0].strip().lower(), ".png")


@lru_cache(maxsize=1)
def _paddle_runtime(cache_home: str) -> tempfile.TemporaryDirectory:
    """PaddleX の一時ファイルを推論プロセス内に分け、検証済みモデルだけを参照する。"""
    runtime = tempfile.TemporaryDirectory(prefix="paddle-runtime-")
    (Path(runtime.name) / "official_models").symlink_to(
        Path(cache_home) / "official_models", target_is_directory=True)
    return runtime


class PaddleOCREngine:
    """offline cache 検証後だけ初期化できる固定 CPU PaddleOCR adapter。

    上限を超える画像は縮めて推論し、観測の bbox は縮める前の座標で返す。
    """

    engine_profile_hash = profile_hash()
    model_revision = profile_hash()

    def __init__(self, cache_home: Path | None = None):
        availability = paddle_availability(cache_home)
        if not availability.available:
            raise OCRUnavailableError(availability.unavailable_reason or "PaddleOCR unavailable")
        os.environ["PADDLE_PDX_CACHE_HOME"] = _paddle_runtime(availability.cache_home).name
        os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
        from paddleocr import PaddleOCR
        threads = ocr_settings.cpu_threads()
        self._ocr = PaddleOCR(
            device="cpu",
            enable_mkldnn=PADDLE_CPU_PROFILE.enable_mkldnn,
            **({"cpu_threads": threads} if threads else {}),
            text_detection_model_name=PADDLE_CPU_PROFILE.detection_model,
            text_recognition_model_name=PADDLE_CPU_PROFILE.recognition_model,
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
            **PADDLE_CPU_PROFILE.inference_kwargs(),
        )

    def predict_file(self, image_path: Path, *, media_type: str) -> OCRPrediction:
        """親が置いた入力ファイルを読む。縮めるときの縮め後ファイルは同じ置き場に作り、親が一緒に消す。"""
        raw = image_path.read_bytes()
        engine_image = ocr_image.downscale_for_engine(raw, media_type, PADDLE_CPU_PROFILE)
        if engine_image.scale_x == 1.0 and engine_image.scale_y == 1.0:
            results = list(self._ocr.predict(str(image_path)))
        else:
            scaled_path = image_path.with_suffix(".scaled" + _paddle_input_suffix(engine_image.media_type))
            scaled_path.write_bytes(engine_image.image_bytes)
            results = list(self._ocr.predict(str(scaled_path)))
        if len(results) != 1:
            raise ValueError(f"PaddleOCR returned {len(results)} results for one image")
        payload: Any = results[0].json if hasattr(results[0], "json") else results[0]
        if isinstance(payload, str):
            payload = json.loads(payload)
        values = payload.get("res", payload)
        texts = values.get("rec_texts") or []
        scores = values.get("rec_scores") or []
        boxes = values.get("rec_boxes") or values.get("rec_polys") or []
        if not (len(texts) == len(scores) == len(boxes)):
            raise ValueError("PaddleOCR result arrays differ in length")
        lines = []
        for index, (text, score, box) in enumerate(zip(texts, scores, boxes, strict=True)):
            # 識別子や空白を直さず、engine 出力の文字列をそのまま保存する
            raw_text = str(text)
            if not raw_text.strip():
                continue
            x1, y1, x2, y2 = _paddle_bbox(box)
            lines.append(EngineLine(
                text=raw_text, confidence=round(float(score), 6), line_id=str(index),
                bbox=[x1 * engine_image.scale_x, y1 * engine_image.scale_y,
                      x2 * engine_image.scale_x, y2 * engine_image.scale_y],
            ))
        return OCRPrediction(lines)


def _run_in_work_dir(work_dir: Path, target: Callable, *args) -> None:
    """強制終了時も親が一時ファイルを回収できる場所で推論する。"""
    tempfile.tempdir = str(work_dir.resolve())
    target(*args)


def _paddle_inference_child(cache_home: str, request_queue: Any, response_queue: Any) -> None:
    """Paddle runtime を FastAPI/worker supervisor から隔離する永続 child process。"""
    try:
        engine = PaddleOCREngine(Path(cache_home))
    except BaseException as exc:
        response_queue.put({"kind": "startup_error", "error_type": exc.__class__.__name__,
                            "errno": exc.errno if isinstance(exc, OSError) else None})
        return
    response_queue.put({"kind": "ready"})
    while True:
        request = request_queue.get()
        if request is None:
            return
        request_id = str(request.get("request_id") or "")
        try:
            prediction = engine.predict_file(Path(request["image_path"]), media_type=request["media_type"])
            response_queue.put({"kind": "result", "request_id": request_id, "payload": prediction.to_payload()})
        except MemoryError:
            response_queue.put({"kind": "oom", "request_id": request_id})
        except BaseException as exc:
            # 原本文字列や engine message を IPC/error log へ運ばず、分類に必要な型名だけを返す
            response_queue.put({"kind": "error", "request_id": request_id, "error_type": exc.__class__.__name__})


class PaddleProcessSupervisor:
    """Paddle 推論を停止可能な child process に閉じ込める1-concurrency supervisor。

    child は model を一度だけ load して複数 job で再利用する。timeout・lease 喪失・SIGTERM 時は child を terminate/kill する。
    """

    engine_profile_hash = profile_hash()
    model_revision = profile_hash()

    def __init__(
        self,
        cache_home: Path | None = None,
        *,
        start_method: str = "spawn",
        process_target: Callable[[str, Any, Any], None] = _paddle_inference_child,
        work_root: Path | None = None,
    ):
        self.cache_home = str((cache_home or _default_cache_home()).expanduser().resolve())
        self._work_root = Path(work_root) if work_root is not None else ocr_workdir.default_work_root()
        ocr_workdir.reclaim_work_dirs(self._work_root)
        self._work_dir = self._work_root / str(os.getpid())
        self._child_ready = False
        self._context = multiprocessing.get_context(start_method)
        self._process_target = process_target
        self._process: Any = None
        self._requests: Any = None
        self._responses: Any = None

    @property
    def loaded(self) -> bool:
        """モデルを載せた推論の子プロセスが生きているか。"""
        return self._process is not None and self._process.is_alive()

    def _start(self) -> None:
        if self._process is not None and self._process.is_alive():
            return
        self.close()
        self._requests = self._context.Queue(maxsize=1)
        self._responses = self._context.Queue(maxsize=2)
        self._work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._process = self._context.Process(
            target=_run_in_work_dir,
            args=(self._work_dir, self._process_target, self.cache_home, self._requests, self._responses),
            name="sherpa-paddle-inference",
            daemon=True,
        )
        self._child_ready = False
        self._process.start()

    def _write_input(self, image_bytes: bytes, media_type: str) -> Path:
        path = self._work_dir / f"{uuid.uuid4().hex}{_paddle_input_suffix(media_type)}"
        path.write_bytes(image_bytes)
        return path

    def _exit_error(self, oom_before: int | None) -> OCRWorkerError:
        """子が結果を返さずに終わった理由を分類する。強制終了（SIGKILL）または OOM の増分があれば資源不足。"""
        exit_code = self._process.exitcode if self._process is not None else None
        while True:  # 死ぬ前に送った ready がまだ読まれていないことがある
            try:
                if self._responses.get(timeout=0.2).get("kind") == "ready":
                    self._child_ready = True
            except (queue.Empty, AttributeError, OSError, EOFError):
                break
        oom_after = ocr_workdir.cgroup_oom_kills()
        oom_delta = oom_after - oom_before if oom_after is not None and oom_before is not None else None
        stage = "inference" if self._child_ready else "startup"
        detail = (
            f"Paddle inference child exited without a result "
            f"(exitcode={exit_code}, stage={stage}, oom_kill_delta={oom_delta if oom_delta is not None else 'unknown'})"
        )
        _log.warning("ocr_worker: %s", detail)
        if exit_code == -signal.SIGKILL or (oom_delta is not None and oom_delta > 0):
            return OCRResourceExhaustedError(detail)
        return OCRInferenceProcessError(detail)

    def _terminate(self) -> None:
        process = self._process
        if process is None:
            return
        if process.is_alive():
            process.terminate()
            process.join(timeout=3)
        if process.is_alive():  # SIGTERM を握り潰した場合の最終境界
            process.kill()
            process.join(timeout=3)

    def close(self) -> None:
        process = self._process
        if process is not None and process.is_alive():
            try:
                self._requests.put_nowait(None)
            except (AttributeError, queue.Full):
                pass
            process.join(timeout=3)
        if process is not None and process.is_alive():
            self._terminate()
        shutil.rmtree(self._work_dir, ignore_errors=True)
        for channel in (self._requests, self._responses):
            if channel is not None:
                try:
                    # kill 直後は、未送信 IPC を破棄して supervisor を優先する（feeder thread の join で停止が hang しうる）
                    channel.cancel_join_thread()
                    channel.close()
                except (AttributeError, ValueError):
                    pass
        self._process = self._requests = self._responses = None

    def predict_monitored(
        self,
        image_bytes: bytes,
        *,
        media_type: str,
        timeout_seconds: float,
        on_tick: Callable[[], None],
        poll_seconds: float = 1.0,
    ) -> OCRPrediction:
        if timeout_seconds <= 0 or poll_seconds <= 0:
            raise ValueError("positive Paddle timeout and poll interval are required")
        self._start()
        request_id = uuid.uuid4().hex
        oom_before = ocr_workdir.cgroup_oom_kills()
        image_path = self._write_input(image_bytes, media_type)
        deadline = time.monotonic() + timeout_seconds
        try:
            self._requests.put({"request_id": request_id, "image_path": str(image_path), "media_type": media_type})
            while True:
                on_tick()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("OCR inference exceeded worker timeout")
                try:
                    response = self._responses.get(timeout=min(poll_seconds, remaining))
                except queue.Empty:
                    if self._process is None or not self._process.is_alive():
                        raise self._exit_error(oom_before)
                    continue
                kind = response.get("kind")
                if kind == "ready":
                    self._child_ready = True
                    continue
                if kind == "startup_error":
                    raise OCRStartupError(response.get("error_type", "unknown"), response.get("errno"))
                if response.get("request_id") != request_id:
                    raise OCRInferenceProcessError("Paddle inference response id mismatch")
                if kind == "result":
                    return OCRPrediction.from_payload(response["payload"])
                if kind == "oom":
                    raise MemoryError("Paddle inference child reported OOM")
                raise OCRInferenceProcessError(
                    f"Paddle inference failed ({response.get('error_type', 'unknown')})"
                )
        except BaseException:
            # timeout/lease 喪失/stopping 時は推論を必ず止める（CPU や原本 bytes を保持し続けないため）
            self._terminate()
            self.close()
            raise
        finally:
            # 入力ファイルは親が作った親のもの。子の終了を確かめた後（または結果を受けた後）に消す
            ocr_workdir.remove_input(image_path)

    def predict(self, image_bytes: bytes, *, media_type: str) -> OCRPrediction:
        """Protocol 互換。製品の `run_once` は `predict_monitored` を使う。"""
        return self.predict_monitored(
            image_bytes,
            media_type=media_type,
            timeout_seconds=PADDLE_CPU_PROFILE.max_input_seconds,
            on_tick=lambda: None,
        )
