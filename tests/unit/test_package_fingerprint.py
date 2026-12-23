"""導入後の照合（pkg_tool の Python パッケージと Docker イメージの実測）。

Python は本物の一時 venv（ネットワークなし・架空のパッケージは dist-info を置いて作る）、
Docker は外部の境界だけ SHERPA_DOCKER の偽のコマンドに差し替える。
"""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import textwrap
import time
from pathlib import Path

import pytest

from _fake_bin import write_fake

from scripts.lib import pkg_tool


@pytest.fixture(scope="module")
def venv_root(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("fp-root")
    subprocess.run([sys.executable, "-m", "venv", str(root / ".venv")], check=True)
    return root


def _site(root: Path) -> Path:
    return next((root / ".venv" / "lib").glob("python*/site-packages"))


def _dist(root: Path, name: str, version: str, requires: tuple[str, ...] = (), extras: tuple[str, ...] = ()) -> None:
    d = _site(root) / f"{name.replace('-', '_')}-{version}.dist-info"
    d.mkdir()
    lines = [f"Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    lines += [f"Provides-Extra: {e}" for e in extras] + [f"Requires-Dist: {r}" for r in requires]
    (d / "METADATA").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def env(venv_root: Path):
    before = {p.name for p in _site(venv_root).iterdir()}
    yield venv_root
    for p in _site(venv_root).iterdir():
        if p.name not in before:
            shutil.rmtree(p)


def _check(root: Path, requirements: str, pins: dict[str, str]) -> bool:
    (root / "requirements.txt").write_text(requirements, encoding="utf-8")
    (root / "constraints.txt").write_text("".join(f"{k}=={v}\n" for k, v in pins.items()), encoding="utf-8")
    want = pkg_tool.pins_digest(pkg_tool.constraint_pins(root / "constraints.txt"))
    return pkg_tool._measure_python_packages(root, False, "") == want


PINS = {"pkg-a": "1.0", "pkg-b": "1.0", "dev-tool": "9.0"}


def test_dev_only_pins_not_installed_still_match(env):
    _dist(env, "pkg-a", "1.0", ("pkg-b>=1",))
    _dist(env, "pkg-b", "1.0")
    assert _check(env, "pkg-a\n", PINS)


def test_missing_required_package_mismatches(env):
    _dist(env, "pkg-a", "1.0", ("pkg-b>=1",))
    assert not _check(env, "pkg-a\n", PINS)


def test_installed_version_differing_from_pin_mismatches(env):
    _dist(env, "pkg-a", "1.0", ("pkg-b>=1",))
    _dist(env, "pkg-b", "2.0")
    assert not _check(env, "pkg-a\n", PINS)


def test_dependency_behind_requested_extra_is_required(env):
    pins = {**PINS, "pkg-x": "1.0"}
    _dist(env, "pkg-a", "1.0", ("pkg-b>=1", 'pkg-x; extra == "x"'), ("x",))
    _dist(env, "pkg-b", "1.0")
    assert not _check(env, "pkg-a[x]\n", pins)
    _dist(env, "pkg-x", "1.0")
    assert _check(env, "pkg-a[x]\n", pins)


def test_required_package_without_pin_must_be_installed(env):
    _dist(env, "pkg-a", "1.0", ("pkg-b>=1", "pkg-c"))
    _dist(env, "pkg-b", "1.0")
    assert not _check(env, "pkg-a\n", PINS)
    _dist(env, "pkg-c", "3.0")
    assert _check(env, "pkg-a\n", PINS)
    assert not _check(env, "pkg-a\npkg-d\n", PINS)   # requirements.txt に直接書いたものも同じ扱い


FAKE_DOCKER = textwrap.dedent("""\
    #!/bin/sh
    case "$1" in
      image) [ -n "$FAKE_ID" ] && echo "$FAKE_ID" || exit 1 ;;
      save) [ -n "$FAKE_TAR" ] && cat "$FAKE_TAR" || exit 1 ;;
    esac
    """)


def _tar(path: Path, config: bytes, member: str, tag: str = "img:1") -> str:
    hex_id = hashlib.sha256(config).hexdigest()
    manifest = json.dumps([{"Config": member.format(hex=hex_id), "RepoTags": [tag], "Layers": []}]).encode()
    with tarfile.open(path, "w") as tf:
        for name, data in ((member.format(hex=hex_id), config), ("layer.tar", b"x" * 4096), ("manifest.json", manifest)):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return f"sha256:{hex_id}"


@pytest.fixture
def docker(tmp_path, monkeypatch):
    script = tmp_path / "docker"
    write_fake(script, FAKE_DOCKER)
    monkeypatch.setenv("SHERPA_DOCKER", str(script))
    monkeypatch.setenv("FAKE_ID", "")
    monkeypatch.delenv("FAKE_TAR", raising=False)
    return tmp_path


def test_matching_image_id_does_not_call_save(docker, monkeypatch):
    monkeypatch.setenv("FAKE_ID", "sha256:aa")
    assert pkg_tool._measure_docker_image("img:1", "sha256:aa") == "sha256:aa"


@pytest.mark.parametrize("member", ["blobs/sha256/{hex}", "{hex}.json"])
def test_other_image_id_falls_back_to_config_digest_in_saved_tar(docker, monkeypatch, member):
    want = _tar(docker / "img.tar", b'{"config": 1}', member)
    monkeypatch.setenv("FAKE_ID", "sha256:manifest-digest")
    monkeypatch.setenv("FAKE_TAR", str(docker / "img.tar"))
    assert pkg_tool._measure_docker_image("img:1", want) == want


def test_image_with_different_config_mismatches(docker, monkeypatch):
    other = _tar(docker / "o.tar", b'{"config": 2}', "blobs/sha256/{hex}")
    want = _tar(docker / "img.tar", b'{"config": 1}', "blobs/sha256/{hex}")
    monkeypatch.setenv("FAKE_ID", "sha256:manifest-digest")
    monkeypatch.setenv("FAKE_TAR", str(docker / "o.tar"))
    assert pkg_tool._measure_docker_image("img:1", want) == other != want


def test_missing_image_is_none(docker):
    assert pkg_tool._measure_docker_image("img:1", "sha256:aa") is None


OCR_IMAGE = "sherpa/ocr-worker:paddleocr-3.7.0-cpu"
OCR_DOCKER = textwrap.dedent("""\
    #!/bin/sh
    case "$1" in
      image)
        case "$5" in
          *-base) image="$BASE" ;;
          *) image="$ORIGINAL" ;;
        esac
        [ -n "$image" ] || exit 1
        case "$4" in
          *sherpa.overlay*) printf '%s\\n' "$image" ;;
          *) echo "${image%% *}" ;;
        esac ;;
      save)
        case "$2" in
          *-base) cat "$FAKE_TAR" ;;
          *) exit 1 ;;
        esac ;;
      *) exit 1 ;;
    esac
    """)


@pytest.fixture
def ocr_docker(docker, monkeypatch):
    write_fake(docker / "docker", OCR_DOCKER)
    want = _tar(docker / "base.tar", b'{"config": 1}', "blobs/sha256/{hex}", OCR_IMAGE + "-base")
    monkeypatch.setenv("FAKE_TAR", str(docker / "base.tar"))
    monkeypatch.setenv("ORIGINAL", 'sha256:overlay linux/amd64 "1"')
    monkeypatch.setenv("BASE", f"{want} linux/amd64")
    return want


def _ocr_check(root, want, *, ref=OCR_IMAGE, recorded=None, full=False):
    entry = f"docker_image/{ref}"
    (root / "PACKAGE-INFO").write_text(f"fp.linux_x86_64.{entry}={want}\n")
    record = root / "record"
    record.write_text(f"fp.{entry}={recorded or want}\n")
    out = root / "measured"
    args = ["fp-full"] if full else ["fp-app", "--record", str(record)]
    rc = pkg_tool.main([*args, "--root", str(root), "--platform", "linux_x86_64", "--out", str(out)])
    if rc == 0:
        assert f"fp.{entry}={want}\n" in out.read_text()
    return rc


def test_app_measures_legacy_ocr_base_for_original_package_entry(docker, ocr_docker, monkeypatch):
    monkeypatch.delenv("FAKE_TAR")
    assert _ocr_check(docker, ocr_docker) == 0
    assert _ocr_check(docker, ocr_docker, ref="docker.io/" + OCR_IMAGE) == 0
    assert _ocr_check(docker, ocr_docker, recorded="sha256:other") == 1
    assert _ocr_check(docker, ocr_docker, full=True) == 1
    assert _ocr_check(docker, ocr_docker, ref="other/" + OCR_IMAGE) == 1


def test_ocr_base_config_must_match_when_image_id_differs(docker, ocr_docker, monkeypatch):
    monkeypatch.setenv("BASE", "sha256:manifest linux/amd64")
    assert _ocr_check(docker, ocr_docker) == 0
    _tar(docker / "base.tar", b'{"config": 2}', "blobs/sha256/{hex}", OCR_IMAGE + "-base")
    assert _ocr_check(docker, ocr_docker) == 1


@pytest.mark.parametrize("field,value", [
    ("BASE", ""), ("BASE", '{want} linux/amd64 "1"'), ("BASE", "{want} linux/arm64"),
    ("ORIGINAL", ""), ("ORIGINAL", 'sha256:old linux/amd64 "11"'), ("ORIGINAL", "sha256:old linux/amd64"),
])
def test_ocr_update_refuses_unusable_base_or_unrelated_mismatch(docker, ocr_docker, monkeypatch, field, value):
    monkeypatch.setenv(field, value.format(want=ocr_docker))
    assert _ocr_check(docker, ocr_docker) == 1


def test_current_ocr_image_without_overlay_uses_its_own_identity(docker, ocr_docker, monkeypatch):
    monkeypatch.setenv("ORIGINAL", f"{ocr_docker} linux/amd64")
    monkeypatch.setenv("BASE", "")
    assert _ocr_check(docker, ocr_docker) == 0


def test_config_whose_content_hash_differs_from_its_name_is_none(docker, monkeypatch):
    with tarfile.open(docker / "bad.tar", "w") as tf:
        for name, data in (("blobs/sha256/" + "0" * 64, b"tampered"),
                           ("manifest.json", json.dumps([{"Config": "blobs/sha256/" + "0" * 64, "RepoTags": ["img:1"]}]).encode())):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    monkeypatch.setenv("FAKE_ID", "sha256:manifest-digest")
    monkeypatch.setenv("FAKE_TAR", str(docker / "bad.tar"))
    assert pkg_tool._measure_docker_image("img:1", "sha256:" + "0" * 64) is None


def test_requirement_behind_included_file_and_continued_line_is_required(env):
    (env / "runtime.txt").write_text("pkg-b \\\n  >=1  # 継続行\n", encoding="utf-8")
    _dist(env, "pkg-a", "1.0")
    assert not _check(env, "pkg-a\n-r runtime.txt\n", PINS)   # 別ファイルの先の pkg-b が無い
    _dist(env, "pkg-b", "1.0")
    assert _check(env, "pkg-a\n--requirement=runtime.txt\n", PINS)


def test_config_larger_than_a_layer_chunk_is_still_hashed(docker, monkeypatch):
    want = _tar(docker / "img.tar", b"{" + b" " * (9 * 1024 * 1024) + b"}", "blobs/sha256/{hex}")
    monkeypatch.setenv("FAKE_ID", "sha256:manifest-digest")
    monkeypatch.setenv("FAKE_TAR", str(docker / "img.tar"))
    assert pkg_tool._measure_docker_image("img:1", want) == want


def test_save_that_never_ends_stops_at_the_deadline(docker, monkeypatch):
    """子が出力を握ったまま止まっても、期限で照合を打ち切る（親だけ止めても子が残る sudo 経由の形）。"""
    write_fake(docker / "docker", '#!/bin/sh\ncase "$1" in image) echo sha256:other ;; save) sleep 8 & wait ;; esac\n')
    monkeypatch.setattr(pkg_tool, "DOCKER_SAVE_TIMEOUT", 0.3)
    monkeypatch.setattr(pkg_tool, "CHILD_STOP_WAIT", 0.3)
    started = time.monotonic()
    assert pkg_tool._measure_docker_image("img:1", "sha256:want") is None
    assert time.monotonic() - started < 6


@pytest.mark.parametrize("required,previous,live,ok", [
    ("3", "3", "4", True),
    ("3", "4", "10", True),
    ("4", "3", "4", True),
    ("3", "4", "3", False),
    ("4", "3", "3", False),
    ("3", "3", "4~local", False),
])
def test_jq_ubuntu_revision(required, previous, live, ok):
    def tools(rev):
        return {"analysis_tools": f"jq=1.7.1-3ubuntu0.24.04.{rev},miller=1"}

    issues = pkg_tool.app_mismatches(tools(required), tools(previous), tools(live))
    assert bool(issues) is not ok
    if not ok:
        assert "今の環境" in issues[0] and f".04.{live}" in issues[0]


@pytest.mark.parametrize("group,package,base", [
    ("analysis_tools", "jq", "1.7.1-3ubuntu0.22.04"),
    ("analysis_tools", "jq", "1.7.2-3ubuntu0.24.04"),
    ("analysis_tools", "miller", "1.7.1-3ubuntu0.24.04"),
    ("docker_engine", "jq", "1.7.1-3ubuntu0.24.04"),
])
def test_unrelated_package_versions_stay_strict(group, package, base):
    expected = {group: f"{package}=1.7.1-3ubuntu0.24.04.3"}
    got = {group: f"{package}={base}.4"}
    assert pkg_tool.app_mismatches(expected, expected, got)


def test_linux_analysis_measures_only_installed_packages(tmp_path, monkeypatch):
    for name in ("dot", "mlr", "jq", "dpkg-query"):
        path = tmp_path / name
        path.write_text("#!/bin/sh\necho 'installed jq=1.7.1-3ubuntu0.24.04.4'\necho 'config-files miller=1'\n")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    expected = {"analysis_tools": "jq=1.7.1-3ubuntu0.24.04.3,miller=1"}
    got = pkg_tool.measure_expected(tmp_path, "linux_x86_64", False, expected, app_update=True)
    issues = pkg_tool.app_mismatches(expected, expected, got)
    assert len(issues) == 1 and "miller" in issues[0] and "未検出" in issues[0]


def test_ocr_model_files_must_match_worker_digest(tmp_path, monkeypatch):
    from sherpa.ingest.ocr_engine import _tree_digest

    monkeypatch.delenv("SHERPA_OCR_MODEL_CACHE", raising=False)
    lock = tmp_path / "docker/ocr-models.lock.json"
    lock.parent.mkdir()
    model = tmp_path / "data/ocr-models/official_models/sample"
    model.mkdir(parents=True)
    weights = model / "weights"
    weights.write_bytes(b"sample")
    lock.write_text(json.dumps({"models": [{"name": "sample", "tree_sha256": _tree_digest(model)}]}))
    (model / ".cache").mkdir()
    (model / ".cache/metadata").touch()
    expected = {"ocr_models": pkg_tool.sha256_file(lock)}
    assert pkg_tool.measure_expected(tmp_path, "linux_x86_64", False, expected) == expected
    weights.write_bytes(b"broken")
    assert pkg_tool.measure_expected(tmp_path, "linux_x86_64", False, expected)["ocr_models"] is None
    weights.unlink()
    assert pkg_tool.measure_expected(tmp_path, "linux_x86_64", False, expected)["ocr_models"] is None
