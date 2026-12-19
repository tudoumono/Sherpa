"""旧の版の形の DB で新版の起動時の処理（`init_schema`）を流す移行の試験。

旧の形は `tests/fixtures/schema/old_*.sql`（旧の版の `_SCHEMA` を並べたもの）。架空の行を入れてから起こし、
守る表の行が残ること・外部への送信の確認が「承認待ち」で 1 回だけ入ること・2 回目の起動で変わらないこと・
表のロックを持った別の接続があると上限の時間で止まり DB が変わらないことを確かめる。

要 Postgres（使い捨ての DB を作る）。DB に届かなければ SKIP。
"""
from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Json

from sherpa import auth, store
from sherpa.store import db, external_send, table_classes

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "schema"
OLD_SHAPES = ["old_0198_release.sql", "old_0198_1116.sql"]
# 新版が落とす列（許可の一覧にある分）。ほかの列は旧の値がそのまま残る。
EXPECTED_DROPPED = {
    "user_settings": {"gemini_api_key", "bedrock_api_key"},
    "ingest_runs": {"ingest_source_id", "scan_root", "scope_mapping_overrides", "republished_at"},
}
OLD_PASSWORD = "old-pass-for-test"
ALICE_TOKEN, BOB_TOKEN = "token-alice-old", "token-bob-old"


def _create_db(base: str, name: str) -> str:
    with psycopg.connect(base, autocommit=True, connect_timeout=3) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    return psycopg.conninfo.make_conninfo(base, dbname=name)


def _drop_db(base: str, name: str) -> None:
    with psycopg.connect(base, autocommit=True, connect_timeout=3) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def scratch(monkeypatch):
    """使い捨ての DB を作る関数を返す。接続先とプールをその DB に向け、終わりに全部消す。"""
    base = db._dsn()
    try:
        psycopg.connect(base, autocommit=True, connect_timeout=3).close()
    except Exception as exc:
        pytest.skip(f"PostgreSQL に接続できない: {exc.__class__.__name__}")
    made: list[str] = []
    monkeypatch.setattr(db, "_PG_POOL", None)

    def make(sql_file: str | None = None, *, copy_from=None) -> str:
        name = f"sherpa_upgrade_{uuid.uuid4().hex[:8]}"
        made.append(name)
        if copy_from is None:
            dsn = _create_db(base, name)
        else:
            template = psycopg.conninfo.conninfo_to_dict(copy_from)["dbname"]
            assert template in made[:-1]
            with psycopg.connect(base, autocommit=True) as admin:
                admin.execute(psycopg.sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    psycopg.sql.Identifier(name), psycopg.sql.Identifier(template)))
            dsn = psycopg.conninfo.make_conninfo(base, dbname=name)
        if sql_file is not None:
            with psycopg.connect(dsn, autocommit=True) as c:
                c.execute((SCHEMA_DIR / sql_file).read_text(encoding="utf-8"))
        db.close_pg_pool()
        monkeypatch.setenv("SHERPA_PG_DSN", dsn)
        return dsn

    try:
        yield make
    finally:
        db.close_pg_pool()
        for name in made:
            _drop_db(base, name)


def _init(monkeypatch) -> None:
    monkeypatch.setattr(db, "_inited", False)
    db.init_schema()


