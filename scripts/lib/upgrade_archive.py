"""配布物を照合し、更新用の空の作業フォルダへ展開する。"""
from __future__ import annotations

import hashlib
import io
import re
import stat
import tarfile
import zipfile
import zlib
from pathlib import Path

_MANIFEST = "PACKAGE-MANIFEST.sha256"
_PROTECTED = (".git", ".env", ".venv", ".venv.prev", "data", "users", "chat-extensions", "updates",
              "tools/node", "tools/codex", "tools/marp/node_modules")


def _verify_checksum(archive, stream, expected=None):
    sidecar = archive.with_name(archive.name + ".sha256")
    if not sidecar.is_file() or sidecar.is_symlink():
        raise ValueError("配布物の隣に同じ名前の .sha256 を置いてください。")
    with sidecar.open("rb") as check:
        checksum = re.fullmatch(rb"([0-9a-fA-F]{64}) [ *]([^\r\n]+)\r?\n?", check.read(4096))
    if not checksum or checksum[2] != archive.name.encode():
        raise ValueError(".sha256 の形式または配布ファイル名が一致しません。")
    if expected is not None and checksum[1].lower().decode() != expected:
        raise ValueError("予約後に配布物が変更されました。")
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    if digest.hexdigest().encode() != checksum[1].lower():
        raise ValueError("配布物の SHA-256 が一致しません。")
    stream.seek(0)


def _relative(name, directory):
    if directory and name.endswith("/"):
        name = name[:-1]
    parts = name.split("/")
    if (parts[0] != "Sherpa" or any(p in ("", ".", "..") for p in parts)
            or "\\" in name or any(ord(c) < 32 for c in name)):
        raise ValueError("配布物に不正なパスがあります。")
    rel = "/".join(parts[1:])
    if not rel and not directory:
        raise ValueError("配布物の先頭は Sherpa フォルダに限ります。")
    key = rel.casefold()
    if any(key == p or key.startswith(p + "/") for p in _PROTECTED):
        raise ValueError("配布物にサーバー固有のファイルが含まれています。")
    return rel


def _write(root, rel, source, mode):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with path.open("xb") as out:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
            out.write(block)
    path.chmod(0o755 if mode & 0o111 else 0o644)
    return digest.hexdigest()


def _extract(package, root):
    seen = set()
    hashes = {}
    zipped = isinstance(package, zipfile.ZipFile)
    for entry in (package.infolist() if zipped else package):
        if zipped:
            name, directory, mode = entry.orig_filename, entry.is_dir(), entry.external_attr >> 16
            valid = stat.S_IFMT(mode) in (0, stat.S_IFDIR if directory else stat.S_IFREG)
        else:
            name, directory, mode = entry.name, entry.isdir(), entry.mode
            valid = directory or entry.isreg()
        if not valid:
            raise ValueError("配布物にリンクまたは特殊ファイルがあります。")
        rel = _relative(name, directory)
        if rel in seen:
            raise ValueError("配布物の中でパスが重複しています。")
        seen.add(rel)
        if not directory:
            with (package.open(entry) if zipped else package.extractfile(entry)) as source:
                hashes[rel] = _write(root, rel, source, mode)
    return hashes


def _check_files(root, actual):
    required = {"VERSION", "install.sh", "PACKAGE-INFO", _MANIFEST}
    if not required <= actual.keys() or not (root / "install.sh").stat().st_mode & stat.S_IXUSR:
        raise ValueError("導入に必要なファイルまたは実行権限がありません。")
    del actual[_MANIFEST]
    with (root / _MANIFEST).open(encoding="utf-8") as lines:
        for line in lines:
            digest, sep, rel = line.rstrip("\n").partition("  ")
            if not sep or digest != actual.pop(rel, None):
                raise ValueError("配布物とファイル一覧の内容が一致しません。")
    if actual:
        raise ValueError("配布物に一覧にないファイルがあります。")


def _check_info(root):
    info = {}
    for line in (root / "PACKAGE-INFO").read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or key in info or not key or key.strip() != key:
            raise ValueError("PACKAGE-INFO に不正な行があります。")
        info[key] = value
    kind, version, commit = (info.get(k, "") for k in ("kind", "version", "commit"))
    if info.get("format") != "1" or kind not in ("app", "full") or not version or not commit:
        raise ValueError("PACKAGE-INFO の形式・種類・版を確認してください。")
    expected = version if commit == "unknown" else f"{version}+{commit}"
    if (root / "VERSION").read_text(encoding="utf-8").rstrip("\n") != expected:
        raise ValueError("配布物の VERSION と PACKAGE-INFO が一致しません。")
    if (root / "dist/offline-kit").is_dir() != (kind == "full"):
        raise ValueError("配布物の種類とオフライン資材の有無が一致しません。")


def unpack(archive: Path, dest: Path, *, expected=None) -> Path:
    """呼び出し側が用意した専用の一時領域へ展開し、照合済みの Sherpa を返す。"""
    if not archive.is_file() or archive.is_symlink():
        raise ValueError("配布ファイルを指定してください。")
    if dest.is_symlink() or (dest.exists() and any(dest.iterdir())):
        raise ValueError("展開先には空の作業フォルダを指定してください。")
    root = dest / "Sherpa"
    with archive.open("rb") as stream:
        _verify_checksum(archive, stream, expected)
        root.mkdir(parents=True, mode=0o700)
        try:
            if archive.suffix.lower() == ".zip":
                with zipfile.ZipFile(stream) as package:
                    hashes = _extract(package, root)
            else:
                with tarfile.open(fileobj=stream, mode="r:gz") as package:
                    hashes = _extract(package, root)
        except (zipfile.BadZipFile, tarfile.TarError, EOFError, RuntimeError, zlib.error) as exc:
            raise ValueError("配布物を展開できません。ZIP または tar.gz の内容を確認してください。") from exc
    _check_files(root, hashes)
    _check_info(root)
    return root


def backup_app(root, target, files):
    """導入済みの配布ファイルだけをアプリ単体の形式で保存する。"""
    info = (root / "PACKAGE-INFO").read_bytes().replace(b"\nkind=full\n", b"\nkind=app\n")
    lines = [hashlib.sha256(info).hexdigest() + "  PACKAGE-INFO\n"]
    entries = []
    for name, digest in files.items():
        if name == "PACKAGE-INFO" or name.startswith("dist/offline-kit/"):
            continue
        _relative("Sherpa/" + name, False)
        path = root / name
        if path.resolve() != path or not path.is_file():
            raise ValueError("アプリの控えに含められないファイルがあります。")
        lines.append(f"{digest}  {name}\n")
        entries.append(name)
    with tarfile.open(target, "x:gz") as tar:
        for name, data in [("PACKAGE-INFO", info), (_MANIFEST, "".join(lines).encode())]:
            entry = tarfile.TarInfo("Sherpa/" + name)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
        for name in entries:
            tar.add(root / name, "Sherpa/" + name, recursive=False)
