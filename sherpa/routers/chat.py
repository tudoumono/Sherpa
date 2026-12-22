"""チャット系エンドポイント。`chat_router` は `GET /chat/methods`・`GET /chat/tools-availability`・`POST /chat/turns`・`GET /chat/turns/{turn_id}/stream`・`GET /chat/turns/running`・`POST /chat/turns/{turn_id}/stop` などのルート。
背景実行の本体（`_turn_run_fn`・`_persist_turn_crash`）は `sherpa/chat_run.py`。
`sherpa.api` を import しない。
設計: docs/design/chat.md「1ターンの流れ」
"""
from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StrictBool, field_validator
from starlette.concurrency import run_in_threadpool

from sherpa import agentic_search, answer_kinds, chat_extensions, chat_methods, chat_run, chat_turns, llm, scope_sel, store
from sherpa import tools_pref as tools_pref_mod
from sherpa.agents import get_provider
from sherpa.providers.codex.sandbox import _codex_sandbox_enabled
from sherpa.chat_router import extract_slash_lens as _extract_slash_lens
from sherpa.chat_service import NO_SCOPE_MESSAGE, _ensure_conversation
from sherpa.providers.base import PERSONAL_ONLY_REFUSED
from sherpa.deps import _WorldField, _current_user, _resolve_world, validated_scope
from sherpa.api_models import conv as api_models_conv
from sherpa.update_wait import ensure_accepting

# router に tags を持たせない（各デコレータの tags と二重になりルート表 golden が一致しなくなる）。
chat_router = APIRouter()


class ChatReq(BaseModel):
    message: str
    extension: chat_extensions.ExtensionChoice | None = None
    method_id: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    world: str | None = _WorldField
    candidate: str | None = Field(default=None, min_length=1, max_length=64)
    conversation_id: int | None = None
    # 検索の対象。`scope_all`＝共有資料の全体（明示の値だけ）・`scope_paths`＝選んだフォルダだけ（`scope_all` と併用不可）・どちらも無い＝共有資料を見ない（`personal` も無ければ 422）。
    scope_paths: list[str] = Field(default_factory=list)
    scope_all: bool = False
    # 探す対象。既定 both＝フィルタなし。
    layer: Literal["docs", "code", "both"] = "both"
    # 調べ方の明示指定。既定 None（省略）＝自動。画面は investigate（調べる）と author（作る）だけを送る。
    # impact・troubleshoot・qa は外部や古い画面の互換で受理する。"auto" は受理しない。
    lens: Literal[answer_kinds.REQUEST_LENSES] | None = None
    # 資料を中心に調べる指定（investigate のときだけ効く）。範囲（scope_paths）とは別。
    doc_focus: bool = False
    # 調べる深さ。既定 "standard"。
    reasoning: Literal["low", "medium", "high", "xhigh"] | None = None
    depth_profile: Literal["quick", "standard", "deep", "max"] = "standard"
    personal: bool = False  # 個人ファイル参照トグル（既定OFF）。
    # Codex の Web 検索をこのチャットで希望するか（既定OFF）。管理者許可と、頭脳が Codex であることが揃わなければサーバ側で常に無効化される（`sherpa/providers/codex/sandbox.py::_web_search_disabled_value` が唯一の判定点）。
    web_search: bool = False
    # 検索経路トグル。既定/省略/null は全 ON。対象は grep/fulltext（ES・全文＋ベクトル）/graph の 3 経路のみ（list_docs/read_around/ask_user は常時ON）で、3 つとも false は 422。
    # キーを `Literal["grep","fulltext","graph"]`・値を `StrictBool` にする（素の `dict[str, bool]` は非 bool 値を静かに bool へ変換するため）。未知キーも型で 422 になる。
    tools: dict[Literal["grep", "fulltext", "graph"], StrictBool] | None = None
    # 利用者が実際に切り替えた軸（画面のチップ操作履歴）。会話メタ（`answer.scope.tools_explicit`）へそのまま残す復元専用の記録で、実行にも 422 判定にも使わない。省略（`None`）は記録なし。
    tools_explicit: list[Literal["grep", "fulltext", "graph"]] | None = None

    @field_validator("tools")
    @classmethod
    def _v_tools(cls, v):
        # 欠落キーを埋めずに生の dict をそのまま保持する（`normalize_tools_pref` は構造検証だけに使い戻り値は捨てる）。埋めると「明示的に true」が失われ、可用性 422 判定（`unavailable_explicit_tools`）が省略キーまで誤検知する。
        if v is not None:
            tools_pref_mod.normalize_tools_pref(v)
        return v