def _seed(dsn: str) -> None:
    """旧の形に架空の行を入れる（どの旧の形にもある列だけを使う）。"""
    pw = auth.hash_password(OLD_PASSWORD)
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO users (uid, email, display_name, password_hash, role, status) VALUES "
                  "('alice','alice@example.test','Alice',%s,'admin','active'),"
                  "('bob','bob@example.test','Bob',%s,'user','disabled'),"
                  "('carol','carol@example.test','Carol',%s,'user','active')", (pw, pw, pw))
        c.execute("INSERT INTO auth_sessions (user_id, token_hash, expires_at) VALUES "
                  "('alice',%s, now() + interval '1 day'), ('bob',%s, now() + interval '1 day')",
                  (auth.token_hash(ALICE_TOKEN), auth.token_hash(BOB_TOKEN)))
        c.execute("INSERT INTO user_settings (user_id, agent, ollama_url, codex_model_provider) VALUES "
                  "('alice','codex','',''), "
                  "('carol','simple','http://ollama.example.test:11434','ollama')")
        if c.execute("SELECT 1 FROM information_schema.columns WHERE table_name='user_settings' "
                     "AND column_name='gemini_api_key'").fetchone():   # 11/16 の版は落とし済み
            c.execute("UPDATE user_settings SET gemini_api_key='old-unused-key' WHERE user_id='carol'")
        c.execute("INSERT INTO system_settings (key, value, updated_by) VALUES "
                  "('openai_endpoint_kind', '\"azure\"', 'alice'),"
                  "('available_models', '[\"model-a\", \"model-b\"]', 'alice')")
        cid = c.execute("INSERT INTO conversations (user_id, version, title, codex_session_id) "
                        "VALUES ('alice','w1','架空の会話','sess-old') RETURNING id").fetchone()[0]
        c.execute("INSERT INTO messages (conversation_id, role, content, answer) VALUES "
                  "(%s,'user','架空の質問',NULL), (%s,'assistant','架空の回答','{\"text\": \"架空の回答\"}')",
                  (cid, cid))
        sid = c.execute("INSERT INTO conversation_shares (conversation_id, owner_user_id, token_hash, created_by) "
                        "VALUES (%s,'alice','share-hash-old','alice') RETURNING id", (cid,)).fetchone()[0]
        c.execute("INSERT INTO conversation_share_invites (share_id, invitee_user_id, invited_by) "
                  "VALUES (%s,'carol','alice')", (sid,))
        c.execute("INSERT INTO usage_events (kind, provider, model, input_tokens, output_tokens, user_id, "
                  "conversation_id) VALUES ('chat','openai','model-a',100,20,'alice',%s),"
                  "('embed','openai','embed-a',50,0,'alice',NULL)", (cid,))
        c.execute("INSERT INTO audit_chain_head (singleton, last_id, last_hash, cnt) VALUES (true, 7, 'h-old', 7)")


def _columns(c, table: str) -> list[str]:
    return [r[0] for r in c.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = %s ORDER BY ordinal_position", (table,)).fetchall()]


def _keep_tables(c) -> list[str]:
    return [t for t, k in table_classes.CLASSES.items()
            if k == table_classes.KEEP and c.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0]]


def _snapshot_keep(dsn: str) -> dict:
    """守る表ごとの、列の一覧と全部の行（`schema_version` は起動ごとに増えうるので外す）。"""
    out = {}
    with psycopg.connect(dsn) as c:
        for t in _keep_tables(c):
            if t == "schema_version":
                continue
            cols = _columns(c, t)
            rows = c.execute(f"SELECT {', '.join(cols)} FROM {t} ORDER BY 1").fetchall()
            out[t] = (cols, [dict(zip(cols, r)) for r in rows])
    return out


def _review_row(dsn: str):
    with psycopg.connect(dsn, row_factory=dict_row) as c:
        return c.execute("SELECT value, updated_at FROM system_settings WHERE key=%s",
                         (external_send.KEY,)).fetchone()


def _old_origin(dsn: str) -> dict:
    with psycopg.connect(dsn, row_factory=dict_row) as c:
        return {"audit_head": external_send.audit_head(c), "settings": external_send.settings_fingerprint(c)}


@pytest.mark.parametrize("shape", OLD_SHAPES)
def test_keep_rows_survive_and_review_is_written_once(scratch, monkeypatch, shape):
    dsn = scratch(shape)
    _seed(dsn)
    before = _snapshot_keep(dsn)
    origin = _old_origin(dsn)

    _init(monkeypatch)
    after = _snapshot_keep(dsn)
    for table, (cols, rows) in before.items():
        if table == "system_settings":
            rows = [r for r in rows if r["key"] != external_send.KEY]
        new_cols, new_rows = after[table]
        dropped = set(cols) - set(new_cols)
        assert dropped <= EXPECTED_DROPPED.get(table, set()), f"{table} で想定外の列が消えた: {dropped}"
        kept = [c for c in cols if c in new_cols]
        if table == "system_settings":
            new_rows = [r for r in new_rows if r["key"] != external_send.KEY]
        assert [{k: r[k] for k in kept} for r in new_rows] == [{k: r[k] for k in kept} for r in rows], table

    first = _review_row(dsn)
    value = external_send.normalize(first["value"])
    assert value["state"] == external_send.PENDING
    assert value["routes"] == list(external_send.ROUTES)
    assert value["origin"] == origin and origin["audit_head"] == "h-old"

    _init(monkeypatch)
    assert _review_row(dsn) == first
    assert _snapshot_keep(dsn) == after


