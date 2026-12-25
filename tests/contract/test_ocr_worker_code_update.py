"""OCR ワーカーのコードが、閉域（ベースイメージ無し）でも更新される契約。"""
from __future__ import annotations

from pathlib import Path

from _fake_bin import write_fake

ROOT = Path(__file__).resolve().parents[2]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_code_is_mounted_read_only_without_mounting_the_project():
    import yaml

    service = yaml.safe_load(_read("docker/ocr/compose.version.yml"))["services"]["ocr-worker"]
    assert service["volumes"] == [{"type": "bind", "source": "./sherpa", "target": "/app/sherpa",
                                   "read_only": True, "bind": {"create_host_path": False}}]
    assert service["environment"]["SHERPA_OCR_SAMPLES_ONLY"] == "${SHERPA_OCR_SAMPLES_ONLY:-0}"
    assert "build" not in service
    assert "sherpa.code-version" in service["labels"]
    assert "sherpa.code-digest" in service["labels"]
    assert service["environment"]["PYTHONPYCACHEPREFIX"].startswith("/tmp/")


def test_worker_code_version_is_visible_in_status():
    status = _read("scripts/status.sh")
    assert "ワーカーのコードが古い" in status and "make up" in status
    assert "ps -q ocr-worker" in status and "sherpa.code-digest" in status


def test_fetch_ocr_models_preflights_shared_libs_on_linux_only():
    fetch = _read("scripts/ocr/fetch_ocr_models.sh")
    pre = fetch.index("libGL.so.1")
    assert pre < fetch.index("import paddleocr")
    assert 'uname -s)" = "Linux"' in fetch
    for lib in ("libglib-2.0.so.0", "libgomp.so.1"):
        assert lib in fetch
    assert "sudo apt-get install -y libgl1 libglib2.0-0 libgomp1" in fetch


def test_failed_code_update_is_not_swallowed_and_status_compares_commit():
    up = _read("scripts/ocr/ocr-up.sh")
    assert "コード更新に失敗" in up and "exit 1" in up[up.index("コード更新に失敗"):]
    assert "ocr-up.sh || true" not in _read("Makefile")
    start = _read("scripts/start.sh")
    assert "ocr-up.sh || true" not in start and "ocr_up_rc" in start
    status = _read("scripts/status.sh")
    assert "rev-parse --short HEAD" in status and "_app_ver" in status


def _run_with_fake_docker(tmp_path: Path, base_platform: str, extra_env: dict[str, str] | None = None) -> list[str]:
    """偽の docker で起動経路を最後まで流し、docker の呼び出し行を返す。"""
    import os
    import subprocess

    log = tmp_path / "docker.log"
    fake = tmp_path / "bin" / "docker"
    log.touch()
    fake.parent.mkdir()
    write_fake(fake,
        "#!/bin/sh\n"
        'echo "ARGS $* IMAGE=${SHERPA_OCR_RUNTIME_IMAGE:-} DIGEST=${SHERPA_OCR_CODE_DIGEST:-} COMPOSE_FILE=${COMPOSE_FILE:-} ROOT=$SHERPA_OCR_WORLD_ROOT SAMPLES=$SHERPA_OCR_SAMPLES_ONLY" >> "$FAKE_DOCKER_LOG"\n'
        '[ "$1" = info ] && [ -n "${FAKE_DOCKER_MEM:-}" ] && echo "$FAKE_DOCKER_MEM"\n'
        'if [ "$1 $2" = "image inspect" ]; then\n'
        '  case "$*" in\n'
        '    *sherpa.overlay*-base) [ "${FAKE_BASE_MISSING:-}" != 1 ] || exit 1; echo "sha256:base $FAKE_BASE_PLATFORM"; exit 0 ;;\n'
        '    *sherpa.overlay*) echo "sha256:original $FAKE_BASE_PLATFORM ${FAKE_OVERLAY:-}"; exit 0 ;;\n'
        '    *python:3.12-slim-bookworm*) exit 1 ;;\n'
        '    *"{{.Os}}/{{.Architecture}}"*) echo "$FAKE_BASE_PLATFORM"; exit 0 ;;\n'
        "    *) exit 0 ;;\n"
        "  esac\n"
        "fi\n"
        "exit 0\n")
    (tmp_path / "models" / "official_models").mkdir(parents=True)
    (tmp_path / "world").mkdir()
    env = {
        **os.environ,
        "PATH": f"{fake.parent}:{os.environ['PATH']}",
        "FAKE_DOCKER_LOG": str(log),
        "FAKE_BASE_PLATFORM": base_platform,
        "SHERPA_OCR_MODEL_CACHE": str(tmp_path / "models"),
        "SHERPA_OCR_WORLD_ROOT": str(tmp_path / "world"),
        "SHERPA_OBSERVATION_DIR": str(tmp_path / "obs"),
        "SHERPA_OCR_ENABLED": "1",
        **_empty_dotenv(tmp_path),
        **(extra_env or {}),
    }
    subprocess.run(["bash", str(ROOT / "scripts/ocr/ocr-up.sh")], env=env, check=True, capture_output=True)
    return log.read_text(encoding="utf-8").splitlines()


