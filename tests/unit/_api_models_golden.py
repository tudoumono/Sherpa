"""API の応答・入力の型（pydantic のモデル）の形と振る舞いを固定する補助。

試験（test_api_models_golden.py）と期待値の作り直し・比べ（scripts/api_models_golden.py）が共用する。test_ 接頭辞でないので収集されない。
ケースは部品 `sherpa.api_models` の下位モジュールの最上位にある pydantic のモデルと、`_OTHERS` のモデル 1 つ（クラスの名前）。
持つ値はモジュールの名前に依らない:

- `schemas`: `model_json_schema` の validation・serialization（鍵は並べ替えない。`$defs` は名前の並びだけ）。
- `shape`: 継承の並び（クラスの名前だけ）・欄ごとの必須かどうか・既定値の repr・別名・`model_config`。
- `behavior`: 代表の値を通した書き出し（`mode="json"` と JSON の文字列）・空の入力のエラー・欄ごとに型の違う値を入れたときのエラー
  （`type` と `loc`）・既定値だけで作れるモデルの `model_dump()` の鍵の並び。
"""
from __future__ import annotations

import difflib
import json
import types
import typing
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "api_models"
PARTS = ("schemas", "shape", "behavior")
_DATETIME_IN = "2026-01-02T03:04:05Z"
_WRONG = {int: "1", str: 1, float: "x", bool: "x"}
_MAX_DEPTH = 6


# 部品の外の型のモジュールのうち、ケースにするモデルの名前。
_OTHERS = {
    "sherpa.schemas_admin_users": ("AdminUserCreateResponse", "AdminUserImportResponse", "AdminUserPatchResponse"),
    "sherpa.schemas_resolve": ("WorldResolveSettingsResponse",),
    "sherpa.schemas_workspace": ("WorkspaceFileDeleteResponse", "WorkspaceFileRow", "WorkspaceFileUploadResponse",
                                 "WorkspaceFilesListResponse", "WorkspaceSearchResponse"),
}


def models() -> dict[str, type]:
    """ケースの名前 → モデル（部品の下位モジュールの最上位から読める pydantic のモデル・`BaseModel` 自身は除く）。"""
    import importlib
    import pkgutil

    from pydantic import BaseModel

    import sherpa.api_models as part

    out: dict[str, type] = {}
    for sub in sorted(m.name for m in pkgutil.iter_modules(part.__path__)):
        for name, value in vars(importlib.import_module(f"{part.__name__}.{sub}")).items():
            if isinstance(value, type) and issubclass(value, BaseModel) and value is not BaseModel:
                assert out.setdefault(name, value) is value, name
    for module, names in _OTHERS.items():
        for name in names:
            out[name] = getattr(importlib.import_module(module), name)
    return out


def cases() -> list[str]:
    return sorted(models())


def golden_path(part: str) -> Path:
    return GOLDEN_DIR / f"{part}.json"


def _strip(tp: Any) -> Any:
    """`Annotated[X, …]` の X と、`X | None` の None でない方（先頭）。"""
    while True:
        origin = typing.get_origin(tp)
        if origin is typing.Annotated:
            tp = typing.get_args(tp)[0]
        elif origin in (typing.Union, types.UnionType):
            tp = [a for a in typing.get_args(tp) if a is not type(None)][0]
        else:
            return tp


def _sample(tp: Any, depth: int) -> Any:
    from datetime import datetime

    from pydantic import BaseModel

    tp = _strip(tp)
    origin = typing.get_origin(tp)
    if tp is Any:
        return {"a": 1}
    if origin is typing.Literal:
        return typing.get_args(tp)[0]
    if origin is list:
        return [_sample(typing.get_args(tp)[0], depth + 1)] if depth < _MAX_DEPTH else []
    if origin is dict:
        return {"k": _sample(typing.get_args(tp)[1], depth + 1)} if depth < _MAX_DEPTH else {}
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        return sample_input(tp, depth + 1)
    if tp is datetime:
        return _DATETIME_IN
    for scalar, value in ((bool, True), (int, 1), (float, 1.5), (str, "x")):
        if tp is scalar:
            return value
    if tp is dict:
        return {"k": 1}
    if tp is list:
        return [1]
    raise TypeError(f"代表の値を作れない型: {tp!r}")


