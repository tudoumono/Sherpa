"""外部連携 API のリクエストの識別と監査。"""
from __future__ import annotations

import asyncio
import threading
import pytest
from sherpa import ext, store
from sherpa.ext import audit, common, request_id, middleware
from sherpa.parts.read import fused_search
from test_ext_api import (  # noqa: F401
    _audit_one,
    _audit_rows,
    _audit_writer_running,
    _capabilities,
    _convert,
    _db,
    _h,
    _key,
    _raise,
    _search,
    _sfx,
    client,
)

# ===== X-Request-Id =====

def test_request_id_echoed_generated_and_recorded_in_audit():
    key = _key("reqid")["key"]
    r = _capabilities(key, "probe-req-1")
    assert r.status_code == 200, r.text
    assert r.headers["X-Request-Id"] == "probe-req-1"

    r2 = _capabilities(key)   # 未指定なら採番される
    assert r2.status_code == 200, r2.text
    assert r2.headers.get("X-Request-Id")

    r3 = _capabilities(rid="probe-req-401")   # 401 にも付く（キー不正でも request_id は解決される）
    assert r3.status_code == 401, r3.text
    assert r3.headers["X-Request-Id"] == "probe-req-401"

    rid = f"probe-audit-req-{_sfx()}"   # 固定リテラルだと共有 DB の過去実行行と衝突しうる
    assert _capabilities(key, rid).status_code == 200
    assert _audit_one(rid, "request_id")["request_id"] == rid


def test_request_id_present_on_representative_error_statuses(monkeypatch):
    """403/404/422/413/429 の代表的な失敗応答にも X-Request-Id が付く（`ExtRequestMiddleware` が一元付与）。"""
    scoped = _key("reqid403", allowed_worlds=["v1"])["key"]
    plain = _key("reqidplain")["key"]

    cases = [
        (403, _search({"world": "other-world-xyz", "query": "x"}, scoped, "probe-403")),
        (404, _search({"world": "no-such-world-xyz", "query": "x"}, plain, "probe-404")),
        (422, _search({"world": "v1", "query": "x", "scope_paths": ["no-such-scope-xyz"]}, plain,
                           "probe-422")),
    ]
    monkeypatch.setattr(ext.convert, "_CONVERT_MAX_BYTES", 10)
    cases.append((413, _convert("big.docx", b"x" * 100, plain, "probe-413")))
    monkeypatch.setattr(ext.auth.ratelimit, "check_ext_api_rate_limit", lambda key_id: 3)
    cases.append((429, _capabilities(plain, "probe-429")))
    for status, r in cases:
        assert r.status_code == status, r.text
        assert r.headers["X-Request-Id"] == f"probe-{status}"


def test_request_id_appears_on_application_log_records(caplog):
    """束縛された request_id が共通ロガー（"sherpa"）のアプリログの `record.request_id` にも乗る。"""
    import logging
    key = _key("logreqid")["key"]
    with caplog.at_level(logging.INFO, logger="sherpa"):
        assert _capabilities(key, "probe-log-reqid").status_code == 200
    assert [rec for rec in caplog.records if getattr(rec, "request_id", None) == "probe-log-reqid"], (
        f"request_id='probe-log-reqid' を持つログレコードが無い: "
        f"{[(rec.name, rec.getMessage()) for rec in caplog.records]}")


# ===== request-level 監査（ExtRequestMiddleware・自動422/未処理例外を含む全終了経路）=====

def test_auto_validation_422_is_audited():
    """handler 本体が実行されない自動バリデーション 422 も、仮置きの action/actor と実ステータスで監査される。"""
    rid = f"probe-auto422-{_sfx()}"
    r = _search({"world": "v1", "query": "x", "k": 999}, _key("auto422")["key"], rid)
    assert r.status_code == 422, r.text
    row = _audit_rows(rid)[0]
    assert row["outcome"] == "error"
    assert row["reason"] == "validation_error"
    assert row["detail"]["http_status"] == 422


