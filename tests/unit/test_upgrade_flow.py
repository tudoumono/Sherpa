"""実際の配布形式で初回導入、旧版からの更新、次の更新を順に確認する。"""
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from test_package_install import FAKE_INSTALLER, PLATFORM, ROOT, build, make_kit, make_source

from scripts.offline.build_installer import build as installer
from scripts.offline.package_zip import package_zip


def source(tmp, name, runtime, doc):
    src = make_source(tmp, name, {"app.py": runtime, "docs/readme.md": doc})
    for path in ("Makefile", "scripts/lib/upgrade.py", "scripts/lib/upgrade_archive.py"):
        shutil.copy2(ROOT / path, src / path)
    for cmd in ("stop", "start", "backup"):
        path = src / f"scripts/{cmd}.sh"
        path.write_text(f'#!/bin/bash\necho {cmd} >> data/order\n[ "$FAIL" != {cmd} ] || exit 1\n'
                        + ('unlink data/run/api.pid || true\n' if cmd == 'stop' else ''))
        if cmd == "start":
            with path.open("a") as f:
                f.write('echo "$LAN $SHERPA_HOST $SHERPA_PORT" > data/listener\n')
        path.chmod(0o755)
    return src


def invoke(base, *args, fail="", ok=True):
    root = base / "Sherpa"
    env = dict(os.environ, SHERPA_INSTALL_PLATFORM=PLATFORM, SHERPA_ENV_FILE=str(base / "empty.env"),
               SHERPA_INSTALL_KIT_INSTALLER=str(base / "fake.sh"), FAKE_ROOT=str(root), FAIL=fail,
               APP_PROC_NEEDLE="sample-api", SHERPA_SYSTEMD_RUN_DIR=str(base / "no-systemd"))
    make = args[0] == "make"
    cmd = list(args) if make else [sys.executable, base / "slouch-install.pyz", *args]
    r = subprocess.run(cmd, cwd=root if make else base, env=env, text=True, capture_output=True, timeout=60)
    assert (r.returncode == 0) == ok, r.stdout + r.stderr
    return r.stdout + r.stderr


@pytest.fixture
def packages(tmp_path, request, monkeypatch):
    (tmp_path / "empty.env").touch()
    (tmp_path / "fake.sh").write_text(FAKE_INSTALLER)
    installer(tmp_path / "slouch-install.pyz")
    kit = make_kit(tmp_path)
    if getattr(request, "param", None) == "docker":
        fake = tmp_path / "initial-docker"
        fake.write_text("#!/bin/sh\necho sha256:abc\n")
        fake.chmod(0o755)
        monkeypatch.setenv("SHERPA_DOCKER", str(fake))
        images = kit / "docker-images"
        images.mkdir()
        meta = tmp_path / "manifest.json"
        meta.write_text('[{"RepoTags":["sample:1"],"Config":"abc.json"}]')
        with tarfile.open(images / "image.tar", "w") as tar:
            tar.add(meta, arcname="manifest.json")
    old = source(tmp_path, "old", "one", "before")
    for rel in ("scripts/lib/upgrade.py", "scripts/lib/upgrade_archive.py"):
        (old / rel).unlink()
    (old / "Makefile").write_text("start:\n\t@./scripts/start.sh\nstop:\n\t@./scripts/stop.sh\nbackup:\n\t@./scripts/backup.sh\n")
    first = package_zip(build(tmp_path, old, kit, "full", "0.20.24"))
    invoke(tmp_path, first, "--install", "Sherpa")
    root = tmp_path / "Sherpa"
    (root / "data/run").mkdir(exist_ok=True)
    api = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)", "sample-api",
                            "--host", "127.0.0.1", "--port", "8011"])
    (root / "data/run/api.pid").write_text(str(api.pid))
    (root / "data/previous.pid").write_text(str(api.pid))
    (root / ".env").write_text("LOCAL=1\n")
    (root / "chat-extensions").mkdir()
    (root / "chat-extensions/local").write_text("kept")
    new = source(tmp_path, "new", "two", "after")
    try:
        yield root, package_zip(build(tmp_path, new, kit, "app", "0.20.25")), kit
    finally:
        api.terminate()
        api.wait()


