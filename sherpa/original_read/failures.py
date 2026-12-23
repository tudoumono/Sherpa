"""原本の解析で確認できた原因だけを固定文で返す。例外の内容は外に出さない。"""
from __future__ import annotations

from zipfile import BadZipFile

from . import base

MESSAGES = {
    "document_format": "資料の形式を認識できません。形式違い、破損、保護の有無を確認してください。",
    "document_protected": "資料が暗号化されています。読み取り可能な原本を確認してください。",
    "document_limit": "資料が読み取り上限を超えたか、安全に展開できません。",
    "reader_missing": "読み取りに必要なライブラリを読み込めません。サーバーの導入状況を確認してください。",
    "reader_failed": "読み取り処理を実行できませんでした。資料の状態は未確認です。",
    "read_unknown": "原本の解析に失敗しました。資料と読み取り処理のどちらが原因かは未確認です。",
    "tool_deadline_exceeded": "処理が制限時間を超えました。",
}


class ReadFailure(ValueError):
    def __init__(self, code):
        super().__init__(MESSAGES[code])
        self.code = code


def classify(exc):
    if isinstance(exc, ReadFailure):
        return exc.code
    if isinstance(exc, (TimeoutError, base._TimeOver)):
        return "tool_deadline_exceeded"
    if isinstance(exc, ImportError):
        return "reader_missing"
    if isinstance(exc, (MemoryError, AssertionError, TypeError, AttributeError, NameError)):
        return "reader_failed"
    if isinstance(exc, BadZipFile):
        return "document_format"
    # 任意の解析器を他形式のエラー処理中に import しない。
    kind = (type(exc).__module__, type(exc).__name__)
    if kind == ("pypdfium2._helpers.misc", "PdfiumError"):
        return {3: "document_format", 4: "document_protected"}.get(getattr(exc, "err_code", None), "read_unknown")
    if kind == ("pdfminer.pdfdocument", "PDFPasswordIncorrect"):
        return "document_protected"
    if kind in {("lxml.etree", "XMLSyntaxError"), ("pdfminer.pdfparser", "PDFSyntaxError")}:
        return "document_format"
    return "read_unknown"


def result(exc):
    code = classify(exc)
    return {"error": MESSAGES[code], "error_code": code}
