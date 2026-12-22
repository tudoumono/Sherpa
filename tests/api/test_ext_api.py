"""外部連携 API（/ext/v1）のテスト。要 Postgres（DB 不可は skip）。

admin 操作はセッション Cookie 認証、convert/search/capabilities/doc/openapi は X-API-Key 認証。
融合ロジックは tests/unit/test_fused_search.py、fd 所有権は tests/unit/test_fd_response.py、
CFB/ZIP の検証部品は tests/unit/test_ext_api_cfb.py。ここでは認証・world/scope・監査・配線を検証する。
"""
from __future__ import annotations

import io
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient
from _test_users import register_test_uid
from sherpa import auth, ext, store
from sherpa.ext import audit, auth as ext_auth
from sherpa.ingest.derived import convert as derived_convert
from sherpa.api import app

client = TestClient(app, raise_server_exceptions=True)

_TAX_DOC = "4期/01_標準/消費税法.md"
_ANSWER_REAL_DOC = "4期/04_運用/障害記録.md"   # fixtures/corpus/v1 実在ファイル
_ADMIN_KEYS = "/ext/v1/admin/keys"
_SELF_KEYS = "/ext/v1/keys"


@pytest.fixture(autouse=True)
def _db():
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")   # 不可なら可視の skip


@pytest.fixture(autouse=True)
def _audit_writer_running():
    """このファイルは lifespan 無しの TestClient を使う。先行テストが lifespan を閉じると監査 writer が
    明示停止のまま残り監査行が書かれないため、各テストの前に起動し直す。"""
    audit._audit_writer.start()
    yield


# ---- ヘルパ ----

def _sfx() -> str:
    return str(int(time.time() * 1000))[-8:]


def _mk_account(prefix: str, role: str, sfx: str) -> tuple[str, str]:
    uid = f"{prefix}{sfx}"
    pw = f"pw-{uid}"
    store.upsert_user(uid, email=f"{uid}@ex.local", display_name=uid.upper(),
                      password_hash=auth.hash_password(pw), role=role, status="active")
    register_test_uid(uid)
    return uid, pw


def _mk_admin(sfx: str) -> tuple[str, str]:
    return _mk_account("exta", "admin", sfx)


def _mk_user(sfx: str) -> tuple[str, str]:
    return _mk_account("extu", "user", sfx)


def _login(uid: str, pw: str) -> None:
    r = client.post("/auth/login", json={"username": uid, "password": pw})
    assert r.status_code == 200, f"login failed: {r.text}"


def _logout() -> None:
    client.post("/auth/logout")


@contextmanager
def _as_admin():
    """admin としてログインした状態で with 本体を実行し、終了時にログアウトする。"""
    uid, pw = _mk_admin(_sfx())
    _login(uid, pw)
    try:
        yield uid
    finally:
        _logout()


def _key(label: str, **body) -> dict:
    """admin 発行（world スコープ等は body で指定）。プレーンキーを含む応答 dict を返す。"""
    with _as_admin():
        r = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"{label}-{_sfx()}", **body})
        assert r.status_code == 200, r.text
        return r.json()


@contextmanager
def _self_issue_enabled(**settings):
    """利用者の自己発行を許可し、終了時に未設定へ戻す。admin 資格と設定 PUT 応答を渡す。"""
    uid, pw = _mk_admin(_sfx())
    _login(uid, pw)
    put = client.put("/admin/settings", json={"user_api_keys_permissions": ["convert", "search", "doc", "codex"], "user_api_keys_allowed": True, **settings})
    assert put.status_code == 200, put.text
    _logout()
    try:
        yield SimpleNamespace(uid=uid, pw=pw, put=put)
    finally:
        _logout()
        _login(uid, pw)
        _disable_keys({"user_api_keys_allowed": None,
                                            **{k: None for k in settings}})
        _logout()


