"""導入先が許可したチャットの追加機能。定義はデータとしてのみ読み込む。"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from . import plugin_directory
from .extension_outputs import instructions, load_spec, read_file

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


class DefinitionError(ValueError):
    """管理者に表示できる固定の読み込みエラー。"""


def _manifest(folder: Path, key: str) -> tuple[Manifest, bytes]:
    data = read_file(folder, "manifest.json", 16384)
    spec = Manifest.model_validate_json(data)
    if spec.id != key or not spec.message.strip() or spec.name in {"調べる", "作る"}:
        raise ValueError
    for attr in ("id", "label"):
        if len({getattr(f, attr) for f in spec.fields}) != len(spec.fields):
            raise ValueError
    if any(len(set(f.options)) != len(f.options) for f in spec.fields):
        raise ValueError
    if spec.outputs and (spec.base != "author" or len(set(spec.outputs)) != len(spec.outputs)):
        raise ValueError
    return spec, data


def _load(root: Path, key: str) -> Definition:
    folder = root / key
    if not root.is_absolute() or folder.is_symlink():
        raise DefinitionError("プラグインの配置先を確認してください。")
    try:
        spec, data = _manifest(folder, key)
    except (ValueError, OSError):
        raise DefinitionError("manifest.json の配置、読み取り権限、定義を確認してください。") from None
    try:
        raw = read_file(folder, "prompt.md", 32768)
        prompt = raw.decode().strip()
        if not prompt or "\0" in prompt:
            raise ValueError
    except (ValueError, OSError):
        raise DefinitionError("prompt.md の配置、読み取り権限、本文を確認してください。") from None
    revision = hashlib.sha256(data + b"\0" + raw)
    specs = {}
    if spec.outputs:
        try:
            specs = load_spec(folder, spec.outputs)
        except ValueError as exc:
            raise DefinitionError(str(exc) or "出力定義を確認してください。") from None
        revision.update(b"\0" + json.dumps(specs, allow_nan=False).encode())
    return Definition(spec, revision.hexdigest(), prompt, specs)


def catalog(*, check=False, errors: dict[str, str] | None = None,
            active: list[str] | None = None, discover=False) -> dict[str, Definition]:
    root = plugin_directory.directory()
    result = {}
    names = set()
    if check:
        active = plugin_directory.enabled(None)
    elif active is None:
        if not discover and not root.is_dir():
            return {}
        active = plugin_directory.enabled(plugin_directory.switches())
    candidates = plugin_directory.discover() if discover or check else []
    for key in dict.fromkeys([*active, *candidates]):
        try:
            if not plugin_directory.valid_id(key):
                key = "（無効な ID）"
                raise DefinitionError("許可一覧のプラグイン ID を確認してください。")
            item = _load(root, key)
            if item.manifest.name in names:
                raise DefinitionError("manifest.json の表示名が別のプラグインと重複しています。")
        except (ValueError, OSError) as exc:
            if errors is not None:
                errors[key] = str(exc) if isinstance(exc, DefinitionError) else "定義を読み込めません。"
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


def task_prompt(prompt: str, automatic: str = "") -> str:
    return "【今回の作業指示】\n" + prompt + ("\n\n" + automatic if automatic else "")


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
        provider._extension_output = output
    provider._uses_chat_extension = True
    provider.system_prompt = (provider.system_prompt or "") + "\n\n" + task_prompt(prompt, instructions(output) if output else "")


if __name__ == "__main__":
    entries = catalog(check=True)
    if not entries:
        raise SystemExit("定義がありません。プラグインの配置先を確認してください。")
    for ident, entry in entries.items():
        print(ident, entry.manifest.name, entry.revision[:12])
