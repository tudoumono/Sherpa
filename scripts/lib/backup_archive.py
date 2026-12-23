"""停止中に取得した各ストアの物理バックアップを展開せず検査する。"""
from __future__ import annotations

import gzip
import json
import posixpath
import re
import stat
import sys
import tarfile
import unicodedata
from pathlib import Path

STORES = {
    "pg": ("PostgreSQL", (r"PG_VERSION", r"global/pg_control", r"base/[0-9]+/[0-9]+")),
    "neo4j": ("Neo4j", (r"databases/system/neostore", r"databases/(?!system/)[^/]+/neostore")),
    "es": ("Elasticsearch", (r"_state/(?:node-[0-9]+\.st|segments_[a-z0-9]+)",)),
}


PLUGIN_ID = re.compile("[a-z][a-z0-9-]{0,31}")
DEFINITIONS = {"manifest.json", "prompt.md", "schema.json", "columns.json"}


def plugin_dir(value):
    """配置先はプラグイン専用とし、親も含めリンクを辿らない。"""
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or any(ord(c) < 32 for c in value):
        raise ValueError("SHERPA_CHAT_EXTENSIONS_DIR には専用の絶対パスを指定してください。")
    for part in (*reversed(path.parents), path):
        try:
            mode = part.lstat().st_mode
        except FileNotFoundError:
            return path
        if not stat.S_ISDIR(mode):
            raise ValueError("プラグインの配置先にはリンクや通常ファイルを指定できません。")
    return path


def matches_plugin(key, raw):
    """独自の配置先を他のアプリの manifest と区別する。"""
    if len(raw) > 16384:
        return False
    try:
        spec = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    return (isinstance(spec, dict) and spec.get("version") == 1
            and spec.get("id") == key
            and spec.get("base") in ("investigate", "author"))


def plugin_files(path, *, warn=False):
    """配置先の取り違えとリンクを拒否し、定義のある候補だけを返す。"""
    def exclude(item):
        if warn:
            print(f"警告: プラグインの控えから除外しました: {str(item.relative_to(path))!r}", file=sys.stderr)

    if not path.exists():
        return []
    children = list(path.iterdir())
    dedicated = path == Path.cwd() / "chat-extensions"
    metadata_only = True
    selected = []
    for child in children:
        info = child.lstat()
        mode = info.st_mode
        if child.name not in {"README.md", ".DS_Store"} or not stat.S_ISREG(mode) or info.st_nlink != 1:
            metadata_only = False
        if stat.S_ISLNK(mode):
            raise ValueError("プラグインの配置先にリンクがあります。")
        if not stat.S_ISDIR(mode) or not PLUGIN_ID.fullmatch(child.name) or child.name in {"investigate", "author"}:
            exclude(child)
            continue
        files = {}
        for item in child.iterdir():
            if item.name not in DEFINITIONS:
                exclude(item)
                continue
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
                raise ValueError("プラグインの定義にリンクがあります。")
            if not stat.S_ISREG(info.st_mode):
                exclude(item)
                continue
            files[item.name] = item
        if "manifest.json" in files:
            if not dedicated:
                with files["manifest.json"].open("rb") as stream:
                    dedicated = matches_plugin(child.name, stream.read(16385))
            selected.extend([child, *files.values()])
        else:
            exclude(child)
    if not dedicated and not metadata_only:
        raise ValueError("プラグイン専用のフォルダを指定してください。")
    return selected


def backup_plugins(path, destination):
    files = plugin_files(path, warn=True)
    with tarfile.open(destination, "w:gz") as archive:
        for item in files:
            archive.add(item, arcname=str(item.relative_to(path)), recursive=False)


def record_plugin(entries, name, info):
    directory, regular = info.isdir(), info.isfile()
    if name == "." and directory:
        return
    parent, base = posixpath.split(name)
    if directory:
        valid = not parent and PLUGIN_ID.fullmatch(base)
    else:
        valid = regular and (name in {"README.md", ".DS_Store"} or PLUGIN_ID.fullmatch(parent))
    if not valid or name in entries:
        raise ValueError("プラグイン専用のフォルダを指定し、リンクや重複を除いてください。")
    entries[name] = directory


