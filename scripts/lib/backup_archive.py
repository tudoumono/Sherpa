"""停止中に取得した各ストアの物理バックアップを展開せず検査する。"""
from __future__ import annotations

import gzip
import posixpath
import re
import sys
import tarfile

STORES = {
    "pg": ("PostgreSQL", (r"PG_VERSION", r"global/pg_control", r"base/[0-9]+/[0-9]+")),
    "neo4j": ("Neo4j", (r"databases/system/neostore", r"databases/(?!system/)[^/]+/neostore")),
    "es": ("Elasticsearch", (r"_state/(?:node-[0-9]+\.st|segments_[a-z0-9]+)",)),
}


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
    count = size = 0
    with gzip.open(path, "rb") as data:
        with tarfile.open(fileobj=data, mode="r|", tarinfo=StrictMember, bufsize=1024 * 1024) as archive:
            for member in archive:
                check_member(member)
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
    if missing:
        raise ValueError(f"{label} のデータファイルを確認できません。空のボリュームや保存先の取り違えを確認してください")
    if patterns:
        print(f"OK: {label} の構成を確認（{count:,} 項目）", file=sys.stderr)
    return size // 1024 + count * 4 + 1


if __name__ == "__main__":
    try:
        print(inspect_archive(sys.argv[1], sys.argv[2]))
    except ValueError as exc:
        sys.exit(str(exc))
    except (OSError, EOFError, tarfile.TarError):
        sys.exit("tar.gz を最後まで読み取れません。控えを確認してください")
