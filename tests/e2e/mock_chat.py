from __future__ import annotations

import re

from mock_history import (
    _answers,
    _cards,
    _default_conversation,
    _history,
    _methods,
    _plans,
)
from mock_http import (
    UNHANDLED,
    _json,
    _post_json,
    _sse,
)
from mock_settings import (
    _CLOSED_CHAT_AGENTS,
    _CODEX_MODEL_PROVIDERS,
    _CONFIG_AGENT_LABELS,
    _recompute_construct_id,
)
from mock_traces import (
    _DEFAULT_STREAM_EVENTS,
)
from mock_users import (
    USERS_SUGGEST_POOL,
)
from mock_worlds import (
    PATH_RULES_FILES,
    PATH_RULES_FOLDERS,
    PREVIEW,
    PREVIEW_GRAPH,
    SCOPES,
    WORLD,
    WORLD_STATUS_RESP,
    world_diff_response,
    world_ingest_accepted_response,
)

CHAT_TURNS_RUNNING_EMPTY = {"turns": []}

# S3: GET /conversations は実形状（store.list_conversations）と同じキー集合を全行に持たせる
# （own/received_share で値は違うが、キーは揃える＝実 SQL が LEFT JOIN で常に全カラムを返すため）。
CONVERSATIONS_LIST = [
    {"id": 101, "title": "消費税率の相談", "version": "v1", "pinned": False,
     "updated_at": "2026-07-01T09:00:00+00:00", "origin": "own", "read_only": False,
     "received_at": None, "shared_by_user_id": None, "shared_by_name": None, "share_status": None,
     "share_expires_at": None},
    {"id": 202, "title": "共有された障害調査", "version": "v1", "pinned": False,
     "updated_at": "2026-07-01T09:30:00+00:00", "origin": "received_share", "read_only": True,
     "received_at": "2026-07-01T09:30:00+00:00", "shared_by_user_id": "admin",
     "shared_by_name": "管理者", "share_status": "active", "share_expires_at": None},
]

# H2（履歴検索・e2e 専用フィクスチャ）: id=101（「消費税率の相談」）のタイトルには現れない語彙で
# 本文一致したことにする（`match.where=="message"`・実装と同じく検索対象は list_conversations と
# 同じ可視集合＝行は既に #convlist に描画済みで、タイトル不一致により隠れているだけ、という状況を
# 再現する。存在しない id を新規に描くわけではない）。`conversations_search_response` が使う。
CONVERSATIONS_MESSAGE_MATCH_SNIPPET = "税率を変えたら夜間バッチが落ちるか心配です"


def conversations_search_response(q: str) -> list:
    """GET /conversations?q= のモック（H1 API の簡易再現・大小文字を区別しない部分一致）。
    タイトル一致は `CONVERSATIONS_LIST` 全行が対象。加えて `CONVERSATIONS_MESSAGE_MATCH_SNIPPET`
    に含まれる語での問い合わせは、id=101 をタイトル不一致の本文一致として1件足す（e2e の
    「タイトル不一致でも本文一致なら表示」シナリオ専用）。どちらにも一致しない行は返さない。"""
    ql = q.lower()
    out = [{**c, "match": {"where": "title", "snippet": c.get("title") or ""}}
           for c in CONVERSATIONS_LIST if ql in (c.get("title") or "").lower()]
    if ql in CONVERSATIONS_MESSAGE_MATCH_SNIPPET.lower():
        message_hit = next(c for c in CONVERSATIONS_LIST if c["id"] == 101)
        out.append({**message_hit, "match": {"where": "message", "snippet": CONVERSATIONS_MESSAGE_MATCH_SNIPPET}})
    return out