def test_ocr_up_switches_from_samples_to_registered_root(tmp_path, monkeypatch):
    import shutil
    import sys

    app = tmp_path / "app"
    (app / "scripts/ocr").mkdir(parents=True)
    (app / "scripts/lib").symlink_to(ROOT / "scripts/lib")
    shutil.copy(ROOT / "scripts/ocr/ocr-up.sh", app / "scripts/ocr")
    (app / "scripts/ocr/ocr_runtime.py").symlink_to(ROOT / "scripts/ocr/ocr_runtime.py")
    (app / "VERSION").write_text("test")
    samples = app / "sherpa/ingest/ocr_samples"
    samples.mkdir(parents=True)
    (app / "sherpa/__init__.py").touch()
    (app / "sherpa/store.py").write_text(
        "import json, os\ndef list_worlds_db(): return json.loads(os.environ['FAKE_REGISTRY'])\n")
    monkeypatch.setitem(globals(), "ROOT", app)

    def start(name, registry, enabled="1"):
        run = tmp_path / name
        run.mkdir()
        lines = _run_with_fake_docker(run, "linux/amd64", {
            "PYTHON_BIN": sys.executable, "SHERPA_OCR_WORLD_ROOT": "", "SHERPA_OCR_ENABLED": enabled,
            "FAKE_REGISTRY": registry,
        })
        return [line for line in lines if " up -d " in line]

    first, = start("empty", "[]")
    assert f"ROOT={samples} SAMPLES=1" in first
    world = tmp_path / "registered/world"
    later, = start("registered", f'[{{"root_path":"{world}"}}]')
    assert f"ROOT={world} SAMPLES=0" in later
    assert not start("disabled", "[]", "0")
    assert not start("db_error", "invalid")
    assert not start("missing", '[{"root_path":"/does-not-exist"}]')


def test_installed_ocr_starts_without_retag_or_rebuild(tmp_path):
    lines = _run_with_fake_docker(tmp_path, "linux/amd64")
    assert not any(ln.startswith(("ARGS build ", "ARGS tag ", "ARGS rmi ", "ARGS pull ")) or " build " in ln for ln in lines)
    up, = [ln for ln in lines if "up -d" in ln]
    assert "compose.version.yml" in up and "--no-build --pull never" in up
    assert "IMAGE=sherpa/ocr-worker:paddleocr-3.7.0-cpu " in up


def test_legacy_overlay_uses_the_same_base_as_the_installer(tmp_path):
    lines = _run_with_fake_docker(tmp_path, "linux/amd64", {"FAKE_OVERLAY": '"1"'})
    up, = [ln for ln in lines if "up -d" in ln]
    assert "IMAGE=sherpa/ocr-worker:paddleocr-3.7.0-cpu-base " in up
    assert not any(" build " in ln or " tag " in ln or " rmi " in ln for ln in lines)


def _empty_dotenv(tmp_path: Path) -> dict[str, str]:
    """利用者の .env を読ませない（空の .env を SHERPA_ENV_FILE に指す）。"""
    f = tmp_path / "empty.env"
    f.write_text("", encoding="utf-8")
    return {"SHERPA_ENV_FILE": str(f)}


