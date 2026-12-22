from __future__ import annotations

from urllib.parse import parse_qs, urlparse

from mock_accounts import (
    accounts,
    board_and_audit,
    health_and_usage,
    workspace,
)
from mock_admin import (
    admin_settings,
)
from mock_chat import (
    CHAT_TURNS_RUNNING_EMPTY,
    CONVERSATIONS_LIST,
    CONVERSATIONS_MESSAGE_MATCH_SNIPPET,
    conversations,
    conversations_search_response,
    preferences,
    search_and_ingest,
    turns,
)
from mock_http import (
    UNHANDLED,
    _json,
    _multipart_filename,
    _post_json,
    _sse,
)
from mock_keys import (
    admin_keys,
    personal_keys,
)
from mock_settings import (
    _CHAT_EXAMPLES_DEFAULT,
    _CLOSED_CHAT_AGENTS,
    _CODEX_MODEL_PROVIDERS,
    _CONFIG_AGENT_LABELS,
    CONFIG_RESP,
    HEALTH_SUMMARY_RESP,
    SETTINGS_RESP,
    SYSTEM_SETTINGS_VIEW,
    _default_model_catalog,
    _recompute_construct_id,
)
from mock_state import (
    MockState,
)
from mock_traces import (
    _DEFAULT_STREAM_EVENTS,
    ANSWER_TRACE,
    IMPACT_ANSWER,
    PLAN_ANSWER,
    PLAN_TRACE,
    V2_BLOCKED_ANSWER,
    V2_BUCKET_DISMANTLE_PRESERVES_ARRIVAL_ORDER_TRACE,
    V2_BUCKET_REPARENT_ORDER_A_TRACE,
    V2_BUCKET_REPARENT_ORDER_B_TRACE,
    V2_BUCKET_REPARENT_ORDER_C_TRACE,
    V2_BUCKET_SURVIVES_SUBAGENT_LANE_INTERLEAVED_TRACE,
    V2_BUCKET_SURVIVING_FRAME_REPOSITIONS_ON_DETACH_TRACE,
    V2_BUDGET_ANSWER,
    V2_CODEX_OLLAMA_ANSWER,
    V2_CONTENT_FILTERED_ANSWER,
    V2_LANE_ANSWER,
    V2_LANE_TRACE,
    V2_NOSUB_ANSWER,
    V2_NOSUB_TRACE,
    V2_NOUSAGE_ANSWER,
    V2_PARENT_ID_OUT_OF_ORDER_TRACE,
    V2_PARENT_ID_TRACE,
    V2_REFUSAL_ANSWER,
    V2_TOOLS_LIMIT_ANSWER,
    V2_TRUNCATED_ANSWER,
    V2_UNKNOWN_STOP_REASON_ANSWER,
    V2_UNKNOWN_STOP_REASON_TRACE,
)
from mock_usage import (
    _HEALTH_COMPONENTS_DEFAULT,
    USAGE_STATS_DEFAULT,
)
from mock_users import (
    ANNOUNCEMENTS,
    AUDIT_ROWS,
    USER_ADMIN,
    USER_MEMBER,
    USERS,
    USERS_SUGGEST_POOL,
    WORKSPACE_FILES,
    _ann_status,
    _filtered_audit_rows,
    auth_me_response,
    workspace_delete_response,
    workspace_upload_response,
)
from mock_validation import (
    _AGENTIC_BUDGET_INT_BOUNDS,
    _CHAT_MAX_TURNS_INT_BOUNDS,
    _DEPTH_BASE_CODEX_REASONING_LEVELS,
    _DEPTH_BASE_INT_BOUNDS,
    _OPENAI_AUTH_HEADERS,
    _OPENAI_ENDPOINT_KINDS,
    _mock_infer_openai_endpoint_kind,
    _mock_normalize_codex_reasoning,
    _mock_openai_endpoint_pending,
    _mock_validate_agentic_budget,
    _mock_validate_chat_max_turns,
    _mock_validate_depth_base,
    _mock_validate_depth_base_int,
    _mock_validate_openai_base_url,
    _mock_validate_openai_endpoint_cross,
    _mock_validate_openai_endpoint_fields,
)
from mock_worlds import (
    _FAILURE_REASON_CATALOG_MOCK,
    _PARTIAL_EXTRACTION_ADVICE_MOCK,
    PATH_RULES_FILES,
    PATH_RULES_FOLDERS,
    PREVIEW,
    PREVIEW_GRAPH,
    SCOPES,
    WORLD,
    WORLD_OPTIONS_RESP,
    WORLD_STATUS_RESP,
    world_diff_response,
    world_ingest_accepted_response,
)

_ROUTES = (
    health_and_usage,
    admin_settings,
    accounts,
    board_and_audit,
    workspace,
    preferences,
    conversations,
    search_and_ingest,
    turns,
    admin_keys,
    personal_keys,
)