def preferences(state, route, request, method, path, query):
    if method == "GET" and path == "/worlds":
        return _json(route, {"worlds": [WORLD]})
    if method == "GET" and path == "/world-options":
        return _json(route, state.world_options_resp)
    if method == "GET" and path in ("/chat/methods", "/chat/extensions"):
        return _json(route, [])
    if method == "GET" and path == "/chat/tools-availability":
        return _json(route, state.tools_availability_resp)
    if method == "GET" and path == "/config":
        # 個人設定の変更直後も、更新後の接続先でバッジを表示する。
        # モデル名は個人設定に無い＝管理者の使えるモデル一覧（model_catalog）の既定から解決する
        # （実サーバの provider_info() が実際に解決したプロバイダの .model を返すのと同じ形）。
        _agent_now = state.settings_resp.get("agent") or "codex"
        _label = _CONFIG_AGENT_LABELS.get(_agent_now, _agent_now)
        _model = {"codex": "gpt-5.5"}.get(_agent_now) or "—"
        return _json(route, {"agent": _agent_now, "label": _label, "model": _model})
    if method == "GET" and path == "/settings":
        return _json(route, state.settings_resp)
    if method == "PUT" and path == "/settings":
        body = _post_json(request)
        state.records["settings_put"].append(body)
        # チャットで閉じた頭脳（AI なし・Gemini・Bedrock）の保存は実サーバ同様 422 で拒否する
        # （`sherpa/routers/system.py::settings_put`）。
        if body.get("agent") in _CLOSED_CHAT_AGENTS:
            return _json(route, {"detail": "agent は codex のみ"
                                           "（Gemini・AWS Bedrock・AI なしの定型応答はチャットでは廃止しました）"},
                        status=422)
        # codex_model_provider は openai/ollama の allowlist（実サーバ
        # `sherpa/routers/system.py::settings_put` の同名チェック相当）。空文字/未指定は
        # 「既定へ戻す」として許可し、それ以外の未知の値は保存前に 422 で拒否する
        # （壊れた値を DB に書かせない＝`_recompute_construct_id` の "codex_invalid" は
        # 既存の壊れたデータを表示するための縮退であって、新規保存の抜け道ではない）。
        # 実サーバは Pydantic フィールド `str | None` の型検証で、文字列以外の非 None 値
        # （`False`/`0`/`{}`/`[]` 等）をこの分岐に来る前に 422 で弾く——`if _new_codex_provider`
        # という truthiness 判定だけだとこれらの falsy な非文字列をすり抜けさせてしまうため、
        # 型チェックを allowlist チェックより先に行う。
        _new_codex_provider = body.get("codex_model_provider")
        if _new_codex_provider is not None and not isinstance(_new_codex_provider, str):
            return _json(route, {"detail": "codex_model_provider は文字列である必要があります"},
                        status=422)
        if _new_codex_provider and _new_codex_provider not in _CODEX_MODEL_PROVIDERS:
            return _json(route, {"detail": "codex_model_provider は openai / ollama のいずれか"},
                        status=422)
        # 個人設定に無いフィールド（旧モデル名・機能別プロバイダ）は settings_resp に
        # キー自体が無いため、下のマージ（`if k in settings_resp`）で自然に無視される
        # （pydantic の未知フィールド無視と同じ挙動を模す）。null は「未指定＝変更しない」
        # （実サーバ `settings_put` の `req.model_dump().items() if v is not None` と同じ意味論）。
        # 保存後の GET /settings が反映済みの値を返すよう簡易マージする（実サーバは
        # `_public_settings(store.get_settings(uid))` を返す＝保存前後で同じキー集合。ここでは
        # `settings_resp`（このクロージャが保持する現在値）をその場で更新する）。
        _secret_key_fields = {"openai_api_key": "openai_key_set"}
        for k, v in body.items():
            if v is None:
                continue
            if k in _secret_key_fields:
                state.settings_resp[_secret_key_fields[k]] = bool(v)
                continue
            if k in state.settings_resp:
                state.settings_resp[k] = v
        # construct_id は agent/codex_model_provider から導出される値（実サーバ
        # `agent_constructs.construct_id`）＝保存済みの生値をそのまま返すキーではない。
        # ここで再計算しないと、agent を変える保存の直後に GET /settings を読む e2e が
        # 「新しい agent なのに古い construct_id」という実サーバでは起きない不整合を見てしまう。
        state.settings_resp["construct_id"] = _recompute_construct_id(state.settings_resp)
        return _json(route, state.settings_resp)
    return UNHANDLED


