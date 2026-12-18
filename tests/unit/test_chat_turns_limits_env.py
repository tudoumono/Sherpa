"""同時実行上限のコード既定（`chat_turns.MAX_TURNS_PER_USER`／`MAX_TURNS_GLOBAL`）、および
管理画面（`system_settings`）が優先する実効値解決 `chat_turns.effective_limits()` の検証。

範囲外・非整数の保存値は既定へ戻す（黙って無制限や 0 にしない）。
`effective_limits()` は `store.get_system_settings()` を monkeypatch して DB 値あり／なし／不正／
DB 不達／`None` 返り値の5パターンを検証する（`tests/unit/test_agentic_search.py` の BUDGET-1 段
（settings > コード既定）テストと同型）。加えて、`effective_limits()`（DB 読み取りを伴いうる）が
`chat_turns.start_turn` が受付の lock（DB の advisory lock）を取る前に解決されること（lock を持ったまま
設定を読まないこと）をスレッドで固定する。
"""
from __future__ import annotations

import os
import threading

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from sherpa import chat_turns as CT  # noqa: E402
from sherpa import store  # noqa: E402


def test_module_constants_are_the_code_defaults():
    assert (CT.MAX_TURNS_PER_USER, CT.MAX_TURNS_GLOBAL) == (2, 8)


# ===== effective_limits(): system_settings（管理画面）> コード既定の2段解決 =====

def test_effective_limits_falls_back_to_module_constants_when_settings_unset(monkeypatch):
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: {})
    assert CT.effective_limits() == (CT.MAX_TURNS_PER_USER, CT.MAX_TURNS_GLOBAL)


def test_effective_limits_settings_overrides_module_constants(monkeypatch):
    monkeypatch.setattr(CT, "MAX_TURNS_PER_USER", 2)
    monkeypatch.setattr(CT, "MAX_TURNS_GLOBAL", 8)
    monkeypatch.setattr(store, "get_system_settings",
                        lambda **kw: {"chat_max_turns_per_user": 5, "chat_max_turns_global": 30})
    assert CT.effective_limits() == (5, 30)


def test_effective_limits_settings_out_of_range_falls_back(monkeypatch):
    """範囲外（1〜16／1〜64 外）・非整数の保存値は「不正な保存値」として コード既定へ倒す
    （fail-safe・PUT 側の Field(ge,le) を通常はすり抜けないが、DB 直接編集等の破損値でも
    落ちないことを固定する）。"""
    monkeypatch.setattr(CT, "MAX_TURNS_PER_USER", 2)
    monkeypatch.setattr(CT, "MAX_TURNS_GLOBAL", 8)
    for bad in (0, -1, 17, "not-an-int"):
        monkeypatch.setattr(store, "get_system_settings", lambda bad=bad, **kw: {"chat_max_turns_per_user": bad})
        assert CT.effective_limits() == (2, 8), bad
    for bad in (0, -1, 65, "not-an-int"):
        monkeypatch.setattr(store, "get_system_settings", lambda bad=bad, **kw: {"chat_max_turns_global": bad})
        assert CT.effective_limits() == (2, 8), bad


def test_effective_limits_settings_read_failure_falls_back(monkeypatch):
    """DB 不達（`store.get_system_settings()` が例外）でもターン受付の上限解決自体は落ちない
    （`depth_profile.effective_base` と同じ fail-open）。"""
    def _boom(**kw):
        raise RuntimeError("db down")
    monkeypatch.setattr(CT, "MAX_TURNS_PER_USER", 2)
    monkeypatch.setattr(CT, "MAX_TURNS_GLOBAL", 8)
    monkeypatch.setattr(store, "get_system_settings", _boom)
    assert CT.effective_limits() == (2, 8)


def test_effective_limits_settings_none_return_falls_back(monkeypatch):
    """`store.get_system_settings()` は契約上 `None` を返すこともあり得る（例外を送出せず
    そのまま返る場合）——`sysset.get(...)` が `AttributeError` で落ちずに コード既定へ倒すことを
    固定する（`depth_profile.effective_base` の `(system_settings or {}).get(...)` と同じ
    fail-open）。"""
    monkeypatch.setattr(CT, "MAX_TURNS_PER_USER", 2)
    monkeypatch.setattr(CT, "MAX_TURNS_GLOBAL", 8)
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: None)
    assert CT.effective_limits() == (2, 8)


# ===== start_turn: 受付の lock を持ったまま設定を読まない（呼び出し順序）=====

def test_start_turn_resolves_effective_limits_before_taking_the_admission_lock(monkeypatch):
    """`effective_limits()`（DB へ読みに行きうる）は `start_turn` が受付の lock を取る**前**に解決される。
    設定の読み取りを足止めしている間も、別の受付（`chat_runs.reserve_turn`）は待たされずに通る。"""
    from datetime import datetime, timezone
    import uuid
    import pytest
    from sherpa.store import chat_runs
    try:
        store.init_schema()
        chat_runs._ensure_table()
    except Exception as e:
        pytest.skip(f"DB down: {e}")
    entered = threading.Event()
    release = threading.Event()

    def _blocking_get_system_settings(**kw):
        entered.set()
        release.wait(timeout=5)
        return {}

    monkeypatch.setattr(store, "get_system_settings", _blocking_get_system_settings)

    def _refused_factory():
        raise RuntimeError("not reached")

    holder: dict = {}

    def _call():
        try:
            CT.start_turn(uid="lock-order-check", conversation_factory=_refused_factory,
                          request={"uid": "lock-order-check"})
        except Exception as e:
            holder["err"] = e

    t = threading.Thread(target=_call, daemon=True)
    t.start()
    other_turn = uuid.uuid4().hex
    try:
        assert entered.wait(timeout=2), "設定の読み取り（store.get_system_settings）に入っていない"
        done = threading.Event()

        def _reserve():
            chat_runs.reserve_turn(turn_id=other_turn, user_id="lock-order-other",
                                   started_at=datetime.now(timezone.utc), conversation_id=None,
                                   scope_paths=None, max_per_user=99, max_global=999)
            done.set()

        threading.Thread(target=_reserve, daemon=True).start()
        assert done.wait(timeout=2), "設定の読み取り中に受付の lock が持たれている"
    finally:
        release.set()
        t.join(timeout=5)
        chat_runs.cancel_reservation(other_turn)
