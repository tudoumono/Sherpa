"""環境の診断のうち、ストア（Postgres・Neo4j・Elasticsearch）の疎通と設定の読み取り専用の読み出し。"""
from __future__ import annotations

import json
import urllib.request

from . import base


# ---------------------------------------------------------------------------
# 1. ストア疎通
# ---------------------------------------------------------------------------

def _check_component(comp_id: str, label: str) -> base.CheckResult:
    """`sherpa.health.COMPONENTS`（Postgres／Neo4j／ES の ping・例外の安全な分類）をそのまま使う。

    `health` 自身は「落ちたときの影響」（down/degraded/none）で状態ドットの色を決めるが、
    doctor は導入直後の**セットアップ検査**なので、ストア3種はどれも接続できて当然という前提で
    一律 NG 扱いにする（health の運用時 degrade 許容とは目的が異なる）。
    """
    from sherpa import health
    comp = next(c for c in health.COMPONENTS if c[0] == comp_id)
    out = health._check_one(*comp)
    if out["ok"]:
        return base.CheckResult(comp_id, label, "ok", "接続できました")
    return base.CheckResult(comp_id, label, "ng", f"{out['detail']}。{out['hint']}")


def check_postgres() -> base.CheckResult:
    return _check_component("postgres", "PostgreSQL 疎通")


def check_neo4j() -> base.CheckResult:
    return _check_component("neo4j", "Neo4j 疎通")


def _es_get(path: str, timeout: float = base._ES_TIMEOUT):
    from sherpa.es import base as es_base
    with urllib.request.urlopen(es_base._url() + path, timeout=timeout) as r:
        return json.loads(r.read())


def check_es_connect() -> base.CheckResult:
    """ES 接続＋バージョン確認（`health._ping_es` は疎通のみで版を返さないため、ここは新規の
    最小 GET。接続先の解決（`es.base._url()`）は既存を使う＝ホスト/ポートの再実装はしない）。

    診断ツールとして、バージョンが取得できない応答（JSON null／数値／`version.number` 欠落等）は
    「不明だが OK」にせず NG にする。応答の形の検証も同じ try に収め、想定外の応答形でも例外を
    外へ漏らさず必ず CheckResult を返す。
    """
    cid, label = "elasticsearch", "Elasticsearch 疎通・バージョン"
    from sherpa import health
    try:
        info = _es_get("/")
        if not isinstance(info, dict):
            raise ValueError("ES のルート応答が予期しない形式です（JSON オブジェクトではありません）")
        version = info.get("version")
        number = version.get("number") if isinstance(version, dict) else None
        if not isinstance(number, str) or not number:
            raise ValueError("ES のバージョン情報（version.number）を取得できません")
    except Exception as e:
        return base.CheckResult(cid, label, "ng", f"{health._classify(e)}（{type(e).__name__}）")
    return base.CheckResult(cid, label, "ok", f"接続できました（バージョン {number}）")


def check_es_kuromoji(es_ok: bool) -> base.CheckResult:
    """`analysis-kuromoji` プラグインの導入確認。プラグイン名（`component` フィールド）の**完全一致**
    で判定する（部分一致だと将来の無関係な別プラグイン名に誤って反応しうる）。"""
    cid, label = "es_kuromoji", "Elasticsearch 日本語検索プラグイン（analysis-kuromoji）"
    if not es_ok:
        return base.CheckResult(cid, label, "skip", "Elasticsearch に接続できないため確認できません")
    from sherpa import health
    try:
        plugins = _es_get("/_cat/plugins?format=json")
        if not isinstance(plugins, list):
            raise ValueError("ES のプラグイン一覧応答が予期しない形式です（配列ではありません）")
        found = any(isinstance(p, dict) and p.get("component") == "analysis-kuromoji" for p in plugins)
    except Exception as e:
        return base.CheckResult(cid, label, "ng", f"{health._classify(e)}（{type(e).__name__}）")
    if found:
        return base.CheckResult(cid, label, "ok", "導入されています")
    return base.CheckResult(cid, label, "ng",
                        "未導入です（動作はしますが日本語の検索精度が下がります・"
                        "analysis-kuromoji プラグインの導入を推奨）")


# ---------------------------------------------------------------------------
# 2. 設定の妥当性
# ---------------------------------------------------------------------------