def _check_chat_write(user: dict, conversation_id: int | None) -> None:
    """チャット書き込み権限チェック。受領共有への追記・他人会話へのアクセスを 403/404 で拒否する。"""
    if conversation_id is None:
        return  # 新規会話は常に許可する。
    # まず読める会話か確認する（他人の ID 直アクセスは None）。
    conv_data = store.get_conversation_for_read(user["uid"], conversation_id)
    if not conv_data:
        # 存在するが別人の会話、または削除済み。
        raise HTTPException(404, "会話が見つかりません")
    if conv_data.get("share_status") == "unavailable":
        raise HTTPException(403, "この共有は利用できません（期限切れ・取消済み）")
    # received_share への追記は拒否する。
    if conv_data["conversation"].get("origin") == "received_share":
        raise HTTPException(403, "共有された会話への追記はできません（読み取り専用）")
    # own でも所有者以外は書き込み不可。
    if not store.owns_conversation(user["uid"], conversation_id):
        raise HTTPException(403, "この会話への書き込み権限がありません")


def _validate_tools_availability(tools: dict | None, availability: dict | None = None) -> None:
    """検索経路トグルで明示的に ON 指定したツールが実接続で到達不可なら 422（ツール名つき）にする。省略/False のキーは対象外。各エンドポイントの `if knowledge:` 分岐内（response 作成前）で呼ぶ。
    `availability`（省略可）: 呼び出し元がターン先頭で 1 回だけ計算した snapshot。この判定と実行本体へ同じ snapshot を渡し、受付時と実行時で可用性の判定が食い違わないようにする。
    """
    bad = agentic_search.unavailable_explicit_tools(tools, availability=availability)
    if bad:
        raise HTTPException(
            422, f"検索経路 {', '.join(bad)} は現在利用できません（接続を確認してください）")


def _prepare_agentic_snapshot(uid: str, web_search: bool, personal_only: bool = False, *, method_id=None, role=None, tools=None):
    """`/chat/turns` の準備手順。
    ① ユーザ設定を一度だけ読み、同一のスナップショットから Provider（Codex）を一度だけ組み立てる。
    ② `_agentic_target_check`（接続先の I/O-free allowlist 検証）→ `tool_availability`（ES/Neo4j への実接続チェック）の順で呼ぶ（不許可の接続先へ通信する前に拒否するため）。
    返り値 `(provider, settings, sys_settings, tools_availability)`。settings・sys_settings・tools_availability は依頼の中身（`chat_run.turn_request`）へ渡す。provider は実行へ渡さない（実行の側が同じ設定から作り直す）。
    個人ワークスペースだけ（`personal_only`）のターンは Web 検索を止め、可用性確認を行わず `tools_availability` は `None`。
    `store.get_settings` の失敗は捕捉せず伝播させる（500 で停止）。
    `_agentic_target_check` が `llm.PreflightRejected`（`SsrfBlocked` を含む）を送出した場合は捕捉し、固定文言の `HTTPException(422)` に変換する（例外の生文言は応答に含めない）。それ以外の例外は伝播して 500 のままにする。
    """
    settings = store.get_settings(uid)
    # `stream_message` と同じ上書き（実行時にも同じ値で冪等に上書きされる）。
    settings = {**settings, "codex_web_search": bool(web_search) and not personal_only}
    sys_settings = store._read_system_settings_fresh()
    method_id = method_id or chat_methods.default_token(sys_settings, settings)
    if method_id:
        settings, sys_settings = chat_methods.resolve(sys_settings, settings, role, method_id, personal_only, uid)
    else:
        chat_methods.check_local_destination(settings, sys_settings)
    provider = get_provider(settings, system_settings=sys_settings)
    if method_id and not chat_methods.matches_provider(provider, settings, sys_settings):
        raise HTTPException(409, "選択した調べ方で回答できません。設定を管理者に確認してください。")
    try:
        provider._agentic_target_check()
    except llm.PreflightRejected:
        raise HTTPException(422, "資料参照の接続先が許可されていません（設定画面で確認してください）")
    tools_availability = None
    if not personal_only:
        tools_availability = agentic_search.tool_availability(tools=tools) if tools else agentic_search.tool_availability()
    return provider, settings, sys_settings, tools_availability


