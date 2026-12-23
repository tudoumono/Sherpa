"""配布用の tar.gz を展開せずに ZIP とその照合ファイルを作る。"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import stat
import tarfile
import tempfile
import zipfile
from pathlib import Path


def _checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return f"{digest.hexdigest()}  {path.name}\n"


def _convert(source: Path, target: Path) -> None:
    names = set()
    with tarfile.open(source, "r|gz") as package, zipfile.ZipFile(target, "x") as archive:
        for member in package:
            name = member.name
            if (not member.isfile() or not name.startswith("Sherpa/") or "\\" in name
                    or any(part in ("", ".", "..") for part in name.split("/")) or name in names):
                raise ValueError("配布物に重複した名前、リンク、または不正なパスがあります。")
            names.add(name)
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | (member.mode & 0o777)) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            info.file_size = member.size
            with package.extractfile(member) as src, archive.open(info, "w") as dest:
                shutil.copyfileobj(src, dest, length=1024 * 1024)
    if not {"Sherpa/PACKAGE-INFO", "Sherpa/PACKAGE-MANIFEST.sha256", "Sherpa/VERSION"} <= names:
        raise ValueError("Slouch の配布情報が不足しています。")


def package_zip(source: Path) -> Path:
    if not source.name.endswith(".tar.gz"):
        raise ValueError("配布用の .tar.gz を指定してください。")
    if source.with_name(source.name + ".sha256").read_text(encoding="utf-8") != _checksum(source):
        raise ValueError("入力の .tar.gz が照合ファイルと一致しません。")
    target = source.with_name(source.name[:-7] + ".zip")
    with tempfile.TemporaryDirectory(dir=source.parent) as tmp:
        staged = Path(tmp) / target.name
        _convert(source, staged)
        checksum = Path(tmp) / (target.name + ".sha256")
        checksum.write_text(_checksum(staged), encoding="utf-8")
        staged.replace(target)
        checksum.replace(target.parent / checksum.name)
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    try:
        target = package_zip(args.archive)
    except (ValueError, OSError, tarfile.TarError, EOFError) as exc:
        parser.exit(1, f"ZIP の作成に失敗しました。{exc}\n")
    print(f"搬入するファイル\n  {target}\n  {target}.sha256")


if __name__ == "__main__":
    main()
