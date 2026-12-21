"""導入先が許可したチャットの追加機能。定義はデータとしてのみ読み込む。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Revision = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
OutputFormat = Literal["json", "csv", "md"]
_MAX_FIELDS = 6


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PanelField(_Strict):
    id: Identifier
    label: Label
    options: list[Label] = Field(max_length=24)


class Manifest(_Strict):
    version: Literal[1]
    id: Identifier
    name: Label
    base: Literal["investigate", "author"]
    action: Label
    message: str = Field(min_length=1, max_length=512)
    fields: list[PanelField] = Field(max_length=_MAX_FIELDS)
    outputs: list[OutputFormat] = Field(default_factory=list, min_length=1, max_length=3)


class ExtensionChoice(_Strict):
    id: Identifier
    revision: Revision
    output: OutputFormat | None = None
    values: dict[Identifier, Annotated[str, StringConstraints(max_length=256)]] = Field(max_length=_MAX_FIELDS)


@dataclass(frozen=True)
class Definition:
    manifest: Manifest
    revision: str
    prompt: str
    specs: dict[str, dict]


class Unavailable(ValueError):
    pass


def _read(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError
    return data


def _load(root: Path, key: str) -> Definition:
    if not re.fullmatch("[a-z][a-z0-9-]{0,31}", key) or key in {"investigate", "author"}:
        raise ValueError
    folder = root / key
    if not root.is_absolute() or folder.is_symlink():
        raise ValueError
    data = _read(folder / "manifest.json", 16384)
    spec = Manifest.model_validate_json(data)
    if spec.id != key or not spec.message.strip() or spec.name in {"調べる", "作る"}:
        raise ValueError
    for attr in ("id", "label"):
        if len({getattr(f, attr) for f in spec.fields}) != len(spec.fields):
            raise ValueError
    if any(len(set(f.options)) != len(f.options) for f in spec.fields):
        raise ValueError
    raw = _read(folder / "prompt.md", 32768)
    prompt = raw.decode().strip()
    if not prompt or "\0" in prompt:
        raise ValueError
    revision = hashlib.sha256(data + b"\0" + raw)
    specs = {}
    if spec.outputs:
        from .extension_outputs import load_spec
        if spec.base != "author" or len(set(spec.outputs)) != len(spec.outputs):
            raise ValueError
        specs = load_spec(folder, spec.outputs)
        if set(specs) != set(spec.outputs):
            raise ValueError
        revision.update(b"\0" + json.dumps(specs, allow_nan=False).encode())
    return Definition(spec, revision.hexdigest(), prompt, specs)


def catalog(*, check=False) -> dict[str, Definition]:
    root = Path(os.getenv("SHERPA_CHAT_EXTENSIONS_DIR", ""))
    result = {}
    names = set()
    for key in os.getenv("SHERPA_CHAT_EXTENSIONS", "").split(","):
        key = key.strip()
        if not key:
            continue
        try:
            item = _load(root, key)
            if item.manifest.name in names:
                raise ValueError
        except (ValueError, OSError):
            if check:
                raise SystemExit("拡張の設定・名前の重複・ファイルを確認してください。") from None
            logging.getLogger(__name__).warning("読み込めないチャット拡張を除外しました。")
            continue
        names.add(item.manifest.name)
        result[key] = item
    return result


def panels() -> list[dict]:
    return [dict(d.manifest.model_dump(exclude={"version"}, exclude_unset=True), revision=d.revision)
            for d in catalog().values()]


def resolve(choice: ExtensionChoice, lens: str | None) -> Definition:
    item = catalog().get(choice.id)
    if not item or choice.revision != item.revision:
        raise Unavailable("拡張が変更または停止されました。画面を再読み込みしてください。")
    if item.specs or choice.output is not None:
        if choice.output not in item.specs:
            raise ValueError
    fields = item.manifest.fields
    if lens != item.manifest.base or set(choice.values) != {f.id for f in fields}:
        raise ValueError
    for field in fields:
        value = choice.values[field.id]
        if "\0" in value or (field.options and value not in field.options):
            raise ValueError
    return item


def prepare(request: dict, settings: dict | None) -> tuple[str, dict]:
    """実行直前にも定義を照合し、入力値は利用者の質問として扱う。"""
    choice = ExtensionChoice.model_validate(request["extension"])
    item = resolve(choice, request["lens"])
    params = {f.label: choice.values[f.id] for f in item.manifest.fields}
    message = request["message"] + "\n\n【" + item.manifest.name + "】"
    if params:
        message += " " + json.dumps(params, ensure_ascii=False)
    context = [item.revision, choice.values, request["world"], request["scope_all"],
               sorted(request["scope_paths"]), request["layer"]]
    output = item.specs.get(choice.output) if choice.output else None
    if output:
        context.append(choice.output)
        message += "（出力形式 " + choice.output.upper() + "）"
    stamp = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
    return message, {**(settings or {}), "_chat_extension": (stamp, item.prompt, output)}


def apply(plan: dict, extension: tuple[str, str, dict | None]) -> None:
    from . import keys, send_target
    target = plan["target"]
    if not send_target.confirmable(target):
        raise Unavailable("拡張の送信先を確認できません。")
    stamp, prompt, output = extension
    provider = plan["provider"]
    destination = provider._ollama_base_url or keys.openai_key_target(provider._system_settings or {})
    if not destination:
        raise Unavailable("拡張の接続先を確認できません。")
    identity = json.dumps([stamp, target, destination, provider.model])
    plan["target"] = "extension:" + hashlib.sha256(identity.encode()).hexdigest()
    if output:
        from .extension_outputs import instructions
        prompt += "\n\n" + instructions(output)
        provider._extension_output = output
    provider._uses_chat_extension = True
    provider.system_prompt = (provider.system_prompt or "") + "\n\n【今回の作業指示】\n" + prompt


if __name__ == "__main__":
    entries = catalog(check=True)
    if not entries:
        raise SystemExit("有効な拡張がありません。SHERPA_CHAT_EXTENSIONS を確認してください。")
    for ident, entry in entries.items():
        print(ident, entry.manifest.name, entry.revision[:12])
