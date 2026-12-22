"""OCR worker の失敗の種類（失敗の記録に書く error_code と、再試行してよいか）。"""
from __future__ import annotations

from . import ocr_router


class OCRWorkerError(RuntimeError):
    error_code = "worker_error"
    retryable = True


class OCRUnavailableError(OCRWorkerError):
    error_code = "engine_unavailable"
    retryable = False


class OCRBindingError(OCRWorkerError):
    error_code = "input_binding_failed"
    retryable = False


class OCRInputNotFoundError(OCRBindingError):
    error_code = "input_not_found"


class OCRInputEscapedError(OCRBindingError):
    error_code = "input_path_escaped"


class OCRInputSymlinkError(OCRBindingError):
    error_code = "input_path_symlink"


class OCRUnsupportedImageError(OCRWorkerError):
    error_code = ocr_router.UNSUPPORTED_IMAGE_FORMAT
    retryable = False


class OCRInputTooLargeError(OCRWorkerError):
    """入力が画素数・バイト数の上限を超える。「文字なし」にせず、理由つきで再試行しない失敗にする。"""
    error_code = "input_too_large"
    retryable = False


class OCRInferenceProcessError(OCRWorkerError):
    error_code = "engine_process_failed"
    retryable = True


class OCRStartupError(OCRInferenceProcessError):
    def __init__(self, error_type, os_error=None):
        super().__init__(f"Paddle inference child could not start ({error_type})")
        self.os_error = os_error


class OCRResourceExhaustedError(OCRWorkerError):
    """子が強制終了（SIGKILL）または cgroup の OOM で消えた。同じ入力・同じ profile では繰り返さない。"""
    error_code = "engine_resource_exhausted"
    retryable = False


class OCRStoppingError(OCRWorkerError):
    error_code = "worker_stopping"
    retryable = True


class OCRLeaseLostError(RuntimeError):
    """lease を失った推論結果を cache/job へ書かないための内部制御例外。"""


TIMEOUT_ERROR_CODE = "timeout"
UNEXPECTED_ERROR_CODE = "engine_failure"
OUT_OF_MEMORY_ERROR_CODE = "oom"


def _retryable_worker_codes(cls: type[OCRWorkerError]) -> set[str]:
    codes = {cls.error_code} if cls.retryable else set()
    for sub in cls.__subclasses__():
        codes |= _retryable_worker_codes(sub)
    return codes


# ワーカーが待ちへ戻す失敗の error_code（試行の上限で failed になったもの）。資源不足・入力の不備などは含めない。
RETRYABLE_ERROR_CODES = frozenset(
    _retryable_worker_codes(OCRWorkerError) | {TIMEOUT_ERROR_CODE, UNEXPECTED_ERROR_CODE}
)