def sample_input(cls, depth: int = 0) -> dict:
    """全部の欄（任意の欄も）に代表の値を入れた入力（鍵は別名）。"""
    return {(f.alias or name): _sample(f.annotation, depth) for name, f in cls.model_fields.items()}


def _errors(cls, data: Any) -> list:
    from pydantic import ValidationError

    try:
        cls.model_validate(data)
    except ValidationError as e:
        return [{"type": err["type"], "loc": list(err["loc"])} for err in e.errors(include_url=False)]
    return []


def _wrong_value(tp: Any) -> Any:
    base = _strip(tp)
    if typing.get_origin(base) is typing.Literal:
        return "__not_a_choice__"
    return _WRONG.get(base, _WRONG.get(type(base), None)) if isinstance(base, type) else None


def _schemas(cls) -> dict:
    out = {}
    for mode in ("validation", "serialization"):
        schema = cls.model_json_schema(mode=mode)
        defs = schema.pop("$defs", None)
        out[mode] = {"schema": schema, "defs": list(defs or {})}
    return out


def _shape(cls) -> dict:
    fields = {}
    for name, f in cls.model_fields.items():
        row = {"required": f.is_required(), "alias": f.alias, "factory": f.default_factory is not None}
        if not f.is_required():
            row["default"] = repr(f.get_default(call_default_factory=True))
        fields[name] = row
    return {"mro": [c.__name__ for c in cls.__mro__],
            "fields": fields,
            "config": {k: repr(v) for k, v in cls.model_config.items()}}


def _behavior(cls) -> dict:
    data = sample_input(cls)
    out: dict[str, Any] = {"input": data}
    errors = _errors(cls, data)
    if errors:
        out["sample_errors"] = errors
    else:
        model = cls.model_validate(data)
        out["dump_json_mode"] = model.model_dump(mode="json")
        out["dump_json_mode_by_alias"] = model.model_dump(mode="json", by_alias=True)
        out["dump_json"] = model.model_dump_json()
    out["empty_errors"] = _errors(cls, {})
    rejects = {}
    for name, f in cls.model_fields.items():
        wrong = _wrong_value(f.annotation)
        if wrong is None:
            continue
        rejects[name] = _errors(cls, {**data, (f.alias or name): wrong})
    out["rejects"] = rejects
    if not any(f.is_required() for f in cls.model_fields.values()):
        made = cls()
        out["defaults_keys"] = list(made.model_dump().keys())
        out["defaults_dump"] = made.model_dump(mode="json")
    return out


def case_payload(name: str) -> dict:
    """1 つのモデルの `{部分: 値}`。"""
    cls = models()[name]
    return {"schemas": _schemas(cls), "shape": _shape(cls), "behavior": _behavior(cls)}


def read_golden(part: str) -> dict:
    return json.loads(golden_path(part).read_text(encoding="utf-8"))


def _compact(value: Any, depth: int = 0) -> str:
    """モデル → 鍵 → 値を 1 行にした JSON（差分を行で読める）。"""
    pad = " " * (depth + 1)
    if isinstance(value, dict) and depth < 2 and value:
        body = ",\n".join(f"{pad}{json.dumps(k, ensure_ascii=False)}: {_compact(v, depth + 1)}" for k, v in value.items())
        return "{\n" + body + "\n" + " " * depth + "}"
    return json.dumps(value, ensure_ascii=False)


def write_golden(part: str, data: dict) -> None:
    path = golden_path(part)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_compact(data) + "\n", encoding="utf-8")


def diff_lines(old: Any, new: Any, name: str) -> list[str]:
    a = json.dumps(old, ensure_ascii=False, indent=1).splitlines()
    b = json.dumps(new, ensure_ascii=False, indent=1).splitlines()
    return [line.rstrip("\n") for line in difflib.unified_diff(a, b, f"old/{name}", f"new/{name}", n=2, lineterm="")]


def import_check(repo: Path) -> None:
    """`repo` の sherpa が読まれていることを確かめる（比べる側の木の取り違えを防ぐ）。"""
    import sherpa
    if not Path(sherpa.__file__).resolve().is_relative_to(repo.resolve()):
        raise SystemExit(f"sherpa が {repo} から読まれていません: {sherpa.__file__}")