def test_ocr_up_scales_workers_to_the_resolved_count_and_defaults_to_one(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    no_dotenv = _empty_dotenv(tmp_path)
    ups = [ln for ln in _run_with_fake_docker(tmp_path / "a", "linux/amd64", no_dotenv) if "up -d" in ln]
    assert len(ups) == 1 and "--scale ocr-worker=1 " in ups[0]
    resolved = {**no_dotenv, "SHERPA_NEO4J_HEAP_RESOLVED": "1228m", "SHERPA_OCR_WORKERS_RESOLVED": "3"}
    ups = [ln for ln in _run_with_fake_docker(tmp_path / "b", "linux/amd64", resolved) if "up -d" in ln]
    assert len(ups) == 1 and "--scale ocr-worker=3 " in ups[0]


def test_ocr_up_reduces_requested_workers_to_what_the_memory_allows(tmp_path):
    # Docker の VM が 8GB（ホストより小さい macOS の Docker Desktop を想定）なら、4 本の希望でも 1 本に減る。
    env = {**_empty_dotenv(tmp_path), "SHERPA_OCR_WORKERS": "4", "FAKE_DOCKER_MEM": str(8 * 1024 ** 3)}
    ups = [ln for ln in _run_with_fake_docker(tmp_path, "linux/amd64", env) if "up -d" in ln]
    assert len(ups) == 1 and "--scale ocr-worker=1 " in ups[0]


def test_legacy_overlay_without_original_never_starts(tmp_path):
    import subprocess

    import pytest

    with pytest.raises(subprocess.CalledProcessError):
        _run_with_fake_docker(tmp_path, "linux/amd64", {"FAKE_OVERLAY": '"1"', "FAKE_BASE_MISSING": "1"})
    log = (tmp_path / "docker.log").read_text()
    assert " up -d " not in log and " build " not in log


def test_ocr_worker_runs_as_amd64_via_version_compose():
    assert "platform: linux/amd64" in _read("docker/ocr/compose.version.yml")


def _run_stale_arch(tmp_path: Path, *, pull_ok: bool, build_ok: bool):
    """arm64 の古い OCR イメージがある状態で ocr-up.sh を流す。偽の docker の呼び出し行と終了コードを返す。"""
    import os
    import subprocess

    log = tmp_path / "docker.log"
    state = tmp_path / "state"
    state.mkdir()
    (state / "plat").write_text("linux/arm64", encoding="utf-8")
    (state / "id").write_text("sha256:" + "a" * 64, encoding="utf-8")
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    write_fake(fake,
        "#!/bin/sh\n"
        'echo "ARGS $*" >> "$FAKE_DOCKER_LOG"\n'
        'S="$FAKE_STATE"\n'
        'case "$1" in\n'
        "  pull) [ \"$FAKE_PULL_OK\" = 1 ] && touch \"$S/base\" && exit 0; exit 1 ;;\n"
        "  compose)\n"
        '    case " $* " in *" build "*)\n'
        '      [ "$FAKE_BUILD_OK" = 1 ] || exit 1\n'
        '      echo linux/amd64 > "$S/plat"; echo "sha256:$(printf b%.0s $(seq 64))" > "$S/id" ;;\n'
        "    esac; exit 0 ;;\n"
        "  image)\n"
        '    case "$*" in\n'
        "      *python:3.12-slim-bookworm*)\n"
        '        [ -f "$S/base" ] || exit 1\n'
        '        case "$*" in *Architecture*) echo linux/amd64 ;; esac; exit 0 ;;\n'
        '      *sherpa.overlay*) echo "$(cat "$S/id") $(cat "$S/plat")"; exit 0 ;;\n'
        '      *"{{.Id}}"*) tr -d "\\n" < "$S/id"; echo; exit 0 ;;\n'
        '      *Architecture*) tr -d "\\n" < "$S/plat"; echo; exit 0 ;;\n'
        "    esac; exit 0 ;;\n"
        "esac\n"
        "exit 0\n")
    (tmp_path / "models" / "official_models").mkdir(parents=True)
    (tmp_path / "world").mkdir()
    env = {
        **os.environ,
        "PATH": f"{fake.parent}:{os.environ['PATH']}",
        "FAKE_DOCKER_LOG": str(log),
        "FAKE_STATE": str(state),
        **_empty_dotenv(tmp_path),
        "FAKE_PULL_OK": "1" if pull_ok else "0",
        "FAKE_BUILD_OK": "1" if build_ok else "0",
        "SHERPA_OCR_MODEL_CACHE": str(tmp_path / "models"),
        "SHERPA_OCR_WORLD_ROOT": str(tmp_path / "world"),
        "SHERPA_OBSERVATION_DIR": str(tmp_path / "obs"),
        "SHERPA_OCR_ENABLED": "1",
    }
    r = subprocess.run(["bash", str(ROOT / "scripts/ocr/ocr-up.sh")], env=env, capture_output=True, text=True)
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return lines, r


def test_stale_arch_image_is_rebuilt_then_old_image_removed(tmp_path):
    lines, r = _run_stale_arch(tmp_path, pull_ok=True, build_ok=True)
    assert r.returncode == 0, r.stderr
    build = next(i for i, ln in enumerate(lines) if ln.startswith("ARGS compose") and " build " in ln + " ")
    rmi = [i for i, ln in enumerate(lines) if ln.startswith("ARGS rmi")]
    assert len(rmi) == 1 and rmi[0] > build and "sha256:" + "a" * 64 in lines[rmi[0]]
    assert not any(ln.startswith("ARGS build ") for ln in lines)
    assert "aaaaaaaaaaaa" in r.stdout and "古いイメージを消しました" in r.stdout


def test_stale_arch_image_untouched_when_base_image_unavailable(tmp_path):
    lines, r = _run_stale_arch(tmp_path, pull_ok=False, build_ok=True)
    assert r.returncode == 1 and "オンライン" in r.stderr
    assert not any(ln.startswith("ARGS rmi") for ln in lines)
    assert not any(ln.startswith("ARGS compose") for ln in lines)


def test_stale_arch_image_kept_when_rebuild_fails(tmp_path):
    lines, r = _run_stale_arch(tmp_path, pull_ok=True, build_ok=False)
    assert r.returncode == 1 and "古いイメージはそのまま残しています" in r.stderr
    assert not any(ln.startswith("ARGS rmi") for ln in lines)


def test_matching_arch_keeps_existing_flow_without_removal(tmp_path):
    lines = _run_with_fake_docker(tmp_path, "linux/amd64")
    assert not any(ln.startswith(("ARGS rmi", "ARGS pull")) for ln in lines)


def test_idle_unload_setting_reaches_the_container_and_status_shows_the_released_state():
    compose = _read("docker-compose.yml")
    worker = compose[compose.index("  ocr-worker:"):compose.index("command: [\"python\", \"-m\", \"sherpa.ingest.ocr_worker\"")]
    assert "SHERPA_OCR_IDLE_UNLOAD_SECONDS: ${SHERPA_OCR_IDLE_UNLOAD_SECONDS:-}" in worker
    assert "SHERPA_OCR_IDLE_UNLOAD_SECONDS" in _read(".env.example")
    assert "待機中（モデルを解放済み）" in _read("scripts/status.sh")


def test_min_free_setting_reaches_the_container():
    """譲る線の設定は、ワーカーのコンテナに渡らないと効かない（渡らないと常に既定の値で空きを見る）。"""
    compose = _read("docker-compose.yml")
    worker = compose[compose.index("  ocr-worker:"):compose.index("command: [\"python\", \"-m\", \"sherpa.ingest.ocr_worker\"")]
    assert "SHERPA_OCR_MIN_FREE_MB: ${SHERPA_OCR_MIN_FREE_MB:-}" in worker
    assert "SHERPA_OCR_MIN_FREE_MB" in _read(".env.example")


def test_tuning_settings_reach_the_container_and_both_model_sets_are_fetched_from_the_lock():
    compose = _read("docker-compose.yml")
    worker = compose[compose.index("  ocr-worker:"):compose.index("\nvolumes:\n")]
    assert "SHERPA_OCR_MODEL: ${SHERPA_OCR_MODEL:-}" in worker
    assert "SHERPA_OCR_ONEDNN: ${SHERPA_OCR_ONEDNN:-}" in worker
    assert "SHERPA_OCR_THREADS: ${SHERPA_OCR_THREADS_RESOLVED:-${SHERPA_OCR_CPUS_RESOLVED:-1}}" in worker
    assert "cpus: ${SHERPA_OCR_CPUS_RESOLVED:-1}" in worker
    env_example = _read(".env.example")
    for name in ("SHERPA_OCR_MODEL", "SHERPA_OCR_ONEDNN", "SHERPA_OCR_CPUS", "SHERPA_OCR_THREADS"):
        assert name in env_example
    fetch = _read("scripts/ocr/fetch_ocr_models.sh")
    assert 'lock["sets"].items()' in fetch and "medium" in fetch and "mobile" in fetch
    assert "SHERPA_OCR_CPUS SHERPA_OCR_THREADS" in _read("scripts/ocr/ocr-up.sh")