@pytest.mark.parametrize("shape", OLD_SHAPES)
def test_new_version_uses_no_column_missing_from_migrated_db(scratch, monkeypatch, shape):
    fresh = scratch()
    _init(monkeypatch)
    with psycopg.connect(fresh) as c:
        want = {t: set(_columns(c, t)) for t in db_tables(c)}
    assert _review_row(fresh) is None

    migrated = scratch(shape)
    _init(monkeypatch)
    with psycopg.connect(migrated) as c:
        missing = {t: cols - set(_columns(c, t)) for t, cols in want.items()}
    assert {t: m for t, m in missing.items() if m} == {}


def db_tables(c) -> list[str]:
    return [r[0] for r in c.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() "
        "AND table_type = 'BASE TABLE'").fetchall()]


@pytest.mark.parametrize("shape", [None, "compose", *OLD_SHAPES])
def test_method_templates_only_on_first_install(scratch, monkeypatch, shape):
    dsn = scratch(shape if shape in OLD_SHAPES else None)
    if shape == "compose":
        with psycopg.connect(dsn) as c:
            c.execute((Path(__file__).resolve().parents[2] / "scripts/install/seed_admin.sql").read_text(encoding="utf-8"))
    _init(monkeypatch)
    sql = "SELECT value FROM system_settings WHERE key='chat_method_templates'"
    with psycopg.connect(dsn) as c:
        row = c.execute(sql).fetchone()
        if shape in OLD_SHAPES:
            assert row is None
        else:
            assert row[0] == [
                {"label": "手早く", "description": "用語の意味や簡単な質問に"},
                {"label": "標準", "description": "仕様や資料、コードの確認に"},
                {"label": "じっくり", "description": "改修の影響範囲や複雑な原因の調査に"},
            ]
            assert c.execute("SELECT key FROM system_settings WHERE key IN ('ai_registry', 'chat_method_default')").fetchall() == []
            c.execute("DELETE FROM system_settings WHERE key='chat_method_templates'")
    _init(monkeypatch)
    with psycopg.connect(dsn) as c:
        assert c.execute(sql).fetchone() is None


def test_existing_review_value_is_not_overwritten(scratch, monkeypatch):
    dsn = scratch(OLD_SHAPES[0])
    decided = {"state": external_send.APPROVED, "routes": [], "decided_by": "alice"}
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO system_settings (key, value, updated_by) VALUES (%s, %s::jsonb, 'alice')",
                  (external_send.KEY, Json(decided)))
    _init(monkeypatch)
    assert _review_row(dsn)["value"] == decided


def test_old_db_without_chain_and_settings_tables_still_starts(scratch, monkeypatch):
    dsn = scratch(OLD_SHAPES[0])
    _seed(dsn)
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("DROP TABLE audit_chain_head")
        c.execute("DROP TABLE user_settings")
    _init(monkeypatch)
    value = _review_row(dsn)["value"]
    assert value["state"] == external_send.PENDING and value["origin"]["audit_head"] == ""


def test_migrated_db_reads_and_writes_as_before(scratch, monkeypatch):
    dsn = scratch(OLD_SHAPES[0])
    _seed(dsn)
    _init(monkeypatch)

    alice = store.get_user_by_uid("alice")
    assert auth.verify_password(OLD_PASSWORD, alice["password_hash"])
    assert store.session_user(auth.token_hash(ALICE_TOKEN))["uid"] == "alice"
    assert store.session_user(auth.token_hash(BOB_TOKEN)) is None

    convs = store.list_conversations("alice")
    assert [c["title"] for c in convs] == ["架空の会話"]
    assert store.list_conversations("carol") == []
    cid = convs[0]["id"]
    assert [m["content"] for m in store.recent_messages(cid, 10)] == ["架空の質問", "架空の回答"]
    store.add_message(cid, "user", "上げた後の質問")
    assert [m["content"] for m in store.recent_messages(cid, 10)][-1] == "上げた後の質問"


