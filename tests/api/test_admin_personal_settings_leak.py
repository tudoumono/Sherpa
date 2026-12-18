"""管理者の個人設定・初期管理者（uid `admin`）の個人設定を、システム全体の処理や管理画面の確認が使わないことの守り。

システムの処理は `store.get_system_run_settings()`（個人の欄が空）で動き、個人設定は本人の依頼の処理だけが読む。
`control` の試験は対照（個人設定が無いときの挙動）、`ignores`／`does_not` の試験は個人設定があっても使わないことの確かめ。
外部境界（実通信・Codex CLI の有無と起動）だけを差し替える。要 Postgres（届かなければ SKIP）。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.types.json import Json

from _test_users import register_test_uid
from sherpa import auth, store
from sherpa.api import app

ROOT = Path(__file__).resolve().parents[2]

INITIAL_ADMIN = "admin"
CENTRAL_KEY = "sk-test-central-key-0000"
INITIAL_ADMIN_KEY = "sk-test-initial-admin-personal-0000"
PRESSER_KEY = "sk-test-presser-admin-personal-0000"
CENTRAL_OLLAMA = "http://127.0.0.1:11999"
INITIAL_ADMIN_OLLAMA = "http://127.0.0.1:18081"
PRESSER_OLLAMA = "http://127.0.0.1:18082"

# 試験が書き換える全体設定の鍵（試験の前に退避し、後で元へ戻す）。
_SYS_KEYS = ("personal_api_keys_allowed", "openai_api_key", "cloud_provider", "embed_provider",
             "ollama_url", "ollama_embed_url", "codex_default_model_provider",
             "openai_endpoint_kind", "openai_base_url", "research_default_provider")

def _set_sys(**kv) -> None:
    with store._connect() as c:
        for k, v in kv.items():
            if v is None:
                c.execute("DELETE FROM system_settings WHERE key=%s", (k,))
            else:
                c.execute("INSERT INTO system_settings (key, value, updated_by) VALUES (%s, %s, 'test') "
                          "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (k, Json(v)))
    store._invalidate_system_settings_cache()


def _set_user(uid: str, **kv) -> None:
    row = {"agent": "", "openai_api_key": None, "ollama_url": "", "codex_model_provider": "", **kv}
    cols = list(row)
    with store._connect() as c:
        c.execute(sql.SQL("INSERT INTO user_settings ({}) VALUES ({}) ON CONFLICT (user_id) DO UPDATE SET {}").format(
            sql.SQL(", ").join(sql.Identifier(k) for k in ["user_id", *cols]),
            sql.SQL(", ").join(sql.Placeholder() for _ in range(len(cols) + 1)),
            sql.SQL(", ").join(sql.SQL("{0}=EXCLUDED.{0}").format(sql.Identifier(k)) for k in cols)),
            [uid, *row.values()])


def _restore_row(c, uid: str, row: dict | None) -> None:
    c.execute("DELETE FROM user_settings WHERE user_id=%s", (uid,))
    if row:
        c.execute(sql.SQL("INSERT INTO user_settings ({}) VALUES ({})").format(
            sql.SQL(", ").join(sql.Identifier(k) for k in row),
            sql.SQL(", ").join(sql.Placeholder() for _ in row)), list(row.values()))


@pytest.fixture
def db():
    """全体設定の対象の鍵と初期管理者の個人設定を退避して空にし、終わったら元へ戻す。"""
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")
    with store._connect() as c:
        saved_sys = c.execute("SELECT key, value, updated_by FROM system_settings WHERE key = ANY(%s)",
                              (list(_SYS_KEYS),)).fetchall()
        saved_admin = c.execute("SELECT * FROM user_settings WHERE user_id=%s", (INITIAL_ADMIN,)).fetchone()
        c.execute("DELETE FROM system_settings WHERE key = ANY(%s)", (list(_SYS_KEYS),))
        c.execute("DELETE FROM user_settings WHERE user_id=%s", (INITIAL_ADMIN,))
    store._invalidate_system_settings_cache()
    made: list[str] = []
    yield made
    with store._connect() as c:
        c.execute("DELETE FROM system_settings WHERE key = ANY(%s)", (list(_SYS_KEYS),))
        for r in saved_sys:
            c.execute("INSERT INTO system_settings (key, value, updated_by) VALUES (%s, %s, %s)",
                      (r["key"], Json(r["value"]), r["updated_by"]))
        _restore_row(c, INITIAL_ADMIN, dict(saved_admin) if saved_admin else None)
        for uid in made:
            c.execute("DELETE FROM user_settings WHERE user_id=%s", (uid,))
    store._invalidate_system_settings_cache()


def _presser(made: list[str]) -> tuple[str, str]:
    """ボタンを押す管理者（初期管理者とは別の admin）。"""
    sfx = str(time.time_ns())[-13:]
    uid, pw = f"pleakadm{sfx}", f"PleakAdm{sfx}"
    store.upsert_user(uid, email=f"{uid}@pleak.local", display_name=uid,
                      password_hash=auth.hash_password(pw), role="admin", status="active")
    register_test_uid(uid)
    made.append(uid)
    return uid, pw


def _login(uid: str, pw: str) -> TestClient:
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/auth/login", json={"username": uid, "password": pw})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture
def fake_codex_cli(monkeypatch):
    """Codex CLI がある体にする（`shutil.which("codex")`）。`codex login status` はログイン済みで返す。CLI は起こさない。"""
    real_which, real_run = shutil.which, subprocess.run
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "/opt/fake/codex" if name == "codex"
                        else real_which(name, *a, **k))

    def run(argv, *a, **k):
        if argv and argv[0] == "codex":
            return subprocess.CompletedProcess(argv, 0, "Logged in", "")
        return real_run(argv, *a, **k)
    monkeypatch.setattr(subprocess, "run", run)


# ---- P-02: 管理画面の API キーの接続テストは、押した管理者の個人のキーでなく中央のキーを送る ----

def _press_cloud_key_test(db, monkeypatch, presser_key: str | None) -> list[str]:
    """管理画面「AI のキー」の接続テスト（キー欄は空＝保存済みで試す）を押したときに、実際に送るキー。
    画面（`web/admin-settings-provider.js::testCloudKey`）と同じ宛先・本文で送る。"""
    from sherpa.ingest import graph_extract
    _set_sys(personal_api_keys_allowed=True, openai_api_key=CENTRAL_KEY)
    uid, pw = _presser(db)
    _set_user(uid, openai_api_key=presser_key)
    sent: list[str] = []
    monkeypatch.setattr(graph_extract, "_probe", lambda cfg, timeout=None: (sent.append(cfg.get("key")), (True, ""))[1])
    r = _login(uid, pw).post("/admin/settings/openai-endpoint-test", json={"provider": "openai"})
    assert r.status_code == 200, r.text
    return sent


def test_p02_control_central_key_without_personal(db, monkeypatch):
    assert _press_cloud_key_test(db, monkeypatch, None) == [CENTRAL_KEY]


def test_p02_admin_key_test_sends_central_key(db, monkeypatch):
    assert _press_cloud_key_test(db, monkeypatch, PRESSER_KEY) == [CENTRAL_KEY]


def test_p02_admin_screen_does_not_call_personal_settings_test():
    js = (ROOT / "web" / "admin-settings-provider.js").read_text(encoding="utf-8")
    assert "fetch('/settings/test'" not in js
    assert "fetch('/admin/settings/openai-endpoint-test'" in js


# ---- P-03: 動作確認（POST /admin/connectivity/check）とシステム状態の Codex の確認は、押した管理者の個人設定でなくシステムの設定で選ぶ ----

def _codex_check_outcome() -> tuple[str, str | None]:
    from sherpa import connectivity
    ctx = connectivity._Ctx()
    try:
        t = connectivity._codex_target(ctx, False)
        return "target", t.provider._ollama_base_url
    except connectivity._Skip:
        return "skip_paid", None
    except connectivity._Ng as e:
        return "ng", e.reason


def test_p03_control_system_default_codex_openai(db, fake_codex_cli):
    _set_sys(codex_default_model_provider="openai")
    _presser(db)
    assert _codex_check_outcome() == ("skip_paid", None)


def test_p03_codex_check_follows_system_settings(db, fake_codex_cli):
    _set_sys(codex_default_model_provider="openai")
    uid, _ = _presser(db)
    _set_user(uid, codex_model_provider="ollama", ollama_url=PRESSER_OLLAMA)
    _set_user(INITIAL_ADMIN, codex_model_provider="ollama", ollama_url=INITIAL_ADMIN_OLLAMA)
    assert _codex_check_outcome() == ("skip_paid", None)


def test_p03_status_page_codex_check_follows_system_settings(db, fake_codex_cli, monkeypatch):
    from sherpa import ai_targets, health
    _set_sys(codex_default_model_provider="openai", ollama_url=CENTRAL_OLLAMA)
    uid, _ = _presser(db)
    _set_user(uid, codex_model_provider="ollama", ollama_url=PRESSER_OLLAMA)
    asked: list[str] = []

    def tags(base, timeout, *, system_settings=None):
        asked.append(base)
        return {"models": []}
    monkeypatch.setattr(ai_targets, "fetch_tags", tags)
    rows = health.ai_snapshot(uid, force=True)  # routers/extras/status_routes.py と同じ渡し方
    assert any(r.get("id") == "codex" for r in rows)
    assert PRESSER_OLLAMA not in asked


# ---- P-04: 利用者を特定しない埋め込みの経路は、初期管理者（uid admin）の個人設定を読まない ----
# 「個人のキーの使用」と「接続先（提供元・Ollama の接続先）の変更」を分けて確かめる。

def _embed_cfg_as_ingest():
    """取り込み（`es/build.py::_index_world`）と同じ渡し方で埋め込みの接続先を決める（settings=None）。"""
    from sherpa import es_publish
    from sherpa.es import base
    sys_s = base._embed_system_settings_snapshot()
    ec, _abort, _keep = es_publish.resolve_embed_target("pleak-world", base._settings(None), sys_s)
    return ec


def _embed_cfg_as_search():
    """検索のクエリ埋め込み（`es/search.py::search`／`search_knn_only`）と同じ渡し方（settings=None・probe=False）。"""
    from sherpa import embeddings
    from sherpa.es import base
    sys_s = base._embed_system_settings_snapshot()
    return embeddings.cfg(base._settings(None), system_settings=sys_s, probe=False)


def test_p04_control_ingest_embed_uses_central_key(db, monkeypatch):
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    _set_sys(personal_api_keys_allowed=True, openai_api_key=CENTRAL_KEY)
    assert _embed_cfg_as_ingest()["key"] == CENTRAL_KEY


def test_p04_ingest_embed_ignores_initial_admin_key(db, monkeypatch):
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    _set_sys(personal_api_keys_allowed=True, openai_api_key=CENTRAL_KEY)
    _set_user(INITIAL_ADMIN, openai_api_key=INITIAL_ADMIN_KEY)
    assert _embed_cfg_as_ingest()["key"] == CENTRAL_KEY


def test_p04_search_embed_ignores_initial_admin_key(db, monkeypatch):
    """個人のキーの使用: 中央のキーがあるとき、検索のクエリ埋め込みは初期管理者の個人のキーでなく中央のキーを使う。"""
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    _set_sys(personal_api_keys_allowed=True, openai_api_key=CENTRAL_KEY)
    assert _embed_cfg_as_search()["key"] == CENTRAL_KEY  # 対照（初期管理者の行が無い）
    _set_user(INITIAL_ADMIN, openai_api_key=INITIAL_ADMIN_KEY)
    assert _embed_cfg_as_search()["key"] == CENTRAL_KEY


def test_p04_search_embed_provider_ignores_initial_admin_key(db, monkeypatch):
    """接続先の変更: 中央のキーが無いとき、初期管理者の個人のキーがあっても検索のクエリ埋め込みは Ollama から OpenAI へ切り替わらない。"""
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    _set_sys(personal_api_keys_allowed=True, ollama_embed_url=CENTRAL_OLLAMA)
    assert _embed_cfg_as_search()["provider"] == "ollama"  # 対照（初期管理者の行が無い）
    _set_user(INITIAL_ADMIN, openai_api_key=INITIAL_ADMIN_KEY)
    ec = _embed_cfg_as_search()
    assert ec["provider"] == "ollama"
    assert ec.get("key") != INITIAL_ADMIN_KEY


def test_p04_embed_url_ignores_initial_admin_ollama_url(db, monkeypatch):
    """再現しない: 埋め込みの Ollama の接続先は purpose="embed" で解決し、初期管理者の ollama_url を読まない。"""
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    _set_sys(embed_provider="ollama", ollama_url=CENTRAL_OLLAMA)
    _set_user(INITIAL_ADMIN, ollama_url=INITIAL_ADMIN_OLLAMA)
    assert _embed_cfg_as_search()["url"] == CENTRAL_OLLAMA
    _set_sys(embed_provider=None)  # auto で Ollama へ倒れる道（クラウド未選択・キーなし）も同じ
    assert _embed_cfg_as_search()["url"] == CENTRAL_OLLAMA


def test_p04_mcp_child_snapshot_excludes_initial_admin_settings(db):
    from sherpa import path_rules
    from sherpa.providers.codex.mcp import _settings_snapshot_env
    _set_sys(personal_api_keys_allowed=True, openai_api_key=CENTRAL_KEY)
    _set_user(INITIAL_ADMIN, openai_api_key=INITIAL_ADMIN_KEY, ollama_url=INITIAL_ADMIN_OLLAMA)
    snap = _settings_snapshot_env(path_rules.SETTINGS_KEY)[store.CHILD_SNAPSHOT_ENV]
    assert INITIAL_ADMIN_KEY not in snap
    assert json.loads(snap)["user"].get("ollama_url") != INITIAL_ADMIN_OLLAMA


# ---- P-05: 連携ジョブ（外部 API の Codex ジョブ）は初期管理者の個人設定でなくシステムの設定で Codex の接続先を選ぶ ----

def _job_codex_target():
    from sherpa import ai_targets, codex_jobs_worker
    return ai_targets.codex_target(codex_jobs_worker._codex_settings(), store._read_system_settings_fresh())


def test_p05_control_job_follows_system_default(db):
    _set_sys(codex_default_model_provider="openai")
    assert _job_codex_target().provider == "openai"


def test_p05_job_ignores_initial_admin_settings(db):
    _set_sys(codex_default_model_provider="openai", ollama_url=CENTRAL_OLLAMA)
    _set_user(INITIAL_ADMIN, codex_model_provider="ollama", ollama_url=INITIAL_ADMIN_OLLAMA)
    t = _job_codex_target()
    assert t.provider == "openai"
    assert t.base != INITIAL_ADMIN_OLLAMA


def test_p05_job_usage_count_ignores_initial_admin_settings(db):
    """状態表示の「Codex を使っているか」の数え方も、連携ジョブの分は初期管理者の個人設定を読まない。"""
    from sherpa import codex_usage
    _set_sys(codex_default_model_provider="openai")
    _set_user(INITIAL_ADMIN, codex_model_provider="ollama")
    asked: list[str] = []

    class _JobsOpen:
        """外部 API の Codex ジョブが使える構成（鍵かジョブがある）と答える接続。読んだ SQL を残す。"""
        def execute(self, q, *a):
            asked.append(q)
            return self

        def fetchone(self):
            return {"open": True}
    job = codex_usage.read_job_settings(_JobsOpen())
    assert job is not None and not any("user_settings" in q for q in asked)
    assert codex_usage.codex_backends(store.get_system_settings(), [], job) == {"openai"}


# ---- 構造の守り: 個人設定は利用者 id を明示したときだけ読め、システムの処理の設定と子プロセスへの写しに個人の値が入らない ----

def test_get_settings_requires_user_id():
    with pytest.raises(TypeError):
        store.get_settings()  # type: ignore[call-arg]


def test_system_run_settings_has_no_personal_values(db):
    _set_sys(personal_api_keys_allowed=True, openai_api_key=CENTRAL_KEY, ollama_url=CENTRAL_OLLAMA)
    uid, _ = _presser(db)
    _set_user(uid, agent="codex", codex_model_provider="ollama", openai_api_key=PRESSER_KEY, ollama_url=PRESSER_OLLAMA)
    _set_user(INITIAL_ADMIN, agent="codex", codex_model_provider="ollama",
              openai_api_key=INITIAL_ADMIN_KEY, ollama_url=INITIAL_ADMIN_OLLAMA)
    run = store.get_system_run_settings()
    assert set(run) == set(store.get_settings(uid))
    assert not run["openai_api_key"] and not run["ollama_url"]
    assert not run["agent"] and not run["codex_model_provider"]


def test_mcp_child_snapshot_has_no_personal_api_key(db, monkeypatch):
    """子プロセスへの写しには、どの利用者の個人のキーの値も入らず、子の中の設定の読み取りもシステムの処理の設定と同じ形になる。"""
    from sherpa import path_rules
    from sherpa.providers.codex.mcp import _settings_snapshot_env
    from sherpa.store import settings as settings_mod
    _set_sys(personal_api_keys_allowed=True, openai_api_key=CENTRAL_KEY)
    uid, _ = _presser(db)
    _set_user(uid, openai_api_key=PRESSER_KEY)
    _set_user(INITIAL_ADMIN, openai_api_key=INITIAL_ADMIN_KEY)
    snap = _settings_snapshot_env(path_rules.SETTINGS_KEY)[store.CHILD_SNAPSHOT_ENV]
    assert PRESSER_KEY not in snap and INITIAL_ADMIN_KEY not in snap
    assert json.loads(snap)["user"]["openai_api_key"] is None
    monkeypatch.setenv(store.CHILD_SNAPSHOT_ENV, snap)
    assert settings_mod.get_system_run_settings() == settings_mod.get_settings(uid) == store.get_system_run_settings()
