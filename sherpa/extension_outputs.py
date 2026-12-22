"""チャット拡張の出力定義と、登録前の成果物の検査。"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import stat
import unicodedata
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .safe_open import open_file_nofollow_walk

_DEFINITION_BYTES = 32 * 1024
_OUTPUT_BYTES = 2 * 1024 * 1024
_DRAFT = "https://json-schema.org/draft/2020-12/schema"


class OutputError(ValueError):
    """利用者に表示できる固定文と位置情報だけで検査結果を伝える。"""


def read_file(folder: Path, name: str, limit: int) -> bytes:
    try:
        fd = open_file_nofollow_walk(folder, (name,))
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                raise ValueError
            if meta.st_size > limit:
                raise OutputError(f"ファイルが容量の上限（{limit:,} バイト）を超えています。")
            data = stream.read(limit + 1)
            if len(data) > limit or len(data) != meta.st_size:
                raise ValueError
            return data
    except OSError:
        raise ValueError("ファイルを安全に読み取れません。") from None


def _object(items):
    value = dict(items)
    if len(value) != len(items):
        raise OutputError("同じ項目名が重複しています。")
    return value


def _number(raw):
    value = float(raw)
    try:
        exact = Decimal(raw)
        if not math.isfinite(value) or exact != Decimal(str(value)):
            raise ValueError
    except InvalidOperation:
        raise ValueError from None
    return int(exact) if value.is_integer() else value


def _json(data):
    value = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_object,
                       parse_constant=_number, parse_float=_number)
    json.dumps(value, ensure_ascii=False).encode()
    return value


def _check_tree(value, depth=0):
    if depth > 32:
        raise ValueError
    if isinstance(value, dict):
        if {"$ref", "$dynamicRef", "$recursiveRef", "$id", "$anchor", "$dynamicAnchor"} & value.keys():
            raise ValueError
        if value.get("$schema", _DRAFT) != _DRAFT:
            raise ValueError
        for child in value.values():
            _check_tree(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _check_tree(child, depth + 1)


def _formula(cell):
    text = unicodedata.normalize("NFKC", cell)
    for char in text:
        if char in "\r\n\t":
            return True
        if not char.isspace() and unicodedata.category(char) not in ("Cf", "Cc"):
            return char in "=+-@"
    return False


def _definition(folder, fmt):
    spec = {"format": fmt}
    if fmt == "json":
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError

        schema = _json(read_file(folder, "schema.json", _DEFINITION_BYTES))
        if not isinstance(schema, dict) or not schema:
            raise ValueError
        _check_tree(schema)
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError:
            raise ValueError from None
        spec["schema"] = schema
    elif fmt == "csv":
        columns = _json(read_file(folder, "columns.json", _DEFINITION_BYTES))
        if not isinstance(columns, list) or not columns:
            raise ValueError
        if any(not isinstance(c, str) or not c.strip() or "\x00" in c or _formula(c) for c in columns):
            raise ValueError
        if len(set(columns)) != len(columns):
            raise ValueError
        spec["columns"] = columns
    elif fmt != "md":
        raise ValueError
    return spec


def load_spec(folder: Path, formats: list[str]) -> dict[str, dict]:
    """固定名の定義だけを読み、サーバーで確認した仕様を返す。"""
    if not isinstance(formats, list) or not all(isinstance(f, str) for f in formats):
        raise ValueError
    if len(set(formats)) != len(formats) or folder.is_symlink():
        raise ValueError
    result = {}
    for fmt in formats:
        try:
            result[fmt] = _definition(folder, fmt)
        except (RecursionError, ArithmeticError, ValueError, TypeError):
            filename = {"json": "schema.json", "csv": "columns.json"}.get(fmt, "manifest.json")
            raise ValueError(f"{filename} の配置、読み取り権限、定義を確認してください。") from None
    return result


def instructions(spec: dict) -> str:
    fmt = spec["format"]
    base = (f"作業ディレクトリ直下に UTF-8 の .{fmt} ファイルを1つだけ作成してください。"
            "上限は2 MiBです。ほかの成果物やリンクは作成しないでください。")
    if fmt == "json":
        return (base + "回答本文に JSON を書くだけでは保存されません。"
                "出力前に根拠を確認し、根拠が足りない場合は内容を捏造しないでください。"
                "作成後にファイルを読み直し、構文と次の JSON Schema を確認して、誤りがあれば同じファイルを修正してください。\n"
                + json.dumps(spec["schema"], ensure_ascii=False))
    if fmt == "csv":
        return (base + "カンマ区切りで、次の列名と順番のヘッダーと1行以上のデータを書いてください。"
                "表計算の数式と解釈される値は使わないでください。\n" + json.dumps(spec["columns"], ensure_ascii=False))
    return base + "Markdown の本文を書いてください。"


def _schema_reason(error):
    reason = {
        "required": "必須項目がありません。",
        "type": "値の種類が違います。",
        "additionalProperties": "指定外の項目があります。",
        "maximum": "数値が上限を超えています。",
        "minimum": "数値が下限を下回っています。",
        "exclusiveMaximum": "数値が指定された境界値以上です。",
        "exclusiveMinimum": "数値が指定された境界値以下です。",
        "multipleOf": "数値が指定された値の倍数ではありません。",
        "uniqueItems": "配列に同じ内容が重複しています。",
        "minItems": "件数が少なすぎます。",
        "maxItems": "件数が多すぎます。",
        "minLength": "文字数が少なすぎます。",
        "maxLength": "文字数が多すぎます。",
        "enum": "指定された選択肢にない値があります。",
        "pattern": "文字列の形式が違います。",
    }.get(error.validator, "指定された条件を満たしていません。")
    indices = [f"{part + 1}件目" for part in error.path if isinstance(part, int)]
    where = f"（配列の{'の'.join(indices[:4])}）" if indices else ""
    return f"JSON の定義に合いません{where}。{reason}"


def _validate(data, spec):
    text = data.decode("utf-8-sig")
    if not text.strip():
        raise OutputError("ファイルが空です。")
    if spec["format"] != "json" and "\x00" in text:
        raise ValueError
    if spec["format"] == "json":
        from jsonschema import Draft202012Validator

        error = next(Draft202012Validator(spec["schema"]).iter_errors(_json(data)), None)
        if error is not None:
            raise OutputError(_schema_reason(error))
    elif spec["format"] == "csv":
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        if next(reader, None) != spec["columns"]:
            raise ValueError
        count = 0
        for row in reader:
            if len(row) != len(spec["columns"]) or any(_formula(c) for c in row):
                raise ValueError
            count += 1
        if not count:
            raise ValueError
    elif spec["format"] != "md":
        raise ValueError


def validated_file(folder: Path, before: set, spec: dict, limit: int) -> tuple[Path, bytes]:
    """指定された成果物が一つだけあることを確認し、検査したバイト列を返す。"""
    if folder.is_symlink():
        raise ValueError
    candidate = None
    for path in folder.iterdir():
        if path.name in {".agents", ".tmp", "AGENTS.md"} or path in before:
            continue
        if candidate is not None:
            raise OutputError("作業場所に複数の出力があります。ファイルは1つだけ作成してください。")
        candidate = path
    if candidate is None:
        raise OutputError("作業場所の直下にファイルが作成されませんでした。")
    if candidate.is_symlink() or not candidate.is_file():
        raise OutputError("フォルダやリンクは保存できません。")
    if candidate.suffix.lower() != "." + spec["format"]:
        raise OutputError("ファイルの拡張子が指定と違います。")
    data = read_file(folder, candidate.name, min(limit, _OUTPUT_BYTES))
    try:
        _validate(data, spec)
    except OutputError:
        raise
    except UnicodeDecodeError:
        raise OutputError("ファイルを UTF-8 として読み取れません。") from None
    except json.JSONDecodeError as exc:
        raise OutputError(f"{exc.lineno}行目の{exc.colno}列目で JSON の構文に誤りがあります。") from None
    except (ValueError, TypeError, RecursionError, ArithmeticError, csv.Error):
        raise OutputError("ファイルの内容が指定された形式に合いません。") from None
    return candidate, data

def isolate_failed_attempt(folder: Path, before: set) -> None:
    """再開失敗時の新規出力を再試行の作業領域から外す。"""
    import tempfile

    if folder.is_symlink():
        raise ValueError
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix="discard-") as quarantine:
        for path in folder.iterdir():
            if path.name not in {".agents", ".tmp", "AGENTS.md"} and path not in before:
                path.rename(Path(quarantine) / path.name)
