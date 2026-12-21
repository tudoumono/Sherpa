"""移行の道具の DB の要る部分（T7・T8 の結合）: 突き合わせが書き換え・削除・持ち主の変更を見つけ、想定した違いでは落ちない・
読み取り専用で表の定義を変えない・`external` の旧の事実の反映と管理者の決定が 1 つのトランザクションで、監査ログの鎖を壊さない。
一時的な DB を作って今の版の定義を流し、架空の行を入れて確かめる。PostgreSQL が無ければ skip。
"""
from __future__ import annotations

import uuid

import psycopg
import pytest
from psycopg.types.json import Json

from scripts.upgrade_parts import baseline, common, external
from sherpa.store import db, external_decisions
from sherpa.store import external_send as es
from sherpa.store.audit import _audit_insert

CLASSES = {t: "keep" for t in ("users", "user_settings", "conversations", "messages", "conversation_shares",
                               "conversation_share_invites", "audit_log", "usage_events", "codex_jobs",
                               "personal_workspace_files")}


@pytest.fixture
def dsn(monkeypatch):
    base = db._dsn()
    name = f"sherpa_upgrade_check_{uuid.uuid4().hex[:8]}"
    try:
        admin = psycopg.connect(base, autocommit=True, connect_timeout=3)
    except Exception as exc:
        pytest.skip(f"PostgreSQL に接続できない: {exc.__class__.__name__}")
    try:
        admin.execute(f'CREATE DATABASE "{name}"')
        target = psycopg.conninfo.make_conninfo(base, dbname=name)
        monkeypatch.setenv("SHERPA_PG_DSN", target)
        monkeypatch.setattr(db, "_inited", False)
        db.init_schema()
        _seed(target)
        yield target
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


def _seed(target: str) -> None:
    with psycopg.connect(target, row_factory=psycopg.rows.dict_row) as c:
        for uid, role in (("admin", "admin"), ("u-simple", "user"), ("u-plain", "user"), ("u-moved", "user")):
            c.execute("INSERT INTO users (uid, email, role) VALUES (%s, %s, %s)", (uid, f"{uid}@example.invalid", role))
        c.execute("INSERT INTO user_settings (user_id, agent, codex_model_provider) VALUES "
                  "('u-simple','simple',''), ('u-moved','simple','ollama'), ('admin','codex','ollama')")
        c.execute("INSERT INTO conversations (user_id, title) VALUES ('u-plain','架空の題'), ('u-simple','架空の題 2')")
        c.execute("INSERT INTO messages (conversation_id, role, content) SELECT id, 'user', '架空の本文' FROM conversations")
        c.execute("INSERT INTO usage_events (kind, provider, model, input_tokens, output_tokens) VALUES "
                  "('intent','ollama','m-x',10,5), ('chat','openai','m-y',100,50)")
        _audit_insert(c, "admin", "test.seed", "system", None, {"n": 1})
        value = es.initial_value(c)
        c.execute("INSERT INTO system_settings (key, value) VALUES (%s, %s)", (es.KEY, Json(value)))


def _record(conn, **kw):
    r = {"kind": common.RECORD_KIND, "version": common.RECORD_VERSION, "db_id": common.db_identity(conn),
         "audit_head": es.audit_head(conn), "settings_fp": es.settings_fingerprint(conn), "stopped": True,
         "live": {"family": "oct", "cli": True, "auth_json": False, "sandbox": True},
         "facts": {"family": "oct", "cli": True, "auth_json": False, "sandbox": True},
         "send_inputs": external.current_inputs(conn)}
    r.update(kw)
    return r


def _schema_shape(target):
    with psycopg.connect(target) as c:
        return c.execute("SELECT table_name, column_name, data_type FROM information_schema.columns "
                         "WHERE table_schema='public' ORDER BY 1,2").fetchall()


def test_baseline_matches_itself_and_reads_only(dsn, tmp_path):
    shape = _schema_shape(dsn)
    with common.connect() as conn:
        base = baseline.build(conn, CLASSES, db._SCHEMA, tmp_path)
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("UPDATE users SET role='user' WHERE uid='admin'")
    assert _schema_shape(dsn) == shape
    with common.connect() as conn:
        _expected, unexpected = baseline.compare(base, conn, tmp_path, common.now_utc())
    assert unexpected == []
    text = repr(base)
    for secret in ("架空の本文", "架空の題", "u-simple", "m-x", "example.invalid"):
        assert secret not in text


