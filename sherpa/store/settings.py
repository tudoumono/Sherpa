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

# 設定の既定値（行が無いときに使う）。`agent=None` は未設定で、呼び出し側が自動選択（`agent_constructs.default_agent`）に倒す。
# `gemini_*`/`bedrock_*` の個人設定列は DB に残るが、ここにも読み書きにも含めない。
# `ollama_url` の既定は空文字（未設定）で、実際の解決は `keys.resolve_ollama_url` が「利用者の選択 → 管理者の既定 → 組み込み既定」の順で行う（ハードコード既定を DB へ焼き付けない）。
_SETTINGS_DEFAULT = {"agent": None, "openai_api_key": None, "ollama_url": "",
                     "codex_model_provider": ""}
_SETTINGS_FIELDS = tuple(_SETTINGS_DEFAULT)

# 固定 advisory lock key（"PKEY"）。`personal_api_keys_allowed` の判定と個人キー書込みを `purge_personal_api_keys()` と直列化する。`update_settings()` が個人キーを書くときだけ取り、書込み直前に同一トランザクションで再確認する。
_PERSONAL_KEY_LOCK = 0x504B4559


class PersonalKeysDisallowedError(Exception):
    """個人キーの書込み直前の再確認で `personal_api_keys_allowed` が偽だった。"""


class OpenAIEndpointSettingsConflict(ValueError):
    """`openai_endpoint_kind`/`openai_base_url` の書込み直前（advisory lock 取得後）に読み直した実効値が、kind が openai 以外なら base_url も必要という整合を満たさなかった（`admin_settings_put` が 422 に変換する）。"""


class OpenAIKeyTargetChanged(OpenAIEndpointSettingsConflict):
    """接続先を変える保存に新しい中央キーが無く、保存済みのキーが残る（`admin_settings_put` が拒否を監査して 422 に変換する）。"""
    audit_reason = "key_required_for_changed_target"


class OpenAIEndpointInvalid(OpenAIEndpointSettingsConflict):
    """保存後の接続先にキーを送れない（`keys.openai_key_target` が None・`admin_settings_put` が拒否を監査して 422 に変換する）。"""
    audit_reason = "endpoint_invalid"


class OpenAIKeyTargetUndetermined(OpenAIEndpointSettingsConflict):
    """中央キーを向ける接続先を保存値から決められない（キーを書かない・`admin_settings_put` が拒否を監査して 422 に変換する）。"""
    audit_reason = "key_target_undetermined"


CHILD_SNAPSHOT_ENV = "SHERPA_MCP_SETTINGS"


def _child_snapshot() -> dict | None:
    """調べものの道具の子プロセスが親から受け取った設定の写し（子以外は None）。"""
    raw = os.environ.get(CHILD_SNAPSHOT_ENV)
    return json.loads(raw) if raw else None


def get_settings(user_id: str) -> dict:
    """利用者本人の頭脳/モデル/キー設定（行が無ければ既定）。キーも含むためサーバ内部用。
    守ること: 本人の依頼の処理だけが読む。システムの処理は `get_system_run_settings` を使う。
    """
    snapshot = _child_snapshot()
    if snapshot is not None:
        return {**_SETTINGS_DEFAULT, **snapshot["user"]}
    _ensure()
    with _connect() as c:
        row = c.execute(
            "SELECT agent, openai_api_key, ollama_url, codex_model_provider "
            "FROM user_settings WHERE user_id=%s", (user_id,)).fetchone()
    return {**_SETTINGS_DEFAULT, **(row or {})}


def get_system_run_settings() -> dict:
    """システムの処理（取り込み・検索の埋め込み・道具の子プロセスと窓口・連携ジョブ・状態表示・管理画面の確認）が使う、`get_settings` と同じ形の設定。
    個人の欄（キー・Ollama の接続先）は空、頭脳と Codex の提供元は空＝読む側が全体設定の既定へ解決する。子プロセスでも同じ形を返す。
    守ること: どの利用者の行（`user_settings`）も読まない。
    """
    return dict(_SETTINGS_DEFAULT)


