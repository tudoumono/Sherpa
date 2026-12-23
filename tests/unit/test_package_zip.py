"""オフライン配布 ZIP の変換と異常終了時の既存出力保護。"""
import hashlib
import io
import stat
import tarfile
import zipfile

import pytest

from scripts.offline.package_zip import package_zip


def _build(tmp_path, extra=None):
    source = tmp_path / "sherpa-test-full-local.tar.gz"
    with tarfile.open(source, "w:gz") as package:
        for path in ["PACKAGE-INFO", "PACKAGE-MANIFEST.sha256", "VERSION", "install.sh", "dist/日本語"]:
            info = tarfile.TarInfo("Sherpa/" + path)
            data = path.encode() * (150000 if path.startswith("dist") else 1)
            info.size = len(data)
            info.mode = 0o755 if path == "install.sh" else 0o644
            package.addfile(info, io.BytesIO(data))
        if extra:
            package.addfile(extra)
    source.with_suffix(".gz.sha256").write_text(f"{hashlib.sha256(source.read_bytes()).hexdigest()}  {source.name}\n")
    return source


def test_zip_preserves_manifest_kit_and_executable(tmp_path):
    source = _build(tmp_path)
    target = package_zip(source)
    assert target.name == "sherpa-test-full-local.zip"
    assert target.with_suffix(".zip.sha256").read_text() == f"{hashlib.sha256(target.read_bytes()).hexdigest()}  {target.name}\n"
    with tarfile.open(source) as package, zipfile.ZipFile(target) as archive:
        assert package.getnames() == archive.namelist()
        for member in package:
            mode = archive.getinfo(member.name).external_attr >> 16
            assert stat.S_ISREG(mode) and stat.S_IMODE(mode) == member.mode
            assert archive.read(member.name) == package.extractfile(member).read()


def test_zip_input_hash_required(tmp_path):
    source = _build(tmp_path)
    source.write_bytes(b"changed")
    with pytest.raises(ValueError, match="照合"):
        package_zip(source)
    assert not list(tmp_path.glob("*.zip"))


@pytest.mark.parametrize("name", ["Sherpa/../other", "Sherpa/VERSION", "Sherpa/link", "another/install.sh"])
def test_zip_refuses_invalid_tar_and_keeps_previous_zip(tmp_path, name):
    previous = package_zip(_build(tmp_path))
    digest = previous.read_bytes()
    extra = tarfile.TarInfo(name)
    if name == "Sherpa/link":
        extra.type = tarfile.SYMTYPE
        extra.linkname = "VERSION"
    with pytest.raises(ValueError, match="不正"):
        package_zip(_build(tmp_path, extra))
    assert previous.read_bytes() == digest