@chat_router.get("/chat/extensions", tags=["チャット"])
def chat_extension_options(request: Request):
    _current_user(request)
    return chat_extensions.panels()


@chat_router.get("/chat/methods", tags=["チャット"])
def chat_method_options(request: Request):
    user = _current_user(request)
    return chat_methods.options(store._read_system_settings_fresh(), user["role"], store.get_settings(user["uid"]))


@chat_router.get("/chat/tools-availability", tags=["チャット"])
def chat_tools_availability(request: Request):
    """検索経路 3 種（grep／全文・ベクトル(ES)／グラフ）が実際に接続できるかを返す（ログイン必須・world/会話に依存しない）。"""
    _current_user(request)
    return agentic_search.tool_availability()


@chat_router.post("/chat/turns", tags=["チャット"], response_model=api_models_conv.ChatTurnStartResponse)
def chat_turns_start(req: ChatReq, request: Request):
    """チャットターンをバックグラウンドで開始する（画面遷移しても止まらない）。
    返り値 `{turn_id, conversation_id}` の `turn_id` で `GET /chat/turns/{turn_id}/stream` を購読する（途中からでも続きから追従できる）。同時実行数の上限（既定は 1 ユーザー 2・全体 8・管理画面の「同時実行の上限」で変更可）を超えると 429 を返し、そのとき会話は作られない。回答を作る処理（回答のワーカー）が動いていなければ 503 を返し、そのときも会話は作られない。
    """
    u = _current_user(request)
    from sherpa.publication import answers

    _check_chat_write(u, req.conversation_id)
    if req.extension:
        if req.personal or req.candidate or not (req.scope_paths or req.scope_all):
            raise HTTPException(422, "追加機能には公開中の共有資料だけを選んでください。")
        if _extract_slash_lens(req.message)[0]:
            raise HTTPException(422, "追加機能ではスラッシュによる操作の変更はできません。")
        try:
            chat_extensions.resolve(req.extension, req.lens)
        except chat_extensions.Unavailable as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, "追加機能の入力を確認してください。") from exc
    w = _resolve_world(req.world)
    if req.candidate is None:
        return _start_question(req, u, w)
    if u.get("role") != "admin":
        raise HTTPException(403, "検証は管理者専用です。")
    if (req.personal or req.conversation_id is not None or not req.scope_all or req.scope_paths
            or req.web_search or req.lens == "author"):
        raise HTTPException(422, "検証では共有資料全体への新しい質問だけを受け付けます。")
    try:
        with answers.execution(w, req.candidate, u["uid"]):
            return _start_question(req, u, w)
    except answers.CandidateChanged as exc:
        raise HTTPException(409, str(exc)) from exc


