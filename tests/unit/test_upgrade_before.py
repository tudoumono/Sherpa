"""移行の道具の `before`（M1）の、DB の要らない部分: 止めた後の記録の条件・箱の名前・記録の権限・空きの式・落とす列の読み取り・出さないもの。"""
from __future__ import annotations

import json
import os

import pytest

from scripts.upgrade_parts import baseline, before, cli, common, facts, send, sizes


@pytest.fixture
def env_file(monkeypatch, tmp_path):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    p = tmp_path / "old.env"
    p.write_text("COMPOSE_PROJECT_NAME=old-box\nSHERPA_CODEX_SANDBOX=1\n", encoding="utf-8")
    return p


def _argv(tmp_path, env_file, *rest):
    return ["--root", str(tmp_path), "--env", str(env_file), "--service-home", str(tmp_path), "before", *rest]


def _quiet(monkeypatch, procs=(), units=0, containers=0):
    monkeypatch.setattr(facts, "app_processes", lambda asgi=None: None if procs is None else list(procs))
    monkeypatch.setattr(facts, "active_units", lambda: units)
    names = None if containers is None else [f"old-box-ocr-worker-{i}" for i in range(containers)]
    monkeypatch.setattr(facts, "app_containers", lambda project: names)
    monkeypatch.setattr(facts, "unit_user", lambda: None)


def test_stopped_run_refuses_while_app_processes_remain(monkeypatch, tmp_path, env_file):
    _quiet(monkeypatch, procs=[(4242, os.getuid())])
    monkeypatch.setattr(common, "connect", lambda **k: pytest.fail("DB につないだ"))
    out = tmp_path / "rec.json"
    assert cli.main(_argv(tmp_path, env_file, "--merge", str(tmp_path / "live.json"), "--out", str(out))) == common.EXIT_NG
    assert not out.exists()


def test_stopped_run_needs_live_record(monkeypatch, tmp_path, env_file):
    _quiet(monkeypatch)
    monkeypatch.setattr(common, "connect", lambda **k: pytest.fail("DB につないだ"))
    assert cli.main(_argv(tmp_path, env_file, "--out", str(tmp_path / "rec.json"))) == common.EXIT_USAGE


@pytest.mark.parametrize("kw", [{"procs": None}, {"units": None}, {"containers": None}, {"containers": 1}])
def test_stopped_run_refuses_when_it_cannot_tell_or_a_worker_container_runs(monkeypatch, tmp_path, env_file, kw):
    _quiet(monkeypatch, **kw)
    monkeypatch.setattr(common, "connect", lambda **k: pytest.fail("DB につないだ"))
    out = tmp_path / "rec.json"
    assert cli.main(_argv(tmp_path, env_file, "--merge", str(tmp_path / "l.json"), "--out", str(out))) == common.EXIT_NG
    assert not out.exists()


def test_failed_or_empty_ps_is_not_stopped(monkeypatch):
    monkeypatch.setattr(common, "run", lambda cmd, timeout=20: None)
    assert facts.app_processes() is None
    monkeypatch.setattr(common, "run", lambda cmd, timeout=20: "  \n")
    assert facts.app_processes() is None


@pytest.mark.parametrize("cmd", [
    "/opt/x/.venv/bin/python -m uvicorn sherpa.api:app --host 127.0.0.1 --port 8000 --workers 1",
    "python3 -m gunicorn -k uvicorn.workers.UvicornWorker sherpa.api:app",
    "/opt/x/.venv/bin/python -m sherpa.ingest.ingest_worker",
    "python -m sherpa.answer_worker",
    "python -m sherpa.mcp_http",
    "python -m sherpa.embed_cache_migrate",
    "/bin/bash /opt/x/scripts/run-ingest-worker.sh serve",
    "bash scripts/run-api.sh serve",
])
def test_old_app_command_lines_are_found(cmd):
    assert facts.is_app_command(cmd)


def test_renamed_asgi_app_and_unrelated_commands():
    assert facts.is_app_command("python -m uvicorn myapp.main:app --port 9000", "myapp.main:app")
    assert not facts.is_app_command("python -m uvicorn myapp.main:app --port 9000")
    assert not facts.is_app_command("python scripts/migration/upgrade_check.py before --live")
    assert not facts.is_app_command("uvicorn other.api:app")


def test_ps_lines_are_parsed_with_owner(monkeypatch):
    out = "  10 1001 python -m uvicorn sherpa.api:app\n  11 0 /sbin/init\n"
    monkeypatch.setattr(common, "run", lambda cmd, timeout=20: out if cmd[0] == "ps" else None)
    assert facts.app_processes() == [(10, 1001)]


