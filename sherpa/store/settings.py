"""ユーザー設定と全体設定（system_settings・キャッシュ含む）の読み書き。
`set_system_settings` 内の `_audit_insert` 呼び出しは facade 属性経由で実行時に解決する。
設計: docs/design/settings.md「置き場の分担」
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import math
import os
import time

from psycopg.types.json import Json

from .db import _connect, _ensure
from ..module_entrance import install as _install_entrance
from . import _settings_update as _update

_install_entrance(__name__, "sherpa.store", {
    "OpenAIEndpointSettingsConflict": "_settings_update",
    "OpenAIKeyTargetChanged": "_settings_update",
    "OpenAIEndpointInvalid": "_settings_update",
    "OpenAIKeyTargetUndetermined": "_settings_update",
    "_system_settings_snapshot": "_settings_update",
    "_OPENAI_KEY_PAIR": "_settings_update",
    "_system_settings_apply": "_settings_update",
    "_URL_SETTINGS_KEYS": "_settings_update",
    "_redact_secret_settings": "_settings_update",
    "_assert_openai_endpoint_update_consistent": "_settings_update",
    "_OPENAI_KEY_TARGET_INPUT_KEYS": "_settings_update",
    "_openai_key_target_names": "_settings_update",
    "openai_key_target_updates": "_settings_update",
    "_bind_openai_key_target": "_settings_update",
    "_write_openai_key_with_target": "_settings_update",
})
del _install_entrance


# 設定の既定値（行が無いときに使う）。`agent=None` は未設定で、呼び出し側が自動選択（`agent_constructs.default_agent`）に倒す。
# `gemini_*`/`bedrock_*` の個人設定列は DB に残るが、ここにも読み書きにも含めない。
# `ollama_url` の既定は空文字（未設定）で、実際の解決は `keys.resolve_ollama_url` が「利用者の選択 → 管理者の既定 → 組み込み既定」の順で行う（ハードコード既定を DB へ焼き付けない）。
_SETTINGS_DEFAULT = {"agent": None, "openai_api_key": None, "legacy_openai_key": False, "ollama_url": "",
                     "codex_model_provider": ""}
_SETTINGS_FIELDS = ("agent", "ollama_url", "codex_model_provider")

class PersonalKeysDisallowedError(Exception):
    """廃止した個人キーへの書き込み。"""


CHILD_SNAPSHOT_ENV = "SHERPA_MCP_SETTINGS"


def _child_snapshot() -> dict | None:
    """調べものの道具の子プロセスが親から受け取った設定の写し（子以外は None）。"""
    raw = os.environ.get(CHILD_SNAPSHOT_ENV)
    return json.loads(raw) if raw else None


def get_settings(user_id: str) -> dict:
    """利用者本人の設定。旧個人キーは有無だけを取得する。
    守ること: 本人の依頼の処理だけが読む。システムの処理は `get_system_run_settings` を使う。
    """
    snapshot = _child_snapshot()
    if snapshot is not None:
        return {**_SETTINGS_DEFAULT, **snapshot["user"]}
    _ensure()
    with _connect() as c:
        row = c.execute(
            "SELECT agent, NULLIF(openai_api_key, '') IS NOT NULL AS legacy_openai_key, ollama_url, codex_model_provider "
            "FROM user_settings WHERE user_id=%s", (user_id,)).fetchone()
    return {**_SETTINGS_DEFAULT, **(row or {})}


def get_system_run_settings() -> dict:
    """システムの処理（取り込み・検索の埋め込み・道具の子プロセスと窓口・連携ジョブ・状態表示・管理画面の確認）が使う、`get_settings` と同じ形の設定。
    個人の欄（キー・Ollama の接続先）は空、頭脳と Codex の提供元は空＝読む側が全体設定の既定へ解決する。子プロセスでも同じ形を返す。
    守ること: どの利用者の行（`user_settings`）も読まない。
    """
    return dict(_SETTINGS_DEFAULT)


def get_key_settings(user_id: str, fields) -> tuple[dict, dict]:
    """中央キーと旧個人キーの有無だけを回答ワーカーで読み直す。"""
    fields = sorted(fields)
    snapshot = _child_snapshot()
    if snapshot is not None:
        user = snapshot["user"]
        system = snapshot["system"]
        return {"legacy_openai_key": bool(user.get("legacy_openai_key") or user.get("openai_api_key"))}, {
            f: system[f] for f in fields if f in system}
    _ensure()
    with _connect() as c:
        row = c.execute("SELECT NULLIF(openai_api_key, '') IS NOT NULL AS legacy_openai_key "
                        "FROM user_settings WHERE user_id=%s", (user_id,)).fetchone()
        rows = c.execute("SELECT key, value FROM system_settings WHERE key = ANY(%s)", (fields,)).fetchall()
    return {"legacy_openai_key": bool(row and row["legacy_openai_key"])}, {r["key"]: r["value"] for r in rows}


def update_settings(user_id="admin", **fields) -> dict:
    """利用者設定を保存する。旧個人キー列は変更しない。"""
    if fields.get("openai_api_key") is not None:
        raise PersonalKeysDisallowedError("個人 API キーは廃止されました")
    cur = get_settings(user_id)
    upd = {k: v for k, v in fields.items() if k in _SETTINGS_FIELDS and v is not None}
    merged = {**cur, **upd}
    # `agent` は明示された値（今回の `fields` に含まれる、または既存行にある）だけを保存する。選ばれていなければ空文字 `''` のままにして、解決済みの頭脳名を DB へ焼き付けない（読み出し側が `default_agent()` で都度解決する）。
    merged["agent"] = merged["agent"] or ""  # 列は NOT NULL（未設定は空文字＝読み出し時に自動選択）。
    merged["codex_model_provider"] = merged["codex_model_provider"] or ""  # 列は NOT NULL（''＝未選択）。
    # 列は NOT NULL（''＝未設定＝`keys.resolve_ollama_url` が中央既定/組み込み既定へ解決する）。
    merged["ollama_url"] = merged["ollama_url"] or ""
    with _connect() as c:
        row = c.execute(
            "INSERT INTO user_settings (user_id, agent, ollama_url, codex_model_provider, updated_at) "
            "VALUES (%s,%s,%s,%s, now()) "
            "ON CONFLICT (user_id) DO UPDATE SET agent=CASE WHEN %s THEN EXCLUDED.agent ELSE user_settings.agent END, "
            "ollama_url=CASE WHEN %s THEN EXCLUDED.ollama_url ELSE user_settings.ollama_url END, "
            "codex_model_provider=CASE WHEN %s THEN EXCLUDED.codex_model_provider "
            "ELSE user_settings.codex_model_provider END, updated_at=now() "
            "RETURNING agent, ollama_url, codex_model_provider",
            (user_id, merged["agent"], merged["ollama_url"], merged["codex_model_provider"],
             "agent" in upd, "ollama_url" in upd, "codex_model_provider" in upd)).fetchone()
    return {**merged, **row}


# 全体設定（system_settings・admin 書込のみ・監査つき）。優先順は system_settings > コード既定（env は初回シードのみ）。認可（admin）は呼び出し側で済ませてから `set_system_settings` を呼ぶ。

# 短TTLの読み取りキャッシュ（プロセス内）。`set_system_settings` は必ずこのキャッシュを無効化する。
_SYSTEM_SETTINGS_CACHE_TTL = 3.0
_system_settings_cache: dict | None = None
_system_settings_cache_ts: float = 0.0


def _invalidate_system_settings_cache() -> None:
    global _system_settings_cache, _system_settings_cache_ts
    _system_settings_cache = None
    _system_settings_cache_ts = 0.0


def _read_system_settings_fresh(*, connect_timeout: float | None = None,
                                statement_timeout_ms: int | None = None) -> dict:
    """system_settings 全件を DB から直接読む（共有キャッシュ `_system_settings_cache` を参照も更新もしない）。
    `get_system_settings()` のキャッシュミス時の実体で、timeout 予算の配分は同一。`providers/__init__.py::get_provider` はこちらを直接呼び、他スレッドのキャッシュ状態に依らない値を得る。
    """
    snapshot = _child_snapshot()
    if snapshot is not None:
        return dict(snapshot["system"])
    budget_started = time.monotonic()
    _ensure(connect_timeout=connect_timeout)
    connect_kwargs = {}
    if connect_timeout is not None:
        remaining = connect_timeout - (time.monotonic() - budget_started)
        if remaining <= 0:
            # `_ensure()` で予算を使い切ったら接続を試みない。
            raise TimeoutError("_read_system_settings_fresh: budget exhausted before connecting")
        connect_kwargs["connect_timeout"] = max(1, math.ceil(remaining))
    with _connect(**connect_kwargs) as c:
        if statement_timeout_ms is not None:
            elapsed_ms = (time.monotonic() - budget_started) * 1000
            remaining_ms = max(1, int(statement_timeout_ms - elapsed_ms))
            # SET LOCAL にして、返却後の接続へ statement_timeout を残さない。
            c.execute(f"SET LOCAL statement_timeout = '{remaining_ms}ms'")
        rows = c.execute("SELECT key, value FROM system_settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


_SYSTEM_SETTINGS_PINNED: contextvars.ContextVar = contextvars.ContextVar("system_settings_pinned", default=None)


@contextlib.contextmanager
def pinned_system_settings(snapshot: dict | None = None):
    """with の間、`get_system_settings` が返す値を 1 つに固定する（取り込み 1 回の作りかけが途中で変わった設定を混ぜないため）。`snapshot` が無ければ今の値を始めに 1 回読む。"""
    try:
        pin = dict(snapshot) if snapshot is not None else get_system_settings()
    except Exception:   # 設定を読めない文脈（DB 停止中）は固定せず、各呼び出しが従来どおり読めないことを扱う
        yield
        return
    token = _SYSTEM_SETTINGS_PINNED.set(pin)
    try:
        yield
    finally:
        _SYSTEM_SETTINGS_PINNED.reset(token)


def get_system_settings(*, connect_timeout: float | None = None,
                        statement_timeout_ms: int | None = None) -> dict:
    """全体設定（system_settings 全件）を `{key: value}` で返す（未設定キーは含まれない・admin 未設定なら空 dict）。短TTLキャッシュ付きで、返り値は都度コピー。value は JSONB の論理値。
    `connect_timeout`/`statement_timeout_ms`（省略可・None＝無期限）は残り時間ベースで渡し、接続確立後に `SET` で発行する（キャッシュ命中時は無関係）。実体は `_read_system_settings_fresh()`。
    キャッシュに触れずに必ず DB から読みたい呼び出し元は、この関数のシグネチャを変えず `_read_system_settings_fresh()` を直接呼ぶ。
    """
    global _system_settings_cache, _system_settings_cache_ts
    pin = _SYSTEM_SETTINGS_PINNED.get()
    if pin is not None:
        return dict(pin)
    now = time.monotonic()
    cached = _system_settings_cache
    if cached is not None and now - _system_settings_cache_ts < _SYSTEM_SETTINGS_CACHE_TTL:
        return dict(cached)
    data = _read_system_settings_fresh(connect_timeout=connect_timeout,
                                       statement_timeout_ms=statement_timeout_ms)
    _system_settings_cache = dict(data)
    _system_settings_cache_ts = now
    return data


class SettingsChangedError(Exception):
    """画面を開いた後に参照先の設定が変わった。"""


def set_system_settings(uid, updates: dict, secret_keys: frozenset | None = None, *,
                        in_txn=None, expected: dict | None = None) -> dict:
    """全体設定を部分更新する（admin 認可は呼び出し側前提）。
    `updates` は `{key: value}`。`value=None` は未設定へ戻す（該当行を削除＝env/既定へフォールバック）、それ以外は upsert する。変更を監査する（`system_settings.updated`・before/after・severity=warning）。
    `secret_keys`（省略可）のキーは、DB へは平文で書くが、監査の before/after だけ `<set>`/`<cleared>` に畳む。
    `in_txn`（省略可）: `(conn, uid, updates)` を受け取る callable。設定変更・監査と同一トランザクションで追加の書込みを行うフック（例: `api_keys.apply_system_settings_and_revoke_if_disabled`）。例外は設定変更ごとロールバックされる。`system_settings.updated` の監査 INSERT より前に呼ぶこと（lock → 更新 → 監査の順序を崩さない）。
    設定変更（before スナップショット→適用）と監査行 INSERT を同一トランザクションで行う。監査が失敗すれば設定変更も rollback され、例外は呼び出し側へ伝播する（500 に変換される）。キャッシュ無効化は commit 成功後に 1 回だけ行う。返り値は適用した updates。
    `_audit_insert` は `_facade._audit_insert`（facade 属性）経由で実行時に解決する（関数内 import はパッケージ初期化中の循環 import を避けるため）。
    """
    _ensure()
    from sherpa import keys as _keys
    from . import _ops_grant
    from sherpa import store as _facade
    if _keys.KEY_TARGET_FIELD in updates:
        raise ValueError("中央キーの印は保存の中で決める")
    with _connect() as c:
        # `_ENV_SEED_LOCK` を env シード・追いつき移行と共有し、system_settings への複数行書込みを直列化する。
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_ENV_SEED_LOCK,))
        if expected is not None and _update._system_settings_snapshot(c, expected) != expected:
            raise SettingsChangedError
        if "openai_endpoint_kind" in updates or "openai_base_url" in updates:
            _update._assert_openai_endpoint_update_consistent(c, updates)
        if any(k in updates for k in ("openai_api_key", *_update._OPENAI_KEY_TARGET_INPUT_KEYS)):
            _update._bind_openai_key_target(c, updates)
        _ops_grant.expire(c, updates)
        # `keys` は一操作復旧（`updates` への `openai_base_url` の補完）と中央キーの印の補完の後に確定させる。
        keys = list(updates)
        before = _update._system_settings_snapshot(c, keys)
        _update._system_settings_apply(c, {k: v for k, v in updates.items() if k not in _update._OPENAI_KEY_PAIR}, uid)
        if "openai_api_key" in updates:
            _update._write_openai_key_with_target(c, updates["openai_api_key"], updates[_keys.KEY_TARGET_FIELD], uid)
        # in_txn を監査 INSERT より前に呼ぶ。`_audit_insert` が取る `_AUDIT_CHAIN_LOCK` と in_txn 側のロックを、全経路で「in_txn 側のロック → `_AUDIT_CHAIN_LOCK`」の一方向に統一し、デッドロックを防ぐ。
        if in_txn is not None:
            in_txn(c, uid, updates)
        _ops_grant.audit(c, uid, before, updates)
        # `secret_keys` の有無に関わらず常に畳む（URL キーの host 化は `_redact_secret_settings` が担う）。
        audit_before = _update._redact_secret_settings(before, secret_keys)
        audit_after = _update._redact_secret_settings(updates, secret_keys)
        _facade._audit_insert(c, uid, "system_settings.updated", "system_settings", None,
                      before_state=audit_before, after_state=audit_after, severity="warning")
    _invalidate_system_settings_cache()
    from sherpa import proxy_bypass  # 遅延 import（循環回避）。Ollama の接続先・許可リストの変更をプロキシの例外へ反映する
    proxy_bypass.apply()
    return updates


def modify_system_setting(uid, key: str, mutate) -> object:
    """`system_settings` の 1 キーを、読み取り・変更・書き込みを 1 つのトランザクション（`_ENV_SEED_LOCK` の advisory lock と行ロック）の中で行う。
    `mutate(現在の値 or None)` が新しい値（None は行の削除）を返す。同じキーを同時に保存する別の呼び出しの変更を失わない。
    監査（`system_settings.updated`・before/after）と設定キャッシュの無効化は `set_system_settings` と同じ。戻り値は書いた値。
    """
    _ensure()
    from sherpa import store as _facade
    with _connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_ENV_SEED_LOCK,))
        row = c.execute("SELECT value FROM system_settings WHERE key=%s FOR UPDATE", (key,)).fetchone()
        before = row["value"] if row else None
        new = mutate(before)
        if new == before:
            return new  # 変えるものが無ければ書かず、監査も残さない
        _update._system_settings_apply(c, {key: new}, uid)
        _facade._audit_insert(c, uid, "system_settings.updated", "system_settings", None,
                              before_state=_update._redact_secret_settings({key: before}), after_state=_update._redact_secret_settings({key: new}),
                              severity="warning")
    _invalidate_system_settings_cache()
    return new


# 固定 advisory lock key（"SEED"）。env→system_settings シード試行を直列化し、`set_system_settings` にも同じ lock を取らせて、`ollama_url`/`ollama_allowlist` の行ロック取得順序が経路ごとに違ってもデッドロックしないようにする。
_ENV_SEED_LOCK = 0x53454544


def seed_system_settings_once(updates: dict, guard_key: str,
                              secret_keys: frozenset | None = None, *, key_target=None) -> tuple[dict, dict]:
    """env→system_settings の初回シード専用の書込み（`sherpa.api._seed_settings_from_env`/`_seed_ollama_url_from_env` 専用）。
    `set_system_settings` と違い既存の行を上書きしない。各 INSERT は `guard_key`（完了マーカー）の行がその INSERT の時点で存在しない場合に限り実行する（`WHERE NOT EXISTS` を INSERT 文へ埋め込む）。`_ENV_SEED_LOCK` は `set_system_settings` とも共有し、複数行書込みの行ロック順序差によるデッドロックを防ぐ。
    中央キー（`openai_api_key`）を含むときは `key_target`（lock の中で読んだ全設定を受け取り、キーを向ける接続先の印か None を返す）が必須。
    キーとその印は `_write_openai_key_with_target` で組で書き、印が None なら何も書かない（呼び出し側が印そのものを渡すのは不可）。
    戻り値: `(applied, conflicts)`。`applied` は実際に INSERT された `{key: value}`、`conflicts` は INSERT がスキップされた `{key: 現在の DB 値（無ければ None）}`。
    """
    _ensure()
    from sherpa import keys
    from sherpa import store as _facade
    if keys.KEY_TARGET_FIELD in updates or ("openai_api_key" in updates and key_target is None):
        raise ValueError("中央キーの印は key_target で lock の中で決める")
    applied: dict = {}
    conflicts: dict = {}
    with _connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_ENV_SEED_LOCK,))
        target = None
        if "openai_api_key" in updates:
            # ① lock の中で読み直す ② キーを入れられるなら印を決める ③ 印が決まらなければ何も書かない
            stored = {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM system_settings").fetchall()}
            if stored.get(guard_key) is None and not stored.get("openai_api_key"):
                target = key_target(stored)
                if target is None:
                    return {}, {}
        for k, v in updates.items():
            if k == "openai_api_key":
                # キーと印は組で書く（印は完了マーカーより前に入れる）
                if target is not None and _update._write_openai_key_with_target(c, v, target, "system", insert_unless=guard_key):
                    applied[k] = v
                    applied[keys.KEY_TARGET_FIELD] = target
                    continue
                row = None
            else:
                row = c.execute(
                    "INSERT INTO system_settings (key, value, updated_by) "
                    "SELECT %s, %s, %s WHERE NOT EXISTS ("
                    "  SELECT 1 FROM system_settings WHERE key = %s"
                    ") ON CONFLICT (key) DO NOTHING RETURNING key",
                    (k, Json(v), "system", guard_key)).fetchone()
            if row is not None:
                applied[k] = v
            else:
                cur = c.execute("SELECT value FROM system_settings WHERE key=%s", (k,)).fetchone()
                conflicts[k] = cur["value"] if cur else None
        if applied:
            # `secret_keys` の有無に関わらず常に畳む（env シードで取り込む URL も生のまま audit_log へ残さない）。
            audit_after = _update._redact_secret_settings(applied, secret_keys)
            _facade._audit_insert(c, "system", "system_settings.env_seeded", "system_settings", None,
                          before_state=None, after_state=audit_after, severity="info")
    if applied:
        _invalidate_system_settings_cache()
    return applied, conflicts


def count_users_with_personal_keys() -> int:
    """個人の OpenAI キーを保存中のユーザー数。"""
    _ensure()
    with _connect() as c:
        row = c.execute(
            "SELECT count(*) AS n FROM user_settings WHERE openai_api_key IS NOT NULL"
        ).fetchone()
    return int(row["n"]) if row else 0


def seed_user_agent_once(agent: str, guard_key: str, version: int) -> int:
    """env→個人設定の頭脳の初回シード専用の書込み（`sherpa.api._seed_user_agent_from_env` 専用）。
    `guard_key`（完了マーカー）が無いときだけ、頭脳が未選択（空）の既存利用者全員（設定行が無い利用者は行を作る）へ `agent` を保存し、マーカーを同じトランザクションで確定する。
    選択済みの利用者は変えない。戻り値は保存した人数（マーカーが既にあれば 0）。
    """
    _ensure()
    from sherpa import store as _facade
    with _connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_ENV_SEED_LOCK,))
        if c.execute("SELECT 1 FROM system_settings WHERE key=%s", (guard_key,)).fetchone():
            return 0
        n = len(c.execute(
            "UPDATE user_settings SET agent=%s, updated_at=now() WHERE COALESCE(agent,'')='' "
            "RETURNING user_id", (agent,)).fetchall())
        n += len(c.execute(
            "INSERT INTO user_settings (user_id, agent, updated_at) "
            "SELECT u.uid, %s, now() FROM users u WHERE u.uid IS NOT NULL "
            "  AND NOT EXISTS (SELECT 1 FROM user_settings s WHERE s.user_id = u.uid) "
            "ON CONFLICT (user_id) DO NOTHING RETURNING user_id", (agent,)).fetchall())
        c.execute(
            "INSERT INTO system_settings (key, value, updated_by) VALUES (%s, %s, 'system') "
            "ON CONFLICT (key) DO NOTHING", (guard_key, Json(version)))
        _facade._audit_insert(c, "system", "system_settings.env_seeded", "system_settings", None,
                              after_state={"user_agent_seeded": n, "agent": agent}, severity="info")
    _invalidate_system_settings_cache()
    return n


def purge_personal_api_keys(actor: str = "system") -> int:
    """旧呼び出しとの互換用。保存済みの個人キーは削除しない。"""
    return 0