@pytest.mark.slow
def test_table_lock_held_by_old_process_stops_within_limit_and_changes_nothing(scratch, monkeypatch):
    dsn = scratch(OLD_SHAPES[0])
    _seed(dsn)
    monkeypatch.setattr(db, "_SCHEMA_TABLE_LOCK_TIMEOUT_MS", 1000)
    holder = psycopg.connect(dsn)
    try:
        holder.execute("LOCK TABLE messages IN ACCESS EXCLUSIVE MODE")
        started = time.monotonic()
        with pytest.raises(db.SchemaLockTimeout, match="旧の版のプロセス"):
            _init(monkeypatch)
        assert time.monotonic() - started < 30
    finally:
        holder.rollback()
        holder.close()
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT to_regclass('ocr_documents')").fetchone()[0] is None
        assert c.execute("SELECT count(*) FROM system_settings WHERE key=%s", (external_send.KEY,)).fetchone()[0] == 0
    _init(monkeypatch)
    assert _review_row(dsn)["value"]["state"] == external_send.PENDING


@pytest.mark.slow
def test_waiting_for_another_startup_is_not_limited(scratch, monkeypatch):
    dsn = scratch(OLD_SHAPES[0])
    monkeypatch.setattr(db, "_SCHEMA_TABLE_LOCK_TIMEOUT_MS", 500)
    holder = psycopg.connect(dsn, autocommit=True)
    holder.execute("SELECT pg_advisory_lock(%s)", (db._SCHEMA_LOCK_KEY,))
    threading.Timer(2.0, holder.close).start()
    _init(monkeypatch)
    assert _review_row(dsn)["value"]["state"] == external_send.PENDING


@pytest.mark.slow
def test_three_startups_at_once_all_pass_and_write_review_once(scratch, monkeypatch):
    dsn = scratch(OLD_SHAPES[1])
    _seed(dsn)
    monkeypatch.setattr(db, "_inited", False)
    errors: list[BaseException] = []

    def run():
        try:
            db.init_schema()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert errors == []
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT count(*) FROM system_settings WHERE key=%s", (external_send.KEY,)).fetchone()[0] == 1

@pytest.mark.parametrize("shape", OLD_SHAPES)
def test_admin_upgrade_and_return_to_original(scratch, monkeypatch, shape):
    from sherpa import keys
    from sherpa.store import settings

    source = scratch(shape)
    _seed(source)
    with psycopg.connect(source, autocommit=True) as c:
        c.execute("UPDATE user_settings SET openai_api_key='fixture-only' WHERE user_id='alice'")
        c.execute("INSERT INTO system_settings(key,value,updated_by) VALUES "
                  "('personal_api_keys_allowed','true','alice'),"
                  "('ollama_embed_url',%s,'alice'),('webhook_allowlist',%s,'alice')",
                  (Json("http://localhost:11438"), Json(["hooks.example.test:443"])))
    before = _snapshot_keep(source)
    copy = scratch(copy_from=source)
    assert _snapshot_keep(copy) == before
    settings._invalidate_system_settings_cache()
    try:
        _init(monkeypatch)
        user = store.get_settings("alice")
        sys = store.get_system_settings()
        assert user["legacy_openai_key"] and not user.get("openai_api_key")
        assert keys.legacy_key_blocked(user, sys)
        assert sys["ollama_embed_url"] == "http://localhost:11438"
        assert sys["webhook_allowlist"] == ["hooks.example.test:443"]
        store.set_system_settings("alice", {"webhook_allowlist": ["another.example.test:443"]})
        _init(monkeypatch)
        with psycopg.connect(copy) as c:
            assert c.execute("SELECT count(*) FROM ops_investigations").fetchone() == (0,)
            assert c.execute("SELECT openai_api_key='fixture-only' FROM user_settings WHERE user_id='alice'").fetchone()[0]
        assert store.get_system_settings()["webhook_allowlist"] == ["another.example.test:443"]
        db.close_pg_pool()
        monkeypatch.setenv("SHERPA_PG_DSN", source)
        assert _snapshot_keep(db._dsn()) == before
        with psycopg.connect(source) as c:
            assert c.execute("SELECT to_regclass('ops_investigations')").fetchone() == (None,)
            assert c.execute("SELECT count(*) FROM users WHERE role='admin' AND status='active'").fetchone() == (1,)
    finally:
        settings._invalidate_system_settings_cache()