@pytest.mark.slow
def test_upgrade_from_old_then_make(tmp_path, packages):
    root, archive, kit = packages
    order = root / "data/order"
    assert "再起動" in invoke(tmp_path, archive, "--root", root, "--plan")
    assert not order.exists()
    invoke(tmp_path, archive, "--root", root)
    assert order.read_text().splitlines() == ["stop", "start"]
    assert (root / "data/listener").read_text().strip() == "0 127.0.0.1 8011"
    assert (root / "app.py").read_text() == "two"
    assert (root / ".env").read_text() == "LOCAL=1\n"
    assert (root / "chat-extensions/local").read_text() == "kept"
    src = source(tmp_path, "docs", "two", "new docs")
    (src / "NOTICE.md").write_text("version 26")
    (src / "sbom.cdx.json").write_text("{}")
    next_version = package_zip(build(tmp_path, src, kit, "app", "0.20.26"))
    (root / "data/run/api.pid").write_text((root / "data/previous.pid").read_text())
    assert "再起動" in invoke(tmp_path, "make", "upgrade-plan", f"FILE={next_version}")
    (root / "data/run/api.pid").unlink()
    docs = package_zip(build(tmp_path, src, kit, "app", "0.20.25"))
    assert "停止不要" in invoke(tmp_path, "make", "upgrade-plan", f"FILE={docs}")
    assert (root / "docs/readme.md").read_text() == "after"
    invoke(tmp_path, "make", "upgrade", f"FILE={docs}")
    assert (root / "docs/readme.md").read_text() == "new docs"
    assert "同じ配布物" in invoke(tmp_path, "make", "upgrade", f"FILE={docs}")
    assert order.read_text().splitlines() == ["stop", "start"]
    (root / "updates").mkdir()
    src = source(tmp_path, "runtime", "three", "new docs")
    new = build(tmp_path, src, kit, "app", "0.20.27")
    for path in new.parent.glob("*"):
        shutil.copy2(path, root / "updates")
    invoke(tmp_path, "make", "upgrade", "BACKUP=1")
    assert order.read_text().splitlines() == ["stop", "start", "stop", "backup"]
    assert (root / "app.py").read_text() == "three"


@pytest.mark.slow
def test_failed_preflight_wait_or_backup_preserves_old_app(tmp_path, packages):
    root, archive, kit = packages
    old = (root / "VERSION").read_text()
    link = root / "docs"
    link.rename(tmp_path / "elsewhere")
    link.symlink_to(tmp_path / "elsewhere")
    invoke(tmp_path, archive, "--root", root, ok=False)
    assert not (root / "data/order").exists()
    link.unlink()
    (tmp_path / "elsewhere").rename(link)
    invoke(tmp_path, archive, "--root", root, fail="stop", ok=False)
    invoke(tmp_path, archive, "--root", root, "--backup", fail="backup", ok=False)
    assert (root / "data/order").read_text().splitlines() == ["stop", "stop", "backup"]
    assert (root / "VERSION").read_text() == old
    assert not (root / "data/.installing").exists()


@pytest.mark.slow
def test_full_update_replaces_kit_before_install(tmp_path, packages):
    root, _, kit = packages
    (kit / "wheels/dummy.whl").rename(kit / "wheels/new.whl")
    src = source(tmp_path, "full", "new", "after")
    full = build(tmp_path, src, kit, "full", "0.20.25")
    (tmp_path / "fake.sh").write_text('test ! -e dist/offline-kit/wheels/dummy.whl || exit 1\n' + FAKE_INSTALLER)
    invoke(tmp_path, full, "--root", root)
    assert (root / "dist/offline-kit/wheels/new.whl").is_file()
    assert list((root / "dist").glob("offline-kit.previous-*/wheels/dummy.whl"))