def get_key_settings(user_id: str, fields) -> tuple[dict, dict]:
    """鍵の欄（`fields`）だけを読む。返り値は `(その利用者の個人設定の欄, 全体設定の欄)`。
    個人設定は行が無ければ既定（`get_settings` と同じ）、全体設定は保存された欄だけを含む（`_read_system_settings_fresh` と同じ）。
    守ること: `fields` は `user_settings` の列名でもある固定の名前に限る（SQL に列名として入る）。
    """
    from psycopg import sql
    fields = sorted(fields)
    snapshot = _child_snapshot()
    if snapshot is not None:
        user = {**_SETTINGS_DEFAULT, **snapshot["user"]}
        system = snapshot["system"]
        return {f: user.get(f) for f in fields}, {f: system[f] for f in fields if f in system}
    _ensure()
    with _connect() as c:
        row = c.execute(sql.SQL("SELECT {} FROM user_settings WHERE user_id=%s").format(
            sql.SQL(", ").join(sql.Identifier(f) for f in fields)), (user_id,)).fetchone()
        rows = c.execute("SELECT key, value FROM system_settings WHERE key = ANY(%s)", (fields,)).fetchall()
    user = {**_SETTINGS_DEFAULT, **(row or {})}
    return {f: user.get(f) for f in fields}, {r["key"]: r["value"] for r in rows}


def update_settings(user_id="admin", **fields) -> dict:
    """設定を upsert する。許可フィールドのみ。`openai_api_key` は None/未指定なら変更しない（書込専用）。
    個人キー列は、この呼び出しが明示的に触れた列だけを UPDATE する（触れていない列は SET から除外し、`purge_personal_api_keys` が割り込んでも消えたキーを書き戻さない）。
    """
    cur = get_settings(user_id)
    upd = {k: v for k, v in fields.items() if k in _SETTINGS_FIELDS and v is not None}
    # 空文字はクリア指示（openai は書込専用キー）。
    if "openai_api_key" in fields and fields["openai_api_key"] == "":
        upd["openai_api_key"] = None
    merged = {**cur, **upd}
    # `agent` は明示された値（今回の `fields` に含まれる、または既存行にある）だけを保存する。選ばれていなければ空文字 `''` のままにして、解決済みの頭脳名を DB へ焼き付けない（読み出し側が `default_agent()` で都度解決する）。
    merged["agent"] = merged["agent"] or ""  # 列は NOT NULL（未設定は空文字＝読み出し時に自動選択）。
    merged["codex_model_provider"] = merged["codex_model_provider"] or ""  # 列は NOT NULL（''＝未選択）。
    # 列は NOT NULL（''＝未設定＝`keys.resolve_ollama_url` が中央既定/組み込み既定へ解決する）。
    merged["ollama_url"] = merged["ollama_url"] or ""
    # 個人キー列は、この呼び出しの `fields` に明示的に含まれていた（クリアの "" も含む）列だけを触れた列として扱い、触れていない列は SET から除外する。SQL に埋め込む列名は固定タプルの静的文字列のみ。
    _key_cols = ("openai_api_key",)
    _key_touched = {k: (k in fields and fields[k] is not None) for k in _key_cols}
    # 個人キーを実際にセットする（非空の値）呼び出しだけ、書込み直前に `personal_api_keys_allowed` を同一トランザクションで再確認する。
    _writing_personal_key = any(fields.get(k) for k in _key_cols)
    set_fragments = [
        "agent=EXCLUDED.agent", "ollama_url=EXCLUDED.ollama_url",
        "codex_model_provider=EXCLUDED.codex_model_provider",
    ]
    set_fragments += [f"{k}=EXCLUDED.{k}" for k in _key_cols if _key_touched[k]]
    set_fragments.append("updated_at=now()")
    set_sql = ", ".join(set_fragments)
    with _connect() as c:
        if _writing_personal_key:
            c.execute("SELECT pg_advisory_xact_lock(%s)", (_PERSONAL_KEY_LOCK,))
            _a6_row = c.execute(
                "SELECT value FROM system_settings WHERE key='personal_api_keys_allowed'").fetchone()
            if not bool(_a6_row["value"] if _a6_row else False):
                raise PersonalKeysDisallowedError(
                    "個人 API キーは無効化されています（管理者が中央設定でキーを管理します）")
        c.execute(
            "INSERT INTO user_settings (user_id, agent, openai_api_key, ollama_url, "
            "  codex_model_provider, updated_at) "
            "VALUES (%s,%s,%s,%s,%s, now()) "
            f"ON CONFLICT (user_id) DO UPDATE SET {set_sql}",
            (user_id, merged["agent"], merged["openai_api_key"], merged["ollama_url"],
             merged["codex_model_provider"]))
    return merged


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