@pytest.mark.parametrize("change", [
    "UPDATE messages SET content='書き換え' WHERE id=(SELECT min(id) FROM messages)",
    "DELETE FROM messages WHERE id=(SELECT max(id) FROM messages)",
    "UPDATE conversations SET user_id='u-moved' WHERE user_id='u-plain'",
    "DELETE FROM usage_events WHERE kind='intent'",
])
def test_compare_finds_unexpected_changes(dsn, tmp_path, change):
    with common.connect() as conn:
        base = baseline.build(conn, CLASSES, db._SCHEMA, tmp_path)
    with psycopg.connect(dsn) as c:
        c.execute(change)
    with common.connect() as conn:
        _, unexpected = baseline.compare(base, conn, tmp_path, common.now_utc())
    assert unexpected


def test_new_audit_rows_are_expected(dsn, tmp_path):
    with common.connect() as conn:
        base = baseline.build(conn, CLASSES, db._SCHEMA, tmp_path)
    with psycopg.connect(dsn, row_factory=psycopg.rows.dict_row) as c:
        _audit_insert(c, "admin", "test.after", "system", None, {"n": 2})
    with common.connect() as conn:
        _, unexpected = baseline.compare(base, conn, tmp_path, common.now_utc())
    assert unexpected == []


def test_facts_narrow_routes_in_one_transaction(dsn):
    with common.connect(write=True) as conn:
        new = external.apply_facts(conn, _record(conn), now=common.now_utc(), auth_now=False, sandbox_now=True)
    assert new["facts_applied"] is True
    with common.connect() as conn:
        assert external.read_review(conn)["routes"] == new["routes"]
        assert baseline.verify_chain(conn)["ok"]


@pytest.mark.parametrize("change", [{"db_id": "other"}, {"audit_head": "old"}, {"settings_fp": "old"}, {"stopped": False}])
def test_facts_refused_changes_nothing(dsn, change):
    with common.connect() as conn:
        before_value = external.read_review(conn)
        rec = _record(conn, **change)
    with pytest.raises(external.Refused), common.connect(write=True) as conn:
        external.apply_facts(conn, rec, now=common.now_utc(), auth_now=False, sandbox_now=True)
    with common.connect() as conn:
        assert external.read_review(conn) == before_value


def _settings(target):
    with psycopg.connect(target) as c:
        return c.execute("SELECT user_id, agent, codex_model_provider, ollama_url, openai_api_key FROM user_settings "
                         "ORDER BY user_id").fetchall()


def test_decision_changes_only_simple_users_and_never_rewrites_them(dsn):
    with pytest.raises(external.Refused), common.connect(write=True) as conn:
        external.apply_decision(conn, external.APPROVE, "u-plain")
    with common.connect(write=True) as conn:
        _, n = external.apply_decision(conn, external.APPROVE, "admin")
    assert n == 2
    rows = {r[0]: r for r in _settings(dsn)}
    assert rows["u-simple"][1:3] == ("", "") and rows["u-moved"][1:3] == ("", "")
    assert rows["admin"][1:3] == ("codex", "ollama")
    with common.connect(write=True) as conn:
        _, n = external.apply_decision(conn, external.APPROVE, "admin")
    assert n == 0
    with psycopg.connect(dsn) as c:
        c.execute("UPDATE user_settings SET agent='codex', codex_model_provider='openai' WHERE user_id='u-moved'")
        c.execute("INSERT INTO user_settings (user_id, agent) VALUES ('u-plain', 'simple')")
    with common.connect(write=True) as conn:
        _new, n = external.apply_decision(conn, external.KEEP_LOCAL, "admin", model="local-model:1")
    assert n == 0
    rows = {r[0]: r for r in _settings(dsn)}
    assert rows["u-simple"][1:3] == ("", "")
    assert rows["u-moved"][1:3] == ("codex", "openai")
    assert rows["u-plain"][1] == "simple"
    with common.connect() as conn:
        assert baseline.verify_chain(conn)["ok"]