@pytest.mark.slow
def test_live_dependency_missing_before_stop(tmp_path, packages):
    root, archive, _ = packages
    (root / "tools/codex/bin/codex").unlink()
    for flags in (("--plan",), ()):
        message = invoke(tmp_path, archive, "--root", root, *flags, ok=False)
        assert "codex_version" in message and "今の環境" in message
        assert not (root / "data/order").exists()
        assert (root / "app.py").read_text() == "one"


def test_preflight_measures_docker_with_sudo(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts/lib"))
    import upgrade

    monkeypatch.delenv("SHERPA_DOCKER", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nexit 1\n")
    docker.chmod(0o755)
    expected = {"docker_image/sample:1": "sha256:abc"}
    with pytest.raises(ValueError, match="sudo -v"):
        upgrade.measure_live(tmp_path, PLATFORM, expected)
    sudo = tmp_path / "sudo"
    sudo.write_text('#!/bin/sh\n[ "$1 $2" = "-n docker" ] || exit 1\necho sha256:abc\n')
    sudo.chmod(0o755)
    assert upgrade.measure_live(tmp_path, PLATFORM, expected) == (expected, ["sudo", "-n", "docker", "info"])
    assert "SHERPA_DOCKER" not in os.environ
    monkeypatch.setenv("SHERPA_DOCKER", "sudo docker")
    assert upgrade.measure_live(tmp_path, PLATFORM, expected) == (expected, ["sudo", "-n", "docker", "info"])
    assert os.environ["SHERPA_DOCKER"] == "sudo docker"


@pytest.mark.slow
def test_same_package_does_not_require_live_dependencies(tmp_path, packages):
    root, archive, _ = packages
    invoke(tmp_path, archive, "--root", root)
    (root / "tools/codex/bin/codex").unlink()
    for flags in (("--plan",), ("--backup",)):
        assert "同じ配布物" in invoke(tmp_path, archive, "--root", root, *flags)
    assert (root / "data/order").read_text().splitlines() == ["stop", "start"]


@pytest.mark.slow
@pytest.mark.parametrize("packages", ["docker"], indirect=True)
@pytest.mark.parametrize("running", [True, False])
def test_sudo_expiry_before_replacement(tmp_path, packages, monkeypatch, running):
    root, archive, _ = packages
    if not running:
        (root / "data/run/api.pid").unlink()
    monkeypatch.delenv("SHERPA_DOCKER", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    (tmp_path / "docker").write_text("#!/bin/sh\nexit 1\n")
    (tmp_path / "sudo").write_text(
        '#!/bin/sh\n[ "$1 $2" = "-n docker" ] || exit 1\n'
        'grep -q backup "$FAKE_ROOT/data/order" 2>/dev/null && exit 1\necho sha256:abc\n')
    for name in ("docker", "sudo"):
        (tmp_path / name).chmod(0o755)
    result = invoke(tmp_path, archive, "--root", root, "--backup", ok=False)
    assert "sudo" in result
    assert (root / "app.py").read_text() == "one"
    assert not (root / "data/.installing").exists()
    assert (root / "data/order").read_text().splitlines() == ["stop", "backup"] + (["start"] if running else [])
    if running:
        assert (root / "data/listener").read_text().strip() == "0 127.0.0.1 8011"


def test_installer_imports_with_python39(tmp_path):
    python = shutil.which("python3.9")
    if not python and sys.platform == "darwin" and Path("/usr/bin/python3").is_file():
        python = "/usr/bin/python3"
    if not python or subprocess.check_output([python, "-V"], text=True).split()[1].split(".")[:2] != ["3", "9"]:
        pytest.skip("Python 3.9 がない環境")
    path = tmp_path / "slouch-install.pyz"
    installer(path)
    subprocess.run([python, str(path), "--help"], cwd=tmp_path, check=True, capture_output=True)