@pytest.mark.parametrize("accessory", ["codex-resources/zsh/bin/zsh", "bin/codex-exec-server"])
def test_cli_visible_with_bundled_codex(tmp_path, accessory):
    root = tmp_path / "tools" / "codex"
    for rel in ("bin/codex", "bin/codex-code-mode-host", "codex-path/rg", "codex-resources/bwrap", accessory):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        path.chmod(0o755)
    assert facts.cli_visible(tmp_path, []) is True


def test_other_service_user_needs_service_home(monkeypatch, tmp_path):
    monkeypatch.setattr(facts, "app_processes", lambda asgi=None: [(10, os.getuid() + 1)])
    monkeypatch.setattr(facts, "active_units", lambda: 0)
    monkeypatch.setattr(facts, "app_containers", lambda project: [])
    monkeypatch.setattr(facts, "unit_user", lambda: None)
    (tmp_path / ".codex").mkdir()
    got = facts.collect(tmp_path, {}, True, None, live=False, project="b")
    assert got["auth_json"] is None and got["service_home_needed"] is True
    got = facts.collect(tmp_path, {}, True, tmp_path, live=False, project="b")
    assert got["auth_json"] is False and got["service_home_needed"] is False
    monkeypatch.setattr(facts, "app_processes", lambda asgi=None: [])
    monkeypatch.setattr(facts, "unit_user", lambda: "service-user-x")
    assert facts.collect(tmp_path, {}, True, None, live=False, project="b")["auth_json"] is None


def test_conflicting_box_names_stop(monkeypatch, tmp_path, env_file):
    env_file.write_text("COMPOSE_PROJECT_NAME=a\nSHERPA_COMPOSE_PROJECT=b\n", encoding="utf-8")
    monkeypatch.setattr(common, "connect", lambda **k: pytest.fail("DB につないだ"))
    assert cli.main(_argv(tmp_path, env_file, "--live", "--out", str(tmp_path / "r.json"))) == common.EXIT_USAGE


def test_unreachable_db_is_exit_2(monkeypatch, tmp_path, env_file):
    monkeypatch.setattr(facts, "collect", lambda *a, **k: {"processes": 0, "units": 0, "containers": 0})
    monkeypatch.setenv("SHERPA_PG_DSN", "host=127.0.0.1 port=1 dbname=none user=x connect_timeout=1")
    assert cli.main(_argv(tmp_path, env_file, "--live", "--out", str(tmp_path / "r.json"))) == common.EXIT_USAGE


def test_record_is_owner_only(tmp_path):
    p = common.write_record(tmp_path / "r.json", {"kind": common.RECORD_KIND, "version": common.RECORD_VERSION})
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    assert common.read_record(p)["kind"] == common.RECORD_KIND
    (tmp_path / "x.json").write_text(json.dumps({"kind": "other"}), encoding="utf-8")
    with pytest.raises(common.UsageError):
        common.read_record(tmp_path / "x.json")


def test_dropped_columns_come_from_new_schema():
    schema = ["ALTER TABLE user_settings DROP COLUMN IF EXISTS gemini_api_key, DROP COLUMN IF EXISTS bedrock_api_key",
              "ALTER TABLE ingest_runs DROP COLUMN scan_root", "ALTER TABLE users DROP CONSTRAINT users_uid_format"]
    assert baseline.dropped_columns(schema) == {"user_settings": {"gemini_api_key", "bedrock_api_key"},
                                                "ingest_runs": {"scan_root"}}


def test_space_formula():
    gib = 1024 ** 3
    a = sizes.need_space(10 * gib, 2 * gib, backup_elsewhere=True)
    b = sizes.need_space(10 * gib, 2 * gib, backup_elsewhere=False)
    assert a == pytest.approx((10 + 5 + 10) * gib * 1.1)
    assert b == pytest.approx(a + 10 * gib + 25 * gib)


def test_index_judge_uses_the_proven_size():
    assert sizes.index_judge(1.9e9, 3000, 3, 3) == common.INFO
    assert sizes.index_judge(2.1e9, 3000, 3, 3) == common.NG
    assert sizes.index_judge(1.0e9, 2000, 3, 3) == common.NG
    assert sizes.index_judge(1.0e9, None, 3, 3) == common.NG
    assert sizes.index_judge(1.0e9, 3000, 4, 3) == common.ASK
    assert sizes.es_memory_limit_mb(32 * 1024 ** 3) == 1638 * 2 + 1024