def test_decision_rolls_back_on_failure(dsn, monkeypatch):
    before_rows = _settings(dsn)

    def boom(*a, **k):
        raise RuntimeError("書けない")
    monkeypatch.setattr(external_decisions, "save_review", boom)
    with pytest.raises(RuntimeError), common.connect(write=True) as conn:
        external.apply_decision(conn, external.APPROVE, "admin")
    assert _settings(dsn) == before_rows


def test_show_writes_nothing(dsn):
    with psycopg.connect(dsn) as c:
        n = c.execute("SELECT count(*) FROM audit_log").fetchone()[0]
    rep = common.Report()
    with common.connect() as conn:
        external.show(rep, conn, None)
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT count(*) FROM audit_log").fetchone()[0] == n
    assert "u-simple" not in rep.render()


def test_convert_simple_only_after_the_simple_route_is_removed(dsn):
    with pytest.raises(external.Refused), common.connect(write=True) as conn:
        external.apply_decision(conn, external.CONVERT, "admin")
    with psycopg.connect(dsn, row_factory=psycopg.rows.dict_row) as c:
        value = es.normalize(c.execute("SELECT value FROM system_settings WHERE key=%s", (es.KEY,)).fetchone()["value"])
        value.update(routes=[es.ROUTE_JOBS], facts_applied=True)
        c.execute("UPDATE system_settings SET value=%s WHERE key=%s", (Json(value), es.KEY))
    with common.connect(write=True) as conn:
        new, n = external.apply_decision(conn, external.CONVERT, "admin")
    assert n == 2 and new["state"] == es.PENDING
    rows = {r[0]: r for r in _settings(dsn)}
    assert rows["u-simple"][1:3] == ("", "")


def test_added_settings_and_logins_are_expected(dsn, tmp_path):
    classes = {**CLASSES, "system_settings": "keep", "auth_sessions": "keep", "audit_chain_head": "keep"}
    with common.connect() as conn:
        base = baseline.build(conn, classes, db._SCHEMA, tmp_path)
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO system_settings (key, value) VALUES ('brand_new_key', '1')")
        c.execute("INSERT INTO auth_sessions (user_id, token_hash, expires_at) VALUES ('admin', 'h', now() + interval '1 day')")
    with common.connect() as conn:
        expected, unexpected = baseline.compare(base, conn, tmp_path, common.now_utc())
    assert unexpected == []
    assert len(expected) == 2
    with psycopg.connect(dsn) as c:
        c.execute(f"UPDATE system_settings SET value='\"changed\"' WHERE key='{es.KEY}'")
    with common.connect() as conn:
        _, unexpected = baseline.compare(base, conn, tmp_path, common.now_utc())
    assert unexpected


def test_facts_accepted_when_settings_changed_after_start_and_old_side_uses_the_record(dsn):
    with common.connect() as conn:
        rec = _record(conn)
    # 起動の後の種まきなどで今の設定が変わっても進める。旧の側は記録の値（簡易の AI は Ollama）で決める
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO system_settings (key, value) VALUES ('research_default_provider', '\"openai\"'), "
                  "('openai_api_key', '\"%s\"')" % ("k" * 40))
    with common.connect(write=True) as conn:
        new = external.apply_facts(conn, rec, now=common.now_utc(), auth_now=False, sandbox_now=True)
    assert es.ROUTE_SIMPLE in new["routes"]


def test_growing_tables_compare_old_rows_by_key(dsn, tmp_path):
    classes = {**CLASSES, "schema_version": "keep"}
    with common.connect() as conn:
        base = baseline.build(conn, classes, db._SCHEMA, tmp_path)
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO schema_version (schema_hash) VALUES ('later')")
    with common.connect() as conn:
        expected, unexpected = baseline.compare(base, conn, tmp_path, common.now_utc())
    assert unexpected == [] and any("schema_version" in e for e in expected)
    with psycopg.connect(dsn) as c:
        c.execute("UPDATE schema_version SET schema_hash='changed' WHERE id=(SELECT min(id) FROM schema_version)")
    with common.connect() as conn:
        _, unexpected = baseline.compare(base, conn, tmp_path, common.now_utc())
    assert any("schema_version" in u for u in unexpected)


