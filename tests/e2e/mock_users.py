from __future__ import annotations

from datetime import UTC, datetime


def _ann_status(a: dict) -> str:
    """S4: サーバ側 _announcement_status のミニ版（mock 専用・厳密な一致は API テスト側で担保）。"""
    if not a.get("published", True):
        return "unpublished"
    now = datetime.now(UTC)
    pub_at, exp_at = a.get("publish_at"), a.get("expire_at")
    if pub_at and datetime.fromisoformat(pub_at) > now:
        return "scheduled"
    if exp_at and datetime.fromisoformat(exp_at) <= now:
        return "expired"
    return "active"


# S3（mock 契約ドリフト対策）: 実 GET /admin/users（store.list_users）は uid/email/display_name/role/
# status/must_change_password/last_login_at を返す。GET /auth/me は別形（email/must_change_password/
# auth_disabled はあるが status は無い）なので、/auth/me のハンドラ側で status を落として組み立てる
# （USER_ADMIN/USER_MEMBER 自体は「ユーザーの素材」として両エンドポイントで使い回す）。
USER_ADMIN = {"uid": "admin", "email": "admin@example.com", "display_name": "管理者", "role": "admin",
              "status": "active", "must_change_password": False}
USER_MEMBER = {"uid": "sato", "email": "sato@example.com", "display_name": "佐藤 太郎", "role": "user",
               "status": "active", "must_change_password": False}


def auth_me_response(current_user: dict) -> dict:
    """GET /auth/me の mock 応答（S3: 実形状＝sherpa/routers/auth.py::auth_me と同キー）。

    uid/email/display_name/role/must_change_password/auth_disabled。status は無い（/admin/users
    専用のフィールド）。auth_disabled は呼び出し元が `user={**USER_ADMIN, "auth_disabled": True}` で
    上書きできる互換モード再現用（既定 False）。RV LOW（2026-07-14 フェーズ7 2巡目）: handler 内
    literal から関数へ抽出＝契約テスト（tests/api/test_mock_api_contract.py）が**この実関数を実行して**
    実 API と突合できるようにする（literal だと mock 側 drift を検知できない）。"""
    return {
        "uid": current_user["uid"], "email": current_user.get("email"),
        "display_name": current_user.get("display_name"), "role": current_user["role"],
        "must_change_password": bool(current_user.get("must_change_password")),
        "auth_disabled": bool(current_user.get("auth_disabled", False)),
    }


# フェーズ7-1 再RV（Codex MEDIUM・2026-07-16）: handler 内で動的に組み立てる応答（個人ワークスペース）も関数へ抽出する（auth_me_response と同じ理由＝契約テストがこの実関数を実行して
# 実 API と突合できるようにする・literal のままだと mock drift を検知できない）。

def workspace_upload_response(file_id: int, rel_path: str, size_bytes: int = 18,
                              sha256: str = "0" * 64) -> dict:
    """POST /workspace/files の mock 応答（実形状＝workspace.py::workspace_file_upload と同キー・
    フラットな {"ok","id","rel_path","size_bytes","sha256"}。created_at/expires_at は含まない
    ＝それらは GET /workspace/files 一覧側だけが持つ）。"""
    return {"ok": True, "id": file_id, "rel_path": rel_path, "size_bytes": size_bytes, "sha256": sha256}


def workspace_delete_response(file_id: int, rel_path: str) -> dict:
    """DELETE /workspace/files/{file_id} の mock 応答（実形状＝workspace.py::workspace_file_delete
    と同キー＝ "file_id" でなく "id" ＋削除した行の "rel_path"）。"""
    return {"ok": True, "id": file_id, "rel_path": rel_path}


USERS = [
    {**USER_ADMIN, "last_login_at": "2026-07-01T09:00:00+00:00"},
    {**USER_MEMBER, "last_login_at": None},
]

# バッチ2・5番（2026-07-03）: GET /users/suggest の候補プール（共有ダイアログの入力補完テスト用）。
USERS_SUGGEST_POOL = [
    {"uid": "tanaka", "display_name": "田中 花子"},
    {"uid": "yamada", "display_name": "山田 太郎"},
]

WORKSPACE_FILES = [
    {"id": 501, "rel_path": "onboarding.md", "size_bytes": 1234,
     "created_at": "2026-07-01T08:00:00+00:00", "expires_at": "2026-07-08T08:00:00+00:00"},
    {"id": 502, "rel_path": "notes/tax.csv", "size_bytes": 2048,
     "created_at": "2026-07-01T08:10:00+00:00", "expires_at": None},
]