def _system_settings_snapshot(conn, keys) -> dict:
    """指定キーの現在値スナップショット（`{key: value|None}`・監査の before/補償用）。"""
    snap: dict = {}
    for k in keys:
        row = conn.execute("SELECT value FROM system_settings WHERE key=%s", (k,)).fetchone()
        snap[k] = row["value"] if row else None
    return snap


_OPENAI_KEY_PAIR = frozenset({"openai_api_key", "openai_api_key_target"})


def _system_settings_apply(conn, updates: dict, uid) -> None:
    """updates を適用する（value=None は行削除＝未設定へ戻す・それ以外は upsert）。中央キーとその印は書かない（`_write_openai_key_with_target` だけが書く）。"""
    if _OPENAI_KEY_PAIR & set(updates):
        raise ValueError("中央キーとその印は _write_openai_key_with_target で組で書く")
    for k, v in updates.items():
        if v is None:
            conn.execute("DELETE FROM system_settings WHERE key=%s", (k,))
        else:
            conn.execute(
                "INSERT INTO system_settings (key, value, updated_by) VALUES (%s,%s,%s) "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), "
                "  updated_by=EXCLUDED.updated_by",
                (k, Json(v), uid))


# 接続先 URL を持つキーは、監査（audit_log・JSONB・平文）には host 表現（`llm._redact_url_for_error`）だけを残す。`secret_keys` の有無に関わらず常に畳む。
_URL_SETTINGS_KEYS = frozenset({"openai_base_url", "ollama_url", "ollama_embed_url"})


def _redact_secret_settings(state: dict, secret_keys: frozenset | None = None) -> dict:
    """監査用: `secret_keys` に含まれるキーの値は `<set>`/`<cleared>` に畳み、キー値（中央 API キー等）を audit_log へ書かない。`_URL_SETTINGS_KEYS`（`openai_base_url`/`ollama_url`）は host 表現のみへ畳む。DB への実際の書込（`_system_settings_apply`）はこの関数を経由しない。
    `openai_base_url` は次の固定文字列に畳む（どの分岐も例外を上げない）:
    - `None`/空文字列 → `<cleared>`。
    - 非文字列（破損した値）→ `(不正な保存値)`。型チェックを先に行い `assert_openai_base_url_allowed` へは渡さない。
    - 文字列だが `llm.assert_openai_base_url_allowed()` の形式検証に落ちる → `<不正なURL>`（不合格なら host 表現を作らない）。
    """
    from sherpa import llm
    secret_keys = secret_keys or frozenset()
    out: dict = {}
    for k, v in state.items():
        if k in secret_keys:
            out[k] = "<set>" if v else "<cleared>"
        elif k == "openai_base_url":
            if v is None or v == "":
                out[k] = "<cleared>"
            elif not isinstance(v, str):
                # 非文字列（`{}`/`[]`/`0`/`False` 等）は `<cleared>` と区別して残す（復旧 PUT の before に破損値を証跡として残すため）。
                out[k] = "(不正な保存値)"
            else:
                try:
                    llm.assert_openai_base_url_allowed(v)
                except Exception:
                    out[k] = "<不正なURL>"
                else:
                    out[k] = llm._redact_url_for_error(v) or "<不正なURL>"
        elif k in _URL_SETTINGS_KEYS:
            out[k] = (llm._redact_url_for_error(v) or "<不正なURL>") if v else "<cleared>"
        else:
            out[k] = v
    return out