def conversations(state, route, request, method, path, query):
    if method == "GET" and path == "/conversations":
        q = (query.get("q") or [None])[0]
        if q is not None:
            return _json(route, conversations_search_response(q))
        return _json(route, CONVERSATIONS_LIST)
    if method == "GET" and path.startswith("/conversations/") and path.endswith("/shares"):
        return _json(route, [{
            "share_id": 77, "sanitized": False, "created_at": "2026-07-01T09:00:00+00:00",
            "expires_at": "2026-07-31T09:00:00+00:00", "revoked_at": None, "refreshed_at": None,
            "last_used_at": None, "invitees": [{"uid": "sato", "name": "佐藤", "accepted_at": None}]}])
    if method == "GET" and path.startswith("/conversations/"):
        cid_str = path.rsplit("/", 1)[-1]
        for detail in (_history, _cards, _plans, _methods, _answers):
            result = detail(route, cid_str)
            if result is not UNHANDLED:
                return result
        return _default_conversation(route)
    if method == "GET" and path == "/users/suggest":
        q = (query.get("q") or [""])[0].strip()
        state.records["users_suggest"].append(q)
        if not q:
            return _json(route, {"users": []})
        ql = q.lower()
        matched = [u for u in USERS_SUGGEST_POOL if ql in u["uid"].lower() or ql in u["display_name"]]
        return _json(route, {"users": matched})
    if method == "POST" and path.endswith("/shares") and path.startswith("/conversations/"):
        body = _post_json(request)
        state.records["share_create"].append(body)
        return _json(route, {"ok": True, "share_id": 77,
                             "url": "/share/conversations/share-token-101",
                             "expires_at": body.get("expires_at")})
    if method == "POST" and path.startswith("/conversation-shares/") and path.endswith("/extend"):
        state.records["share_extend"].append((path, _post_json(request)))
        return _json(route, {"ok": True, "share_id": 77, "expires_at": "2026-08-30T09:00:00+00:00"})
    return UNHANDLED


def search_and_ingest(state, route, request, method, path, query):
    if method == "GET" and path == "/scopes":
        return _json(route, SCOPES)
    if method == "GET" and path == "/ingest/workers":
        return _json(route, {"ocr_message": None})
    if method == "GET" and path == "/ingest/preview":
        return _json(route, {**PREVIEW, "path_rules": state.path_rules_saved})
    if method == "GET" and path == "/ingest/preview/graph":
        return _json(route, PREVIEW_GRAPH)
    if method == "GET" and path == "/admin/es/search":
        # S2: ヒットに由来（extraction_method）と照合差分（has_conflicts）を通す。
        q = (query.get("query") or [""])[0]
        state.records["es_search"].append(query)
        return _json(route, {"world": "w1", "query": q, "scope_paths": [], "hits": [
            {"doc_id": "4期/02_設計/01_基本設計/スキャン図面.pdf", "line": 3,
             "snippet": f"{q}: 画像から読み取った本文（精度は低め）。", "score": 2.1, "ext": ".pdf",
             "extraction_method": "markitdown_ocr", "confidence": 0.4},
            {"doc_id": "4期/02_設計/01_基本設計/旧料金表.xls", "line": 8,
             "snippet": f"{q}: 旧形式を変換して読み取った本文。", "score": 1.5, "ext": ".xls",
             "extraction_method": "ooxml", "confidence": 1.0, "has_conflicts": True},
        ] if q else []})
    if method == "GET" and path == "/fs/list":
        current = (query.get("path") or [""])[0]
        if current == "":
            return _json(route, {"path": "", "parent": None, "entries": [{"name": "c", "path": "/mnt/c"}]})
        if current == "/mnt/c":
            return _json(route, {"path": "/mnt/c", "parent": None,
                                 "entries": [{"name": "ProjectA", "path": "/mnt/c/ProjectA"}]})
        return _json(route, {"path": "/mnt/c/ProjectA", "parent": "/mnt/c", "entries": []})
    if method == "GET" and path == "/worlds/w1/status":
        return _json(route, WORLD_STATUS_RESP)
    if method == "POST" and path == "/worlds/disk-estimate":
        return _json(route, {"state": "ready", "status": "ok", "files": 2, "lines": []})
    if method == "POST" and path == "/worlds/diff":
        body = _post_json(request)
        state.records["world_diff"].append(body)
        return _json(route, world_diff_response(body.get("path")))
    if method == "POST" and path == "/worlds":
        body = _post_json(request)
        state.records["world_register"].append(body)
        return _json(route, world_ingest_accepted_response(WORLD["world_id"]))
    if method == "GET" and path == "/worlds/w1/resolve-settings":
        return _json(route, {"ok": True, "world_id": "w1", "copy_paths": [], "path_aliases": {}, "name_rules": [],
                             "warnings": [], "changed": False, "refresh_started": False, "note": ""})
    if method == "PUT" and path == "/worlds/w1/resolve-settings":
        body = _post_json(request)
        state.records["resolve_settings_put"].append(body)
        return _json(route, {"ok": True, "world_id": "w1", "copy_paths": body.get("copy_paths", []),
                             "path_aliases": body.get("path_aliases", {}), "name_rules": body.get("name_rules", []),
                             "warnings": [f"COPY の取り込み元の場所「{p}」は資料フォルダの中に見つかりません"
                                          for p in body.get("copy_paths", [])],
                             "changed": True, "refresh_started": True,
                             "note": "保存しました。資料を取り込み直しています（時間がかかります）。"})
    if method == "GET" and path == "/admin/path-rules":
        state.records["path_rules_get"].append(query)
        return _json(route, {"world": "w1", "label": "4期更改", "rules": state.path_rules_saved, "removed_missing": 0,
                             "folders": PATH_RULES_FOLDERS})
    if method == "GET" and path == "/admin/path-rules/files":
        folder = (query.get("folder") or [""])[0]
        files = PATH_RULES_FILES.get(folder, [])
        return _json(route, {"folder": folder, "files": files, "truncated": False, "total": len(files),
                             "next_offset": None})
    if method == "PUT" and path == "/admin/path-rules":
        body = _post_json(request)
        state.records["path_rules_put"].append(body)
        state.path_rules_saved[:] = body.get("rules", [])
        return _json(route, {"world": "w1", "rules": state.path_rules_saved, "dropped_children": []})
    if method == "GET" and path == "/admin/build-marks":
        return _json(route, {"world": "w1", "marks": state.build_marks_saved, "layout_folders": []})
    if method == "PUT" and path == "/admin/build-marks":
        body = _post_json(request)
        state.records["build_marks_put"].append(body)
        state.build_marks_saved[:] = body.get("marks", [])
        return _json(route, {"world": "w1", "marks": state.build_marks_saved, "layout_folders": []})
    if method == "POST" and path == "/worlds/w1/refresh":
        state.records["world_refresh"].append(True)
        return _json(route, world_ingest_accepted_response("w1"))
    return UNHANDLED