def install_api_mocks(page, *, auth_status: int = 200, user: dict | None = None,
                      login_status: int = 200,
                      health_components: list | None = None, usage_stats: dict | None = None,
                      system_settings: dict | None = None, settings: dict | None = None,
                      stream_events: list | None = None, extra_users: list | None = None,
                      tools_availability: dict | None = None, notifications: list | None = None,
                      world_options: dict | None = None, path_rules: list | None = None):
    state = MockState(
        auth_status=auth_status,
        user=user,
        login_status=login_status,
        health_components=health_components,
        usage_stats=usage_stats,
        system_settings=system_settings,
        settings=settings,
        stream_events=stream_events,
        extra_users=extra_users,
        tools_availability=tools_availability,
        notifications=notifications,
        world_options=world_options,
        path_rules=path_rules,
    )

    def handler(route):
        request = route.request
        parsed = urlparse(request.url)
        path = parsed.path
        method = request.method.upper()
        query = parse_qs(parsed.query)
        for respond in _ROUTES:
            result = respond(state, route, request, method, path, query)
            if result is not UNHANDLED:
                return result
        route.continue_()

    page.route("**/*", handler)
    return state.records


# S3（mock 契約ドリフト対策）: 機械可読レジストリ。`handler()` が明示的に応答する (method, path) の
# 一覧（path は FastAPI ルート表記＝OpenAPI と同じ `{param}` テンプレート）。
# `tests/api/test_mock_api_contract.py` がこれを実ルート表と突合し、実 API に無いルートを
# 偽装したままにしていないかを検査する（旧ルート撤去・改名の検知）。
MOCKED: list[tuple[str, str]] = [
    ("GET", "/auth/me"),
    ("GET", "/update-wait"),
    ("GET", "/health/summary"),
    ("GET", "/admin/health"),
    ("GET", "/admin/ops/background"),
    ("GET", "/admin/usage/stats"),
    ("GET", "/admin/usage/export"),
    ("GET", "/admin/log-status"),
    ("GET", "/admin/settings"),
    ("PUT", "/admin/settings"),
    ("POST", "/admin/settings/openai-endpoint-test"),
    ("POST", "/admin/settings/ollama-test"),
    ("POST", "/auth/login"),
    ("POST", "/auth/logout"),
    ("GET", "/admin/users"),
    ("POST", "/admin/users"),
    ("PATCH", "/admin/users/{uid}"),
    ("GET", "/notifications"),
    ("GET", "/announcements"),
    ("POST", "/admin/announcements"),
    ("PATCH", "/admin/announcements/{id}"),
    ("GET", "/admin/audit"),
    ("GET", "/admin/audit/export"),
    ("GET", "/workspace/files"),
    ("POST", "/workspace/files"),
    ("DELETE", "/workspace/files/{file_id}"),
    ("GET", "/documents/download"),
    ("GET", "/workspace/files/{file_id}/download"),
    ("GET", "/worlds"),
    ("GET", "/world-options"),
    ("GET", "/config"),
    ("GET", "/settings"),
    ("PUT", "/settings"),
    ("GET", "/conversations"),
    ("GET", "/conversations/{cid}"),
    ("GET", "/users/suggest"),
    ("POST", "/conversations/{cid}/shares"),
    ("GET", "/conversations/{cid}/shares"),
    ("POST", "/conversation-shares/{share_id}/extend"),
    ("GET", "/scopes"),
    ("GET", "/ingest/workers"),
    ("GET", "/ingest/preview"),
    ("GET", "/ingest/preview/graph"),
    ("GET", "/admin/es/search"),
    ("GET", "/fs/list"),
    ("GET", "/worlds/{wid}/status"),
    ("POST", "/worlds/disk-estimate"),
    ("POST", "/worlds/diff"),
    ("POST", "/worlds"),
    ("POST", "/worlds/{wid}/refresh"),
    ("GET", "/admin/path-rules"),
    ("GET", "/admin/path-rules/files"),
    ("PUT", "/admin/path-rules"),
    ("GET", "/admin/build-marks"),
    ("PUT", "/admin/build-marks"),
    ("GET", "/worlds/{wid}/resolve-settings"),
    ("PUT", "/worlds/{wid}/resolve-settings"),
    ("GET", "/chat/extensions"),
    ("POST", "/chat/turns"),
    ("GET", "/chat/turns/{turn_id}/stream"),
    ("POST", "/chat/turns/{turn_id}/stop"),
    ("GET", "/chat/turns/running"),
    # 外部連携 API キー（管理者/利用者）。
    ("POST", "/ext/v1/admin/keys/impact"),
    ("POST", "/ext/v1/admin/keys"),
    ("GET", "/ext/v1/admin/keys"),
    ("DELETE", "/ext/v1/admin/keys/{key_id}"),
    ("POST", "/ext/v1/admin/keys/recover"),
    ("POST", "/ext/v1/keys"),
    ("GET", "/ext/v1/keys"),
    ("DELETE", "/ext/v1/keys/{key_id}"),
    ("POST", "/ext/v1/keys/recover"),
]
