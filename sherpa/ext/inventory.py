"""公開先の原本台帳と、キー・範囲・世代に結びついた一覧の続き。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException

from sherpa import path_rules
from sherpa.ext.common import _resolve_world_or_error
from sherpa.ingest.text_kind import is_sensitive_doc_id
from sherpa.publication import binding, manifest, state


_PAGE_KEY = secrets.token_bytes(32)


def resync():
    return HTTPException(409, {"code": "resync_required", "message": "一覧を先頭から取得し直してください。"})


def clean(path: str) -> str:
    try:
        if path_rules.normalize_path(path) != path or (len(path) > 1 and path[1] == ":"):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "資料フォルダからの相対パスを指定してください。") from None
    return path


def readable_name(path: str) -> bool:
    return (len(path) <= 4096 and not path.startswith("/") and "\\" not in path and "\0" not in path
            and not (len(path) > 1 and path[1] == ":")
            and all(p not in ("", ".", "..") and not is_sensitive_doc_id(p) for p in path.split("/")))


@dataclass
class Inventory:
    world: str
    root: Path
    generation: str
    files: dict
    rules: path_rules.Rules

    def version(self, name):
        from .doc import document_version
        entry = self.files.get(name)
        if not entry or not readable_name(name) or self.rules.excluded(name):
            return None
        return document_version(self.world, name, published=entry, root=self.root)

    def archive_member(self, name):
        from sherpa import safe_open
        from sherpa.ingest.archive_extract import archive_kind
        import os

        parts = name.split("/")
        if not readable_name(name) or self.rules.excluded(name):
            return False
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            entry = self.files.get(parent)
            if not entry or not archive_kind(parent) or self.rules.excluded(parent):
                continue
            try:
                fd = safe_open.open_file_nofollow_walk(self.root, tuple(parts[:i]))
                with os.fdopen(fd, "rb") as stream:
                    st = os.fstat(stream.fileno())
                    return entry[:3] == [st.st_mtime_ns, st.st_ctime_ns, st.st_size]
            except (FileNotFoundError, NotADirectoryError, PermissionError):
                return False
            except OSError:
                raise HTTPException(503, "アーカイブを確認できません。") from None
        return False

    def documents(self, prefixes, after):
        for name in sorted(self.files):
            if name > after and name.startswith(prefixes):
                version = self.version(name)
                if version:
                    yield {"doc_id": name, "version": version}

    def folders(self, parent, after):
        prefix = parent + "/" if parent else ""
        groups = {}
        for name in self.files:
            if name.startswith(prefix):
                part, sep, rest = name[len(prefix):].partition("/")
                if sep and part > after:
                    groups.setdefault(part, []).append((rest, name))
        for part in sorted(groups):
            try:
                clean(prefix + part)
            except HTTPException:
                continue
            candidates = groups[part]
            visible = child = False
            for rest, name in candidates:
                segment, sep, _ = rest.partition("/")
                if not sep and visible:
                    continue
                if self.version(name) is None:
                    continue
                visible = True
                if sep:
                    try:
                        clean(prefix + part + "/" + segment)
                    except HTTPException:
                        continue
                    child = True
                    break
            if visible:
                yield {"name": part, "path": prefix + part, "has_children": child}


def ready(slot):
    return bool(slot and slot.get("status") == "ready" and slot.get("access") and slot.get("sig"))


def inventory(world: str) -> Inventory:
    slot = binding.current(world)
    if not ready(slot):
        raise resync()
    root = _resolve_world_or_error(world)
    try:
        stat = root.stat()
        rules = path_rules.rules_for(world)
        access = manifest.digest([str(root.resolve()), stat.st_dev, stat.st_ino, path_rules.snapshot_env(world, rules)])
    except (OSError, path_rules.PathRulesUnavailable):
        raise HTTPException(503, "公開範囲を確認できません。") from None
    if slot["access"] != access:
        raise resync()
    files = state.files(world, slot)
    if files is None:
        raise HTTPException(503, "公開台帳を読み取れません。")
    return Inventory(world, root, slot["id"], files, rules)


class Page:
    """公開済みの最後の名前を使う。非公開行の位置・件数は渡さない。"""

    def __init__(self, view, key, scope, limit, cursor):
        ctx = [view.world, view.generation, key["key_id"], key["permissions"],
               sorted(key["allowed_worlds"]) if key["allowed_worlds"] is not None else None, scope, limit]
        self._binding = hmac.digest(_PAGE_KEY, manifest.digest(ctx).encode(), "sha256")
        self.limit = limit
        self.after = ""
        self.expires = int(time.time()) + 3600
        if cursor is not None:
            self._resume(cursor)

    def _stamp(self, encoded):
        return hmac.new(self._binding, encoded.encode(), hashlib.sha256).hexdigest()

    def _resume(self, token):
        encoded, _, stamp = token.partition(".")
        if not token.isascii() or not hmac.compare_digest(self._stamp(encoded), stamp):
            raise resync()
        self.after, self.expires = json.loads(base64.urlsafe_b64decode(encoded))
        if self.expires <= time.time():
            raise resync()

    def collect(self, rows, field):
        from itertools import islice
        found = list(islice(rows, self.limit + 1))
        if len(found) <= self.limit:
            return found, None
        found.pop()
        payload = json.dumps([found[-1][field], self.expires], ensure_ascii=False).encode()
        encoded = base64.urlsafe_b64encode(payload).decode()
        return found, encoded + "." + self._stamp(encoded)


def download_entry(world, name):
    """公開台帳にない原本はサイズや形式の判定より前に拒否する。"""
    if not binding.current(world):
        return None
    view = inventory(world)
    entry = view.files.get(name)
    if entry and len(entry) == 4 and readable_name(name) and not view.rules.excluded(name):
        return entry
    if view.archive_member(name):
        return None
    raise HTTPException(404, "文書が見つかりません")