def _assert_openai_endpoint_update_consistent(conn, updates: dict) -> None:
    """`openai_endpoint_kind`/`openai_base_url` の実効値（この更新後に有効になる値）を、advisory lock 取得後の同一コネクションから読み直して整合検証する（kind が openai 以外なら base_url も必要・`llm.assert_openai_endpoint_consistent` が判定する）。
    不整合なら `OpenAIEndpointSettingsConflict`（呼び出し元が 422 へ変換）を送出し、書込みは行わない。
    一操作復旧: 既存の `openai_base_url` が非文字列に破損している状態で `openai_endpoint_kind` を `"openai"` へ保存する PUT は、`updates["openai_base_url"] = None` を補って 1 回で復旧する（kind=openai では base_url は使われない）。
    """
    from sherpa import llm
    row_kind = conn.execute("SELECT value FROM system_settings WHERE key=%s",
                            ("openai_endpoint_kind",)).fetchone()
    row_base = conn.execute("SELECT value FROM system_settings WHERE key=%s",
                            ("openai_base_url",)).fetchone()
    cur_kind = row_kind["value"] if row_kind else None
    cur_base = row_base["value"] if row_base else None
    if (updates.get("openai_endpoint_kind") == "openai"
            and "openai_base_url" not in updates
            and cur_base is not None and not isinstance(cur_base, str)):
        updates["openai_base_url"] = None
    eff_kind = (updates["openai_endpoint_kind"] if "openai_endpoint_kind" in updates
               else cur_kind) or "openai"
    eff_base = (updates["openai_base_url"] if "openai_base_url" in updates
               else cur_base)
    # `None` だけを未設定として扱う（falsy な非文字列を `or ""` で潰すと破損値の復旧判定が効かなくなる）。
    if eff_base is not None and not isinstance(eff_base, str):
        raise OpenAIEndpointSettingsConflict(
            "接続先 URL（openai_base_url）の値が不正です（文字列ではありません）")
    try:
        llm.assert_openai_endpoint_consistent(eff_kind, eff_base or "")
    except ValueError as e:
        raise OpenAIEndpointSettingsConflict(str(e)) from e


_OPENAI_KEY_TARGET_INPUT_KEYS = ("openai_endpoint_kind", "openai_base_url", "openai_auth_header")


def _openai_key_target_names() -> tuple:
    from sherpa import keys
    return ("openai_api_key", keys.KEY_TARGET_FIELD, *_OPENAI_KEY_TARGET_INPUT_KEYS)


def openai_key_target_updates(current: dict, updates: dict) -> dict:
    """`current` へ `updates` を保存するときに一緒に書く中央キーの印（`{印のキー: 値}` か空）。保存と保存前の検証が共有する。
    接続先を変える保存は、キーの有無に関わらず保存後の接続先が不正なら `OpenAIEndpointInvalid`。
    接続先を変える保存に新しいキーが無く保存済みのキーが残るなら `OpenAIKeyTargetChanged`。
    """
    from sherpa import keys
    current = {k: current.get(k) for k in _openai_key_target_names() if current.get(k) is not None}
    effective = {k: v for k, v in {**current, **updates}.items() if v is not None}
    target = keys.openai_key_target(effective)
    if updates.get("openai_api_key"):
        if target is None:
            raise OpenAIKeyTargetUndetermined(
                "保存されている接続先が不正なため API キーを保存できません（先に接続先を設定し直してください）")
        return {keys.KEY_TARGET_FIELD: target}
    if target is None and any(k in updates for k in _OPENAI_KEY_TARGET_INPUT_KEYS):
        raise OpenAIEndpointInvalid("接続先の設定が不正です（種別・接続先 URL・認証ヘッダの組み合わせを見直してください）")
    if "openai_api_key" in updates:
        return {keys.KEY_TARGET_FIELD: None}
    if (current.get("openai_api_key")
            and any(k in updates for k in _OPENAI_KEY_TARGET_INPUT_KEYS)
            and not keys.key_usable_for(keys.central_key_target(current), effective)):
        raise OpenAIKeyTargetChanged(
            "接続先を変えるときは API キーも入力してください（保存済みのキーは変更前の接続先にだけ使います）")
    return {}