# S4: 掲示板の公開/削除タイマー。1件だけ最初から「掲載終了済み」を種として持たせ、編集フォームの
# 日時欄プレフィルの逆変換（ISO→datetime-local・UTC→JST）を確認できるようにする。
ANNOUNCEMENTS = [
    {"id": 901, "author_uid": "admin", "title": "定期メンテナンスのお知らせ", "body": "本文です。",
     "category": "maintenance", "pinned": False, "published": True,
     "publish_at": None, "expire_at": "2026-06-01T09:00:00+00:00", "status": "expired",
     "created_at": "2026-05-01T09:00:00+00:00", "updated_at": "2026-05-01T09:00:00+00:00"},
]

# フェーズ7-1（response_model 実測）で発見した実ドリフト是正: 実 GET /admin/audit（store.list_audit）
# の各行は id/request_id/session_id/ip_hash/user_agent/before_state/after_state も常に持つ列
# （旧モックは欠落＝ネストした list 要素までは既存の mock 契約テストが突合しない粒度のため
# 見逃されていた）。id は行ごとに一意な値を割り当てる・それ以外はダミーで None のまま。
AUDIT_ROWS = [
    {"id": 1, "created_at": "2026-07-01T09:10:00+00:00", "actor_user_id": "admin",
     "action": "auth.login", "resource_type": "user", "resource_id": "user:admin",
     "outcome": "success", "severity": "info", "reason": None, "detail": {"method": "password"},
     "request_id": None, "session_id": None, "ip_hash": None, "user_agent": None,
     "before_state": None, "after_state": None},
    {"id": 2, "created_at": "2026-07-01T09:20:00+00:00", "actor_user_id": "admin",
     "action": "share.created", "resource_type": "share", "resource_id": "share:77",
     "outcome": "success", "severity": "info", "reason": None, "detail": {"invitees": 2},
     "request_id": None, "session_id": None, "ip_hash": None, "user_agent": None,
     "before_state": None, "after_state": None},
    {"id": 3, "created_at": "2026-07-01T09:30:00+00:00", "actor_user_id": "sato",
     "action": "auth.login_failed", "resource_type": "user", "resource_id": "user:sato",
     "outcome": "deny", "severity": "warning", "reason": "bad_credentials", "detail": {"uid": "sato"},
     "request_id": None, "session_id": None, "ip_hash": None, "user_agent": None,
     "before_state": None, "after_state": None},
    {"id": 4, "created_at": "2026-07-01T09:40:00+00:00", "actor_user_id": "admin",
     "action": "workspace.file_uploaded", "resource_type": "workspace_file", "resource_id": "pwf:501",
     "outcome": "success", "severity": "info", "reason": None, "detail": {"rel_path": "onboarding.md"},
     "request_id": None, "session_id": None, "ip_hash": None, "user_agent": None,
     "before_state": None, "after_state": None},
    # 撤去済みの機能（利用統計チャット）が過去に残した pending→結果 2行の監査行。同じ request_id で
    # 対応付く pending 行＋failure 行の対（audit.js::OUTCOME_LABEL の「送信前記録」/「失敗」表示・
    # oc-pending/oc-error の色分け・行の title 属性・行クリック展開の詳細先頭に request_id が出る
    # ことを e2e から確認できるようにする）。
    {"id": 5, "created_at": "2026-07-01T09:50:00+00:00", "actor_user_id": "admin",
     "action": "admin.usage_chat_asked", "resource_type": "usage", "resource_id": None,
     "outcome": "pending", "severity": "info", "reason": None,
     "detail": {"question_len": 12, "history_len": 0, "status_code": None, "reason": None,
                "history_truncated": False},
     "request_id": "req-usagechat-e2e-001", "session_id": None, "ip_hash": None, "user_agent": None,
     "before_state": None, "after_state": None},
    {"id": 6, "created_at": "2026-07-01T09:50:01+00:00", "actor_user_id": "admin",
     "action": "admin.usage_chat_asked", "resource_type": "usage", "resource_id": None,
     "outcome": "failure", "severity": "info", "reason": "llm_call_failed",
     "detail": {"question_len": 12, "history_len": 0, "status_code": 502, "reason": "llm_call_failed",
                "history_truncated": False},
     "request_id": "req-usagechat-e2e-001", "session_id": None, "ip_hash": None, "user_agent": None,
     "before_state": None, "after_state": None},
]


def _filtered_audit_rows(query: dict[str, list[str]]) -> list[dict]:
    rows = list(AUDIT_ROWS)
    actor = (query.get("actor") or [""])[0]
    action = (query.get("action") or [""])[0]
    outcome = (query.get("outcome") or [""])[0]
    severity = (query.get("severity") or [""])[0]
    if actor:
        rows = [r for r in rows if actor in (r.get("actor_user_id") or "")]
    if action:
        if action.endswith("*"):
            prefix = action[:-1]
            rows = [r for r in rows if (r.get("action") or "").startswith(prefix)]
        else:
            rows = [r for r in rows if action in (r.get("action") or "")]
    if outcome:
        rows = [r for r in rows if r.get("outcome") == outcome]
    if severity:
        rows = [r for r in rows if r.get("severity") == severity]
    return rows