def test_release_excludes_every_update_of_that_folder(dsn):
    """手放しは、更新（全体・1 文書）が取るのと同じ資料フォルダの錠を取る。更新が動いていれば断り、手放す間の更新は待ち、ほかの資料フォルダは待たない。
    途中で止まった更新の行があっても断る。"""
    from scripts.upgrade_parts import embed_keep_cmd
    with db.world_lock("w1"):                                      # 更新が動いている
        with common.connect() as conn:
            assert "動いている" in embed_keep_cmd.hold_updates(conn, "w1")
    with common.connect() as conn:
        assert embed_keep_cmd.hold_updates(conn, "w1") is None
        with pytest.raises(psycopg.errors.LockNotAvailable):
            with db.world_lock("w1", timeout_ms=300):
                pass
        with db.world_lock("w2", timeout_ms=300):
            pass
    with db.world_lock("w1", timeout_ms=300):                      # 終われば錠は残らない
        pass
    for world, doc in (("w1", ""), ("w2", "a.md")):
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("INSERT INTO ingest_replacements (world, doc, kind, ingest_no) VALUES (%s, %s, 'build', 1)", (world, doc))
        with common.connect() as conn:
            assert "終わっていない" in embed_keep_cmd.hold_updates(conn, world)


def test_records_pass_from_live_to_stopped_to_after(dsn, tmp_path, monkeypatch, capsys):
    """手順書の段 2（動いている間の記録）→ 段 4（止めた後の記録）→ 段 11（旧の事実）→ 段 12（突き合わせ）を、書いた記録のファイルを渡しながら続けて流す。"""
    from scripts.upgrade_parts import before, code_check, commands, facts, sizes
    fact = {"family": "oct", "cli": True, "auth_json": False, "sandbox": True, "codex_config_provider": False,
            "service_home_needed": False, "processes": 0, "units": 0, "containers": 0, "container_names": []}
    monkeypatch.setattr(facts, "collect", lambda *a, **k: dict(fact))
    monkeypatch.setattr(sizes, "report", lambda *a, **k: None)
    env = tmp_path / "old.env"
    env.write_text(f"COMPOSE_PROJECT_NAME=box-old\nSHERPA_USERS_DIR={tmp_path}/users\n", encoding="utf-8")
    new_env = tmp_path / "new.env"
    new_env.write_text(f"COMPOSE_PROJECT_NAME=box-new\nSHERPA_USERS_DIR={tmp_path}/users\n", encoding="utf-8")
    monkeypatch.setattr(common, "load_env", lambda p: common.parse_env(p))
    with psycopg.connect(dsn) as c:                                # 旧の DB には、外部への送信の確認の設定がまだ無い
        c.execute("DELETE FROM system_settings WHERE key=%s", (es.KEY,))
    live, stopped = tmp_path / "live.json", tmp_path / "before.json"
    kw = {"root": common.ROOT, "service_home": None, "classes": code_check.load_classes()}
    before.run(common.Report(), env_file=env, out=live, live=True, merge=None, **kw)
    assert common.read_record(live)["stopped"] is False
    before.run(common.Report(), env_file=env, out=stopped, live=False, merge=live, **kw)
    record = common.read_record(stopped)
    assert record["stopped"] is True and record["baseline"]["tables"] and record["app_version"]
    with common.connect(write=True) as conn:                       # 新版の初めての起動が書く分
        conn.execute("INSERT INTO system_settings (key, value) VALUES (%s, %s)", (es.KEY, Json(es.initial_value(conn))))
        external.apply_facts(conn, record, now=common.now_utc(), auth_now=False, sandbox_now=True)
    rep = common.Report()
    assert commands.after(rep, root=common.ROOT, env_file=new_env, record_path=stopped) == common.EXIT_OK, rep.lines


def test_broken_migration_history_blocks_both_interfaces(dsn, tmp_path):
    from scripts.upgrade_parts import cli

    env = tmp_path / "sample.env"
    env.write_text("COMPOSE_PROJECT_NAME=sample-box\n")
    with common.connect(write=True) as conn:
        value = external.read_review(conn)
        value.update(routes=["simple"], state="approved", simple_migrated=True, simple_users={})
        external.save_review(conn, value, "admin")
    with common.connect() as conn:
        view = external.preview(conn)
        assert view["broken"] and view["state"] == "pending" and not view["actions"]
        assert view["routes"] == list(es.ROUTES)
    assert cli.main(["--root", str(tmp_path), "--env", str(env), "external"]) == common.EXIT_NG