@contextmanager
def _issuer(who: str, **settings):
    """who="admin": admin ログイン済みで発行ルートを返す。who="self": 自己発行を許可し、利用者
    ログイン済みで自己発行ルートを返す。"""
    if who == "admin":
        with _as_admin():
            yield _ADMIN_KEYS
        return
    with _self_issue_enabled(**settings):
        _login(*_mk_user(_sfx()))
        try:
            yield _SELF_KEYS
        finally:
            _logout()


def _h(key: str | None = None, rid: str | None = None) -> dict:
    h = {}
    if key:
        h["X-API-Key"] = key
    if rid:
        h["X-Request-Id"] = rid
    return h


_DOCX_XML = """<?xml version="1.0"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
 <w:body>
  <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>タイトル見出し</w:t></w:r></w:p>
  <w:p><w:r><w:t>本文テキストABC</w:t></w:r></w:p>
 </w:body>
</w:document>"""


def _zip_bytes(members) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in members:
            z.writestr(name, content)
    return buf.getvalue()


def _make_docx_bytes() -> bytes:
    return _zip_bytes([("word/document.xml", _DOCX_XML)])


def _convert(filename, content, key=None, rid=None):
    return client.post("/ext/v1/convert",
                       files={"file": (filename, io.BytesIO(content), "application/octet-stream")},
                       headers=_h(key, rid))


def _search(payload, key=None, rid=None):
    if "scope_paths" not in payload and "scope_all" not in payload:
        payload = {**payload, "scope_all": True}   # 範囲の指定は必須（省略は 422）。指定の無い呼び出しは全体を明示して流す
    return client.post("/ext/v1/search", json=payload, headers=_h(key, rid))


def _capabilities(key=None, rid=None):
    return client.get("/ext/v1/capabilities", headers=_h(key, rid))


def _doc(world, path, key=None):
    return client.get("/ext/v1/doc", params={"world": world, "path": path}, headers=_h(key))


def _audit_rows(rid, cols="outcome, reason, detail"):
    with store._connect() as c:
        return c.execute(f"SELECT {cols} FROM audit_log WHERE request_id=%s ORDER BY id",
                         (rid,)).fetchall()


def _audit_one(rid, cols="outcome, reason, detail"):
    rows = _audit_rows(rid, cols)
    assert len(rows) == 1, f"監査行はちょうど1件のはず（実際 {len(rows)} 件）"
    return rows[0]


def _raise(exc):
    def _f(*a, **kw):
        raise exc
    return _f


def _list_row(route, key_id):
    return next(x for x in client.get(route).json()["keys"] if x["id"] == key_id)


def _disable_keys(settings):
    plan = client.post("/ext/v1/admin/keys/impact", json={
        "user_api_keys_allowed": False, "user_api_keys_permissions": ["convert", "search", "doc", "codex"]})
    return client.put("/admin/settings", json={**settings, "impact_token": plan.json()["impact_token"]})


# ===== APIキー基盤 =====

@pytest.mark.parametrize("call", [
    lambda: _convert("a.docx", _make_docx_bytes()),
    lambda: _search({"world": "v1", "query": "税"}),
    lambda: _capabilities(),
    lambda: _doc("v1", _TAX_DOC),
    lambda: client.get("/ext/v1/openapi.json"),
], ids=["convert", "search", "capabilities", "doc", "openapi"])
def test_ext_endpoints_require_api_key(call):
    assert call().status_code == 401


def test_admin_key_create_requires_admin():
    _login(*_mk_user(_sfx()))
    try:
        assert client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": "x"}).status_code == 403
    finally:
        _logout()