def test_key_state_does_not_need_the_value():
    assert send.key_state({}) == "none"
    assert send.key_state({"openai_api_key": "sk-REPLACE_ME"}) == "none"
    assert send.key_state({"openai_api_key": "k" * 30, "openai_endpoint_kind": "azure"}) == "real"
    assert send.key_state({"openai_api_key": "k" * 30, "openai_endpoint_kind": "broken"}) == "invalid_endpoint"


def test_send_report_shows_no_names_or_urls(monkeypatch):
    secret_url, secret_user, secret_model = "http://inner-host.example:11434", "user-name-x", "deploy-name-y"
    monkeypatch.setattr(send, "active_api_keys", lambda c: (2, 1))
    monkeypatch.setattr(send, "personal_key_holders", lambda c: 1)
    monkeypatch.setattr(send, "retired_api_calls", lambda c: 0)
    monkeypatch.setattr(send, "personal_ollama", lambda c: (1, 1))
    monkeypatch.setattr(send, "ollama_models", lambda url, names, timeout=6: ("つながる", [True, False, False], 3))
    sys_s = {"ollama_url": secret_url, "openai_base_url": "https://inner.openai.azure.com/",
             "openai_api_key": "k" * 40, "model_catalog": {"ollama": {"subsearch": {"default": secret_model}}}}
    users = [{"uid": secret_user, "agent": "simple", "codex_model_provider": "", "has_files": True}]
    f = {"family": "oct", "cli": True, "auth_json": False, "sandbox": True, "codex_config_provider": False}
    inp = send.inputs(sys_s, users, None)
    ev = send.evaluate(f, inp, send.new_facts(f), inp)
    rep = common.Report()
    send.report_items(rep, f, sys_s, users, None, object(), ev)
    text = rep.render()
    assert "権限未設定 1" in text
    for s in (secret_url, "inner", secret_user, secret_model, "k" * 10):
        assert s not in text
    assert len([ln for ln in rep.lines if ln[0].startswith("3-")]) == 14


def _inp(**kw):
    v = {"key": "none", "research": "", "default": "", "users": {"u": ["simple", ""]}, "admin": ""}
    v.update(kw)
    return v


OLD_FACTS = {"family": "oct", "cli": True, "auth_json": False, "sandbox": True}


def test_old_side_uses_only_the_recorded_values():
    # 記録の時点では簡易の AI が Ollama・キーなし。起動の後に設定が変わっても、旧の側はそれで決める
    old_in = _inp()
    now_in = _inp(key="real", research="openai")
    ev = send.evaluate(OLD_FACTS, old_in, send.new_facts(OLD_FACTS), now_in)
    assert ev["simple"]["applies"] and ev["simple"]["users"] == 1


def test_missing_recorded_values_are_undetermined():
    ev = send.evaluate(OLD_FACTS, {}, send.new_facts(OLD_FACTS), _inp(key="real", users={"u": ["", ""]}))
    assert ev["unselected"]["applies"] and ev["jobs"]["applies"]


def test_new_side_takes_sandbox_and_auth_from_the_new_environment():
    f = send.new_facts(OLD_FACTS, auth_json=False, sandbox=False, known=True)
    assert f["sandbox"] is False and f["auth_json"] is False and f["cli"] is True
    assert send.new_facts(OLD_FACTS, auth_json=True, sandbox=None, known=True)["sandbox"] is None
    # 新しい環境でサンドボックスが切られていれば、個人ファイルだけの質問は送らない（当たらない）
    inp = _inp(key="real", users={"u": ["codex", "openai"]})
    off = send.evaluate(OLD_FACTS, inp, f, inp)
    assert not off["personal_only"]["applies"]


@pytest.mark.parametrize("ec,metas,want", [
    ({"provider": "openai", "model": "secret-model-a", "dim": 512}, [{"embed_provider": "openai", "embed_model": "secret-model-a", "dim": 512}], common.OK),
    ({"provider": "openai", "model": "secret-model-a", "dim": 1536}, [{"embed_provider": "openai", "embed_model": "secret-model-a", "dim": 512}], common.NG),
    ({"provider": "openai", "model": "secret-model-b", "dim": 512}, [{"embed_provider": "openai", "embed_model": "secret-model-a", "dim": 512}], common.NG),
    ({"provider": "ollama", "model": "secret-model-a", "dim": 512}, [{"embed_provider": "openai", "embed_model": "secret-model-a", "dim": 512}], common.NG),
    (None, [{"embed_provider": "openai", "embed_model": "secret-model-a", "dim": 512}], common.NG),
    ({"provider": "ollama", "model": "secret-model-a", "dim": None}, [{"embed_provider": "ollama", "embed_model": "secret-model-a", "dim": 1024}], common.ASK),
    ("error", [{"dim": 512}], common.ASK),
    ({"provider": "openai", "model": "secret-model-a", "dim": 512}, [{"mapping_version": "15"}], common.INFO),
])
def test_embedding_setting_is_compared_with_the_index(ec, metas, want):
    from scripts.upgrade_parts import basics
    judge, text = basics.embed_match(ec, metas)
    assert judge == want
    assert "secret-model" not in text