def test_unhandled_exception_gets_request_id_and_is_audited(monkeypatch):
    monkeypatch.setattr(fused_search, "search", _raise(RuntimeError("simulated bug")))
    rid = f"probe-500-{_sfx()}"
    r = _search({"world": "v1", "query": "x"}, _key("unhandled500")["key"], rid)
    assert r.status_code == 500, r.text
    assert r.headers["X-Request-Id"] == rid
    assert _audit_rows(rid, "detail")[0]["detail"]["http_status"] == 500


def test_audit_row_has_all_fields_exactly_once():
    r = _search({"world": "v1", "query": "税", "engines": ["keyword"]}, _key("auditfields")["key"])
    assert r.status_code == 200, r.text
    with store._connect() as c:
        rows = c.execute("SELECT outcome, detail FROM audit_log WHERE action='ext_api.search' "
                         "AND request_id=%s", (r.headers["X-Request-Id"],)).fetchall()
    assert len(rows) == 1, f"監査行はちょうど1件のはず（実際 {len(rows)} 件）"
    detail = rows[0]["detail"]
    for field in ("http_status", "duration_ms", "result_count", "method", "path", "world", "prefix",
                  "business_outcome"):
        assert field in detail, f"detail に {field} が無い: {detail}"
    assert detail["http_status"] == 200
    assert detail["method"] == "POST"
    assert detail["path"] == "/ext/v1/search"
    assert rows[0]["outcome"] == "success"


@pytest.mark.parametrize("api_key, expected_actor", [("issued", "issued"), ("sk-ext-totally-bogus-key-xyz", "ext:unknown")],
                         ids=["valid_key", "unknown_key"])
def test_malformed_json_body_is_still_audited(api_key, expected_actor):
    """本文が JSON として解析できず `require_api_key` 前に失敗しても、フォールバックが X-API-Key から
    identity を解決して監査行を 1 件書く（無効なキーなら actor は "ext:unknown"）。"""
    issued = _key("malformed")
    if api_key == "issued":
        api_key, expected_actor = issued["key"], f"ext:{issued['id']}"
    rid = f"probe-malformed-{_sfx()}"
    r = client.post("/ext/v1/search", content=b"{not valid json at all",
                    headers={**_h(api_key, rid), "Content-Type": "application/json"})
    assert r.status_code == 422, r.text
    assert r.headers["X-Request-Id"] == rid

    row = _audit_rows(rid, "actor_user_id, outcome, reason, detail")[-1]
    assert row["actor_user_id"] == expected_actor
    if expected_actor != "ext:unknown":
        assert row["detail"]["business_outcome"] == "failed"


def _minimal_asgi_http_scope(path: str, headers: list) -> dict:
    """手組みの ASGI HTTP scope。`query_string`/`scheme`/`server`/`client`/`root_path` を省くと、応答開始前に
    例外が起きた経路で Starlette の `ServerErrorMiddleware` が KeyError を起こすことがある。"""
    return {"type": "http", "method": "GET", "path": path, "raw_path": path.encode(),
            "query_string": b"", "scheme": "http", "root_path": "",
            "server": ("testserver", 80), "client": ("testclient", 12345), "headers": headers}


def _bare_ext_app():
    """`ExtRequestMiddleware` 未装着の裸の FastAPI app（`sherpa.api.app` は装着済みで、直接包むと二重に呼ばれ
    監査行が複数書かれる）。middleware 単体テスト専用。"""
    from fastapi import FastAPI
    bare = FastAPI()
    bare.include_router(common.router)
    return bare


def _run_through_middleware(api_key: str, rid: str, send, expect_exc):
    """`/ext/v1/capabilities` を `ExtRequestMiddleware` へ直接流し、`send` が投げた例外を返す。"""
    async def _run():
        scope = _minimal_asgi_http_scope(
            "/ext/v1/capabilities", [(b"x-api-key", api_key.encode()), (b"x-request-id", rid.encode())])

        async def _receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        with pytest.raises(expect_exc) as ei:
            await middleware.ExtRequestMiddleware(_bare_ext_app())(scope, _receive, send)
        return ei.value

    return asyncio.run(_run())


