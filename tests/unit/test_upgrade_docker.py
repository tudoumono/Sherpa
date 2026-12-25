"""Docker の版差を含むフル更新とアプリ単体更新。"""
import os

import pytest
from test_package_install import build
from test_upgrade_flow import invoke, packages, source

from scripts.lib.pkg_compat import app_mismatches
from scripts.offline.package_zip import package_zip

KIT = {"docker-ce": "5:29.10.2", "docker-ce-cli": "5:29.10.2", "containerd.io": "2.4.3",
       "docker-compose-plugin": "5.8.1", "docker-buildx-plugin": "0.39.1"}
HOST = {"docker-ce": "5:29.9.3", "docker-ce-cli": "5:29.9.3", "containerd.io": "2.4.2",
        "docker-compose-plugin": "5.7.3"}


def tokens(packages):
    return [f"{name}={ver}-{'4' if ver == '2.4.2' else '1'}~ubuntu.24.04~noble"
            for name, ver in sorted(packages.items())]


def fp(packages):
    return {"docker_engine": ",".join(tokens(packages))}


def test_history_and_live():
    assert not app_mismatches(fp(KIT), fp(HOST), fp(HOST))
    assert not app_mismatches(fp(KIT), fp(KIT), fp(HOST))
    old = fp({**KIT, "docker-ce": "5:29.9.2"})
    assert app_mismatches(old, old, fp({**HOST, "docker-ce": "5:29.9.2"}))
    assert app_mismatches(fp(KIT), fp(KIT), {"docker_engine": fp(HOST)["docker_engine"].replace("noble", "jammy")})
    for name in HOST:
        missing = HOST.copy()
        del missing[name]
        assert app_mismatches(fp(KIT), fp(KIT), fp(missing))
    for name, ver in (("docker-ce", "5:29.9.2"), ("docker-ce-cli", "5:28.9.3"),
                      ("containerd.io", "2.4.1"), ("docker-compose-plugin", "5.7.2")):
        assert app_mismatches(fp(KIT), fp(KIT), fp({**HOST, name: ver}))


@pytest.mark.slow
def test_full_then_app(tmp_path, packages, monkeypatch):
    root, _, kit = packages
    debs = kit / "docker-engine/debs"
    debs.mkdir(parents=True)
    (debs / "PACKAGES").write_text(" ".join(KIT))
    for token in tokens(KIT):
        (debs / (token.replace("=", "_") + "_amd64.deb")).touch()
    query = tmp_path / "dpkg-query"
    query.write_text("#!/bin/sh\n" + "".join(f"echo 'installed {t}'\n" for t in tokens(HOST)) + "exit 1\n")
    query.chmod(0o755)
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/sh
case "$1" in
  info) test "$FAIL" != info ;;
  compose) test "$FAIL" != compose && grep -q services "$3" ;;
  *) exit 1 ;;
esac
""")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("SHERPA_DOCKER", str(docker))
    for kind, version in (("full", "0.20.32"), ("app", "0.20.33")):
        src = source(tmp_path, kind, kind, "docs")
        (src / "docker-compose.yml").write_text("services: {}\n")
        archive = package_zip(build(tmp_path, src, kit, kind, version))
        args = (archive, "--root", root) if kind == "full" else ("make", "upgrade", f"FILE={archive}")
        order = root / "data/order"
        before = order.read_bytes() if order.exists() else b""
        for failure in ("info", "compose"):
            assert "Docker" in invoke(tmp_path, *args, fail=failure, ok=False)
            assert (order.read_bytes() if order.exists() else b"") == before
        plan = (*args, "--plan") if kind == "full" else ("make", "upgrade-plan", args[-1])
        assert "版差" in invoke(tmp_path, *plan)
        assert "更新を完了" in invoke(tmp_path, *args)
        assert (root / "app.py").read_text() == kind
        assert "fp.docker_engine=" + ",".join(sorted(tokens(HOST))) in (root / "data/.installed").read_text()