def _bind_openai_key_target(conn, updates: dict) -> None:
    """中央キーと、そのキーを向けた接続先の印を同じ保存で書く（`openai_key_target_updates` の判定）。"""
    updates.update(openai_key_target_updates(_system_settings_snapshot(conn, _openai_key_target_names()), updates))


def _write_openai_key_with_target(conn, key, target, uid, *, insert_unless: str | None = None) -> bool:
    """中央キーと、そのキーを向けた接続先の印を組で書く（中央キーと印の唯一の書き手）。
    キーを入れるときは印を必ず上書きし、キーを消すときは印も消す。印を決められない（None）キーは書かない。
    `insert_unless`（env の取り込み）: キーが無く、その完了の印も無いときだけキーを入れる。キーが入らなければ印にも触れない。戻り値はキーを書いたか。
    """
    from sherpa import keys
    if not key:
        if insert_unless is not None:
            raise ValueError("env の取り込みで中央キーは消さない")
        for k in ("openai_api_key", keys.KEY_TARGET_FIELD):
            conn.execute("DELETE FROM system_settings WHERE key=%s", (k,))
        return True
    if target is None:
        raise OpenAIKeyTargetUndetermined(
            "保存されている接続先が不正なため API キーを保存できません（先に接続先を設定し直してください）")
    upsert = ("INSERT INTO system_settings (key, value, updated_by) VALUES (%s,%s,%s) "
              "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), "
              "  updated_by=EXCLUDED.updated_by")
    if insert_unless is None:
        conn.execute(upsert, ("openai_api_key", Json(key), uid))
    elif conn.execute(
            "INSERT INTO system_settings (key, value, updated_by) "
            "SELECT %s, %s, %s WHERE NOT EXISTS ("
            "  SELECT 1 FROM system_settings WHERE key = %s"
            ") ON CONFLICT (key) DO NOTHING RETURNING key",
            ("openai_api_key", Json(key), uid, insert_unless)).fetchone() is None:
        return False
    conn.execute(upsert, (keys.KEY_TARGET_FIELD, Json(target), uid))
    return True