def _assert_failed_delivery_audit(rid, reason, http_status):
    row = _audit_one(rid)
    assert row["outcome"] == "error", row
    assert row["reason"] == reason
    assert row["detail"]["business_outcome"] == "failed"
    assert row["detail"]["http_status"] == http_status


def test_cancelled_request_still_writes_audit_and_resets_contextvar():
    """応答完了前の `CancelledError` でも、監査書込と ContextVar reset は `asyncio.shield()` で完了する。
    status は 0 のまま success 扱いにならない。"""
    rid = f"probe-cancel-{_sfx()}"

    async def _send(message):
        if message["type"] == "http.response.start":
            raise asyncio.CancelledError()

    _run_through_middleware(_key("cancel")["key"], rid, _send, asyncio.CancelledError)
    assert request_id._request_id_ctx.get() is None, "ContextVar がリクエスト後にリセットされていない"
    _assert_failed_delivery_audit(rid, "cancelled", 0)


def test_send_start_failure_with_self_generated_500_also_failing_is_audited():
    """`http.response.start` の送信が失敗し、自己生成 500 の再送も失敗しても、例外を握り潰さず
    outcome=error・reason=delivery_failed で監査し、最初の送信例外を再送出する。"""
    rid = f"probe-sendfail-{_sfx()}"
    raised: list[Exception] = []

    async def _send(message):
        exc = ConnectionResetError("simulated early disconnect (every send fails)")
        raised.append(exc)
        raise exc

    err = _run_through_middleware(_key("sendfail")["key"], rid, _send, ConnectionResetError)
    assert len(raised) >= 2, f"send が 2 回以上（start 失敗＋自己生成500の再送失敗）呼ばれるはず（実際 {len(raised)} 回）"
    assert err is raised[0], "再送出された例外が最初の送信失敗そのものではない（後続の例外にすり替わっている）"
    _assert_failed_delivery_audit(rid, "delivery_failed", 0)


def test_send_body_failure_after_start_succeeds_is_audited_as_delivery_failed():
    """`http.response.start` 成功後の body 送信失敗（早期切断）は、観測できた status（200）を残したまま
    "success" に誤記録せず delivery_failed で監査する。"""
    rid = f"probe-bodyfail-{_sfx()}"

    async def _send(message):
        if message["type"] == "http.response.body":
            raise ConnectionResetError("simulated disconnect mid-body")

    _run_through_middleware(_key("bodyfail")["key"], rid, _send, ConnectionResetError)
    _assert_failed_delivery_audit(rid, "delivery_failed", 200)


def test_audit_write_does_not_block_event_loop(monkeypatch):
    """監査 DB 書込は専用 writer スレッドへ逃がされ、書込みが遅延しても同じ event loop の他コルーチンは進む。"""
    orig_write = audit._write_pending_audit
    release = threading.Event()

    def _slow_write(pending, *a, **kw):
        release.wait(timeout=5)
        return orig_write(pending, *a, **kw)

    monkeypatch.setattr(ext.audit, "_write_pending_audit", _slow_write)
    rid = f"probe-evloop-{_sfx()}"

    async def _run():
        pending = audit._init_audit_pending("ext_api.search", "ext_search", "ext:evloop-test")
        write_task = asyncio.ensure_future(
            audit._write_pending_audit_async(pending, 200, 1.0, "GET", "/x", rid))
        await asyncio.sleep(0.1)   # 書込みが release.wait() で止まっている間に…

        progressed = {"v": False}

        async def _other_coro():
            await asyncio.sleep(0.05)
            progressed["v"] = True

        await asyncio.wait_for(_other_coro(), timeout=2)   # …別コルーチンが進む
        assert progressed["v"] is True
        assert not write_task.done(), "監査書込みがまだ release 待ちのはず"
        release.set()
        await asyncio.wait_for(write_task, timeout=5)

    asyncio.run(_run())
    assert _audit_one(rid, "actor_user_id")["actor_user_id"] == "ext:evloop-test"
