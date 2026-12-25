"""配布資材と導入先の依存関係を照合する。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path

SET_COMPONENTS = frozenset({"chromium", "libreoffice", "fonts", "docker_engine", "analysis_tools"})
_JQ_PATCH = re.compile(r"((?:jq|libjq1)=[^,=]+ubuntu[0-9]+\.[0-9]{2}\.[0-9]{2})\.([0-9]+)")


_DOCKER_MIN = {
    "docker-ce": (29, 9, 3), "docker-ce-cli": (29, 9, 3),
    "containerd.io": (2, 4, 2), "docker-compose-plugin": (5, 7, 3),
}
_NOBLE = re.compile(r"([0-9]+:)?([0-9]+)\.([0-9]+)\.([0-9]+)-[0-9]+~ubuntu\.24\.04~noble")


def _docker_matches(wanted, installed):
    name, _, version = wanted.partition("=")
    if name == "docker-buildx-plugin":
        return True  # 配布済みイメージを使うため、現地でのビルドは不要。
    floor = _DOCKER_MIN.get(name)
    target = _NOBLE.fullmatch(version)
    if not floor or not target:
        return wanted in installed
    if int(target[2]) != floor[0]:
        return False
    for token in installed:
        key, _, value = token.partition("=")
        actual = _NOBLE.fullmatch(value)
        if key == name and actual and actual.group(1, 2) == target.group(1, 2):
            return tuple(map(int, actual.groups()[1:])) >= floor
    return False


def check_docker(compose, expected, measured, run_text, probe=None):
    """更新前と導入後に、対象の構成を実際の Docker で検査する。"""
    if "docker_engine" not in expected:
        return []
    docker = probe[:-1] if probe else shlex.split(os.environ.get("SHERPA_DOCKER") or "docker")
    if not probe and run_text([*docker, "info"], timeout=20) is None:
        return ["Docker に接続できません。起動状態と実行権限を確認してください。"]
    if run_text([*docker, "compose", "-f", str(compose), "config", "--quiet"], timeout=20) is None:
        return ["Docker Compose で更新先の構成を確認できません。プラグインと設定を確認してください。"]
    if measured.get("docker_engine") != expected["docker_engine"]:
        print(f"Docker の版差を許容しました。導入済み={measured['docker_engine']} / 同梱={expected['docker_engine']}", file=sys.stderr)
    return []


def _matches(component, wanted, installed, *, history):
    if component == "docker_engine":
        return _docker_matches(wanted, installed)
    if wanted in installed:
        return True
    patch = _JQ_PATCH.fullmatch(wanted) if component == "analysis_tools" else None
    if not patch:
        return False
    for token in installed:
        actual = _JQ_PATCH.fullmatch(token)
        if actual and actual[1] == patch[1] and (history or int(actual[2]) >= int(patch[2])):
            return True
    return False


def mismatches(expected: dict[str, str], actual: dict[str, str | None], label: str, *, history=False) -> list[str]:
    bad = []
    for name, want in sorted(expected.items()):
        got = actual.get(name)
        if got is None:
            bad.append(f"{name}: {label}を測れません（欠けている）。要求={want}")
        elif name in SET_COMPONENTS:
            installed = set(got.split(","))
            for token in sorted(set(want.split(","))):
                if not _matches(name, token, installed, history=history):
                    key = token.partition("=")[0]
                    found = sorted(t for t in installed if t.partition("=")[0] == key)
                    bad.append(f"{name}: 要求={token} / {label}={','.join(found) or '未検出'}")
        elif got != want:
            bad.append(f"{name}: パッケージ={want} / {label}={got}")
    return bad


def app_mismatches(expected, recorded, measured):
    bad = mismatches(expected, recorded, "前回の記録", history=True)
    bad += mismatches(expected, measured, "今の環境")
    # 前回の記録にある修正版からの後退も検出する。
    tools = recorded.get("analysis_tools", "")
    if "analysis_tools" in expected and not bad:
        required = {t.partition("=")[0] for t in expected["analysis_tools"].split(",")}
        patches = [t for t in tools.split(",") if _JQ_PATCH.fullmatch(t) and t.partition("=")[0] in required]
        if patches:
            bad += mismatches({"analysis_tools": ",".join(patches)}, measured, "今の環境")
    return bad


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def ocr_models_match(cache: Path, lock: Path) -> bool:
    """単体の更新コマンドでも OCR ワーカーの _tree_digest と同じ形式で照合する。"""
    base = cache / "official_models"
    if not base.is_dir() or base.is_symlink():
        return False
    models = json.loads(lock.read_text(encoding="utf-8"))["models"]
    for model in models:
        name = model["name"]
        if not name or name in (".", "..") or Path(name).name != name:
            return False
        folder = base / name
        if not folder.is_dir() or folder.is_symlink():
            return False
        digest = hashlib.sha256()
        for item in sorted(folder.rglob("*"), key=lambda path: path.relative_to(folder).as_posix()):
            rel = item.relative_to(folder)
            if ".cache" in rel.parts:
                continue
            if item.is_symlink():
                return False
            if item.is_file():
                encoded = rel.as_posix().encode()
                digest.update(len(encoded).to_bytes(4, "big") + encoded + sha256_file(item).encode())
        if digest.hexdigest() != model["tree_sha256"]:
            return False
    return bool(models)