def set_system_settings(uid, updates: dict, secret_keys: frozenset | None = None, *,
                        in_txn=None) -> dict:
    """全体設定を部分更新する（admin 認可は呼び出し側前提）。
    `updates` は `{key: value}`。`value=None` は未設定へ戻す（該当行を削除＝env/既定へフォールバック）、それ以外は upsert する。変更を監査する（`system_settings.updated`・before/after・severity=warning）。
    `secret_keys`（省略可）のキーは、DB へは平文で書くが、監査の before/after だけ `<set>`/`<cleared>` に畳む。
    `in_txn`（省略可）: `(conn, uid, updates)` を受け取る callable。設定変更・監査と同一トランザクションで追加の書込みを行うフック（例: `api_keys.apply_system_settings_and_revoke_if_disabled`）。例外は設定変更ごとロールバックされる。`system_settings.updated` の監査 INSERT より前に呼ぶこと（lock → 更新 → 監査の順序を崩さない）。
    設定変更（before スナップショット→適用）と監査行 INSERT を同一トランザクションで行う。監査が失敗すれば設定変更も rollback され、例外は呼び出し側へ伝播する（500 に変換される）。キャッシュ無効化は commit 成功後に 1 回だけ行う。返り値は適用した updates。
    `_audit_insert` は `_facade._audit_insert`（facade 属性）経由で実行時に解決する（関数内 import はパッケージ初期化中の循環 import を避けるため）。
    """
    _ensure()
    from sherpa import keys as _keys
    from sherpa import store as _facade
    if _keys.KEY_TARGET_FIELD in updates:
        raise ValueError("中央キーの印は保存の中で決める")
    with _connect() as c:
        # `_ENV_SEED_LOCK` を env シード・追いつき移行と共有し、system_settings への複数行書込みを直列化する。
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_ENV_SEED_LOCK,))
        if "openai_endpoint_kind" in updates or "openai_base_url" in updates:
            _assert_openai_endpoint_update_consistent(c, updates)
        if any(k in updates for k in ("openai_api_key", *_OPENAI_KEY_TARGET_INPUT_KEYS)):
            _bind_openai_key_target(c, updates)
        # `keys` は一操作復旧（`updates` への `openai_base_url` の補完）と中央キーの印の補完の後に確定させる。
        keys = list(updates)
        before = _system_settings_snapshot(c, keys)
        _system_settings_apply(c, {k: v for k, v in updates.items() if k not in _OPENAI_KEY_PAIR}, uid)
        if "openai_api_key" in updates:
            _write_openai_key_with_target(c, updates["openai_api_key"], updates[_keys.KEY_TARGET_FIELD], uid)
        # in_txn を監査 INSERT より前に呼ぶ。`_audit_insert` が取る `_AUDIT_CHAIN_LOCK` と in_txn 側のロックを、全経路で「in_txn 側のロック → `_AUDIT_CHAIN_LOCK`」の一方向に統一し、デッドロックを防ぐ。
        if in_txn is not None:
            in_txn(c, uid, updates)
        # `secret_keys` の有無に関わらず常に畳む（URL キーの host 化は `_redact_secret_settings` が担う）。
        audit_before = _redact_secret_settings(before, secret_keys)
        audit_after = _redact_secret_settings(updates, secret_keys)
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
        _system_settings_apply(c, {key: new}, uid)
        _facade._audit_insert(c, uid, "system_settings.updated", "system_settings", None,
                              before_state=_redact_secret_settings({key: before}), after_state=_redact_secret_settings({key: new}),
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
                if target is not None and _write_openai_key_with_target(c, v, target, "system", insert_unless=guard_key):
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
            audit_after = _redact_secret_settings(applied, secret_keys)
            _facade._audit_insert(c, "system", "system_settings.env_seeded", "system_settings", None,
                          before_state=None, after_state=audit_after, severity="info")
    if applied:
        _invalidate_system_settings_cache()
    return applied, conflicts


def count_users_with_personal_keys() -> int:
    """個人の OpenAI キーを保存中のユーザー数（`personal_api_keys_allowed` を OFF にする前の確認ダイアログ用）。"""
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
    """`personal_api_keys_allowed` が偽のとき、全ユーザーの個人の OpenAI キーを NULL へ一括削除する。呼び出し側（管理画面の保存時・起動時）が偽のときに呼ぶ。
    冪等: 既に NULL の行は対象外で、実際に変更した行数だけが `RETURNING` に乗る。0件のときは監査行も作らない。
    `_PERSONAL_KEY_LOCK` を `update_settings()` の個人キー書込みと共有する。
    """
    _ensure()
    from sherpa import store as _facade
    with _connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_PERSONAL_KEY_LOCK,))
        rows = c.execute(
            "UPDATE user_settings SET openai_api_key=NULL, updated_at=now() "
            "WHERE openai_api_key IS NOT NULL "
            "RETURNING user_id").fetchall()
        count = len(rows)
        if count:
            _facade._audit_insert(c, actor, "user_settings.personal_keys_purged", "user_settings", None,
                          detail={"count": count}, severity="warning")
    return count
