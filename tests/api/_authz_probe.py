"""認可プローブ共通基盤（フェーズ7 S4）。

`tests/api/test_authz_matrix.py`（役割×全ルートの認可マトリクス）などが共有する「全 APIRoute を
決定的に叩く」ための土台（プレースホルダ・最小 body・request ヘルパ・ルート列挙）を1本化する。

測り方の約束（両テストファイル共通）:
  - GET は共通のダミー query（`query`/`q`/`rel`）を常に付す。追加の必須 query を持つルートは
    `_EXTRA_QUERY` で個別に補う。
  - POST/PUT/PATCH は既定で空 body（`{}`）で叩く。Pydantic の必須フィールドを持つ body は
    `_JSON_BODY` で**各モデルの必須フィールドだけを満たす最小 payload**を用意し、
    body validation を通過させて handler 内の認証チェックまで到達させる
    （さもないと 401 でなく 422 で止まり、認可退行を検出できない）。
  - multipart（`UploadFile = File(...)`）は `_MULTIPART_ROUTES` で最小ファイルを添付する。
  - path パラメータは `_PLACEHOLDERS` のダミー値で埋める。

S4 で `id`/`key_id` を "1" から大きな未使用値へ変更した理由: test_authz_matrix.py は
ログイン済みセッションで実際に handler の中まで実行させる
「許可側」probe も行う。dev の Postgres は共有・汚染された実データを持つため（既存メモ参照）、
"1" のような小さい ID が実在の `announcements`/`ext_api_keys` 行と衝突すると、admin probe が
本物の行を書き換え/失効させてしまいかねない。実在しないことがほぼ確実な大きな ID にして
「対象が見つからない → 404（副作用なし）」を保証する。
"""
from __future__ import annotations

import re

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from sherpa.api import app

_PLACEHOLDERS = {
    "investigation": "99999999", "uid": "admin", "cid": "1", "token": "tok", "share_id": "1",
    "file_id": "1", "aid": "1", "wid": "w1", "world": "w1", "source_id": "1",
    "id": "999999999", "turn_id": "x", "key_id": "999999999",
    "conversation_id": "999999999", "message_id": "999999999",
    "job_id": "nonexistent-job-id",
}

# SH-1（2026-08-23-共有フォーク.md）: `POST /conversations/{wid}/fork` は `wid` を**会話 id（int）**
# として使う（受領共有ラッパーの id・`_PLACEHOLDERS["wid"]="w1"` は world id（str）用の既存割当で
# 衝突する）。この1ルートに限り `wid` の置換値を上書きする（グローバル割当は変えない＝
# `/worlds/{wid}/...` 系への影響ゼロ）。
_PATH_PLACEHOLDER_OVERRIDES: dict[tuple[str, str], dict[str, str]] = {
    ("POST", "/conversations/{wid}/fork"): {"wid": "999999999"},
}

# POST/PUT/PATCH の最小有効 body（Pydantic の必須フィールドだけ満たし、handler 先頭の
# `_current_user`/`_require_admin` まで到達させる）。値は認証チェックより前に評価されないため、
# 型さえ満たせば内容は任意。ここに無いルートは全フィールドが optional（既定 `{}` で
# validation を通る）か、body 自体が無いため既定の空 `{}` のままで良い。
# 対応する Pydantic モデルは sherpa/api.py・sherpa/routers/*.py（ExtSearchReq のみ sherpa/ext/search.py）参照:
#   PasswordChangeReq / UserCreateReq / ShareCreateReq / ChatReq /
#   TestReq / RenameReq / WorldReq / DiffReq /
#   DisableReq / RebindReq / ReconvertReq / AnnouncementCreateReq
# （`POST /chat/{conversation_id}/messages/{message_id}/feedback` は
#   body の型を固定しない自前パース（`routers/chat.py::chat_message_feedback`）のため対象外・下の最小 body は認証チェックへ
#   到達させるためだけの任意の妥当な値）
_JSON_BODY: dict[tuple[str, str], dict] = {
    ("POST", "/admin/chat-plugins/toggle"): {"id": "brief", "enabled": False},
    ("POST", "/admin/publication/{world}"): {"action":"mode","token":"x","mode":"important"},
    ("POST", "/admin/investigations"): {"question":"確認","target":"x"*64},
    ("PATCH", "/admin/investigations/{investigation}"): {"title":"確認","revision":1},
    ("POST", "/admin/ops/tools"): {"name":"unknown","enabled":False},
    ("POST", "/admin/ops/checks"): {"ids":["invalid"]},
    ("PUT", "/admin/ai"): {"revision":"x","connections":{}},
    ("PUT", "/admin/ai/external-review"): {"revision":"x","action":"approve","confirmed":True},
    ("POST", "/admin/ai/use"): {"revision":"x","connection":"cloud","model":"example","purpose":"check"},
    ("POST", "/admin/ai/models"): {"revision":"x","connection":"cloud","approved":False},
    ("POST", "/admin/ai/connections/remove"): {"revision":"x","connection":"cloud","approved":False},
    ("POST", "/auth/change-password"): {
        "current_password": "x", "new_password": "x", "confirm_password": "x"},
    ("POST", "/admin/users/release-ollama"): {"confirmations":{"unknown":"invalid"}},
    ("POST", "/admin/users"): {"uid": "probeuser", "password": "x"},
    ("POST", "/admin/announcements"): {"title": "x", "body": "x"},
    ("POST", "/conversations/{cid}/shares"): {
        "invitee_user_ids": ["x"], "expires_at": "2999-01-01T00:00:00+00:00"},
    ("POST", "/chat/turns"): {"message": "x"},   # ChatReq と同一モデル（背景実行版チャット送信）
    ("POST", "/chat/{conversation_id}/messages/{message_id}/feedback"): {"rating": "up"},
    ("PATCH", "/conversations/{cid}"): {"title": "x"},
    ("POST", "/worlds"): {"path": "/tmp/sherpa-auth-snapshot-probe"},
    ("POST", "/worlds/diff"): {"path": "/tmp/sherpa-auth-snapshot-probe"},
    ("POST", "/worlds/disk-estimate"): {"path": "/tmp/sherpa-auth-snapshot-probe"},
    ("POST", "/worlds/{wid}/rebind"): {"path": "/tmp/sherpa-auth-snapshot-probe"},
    ("POST", "/worlds/{wid}/graph-rebuild"): {"current_id": "probe"},
    ("POST", "/worlds/{wid}/source-recheck"): {"token": "test"},
    ("POST", "/worlds/{wid}/reconvert"): {"rel": "x"},
    ("POST", "/admin/usage/quality-runs"): {"rounds": 1, "condition": "main",
                                            "executed_from": "2026-01-01T00:00:00+09:00",
                                            "executed_to": "2026-01-02T00:00:00+09:00"},
    ("POST", "/ext/v1/admin/keys"): {"permissions": ["search"], "label": "x"},
    ("POST", "/ext/v1/search"): {"world": "x", "query": "x"},
    ("POST", "/ext/v1/keys"): {"permissions": ["search"], "label": "x"},
    # `client_op_id` は必須かつ UUID 形式のみ受理（さもないと 422 で止まり 401 を検出できない）。
    ("POST", "/ext/v1/admin/keys/recover"): {"client_op_id": "00000000-0000-4000-8000-000000000000"},
    ("POST", "/ext/v1/admin/keys/{key_id}/migrate"): {"revision": 0, "permissions": ["search"]},
    ("POST", "/ext/v1/admin/keys/impact"): {"user_api_keys_allowed": False, "user_api_keys_permissions": []},
    ("POST", "/ext/v1/admin/keys/{key_id}/rotate"): {"revision": 0, "client_op_id": "00000000-0000-4000-8000-000000000000"},
    ("POST", "/ext/v1/keys/{key_id}/rotate"): {"revision": 0, "client_op_id": "00000000-0000-4000-8000-000000000000"},
    ("POST", "/ext/v1/keys/recover"): {"client_op_id": "00000000-0000-4000-8000-000000000000"},
}

