"""更新用の圧縮ファイルと、展開後の全ファイルの照合。"""
import hashlib
import io
import stat
import tarfile
import zipfile

import pytest
from test_package_install import build, make_kit, make_source

from scripts.lib.upgrade_archive import unpack


def _sign(path):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_name(path.name + ".sha256").write_text(f"{digest}  {path.name}\n")
    return path


@pytest.mark.parametrize("kind", ["app", "full"])
def test_actual_package_and_zip(tmp_path, kind):
    src = make_source(tmp_path, "src", {"docs/手順.md": "テスト"})
    archive = build(tmp_path, src, make_kit(tmp_path), kind, "0.20.25")
    first = unpack(archive, tmp_path / "first")
    zipped = tmp_path / "配布.zip"
    with zipfile.ZipFile(zipped, "w", zipfile.ZIP_DEFLATED) as out:
        for path in first.rglob("*"):
            out.write(path, path.relative_to(first.parent))
    second = unpack(_sign(zipped), tmp_path / "second")
    assert (second / "docs/手順.md").read_text() == "テスト"
    assert (second / "install.sh").stat().st_mode & stat.S_IXUSR
    assert (second / "dist/offline-kit").is_dir() == (kind == "full")


def test_checks_outer_digest_before_writing(tmp_path):
    archive = tmp_path / "update.zip"
    archive.write_bytes(b"wrong")
    dest = tmp_path / "stage"
    with pytest.raises(ValueError, match="sha256"):
        unpack(archive, dest)
    _sign(archive)
    archive.write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA-256"):
        unpack(archive, dest)
    assert not dest.exists()


@pytest.mark.parametrize("name", ["Sherpa/../../escaped", "/tmp/file", "root/file", "Sherpa/.env",
                                  "Sherpa/data/file", "Sherpa/../file", "Sherpa/a\\b"])
def test_reject_unsafe_path(tmp_path, name):
    archive = tmp_path / "update.zip"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr(name, b"no")
    with pytest.raises(ValueError, match="パス|固有"):
        unpack(_sign(archive), tmp_path / "stage")
    assert not (tmp_path / "escaped").exists()


@pytest.mark.parametrize("link", [tarfile.LNKTYPE, tarfile.SYMTYPE, tarfile.FIFOTYPE])
def test_reject_special_members(tmp_path, link):
    archive = tmp_path / "update.tar.gz"
    with tarfile.open(archive, "w:gz") as out:
        entry = tarfile.TarInfo("Sherpa/item")
        entry.type = link
        entry.linkname = "../outside"
        out.addfile(entry)
    with pytest.raises(ValueError, match="リンク"):
        unpack(_sign(archive), tmp_path / "stage")


def test_zip_symlink(tmp_path):
    archive = tmp_path / "update.zip"
    with zipfile.ZipFile(archive, "w") as out:
        entry = zipfile.ZipInfo("Sherpa/link")
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        out.writestr(entry, b"../outside")
    with pytest.raises(ValueError, match="リンク"):
        unpack(_sign(archive), tmp_path / "stage")


@pytest.mark.parametrize("fault", ["duplicate", "missing", "extra", "changed", "wrong_version"])
def test_bad_inner_manifest_or_metadata(tmp_path, fault):
    archive = tmp_path / "update.tar.gz"
    files = {"VERSION": b"0.20.25+abc", "install.sh": b"install", "demo": b"x",
             "PACKAGE-INFO": b"format=1\nkind=app\nversion=0.20.25\ncommit=abc\n"}
    if fault == "wrong_version":
        files["VERSION"] = b"0.20.24+abc"
    files["PACKAGE-MANIFEST.sha256"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items()
    ).encode()
    if fault == "missing":
        del files["demo"]
    elif fault == "extra":
        files["extra"] = b"y"
    elif fault == "changed":
        files["demo"] = b"z"
    with tarfile.open(archive, "w:gz") as out:
        for name, data in files.items():
            entry = tarfile.TarInfo("Sherpa/" + name)
            entry.mode = 0o755
            entry.size = len(data)
            out.addfile(entry, io.BytesIO(data))
            if fault == "duplicate":
                out.addfile(entry, io.BytesIO(data))
    with pytest.raises(ValueError, match="重複|一覧|VERSION"):
        unpack(_sign(archive), tmp_path / "stage")


def test_old_ollama_home_in_kit_only_exports_model_files(tmp_path):
    src = make_source(tmp_path, "src", {})
    kit = make_kit(tmp_path)
    home = kit / "ollama/dot-ollama"
    for name in ("history", "id_ed25519", "models/other", "models/manifests/sample", "models/blobs/sample"):
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("dummy")
    package = build(tmp_path, src, kit, "full", "0.20.25")
    tree = unpack(package, tmp_path / "out") / "dist/offline-kit/ollama/dot-ollama"
    assert {str(p.relative_to(tree)) for p in tree.rglob("*") if p.is_file()} == {
        "models/manifests/sample", "models/blobs/sample"}
