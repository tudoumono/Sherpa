"""会話・メッセージ・文書の台帳・資料フォルダの登録の DDL。`db._SCHEMA` の先頭へ展開される。
設計: docs/design/data.md「PostgreSQL（主な表と役割）」
"""
from __future__ import annotations

BASE_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS conversations (
        id SERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT 'admin',
        version TEXT NOT NULL DEFAULT 'v1',
        title TEXT,
        codex_session_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        pinned BOOLEAN NOT NULL DEFAULT false,
        origin TEXT NOT NULL DEFAULT 'own',
        source_conversation_id INTEGER REFERENCES conversations(id) ON DELETE SET NULL,
        shared_by_user_id TEXT,
        received_at TIMESTAMPTZ,
        read_only BOOLEAN NOT NULL DEFAULT false,
        deleted_at TIMESTAMPTZ,
        contains_personal_workspace BOOLEAN NOT NULL DEFAULT false,
        forked_from_user_id TEXT,
        forked_at TIMESTAMPTZ
    )""",
    "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS codex_session_sent_to TEXT",  # `codex_session_id` の送り先（`sherpa/send_target.py` の印）。NULL＝分からない
    """CREATE TABLE IF NOT EXISTS messages (
        id SERIAL PRIMARY KEY,
        conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        role TEXT NOT NULL,
        content TEXT NOT NULL DEFAULT '',
        lens TEXT,
        route JSONB,
        trace JSONB,
        answer JSONB,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        personal BOOLEAN NOT NULL DEFAULT false       -- そのターンが個人ファイル/Codex書込を使ったか（sanitized share 用）
    )""",
    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS sent_to TEXT",  # 質問の送り先（`sherpa/send_target.py` の印）。質問の行にだけ書く。NULL＝分からない
    "CREATE INDEX IF NOT EXISTS msg_conv ON messages(conversation_id)",
    # 文書台帳。世代内パス scope_path と層 layer を持つ。
    """CREATE TABLE IF NOT EXISTS documents (
        id SERIAL PRIMARY KEY,
        kb_id TEXT NOT NULL DEFAULT 'global',
        version TEXT NOT NULL,
        name TEXT NOT NULL,                       -- doc_id（MD=stem／ソース=basename・grep/グラフと一致）
        layer TEXT NOT NULL DEFAULT 'version',    -- common / version / personal
        scope_path TEXT,                          -- 版内のフォルダパス（版プレフィックス無し・NULL=版直下/共通）
        doctype TEXT,
        branch TEXT,                              -- source / office
        original_path TEXT,                       -- 原本（DL保証）URI
        md_path TEXT,                             -- MD化版（Office枝のみ）
        status TEXT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        importance TEXT,                          -- `GET /documents` の台帳高速経路が実走査せず返せるよう ingest 時（`ingest/worker.py::_ledger_rows`）に 1 回だけ解決して持つ（無ければ 3 列とも NULL）
        importance_reason TEXT,
        importance_source TEXT,
        UNIQUE (kb_id, version, name)
    )""",
    "CREATE INDEX IF NOT EXISTS doc_ver ON documents(kb_id, version)",
    # world レジストリ（world_id → 参照元 root_path の 1:1 バインド）。参照先変更（rebind）はこの行を更新し、その world の派生物を全削除して再ミラーする（worlds.rebind）。
    """CREATE TABLE IF NOT EXISTS worlds (
        kb_id TEXT NOT NULL DEFAULT 'global',
        world_id TEXT NOT NULL,                    -- 取込ディレクトリ識別子（例 第2期システム / XXX開発）
        root_path TEXT NOT NULL,                   -- 参照元のルート（WSL パス・external_reference の鏡元）
        label TEXT,                                -- 表示名
        storage_mode TEXT NOT NULL DEFAULT 'external_reference'
            CHECK (storage_mode IN ('external_reference','managed_copy')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_sig TEXT,                             -- 変更検知用の署名（フォルダ内容のハッシュ）
        last_synced_at TIMESTAMPTZ,                -- 最終同期時刻
        last_manifest JSONB,                       -- 最後に取り込んだ時点のファイル明細（rel→[mtime_ns,ctime_ns,size]）・差分チェックの基準
        last_doc_count INTEGER,                    -- 成功確定した取り込みが最後に数えた doctype 対応原本の件数（`worker._run_locked` の成功パスのみ更新・`/ext/v1/capabilities` が走査せず返す）。NULL＝未確定
        last_scan_report JSONB,                    -- 取り込み集計（`corpus_docs.scan_report()`）のキャッシュ（`GET /worlds/{wid}/status` がフォルダを歩かない）。直近の run が失敗でも直前に成功した集計を保つ。NULL＝未集計
        last_scan_report_at TIMESTAMPTZ,
        resolve_applied_sig TEXT,                  -- 最後に確定したグラフが使った解決範囲の設定のハッシュ（`resolve_settings.signature_material`・NULL/空＝設定なしで作った）。現在の設定と違えば「設定が未反映」
        resolve_settings JSONB,                    -- 解決範囲の設定（`{copy_paths:[prefix…], path_aliases:{別名:prefix}}`・`ingest/resolve_settings.py`）。NULL＝設定なし
        PRIMARY KEY (kb_id, world_id)
    )""",
    # 既存 DB 向け。
    "ALTER TABLE worlds ADD COLUMN IF NOT EXISTS resolve_settings JSONB",
    "ALTER TABLE worlds ADD COLUMN IF NOT EXISTS resolve_applied_sig TEXT",
    # 1 world = 1 参照元（双方向 1:1）。同じ root を別 world に二重登録させない。
    "CREATE UNIQUE INDEX IF NOT EXISTS worlds_root ON worlds(kb_id, root_path)",
]