# GET の追加必須 query（共通ダミー `query`/`q`/`rel` だけでは満たせないルート専用）。
_EXTRA_QUERY: dict[tuple[str, str], dict] = {
    ("GET", "/ext/v1/doc"): {"world": "x", "path": "x"},
}

# multipart（`UploadFile = File(...)`）で叩く必要があるルート。
_MULTIPART_ROUTES = {("POST", "/workspace/files"), ("POST", "/ext/v1/convert"),
                     ("POST", "/admin/users/import")}


def _fill(path: str, key: tuple[str, str] | None = None) -> str:
    overrides = _PATH_PLACEHOLDER_OVERRIDES.get(key, {}) if key else {}
    return re.sub(r"\{(\w+)\}", lambda m: overrides.get(m.group(1), _PLACEHOLDERS.get(m.group(1), "x")), path)


def _add_route_keys(keys: set[tuple[str, str]], r: APIRoute) -> None:
    for m in r.methods:
        if m not in ("HEAD", "OPTIONS"):
            keys.add((m, r.path))


def _api_route_keys() -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for r in app.routes:
        if isinstance(r, APIRoute):
            _add_route_keys(keys, r)
        elif hasattr(r, "effective_route_contexts"):
            # FastAPI 0.139+ の遅延 `app.include_router()`（`_IncludedRouter`・E1 の ext.common.router で
            # 初導入）。app.routes には未展開のまま積まれるため、実体の APIRoute を展開して数える
            # （さもないと /ext/v1/convert がルート集合チェックから漏れて認可退行検知が効かない）。
            for ctx in r.effective_route_contexts():
                if isinstance(ctx.original_route, APIRoute):
                    _add_route_keys(keys, ctx.original_route)
    return keys


def _request(client: TestClient, method: str, path: str, *, extra_query: dict | None = None,
             json_override: dict | None = None):
    """`(method, path)` を `_PLACEHOLDERS`/`_JSON_BODY`/`_EXTRA_QUERY`/`_MULTIPART_ROUTES` に
    従って埋めて叩く。`extra_query` は呼び出し側が追加の query を足したい場合（例:
    `include_unpublished=true` の条件付き認可テスト）に使う。`json_override` は非 GET/DELETE の
    JSON body を丸ごと差し替える（RV MED 2026-07-14: 認可マトリクスの「安全な許可側 probe」用＝
    handler 到達後・外部接続/実行前の決定的分岐で返させる専用 body）。"""
    key = (method, path)
    url = _fill(path, key)
    if key in _MULTIPART_ROUTES:
        return client.post(url, files={"file": ("probe.txt", b"probe", "text/plain")})
    if method == "GET":
        params = {"query": "x", "q": "x", "rel": "x", **_EXTRA_QUERY.get(key, {}), **(extra_query or {})}
        return client.get(url, params=params)
    if method == "DELETE":
        return client.delete(url)
    body = json_override if json_override is not None else _JSON_BODY.get(key, {})
    return client.request(method, url, json=body)
