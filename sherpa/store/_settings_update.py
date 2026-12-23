"""全体設定の更新に使う値の検証、書き込みと監査用の秘匿処理。"""
from __future__ import annotations

from psycopg.types.json import Json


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
    secret_keys = (secret_keys or frozenset()) | {"ops_model", "ops_external_approval", "infinity_keys"}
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
    if updates.get("openai_endpoint_kind") or updates.get("openai_api_key"):
        if _system_settings_snapshot(conn, ["cloud_connection_removed"])["cloud_connection_removed"]:
            updates["cloud_connection_removed"] = None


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