def turns(state, route, request, method, path, query):
    if method == "POST" and path == "/chat/turns":
        # 背景実行（覗き窓方式・docs/proposals/2026-07-03-チャット背景実行.md）: 送信の既定フロー。
        # turn_id は固定値（"turn-101"）＝個別テストが `**/chat/turns/*/stream**` のような
        # ワイルドカードで上書きする際も値を知る必要がない。
        body = _post_json(request)
        state.records["turn_starts"].append(body)
        # SC-6e: 実サーバ（sherpa/routers/chat.py::_validate_tools_availability・
        # chat_turns_start）と同じ「明示 ON かつ不達」の 422 をここでも再現する。これが無いと
        # クライアント側の「送信直前に不達かつONのキーを省略する」修正
        # （web/chat/inquiry.js::toolsForSend）が実際に 422 を防いでいることを e2e で検証できない。
        _tools_body = body.get("tools") or {}
        _unavail_explicit = [k for k in ("grep", "fulltext", "graph")
                             if _tools_body.get(k) is True and not state.tools_availability_resp.get(k, True)]
        if _unavail_explicit:
            return _json(route, {"detail": f"検索経路 {', '.join(_unavail_explicit)} は現在利用できません"
                                          "（接続を確認してください）"}, status=422)
        return _json(route, {"turn_id": "turn-101", "conversation_id": body.get("conversation_id") or 101})
    if method == "GET" and re.match(r"^/chat/turns/[^/]+/stream$", path):
        state.records["turn_stream_urls"].append(request.url)
        # 呼び出し元が `stream_events=` で丸ごと上書き可（UIフィードバック・2026-07-03・AI回答のMarkdown表示
        # のテスト等で使う従来どおりの仕組み）。
        return _sse(route, state.stream_events if state.stream_events is not None else _DEFAULT_STREAM_EVENTS)
    if method == "POST" and re.match(r"^/chat/turns/[^/]+/stop$", path):
        state.records["turn_stops"].append(path)
        return _json(route, {"ok": True})
    if method == "GET" and path == "/chat/turns/running":
        # 既定は「実行中ターンなし」（トップバーのバッジは隠れたまま）。個別テストは
        # `page.route("**/chat/turns/running", ...)` で上書きする。
        return _json(route, CHAT_TURNS_RUNNING_EMPTY)
    return UNHANDLED