def test_admin_key_lifecycle():
    adm = _mk_admin(_sfx())
    _login(*adm)
    issued = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"lifecycle-{_sfx()}"}).json()
    plain, key_id = issued["key"], issued["id"]
    assert plain.startswith("sk-ext-"), issued

    # 一覧は key_prefix のみ（プレーンキーは出ない）。
    r = client.get(_ADMIN_KEYS)
    assert r.status_code == 200, r.text
    row = next(x for x in r.json()["keys"] if x["id"] == key_id)
    assert row["key_prefix"] == issued["key_prefix"]
    assert all(plain not in v for v in row.values() if isinstance(v, str))
    _logout()

    assert _convert("a.docx", _make_docx_bytes(), plain).status_code == 200

    _login(*adm)
    r = client.delete(f"{_ADMIN_KEYS}/{key_id}")
    assert r.status_code == 200, r.text
    assert r.json()["revoked_at"]
    _logout()

    assert _convert("a.docx", _make_docx_bytes(), plain).status_code == 401   # 失効後

    _login(*adm)
    assert client.delete(f"{_ADMIN_KEYS}/{key_id}").status_code == 200   # 再 DELETE は冪等
    assert client.delete(f"{_ADMIN_KEYS}/999999999").status_code == 404
    _logout()


def test_key_hash_only_in_db():
    issued = _key("hashonly")
    row = store.api_key_by_hash(ext_auth._hash_key(issued["key"]))
    assert row is not None
    assert row["key_hash"] != issued["key"]
    assert issued["key"] not in row["key_hash"]


# ===== POST /ext/v1/convert =====

def test_convert_docx_roundtrip():
    r = _convert("doc.docx", _make_docx_bytes(), _key("convert")["key"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["unsupported"] is False
    assert body["method"] == "ooxml"
    assert "タイトル見出し" in body["md"]
    assert body["filename"] == "doc.docx"
    assert body["size_bytes"] == len(_make_docx_bytes())


@pytest.mark.parametrize("name, content, patch, status", [
    ("a.txt", b"hello", {}, 422),
    ("big.docx", b"x" * 2000, {"_CONVERT_MAX_BYTES": 1000}, 413),
    ("bomb.docx", _zip_bytes([("word/document.xml", _DOCX_XML + "A" * 1000)]),
     {"_ZIP_MAX_UNCOMPRESSED": 100}, 422),
], ids=["extension", "size_limit", "zip_bomb"])
def test_convert_rejects(monkeypatch, name, content, patch, status):
    for k, v in patch.items():
        monkeypatch.setattr(next(m for m in (ext.convert, ext.doc, ext.zipsafe) if hasattr(m, k)), k, v)  # 定数を読むモジュール
    r = _convert(name, content, _key("convrej")["key"])
    assert r.status_code == status, r.text


def test_convert_broken_file_is_unsupported_200_and_audited_as_failed_business_outcome():
    """壊れた zip は変換 None＝HTTP 200・`unsupported: true`。監査は outcome=success のまま
    business_outcome=failed を別列で記録する。"""
    rid = f"probe-convfail-{_sfx()}"
    r = _convert("broken.docx", b"not a real zip file", _key("broken")["key"], rid)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["unsupported"] is True
    assert body["md"] is None
    assert body["reason"] == "conversion_failed"

    row = _audit_one(rid)
    assert row["outcome"] == "success"
    assert row["detail"]["business_outcome"] == "failed"


def test_convert_tmpfile_cleaned(monkeypatch):
    created: list[Path] = []
    orig_to_markdown = derived_convert.to_markdown

    def _spy(path):
        created.append(Path(path))
        return orig_to_markdown(path)

    monkeypatch.setattr(derived_convert, "to_markdown", _spy)
    r = _convert("clean.docx", _make_docx_bytes(), _key("tmpclean")["key"])
    assert r.status_code == 200, r.text
    assert created, "to_markdown が呼ばれていない（スパイ未到達）"
    for p in created:
        assert not p.exists(), f"一時ファイルが残っている: {p}"


def test_update_wait_blocks_conversion_then_allows_retry():
    from sherpa import update_wait
    key = _key("convert")["key"]
    with store._connect(autocommit=True) as c:
        c.execute("SELECT pg_advisory_lock(%s,%s)", (update_wait._NS, update_wait._GATE))
        response = _convert("sample.docx", _make_docx_bytes(), key)
        assert response.status_code == 503 and "Retry-After" in response.headers
    assert _convert("sample.docx", _make_docx_bytes(), key).status_code == 200