def check_manifests(entries):
    for name, directory in entries.items():
        folder = name if directory else posixpath.dirname(name)
        if folder and f"{folder}/manifest.json" not in entries:
            raise ValueError("プラグインの配置先に manifest.json のないフォルダがあります。")


def check_missing_paths(value, others):
    """未作成の末尾は大文字小文字や正規化の違いで同じ場所になり得る。"""
    def parts(path):
        return tuple(unicodedata.normalize("NFC", part).casefold() for part in path.parts)

    path = Path(value)
    for other in map(Path, others):
        if path.exists() and other.exists():
            continue
        depth = min(len(path.parts), len(other.parts))
        if parts(path)[:depth] == parts(other)[:depth]:
            raise ValueError("プラグインの配置先が他の置き場と重なっています。")


def check_member(member):
    name = member.name
    if name.startswith("/") or ".." in name.split("/"):
        raise ValueError("展開先の外を指す危険な path があります")
    if member.issym() or member.islnk():
        if member.linkname.startswith("/") or ".." in member.linkname.split("/"):
            raise ValueError("展開先の外を指すリンクがあります")
    elif not (member.isfile() or member.isdir()):
        raise ValueError("通常のファイル、フォルダ、リンク以外の項目があります")


class StrictMember(tarfile.TarInfo):
    """途中で壊れたヘッダーを末尾として扱わない。"""

    @classmethod
    def fromtarfile(cls, archive):
        try:
            return super().fromtarfile(archive)
        except tarfile.EOFHeaderError:
            raise
        except tarfile.HeaderError as exc:
            raise tarfile.ReadError("invalid tar header") from exc


def inspect_archive(path, kind):
    label, patterns = STORES.get(kind, (kind, ()))
    missing = set(patterns)
    entries = {}
    count = size = 0
    with gzip.open(path, "rb") as data:
        with tarfile.open(fileobj=data, mode="r|", tarinfo=StrictMember, bufsize=1024 * 1024) as archive:
            for member in archive:
                check_member(member)
                if kind == "plugins":
                    record_plugin(entries, posixpath.normpath(member.name), member)
                count += 1
                size += member.size
                name = posixpath.normpath(member.name)
                if kind == "pg" and name == "PG_VERSION":
                    if (not member.isfile() or member.size > 16
                            or archive.extractfile(member).read().strip() != b"16"):
                        raise ValueError("PostgreSQL 16 のデータではありません。移行元の版を確認してください")
                if member.isfile() and member.size:
                    missing = {pattern for pattern in missing if not re.fullmatch(pattern, name)}
                archive.members.clear()
            if archive.fileobj.read(512) != bytes(512):
                raise tarfile.ReadError("missing end of archive")
            while chunk := archive.fileobj.read(1024 * 1024):
                if chunk.strip(b"\0"):
                    raise tarfile.ReadError("unexpected data after end of archive")
    if kind == "plugins":
        check_manifests(entries)
    if missing:
        raise ValueError(f"{label} のデータファイルを確認できません。空のボリュームや保存先の取り違えを確認してください")
    if patterns:
        print(f"OK: {label} の構成を確認（{count:,} 項目）", file=sys.stderr)
    return size // 1024 + count * 4 + 1


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--check-overlap":
            check_missing_paths(sys.argv[2], sys.argv[3:])
        elif sys.argv[1] == "--plugins-dir":
            path = plugin_dir(sys.argv[2])
            plugin_files(path)
            print(path)
        elif sys.argv[1] == "--backup-plugins":
            backup_plugins(plugin_dir(sys.argv[2]), sys.argv[3])
        else:
            print(inspect_archive(sys.argv[1], sys.argv[2]))
    except ValueError as exc:
        sys.exit(str(exc))
    except (OSError, EOFError, tarfile.TarError):
        if sys.argv[1] in {"--plugins-dir", "--backup-plugins"}:
            sys.exit("プラグインの配置先を確認できません。")
        sys.exit("tar.gz を最後まで読み取れません。控えを確認してください")