def _fetch_system_settings_readonly() -> dict:
    """`system_settings` を DDL 抜きで読む。

    `sherpa.store.get_system_settings()` は未初期化なら `_ensure()`→`init_schema()`（全テーブルの
    CREATE／列追加／是正 UPDATE）を実行してから読む契約で、doctor の読み取り専用契約に反する
    （DDL 権限を持たない読み取り専用ロールで動かせない・advisory lock も取る）。ここでは
    `sherpa.store.db._connect()`（DSN／`row_factory` の組み立てだけを再利用）で新規のショート接続を
    開き、`SELECT key, value FROM system_settings` だけを実行する。テーブル未作成・権限不足は
    そのまま例外を呼び出し元へ返す（握り潰さない＝呼び出し元は NG として扱う契約）。
    """
    from sherpa.store.db import _connect
    with _connect(connect_timeout=base._PG_READONLY_TIMEOUT, options=base._PG_READONLY_OPTIONS) as c:
        rows = c.execute("SELECT key, value FROM system_settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


def _read_active_user_configs_readonly() -> list[dict]:
    """有効な（`users.status='active'`）利用者の `user_settings` を DDL 抜きで読む（個人設定を保存していない利用者も未選択の行として含める・読み取り専用
    SELECT のみ・理由は `_fetch_system_settings_readonly` と同じ）。無効化済み利用者の残存設定を
    要否判定に混入させない。`user_id` は読まない（個々の利用者名は出力に使わない・件数のみ扱う）。

    `ollama_url` も併せて読む（`_resolve_ollama_usages` が個人の接続先上書きによる Ollama 利用を
    判定するために使う）。

    個人 API キーの**値そのものは読まない**（`check_selected_provider_key` が A6 個人キー許可時の
    「中央キーは無いが個人キーを持つ利用者が n 人いる」を判定するために使うのは真偽値だけで十分
    ＝キー列そのものを SELECT せず、`IS NOT NULL AND <> ''` を SQL 側で真偽値へ畳んでから返す）。
    この真偽値は**本番の truthy 判定**（`sherpa.keys.resolve_api_key()` の `if personal: return
    personal`）と完全に一致させる: プレースホルダ値（`sk-REPLACE_ME` 等）・空白のみの値も本番は
    「値あり」として実際に使おうとするため、ここで `NULL`／空文字列以外を一律「あり」として畳む
    （プレースホルダ・空白を除外する処理は入れない＝除外すると、本番が実際に送信を試みて必ず
    失敗する構成を doctor だけが「未使用」と誤認する）。
    """
    from sherpa.store.db import _connect
    with _connect(connect_timeout=base._PG_READONLY_TIMEOUT, options=base._PG_READONLY_OPTIONS) as c:
        rows = c.execute(
            "SELECT us.agent, us.codex_model_provider, us.ollama_url, "
            "(us.openai_api_key IS NOT NULL AND us.openai_api_key <> '') AS has_openai_key "
            "FROM users u LEFT JOIN user_settings us ON us.user_id = u.uid "
            "WHERE u.status = 'active'",
        ).fetchall()
    return [dict(r) for r in rows]


def _read_codex_job_settings(pg_ok: bool):
    """外部 API の Codex ジョブが使える構成なら、ジョブが使う設定（`sherpa.codex_usage.read_job_settings`・読み取り専用 SELECT）。
    使えなければ None、PostgreSQL に届かない・読めなければ `consumption._JOBS_UNREADABLE`。"""
    from sherpa import codex_usage
    from sherpa.store.db import _connect
    from . import consumption
    if not pg_ok:
        return consumption._JOBS_UNREADABLE
    try:
        with _connect(connect_timeout=base._PG_READONLY_TIMEOUT, options=base._PG_READONLY_OPTIONS) as c:
            return codex_usage.read_job_settings(c)
    except Exception:
        return consumption._JOBS_UNREADABLE


def _load_system_settings(pg_ok: bool) -> tuple[base.CheckResult, dict | None]:
    """system_settings の読み取り結果を1つの `CheckResult` として明示する（読み取り失敗を黙って
    `sys_s = None` にすると、以後の各項目が理由を示さないまま `skip` だらけになるため）。"""
    cid, label = "system_settings_read", "system_settings 読み取り（読み取り専用 SELECT・DDL なし）"
    if not pg_ok:
        return base.CheckResult(cid, label, "skip", "PostgreSQL に接続できないため確認できません"), None
    try:
        sys_s = _fetch_system_settings_readonly()
    except Exception as e:
        from sherpa import health
        detail = (f"{health._classify(e)}（{type(e).__name__}）。DDL 権限が無い構成、または"
                  "アプリを一度も起動していない（スキーマ未作成）可能性があります")
        return base.CheckResult(cid, label, "ng", detail), None
    return base.CheckResult(cid, label, "ok", "読み取れました"), sys_s


def _load_active_user_configs(pg_ok: bool) -> tuple[base.CheckResult, list[dict] | None]:
    """有効な利用者の `user_settings` 読み取り結果を1つの `CheckResult` として明示する（同上の理由）。
    Codex／Ollama の要否判定（`_codex_required`／`_resolve_ollama_usages`）が使う。"""
    cid, label = "user_settings_read", "user_settings 読み取り（有効利用者のみ・読み取り専用 SELECT）"
    if not pg_ok:
        return base.CheckResult(cid, label, "skip", "PostgreSQL に接続できないため確認できません"), None
    try:
        rows = _read_active_user_configs_readonly()
    except Exception as e:
        from sherpa import health
        detail = (f"{health._classify(e)}（{type(e).__name__}）。"
                  "Codex/Ollama の要否判定は安全側（必須扱い）に倒します")
        return base.CheckResult(cid, label, "ng", detail), None
    return base.CheckResult(cid, label, "ok", f"読み取れました（{len(rows)} 件）"), rows