def _start_question(req, u, w):
    uid = u["uid"]
    # 範囲の指定があるときだけ実在 world＋scope を検証する（開始前に弾く）。指定が無ければ空（未選択）のまま個人ワークスペースだけで進める。
    scope = (validated_scope(w, req.scope_paths, req.scope_all)
             if (req.scope_all or req.scope_paths) else scope_sel.from_wire([], False))
    personal_only = scope_sel.is_none(scope)
    if personal_only and not req.personal:  # 範囲も個人ワークスペースも無い＝Codex を起動せず、モデルへ何も送らない
        raise HTTPException(422, NO_SCOPE_MESSAGE)
    if personal_only and not _codex_sandbox_enabled():  # シェルから資料フォルダや他の利用者のファイルを読めるため拒否する
        raise HTTPException(422, PERSONAL_ONLY_REFUSED)
    ensure_accepting()
    # settings を一度だけ読み、Provider を同じスナップショットから準備する。接続先検証→可用性チェックの順で行い、受付（422判定）と背景実行本体へ同じ settings/snapshot を渡す。
    _provider, settings, sys_settings, tools_availability = _prepare_agentic_snapshot(
        uid, req.web_search, personal_only, tools=req.tools, **({"method_id": req.method_id, "role": u["role"]} if req.method_id else {}))
    if not req.method_id and u.get("role") != "admin" and (sys_settings or {}).get("ai_registry"):
        chat_methods.check_default(sys_settings, settings, personal_only, uid)
    if not personal_only:
        _validate_tools_availability(req.tools, availability=tools_availability)  # 明示ON指定の不達ツールは 422（ツール名つき）。

    def _make_conversation() -> int:
        # `chat_turns.start_turn` が枠を予約した後・lock の外で呼ぶ（DB I/O をロック保持中に行わない）。会話タイトルはスラッシュ接頭辞を除去した後の本文から作る。
        if req.candidate:
            from sherpa.publication.answers import create_validation
            return create_validation(uid, w, req.candidate)
        _, title_message = _extract_slash_lens(req.message)
        return _ensure_conversation(req.conversation_id, title_message, w, uid)

    # 実行へは依頼の中身（JSON にして戻した辞書・鍵の欄なし）を表に置いて渡す。頭脳（`provider`）は受付の確かめにだけ使い、実行の側で作り直す。
    turn_req = chat_run.turn_request(req.message, w, uid, scope, req.personal,
                                     layer=req.layer, lens=req.lens, web_search=req.web_search,
                                     doc_focus=req.doc_focus, reasoning=req.reasoning,
                                     depth_profile=req.depth_profile, tools=req.tools,
                                     tools_explicit=req.tools_explicit,
                                     tools_availability=tools_availability,
                                     settings=settings, sys_settings=sys_settings)
    if req.extension:
        turn_req["extension"] = req.extension.model_dump()
    if req.candidate:
        turn_req["candidate"] = req.candidate
    try:
        # `known_conversation_id`: リクエストが既存会話への継続（`req.conversation_id` 明示）のときだけ渡す。新規会話（None）は会話単位の排他判定の対象外。
        rec = chat_turns.start_turn(uid=uid, conversation_factory=_make_conversation,
                                    request=turn_req,
                                    known_conversation_id=req.conversation_id,
                                    scope_paths=[] if scope_sel.is_all(scope) else scope,
                                    scope_all=scope_sel.is_all(scope))
    except chat_turns.ConversationGoneError:
        raise HTTPException(404, "会話が見つかりません")
    except chat_turns.NoAnswerWorkerError:
        raise HTTPException(503, "回答を作る処理が動いていないため、受け付けられませんでした。しばらくしてからもう一度お試しください。"
                                 "続くときは管理者に連絡してください。")
    except chat_turns.TurnLimitError as e:
        if e.scope == "conversation":
            raise HTTPException(429, "この会話の別の回答を実行中です。終わってからもう一度お試しください。")
        raise HTTPException(429, "実行中の回答が終わってからもう一度お試しください。")
    return {"turn_id": rec.turn_id, "conversation_id": rec.conversation_id}