def test_blank_dim_setting_resolves_to_the_effective_value(monkeypatch):
    from scripts.upgrade_parts import basics
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    ec = basics.new_embed_config({"openai_api_key": "k" * 40, "openai_endpoint_kind": "openai"})
    assert ec["provider"] == "openai" and ec["dim"] == 1536


@pytest.mark.parametrize("now,old,want", [(True, False, True), (False, False, False), (None, False, None),
                                          (False, True, None), (None, True, None), (False, None, None)])
def test_new_side_auth_is_undetermined_unless_known(now, old, want):
    assert send.new_facts({**OLD_FACTS, "auth_json": old}, auth_json=now, sandbox=True, known=True)["auth_json"] is want


def test_undetermined_new_auth_keeps_the_unselected_route():
    # 旧は認証なし（自動は Ollama）。新の認証が決められなければ、外部へ変わり得るので外さない
    old_facts = {**OLD_FACTS, "auth_json": False}
    inp = _inp(users={"u": ["", ""]})
    ev = send.evaluate(old_facts, inp, send.new_facts(old_facts, auth_json=None, sandbox=True, known=True), inp)
    assert ev["unselected"]["applies"]


def test_ocr_worker_container_is_named_with_a_stop_command(monkeypatch, tmp_path, env_file, capsys):
    _quiet(monkeypatch, containers=1)
    monkeypatch.setattr(common, "connect", lambda **k: pytest.fail("DB につないだ"))
    out = tmp_path / "rec.json"
    assert cli.main(_argv(tmp_path, env_file, "--merge", str(tmp_path / "l.json"), "--out", str(out))) == common.EXIT_NG
    text = capsys.readouterr().out
    assert "OCR のワーカーのコンテナ" in text and "docker stop old-box-ocr-worker-0" in text
    assert not out.exists()


def test_route_changes_alone_do_not_fail_before(monkeypatch):
    monkeypatch.setattr(send, "active_api_keys", lambda c: (1, 0))
    monkeypatch.setattr(send, "personal_key_holders", lambda c: 0)
    monkeypatch.setattr(send, "retired_api_calls", lambda c: 0)
    monkeypatch.setattr(send, "personal_ollama", lambda c: (0, 0))
    monkeypatch.setattr(send, "ollama_models", lambda url, names, timeout=6: ("つながる", [True, True, True], 3))
    users = [{"uid": "a", "agent": "simple", "codex_model_provider": "", "has_files": True},
             {"uid": "b", "agent": "", "codex_model_provider": "", "has_files": False}]
    f = {"family": "v0198", "cli": True, "auth_json": True, "sandbox": True, "codex_config_provider": False}
    inp = send.inputs({}, users, {"codex_model_provider": "ollama"})
    ev = send.evaluate(f, inp, send.new_facts(f), inp)
    rep = common.Report()
    send.report_items(rep, f, {}, users, {"codex_model_provider": "ollama"}, object(), ev)
    assert "キーごとに権限を指定" not in rep.render()
    routes_lines = [ln for ln in rep.lines if ln[0] in ("3-6", "3-7", "3-8", "3-9")]
    held = [ln for ln in routes_lines if "管理者が決めるまで送らずに止まります" in ln[3]]
    assert len(held) >= 2 and all(ln[1] == common.ASK for ln in held)
    assert all(ln[1] != common.NG for ln in routes_lines)
    assert not rep.failed()


def test_env_file_default_follows_the_start_scripts(monkeypatch, tmp_path):
    monkeypatch.delenv("SHERPA_ENV_FILE", raising=False)
    monkeypatch.setattr(common, "SYSTEM_ENV_FILE", tmp_path / "none.env")
    assert common.default_env_file(tmp_path) == tmp_path / ".env"
    monkeypatch.setenv("SHERPA_ENV_FILE", str(tmp_path / "x.env"))
    assert common.default_env_file(tmp_path) == tmp_path / "x.env"
    monkeypatch.delenv("SHERPA_ENV_FILE")
    (tmp_path / "sys.env").write_text("", encoding="utf-8")
    monkeypatch.setattr(common, "SYSTEM_ENV_FILE", tmp_path / "sys.env")
    with pytest.raises(common.UsageError):
        common.default_env_file(tmp_path)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    assert cli.main(["--root", str(tmp_path), "ready"]) == common.EXIT_USAGE