@chat_router.get("/chat/turns/{turn_id}/stream", tags=["チャット"])
def chat_turns_stream(turn_id: str, request: Request, cursor: int = Query(0, ge=0)):
    """ターンの思考イベントを cursor から replay→追従する SSE。切断は購読解除にすぎず、ターンはサーバ側で続く。完了済みターンへの購読は残イベントを replay して終了する。所有者以外・存在しない turn_id は 404（存在有無を教えない）。"""
    u = _current_user(request)
    gen = chat_turns.iter_sse(turn_id, u["uid"], cursor)
    if gen is None:
        raise HTTPException(404, "ターンが見つかりません")
    return StreamingResponse(gen, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@chat_router.get("/chat/turns/running", tags=["チャット"], response_model=api_models_conv.ChatTurnsRunningResponse)
def chat_turns_running(request: Request, all: bool = Query(False)):
    """現在ユーザーが実行中（未完了）のターン一覧。トップバーの「回答作成中」表示と、会話を開いたときの自動再購読に使う。
    `all=true` は管理者専用（それ以外は 403）で、全員分を `uid` 付きで返す（既定は本人分のみ・`uid` は null）。固まったターンを管理者が `/chat/turns/{turn_id}/stop` で解放するために使う。
    """
    u = _current_user(request)
    if all and u.get("role") != "admin":
        raise HTTPException(403, "管理者のみ")
    recs = chat_turns.list_running(u["uid"], all_users=all)
    return {"turns": [{"turn_id": r.turn_id, "conversation_id": r.conversation_id,
                       "started_at": r.started_at.isoformat(),
                       **({"uid": r.uid} if all else {"scope_paths": r.scope_paths, "scope_all": r.scope_all})}
                      for r in recs]}


@chat_router.post("/chat/turns/{turn_id}/stop", tags=["チャット"], response_model=api_models_conv.ChatTurnStopResponse)
def chat_turns_stop(turn_id: str, request: Request):
    """実行中ターンを停止する（本人のターン・管理者は全員のターン）。停止までに頭脳が停止の終端（途中までの回答）を返していればその assistant メッセージを保存し、返していなければ保存しない。どちらも監査には `chat.turn` として `stopped: true` 付きで記録する。存在しない/他人/完了済みはすべて `{"ok": false}`。"""
    u = _current_user(request)
    return {"ok": chat_turns.stop_turn(turn_id, u["uid"], is_admin=u.get("role") == "admin")}


# 回答ごとの利用者フィードバック。

# 本文サイズ上限（バイト）。FastAPI の自動 `Body()` パース（本文全体をバッファしてから検証する）より前に、チャンク読みで打ち切る（`routers/audit_usage.py::_read_capped_json_body` と同じ）。
_FEEDBACK_BODY_MAX_BYTES = 65_536  # 64KiB。
_FEEDBACK_TAGS_MAX = 4
_FEEDBACK_BODY_PARSE_ERROR_MSG = "リクエスト本文が解析できません（UTF-8 の JSON オブジェクトのみ受理します）"


async def _read_capped_feedback_body(request: Request) -> dict:
    """本文をチャンク読みで `_FEEDBACK_BODY_MAX_BYTES` まで読み、UTF-8 の JSON オブジェクトとして解析する。"""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > _FEEDBACK_BODY_MAX_BYTES:
            raise HTTPException(
                413, f"リクエスト本文が上限（{_FEEDBACK_BODY_MAX_BYTES // 1024}KiB）を超えています")
        chunks.append(chunk)
    raw = b"".join(chunks)
    try:
        text = raw.decode("utf-8")
        data = json.loads(text) if text else {}
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise HTTPException(400, _FEEDBACK_BODY_PARSE_ERROR_MSG)
    if not isinstance(data, dict):
        raise HTTPException(400, _FEEDBACK_BODY_PARSE_ERROR_MSG)
    return data


_FEEDBACK_REQUEST_BODY_SCHEMA = {
    "type": "object",
    "required": ["rating"],
    "properties": {
        "rating": {"type": "string", "enum": ["up", "down"]},
        "tags": {
            "type": ["array", "null"],
            "items": {"type": "string", "enum": list(store.MESSAGE_FEEDBACK_TAGS)},
            "maxItems": _FEEDBACK_TAGS_MAX,
            "description": "定型タグ。重複は自動的にまとめる。省略/null は空配列扱い。",
        },
        "comment": {
            "type": ["string", "null"],
            "description": (f"一言（任意）。前後の空白を除いて"
                            f"{store.MESSAGE_FEEDBACK_COMMENT_MAX_LEN}字を超える場合は拒否する。"),
        },
    },
}


@chat_router.post(
    "/chat/{conversation_id}/messages/{message_id}/feedback", tags=["チャット"],
    openapi_extra={"requestBody": {"required": True, "content": {"application/json": {
        "schema": _FEEDBACK_REQUEST_BODY_SCHEMA}}}},
    responses={
        400: {"description": "リクエスト本文が解析できません"},
        403: {"description": "共有された会話にはフィードバックを送信できません"},
        404: {"description": "会話またはメッセージが見つかりません"},
        413: {"description": "リクエスト本文がサイズ上限を超えています"},
        422: {"description": "rating・タグ・一言のいずれかが不正です（送信値は反射しません）"},
    },
)
async def chat_message_feedback(conversation_id: int, message_id: int, request: Request):
    """回答ごとの利用者フィードバック（👍/👎＋定型タグ＋任意の一言）を投稿する。会話の所有者のみ投稿できる（共有された会話の閲覧者は 403）。同じ利用者が同じメッセージへ再送すると上書きする（1 利用者×1 メッセージにつき最新 1 件）。タグは重複をまとめたうえで最大 4 件。入力不正の 422 は固定文言のみで、送信値は反射しない。
    """
    u = await run_in_threadpool(_current_user, request)

    body = await _read_capped_feedback_body(request)
    rating = body.get("rating")
    if rating not in ("up", "down"):
        raise HTTPException(422, "rating は up/down のいずれかで指定してください")
    tags_in = body.get("tags")
    if tags_in is None:
        tags_in = []
    if not isinstance(tags_in, list) or not all(isinstance(t, str) for t in tags_in):
        raise HTTPException(422, "タグは文字列の配列で指定してください")
    if any(t not in store.MESSAGE_FEEDBACK_TAGS for t in tags_in):
        raise HTTPException(422, "タグが不正です")
    tags = sorted(dict.fromkeys(tags_in))  # 重複をまとめる（保存・集計とも一意にする）。
    if len(tags) > _FEEDBACK_TAGS_MAX:
        raise HTTPException(422, f"タグは{_FEEDBACK_TAGS_MAX}件以内にしてください")
    comment_in = body.get("comment")
    if comment_in is not None and not isinstance(comment_in, str):
        raise HTTPException(422, "一言は文字列で指定してください")
    comment = (comment_in or "").strip() or None
    if comment and len(comment) > store.MESSAGE_FEEDBACK_COMMENT_MAX_LEN:
        raise HTTPException(422, f"一言は{store.MESSAGE_FEEDBACK_COMMENT_MAX_LEN}文字以内にしてください")

    def _persist() -> dict:
        if not store.owns_conversation(u["uid"], conversation_id):
            conv = store.get_conversation_for_read(u["uid"], conversation_id)
            if conv and conv["conversation"].get("origin") == "received_share":
                raise HTTPException(403, "共有された会話にはフィードバックを送信できません")
            raise HTTPException(404, "会話が見つかりません")
        if not store.owns_assistant_message(u["uid"], conversation_id, message_id):
            raise HTTPException(404, "メッセージが見つかりません")
        return store.upsert_message_feedback(message_id, u["uid"], rating, tags, comment)

    fb = await run_in_threadpool(_persist)
    return {"ok": True, "message_id": message_id, "rating": fb["rating"],
           "tags": fb["tags"], "comment": fb["comment"]}
