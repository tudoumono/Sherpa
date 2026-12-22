"""システム系の追加エンドポイントの出力の固定のケース（`_system_extras_golden` が流す）。

ケースは `{settings, user, requests, faults, ...}`。`requests` は `[メソッド, パス, 本文]` の列で、同じ外の世界の中で順に送る。
`faults` は「偽物の名前 → 失敗の種類」（`raise`・`conflict`・`order`・`client_op`・`disallowed`・`quota`・`none`＝store の偽物が None を返す）。
値はすべて架空のもの（鍵は本物の形にしない）。
"""
from __future__ import annotations

from _system_extras_golden import ADMIN, MEMBER

_KEY = "test-central-key-not-real"
_UUID = "123E4567-E89B-12D3-A456-426614174000"

FULL = {
    "arms_enabled": ["ooxml", "pdf_text"], "legacy_backend": "office_com", "rag_llm_render": "on", "ocr_enabled": True,
    "vlm": {"provider": "ollama", "model": "vision-model-a"}, "ollama_allowlist": ["192.0.2.5:11434"],
    "webhook_allowlist": ["hooks.example.test:443"], "codex_session_retention_days": 0, "cloud_provider": "openai",
    "personal_api_keys_allowed": True, "web_search_allowed": True, "user_api_keys_allowed": True,
    "user_api_keys_daily_quota_default": 500,
    "codex_default_model_provider": "openai", "openai_api_key": _KEY, "ollama_url": "http://192.0.2.5:11434",
    "ollama_embed_url": "http://192.0.2.6:11434", "openai_endpoint_kind": "azure",
    "openai_base_url": "https://example-res.openai.azure.com/openai/v1", "openai_auth_header": "api-key",
    "openai_api_version": "2024-10-21",
    "model_catalog": {"openai": {"chat": {"allowed": ["model-x", "model-y"], "default": "model-y"}},
                      "ollama": {"chat": {"allowed": ["model-a", "model-b"], "default": "model-a"}}},
    "depth_base_grep_max_hits": 50, "depth_base_read_window": 80, "depth_base_codex_reasoning": "high",
    "embed_parallel": 8, "embed_dim": 1024, "embed_provider": "ollama", "embed_request_timeout_s": 120,
    "embed_batch_size": 20, "max_review_rounds": 5, "codex_worker_model": "worker-model-a", "codex_mode": "plain",
    "chat_max_turns_per_user": 3, "chat_max_turns_global": 10, "agentic_budget_per_result": 65536,
    "workspace_max_bytes": 2 * 1024 * 1024, "workspace_ttl_days": 30,
    "chat_examples": {"enabled": True, "items": ["架空の例文その一", "架空の例文その二"]},
}

# PUT の鍵ごとの [正しい値, [不正な値…]]（並びは PUT の検証の順）。
PUT_VALUES = {
    "arms_enabled": [["ooxml", " pdf_text ", "ooxml", ""], [["nope"], "ooxml", [1]]],
    "legacy_backend": ["office_com", ["bogus", 5, "libreoffice"]],
    "rag_llm_render": [" ON ", ["maybe", 3]],
    "vlm": [{"provider": "openai", "model": " vision-b ", "cloud_allowed": True},
            [{"x": 1}, {"provider": "bad"}, {"model": " "}, {"cloud_allowed": "yes"}, "str"]],
    "ollama_allowlist": [["192.0.2.5:11434", "[::1]:11434", "192.0.2.5:11434"],
                         [["http://x:1"], ["a@b:1"], [5], "x", ["host:notaport"]]],
    "webhook_allowlist": [["hooks.example.test:443", " hooks.example.test:443 "],
                          [["http://x:1"], ["a/b:1"], [5], "x", ["host:notaport"]]],
    "codex_session_retention_days": [0, [-1, "5", True]],
    "cloud_provider": [" OpenAI ", ["gemini", "bogus", 5]],
    "personal_api_keys_allowed": [True, ["yes"]],
    "web_search_allowed": [True, [1]],
    "user_api_keys_allowed": [False, ["no"]],
    "ocr_enabled": [True, ["on"]],
    "user_api_keys_daily_quota_default": [100, [0, "100"]],
    "codex_default_model_provider": ["openai", ["bogus"]],
    "depth_base_grep_max_hits": [50, [0]],
    "depth_base_read_window": [100, [5]],
    "depth_base_codex_reasoning": [" HIGH ", ["ultra", 3]],
    "embed_provider": ["ollama", ["bogus"]],
    "ollama_embed_url": ["http://192.0.2.6:11434", ["not a url"]],
    "embed_parallel": [4, [0]],
    "embed_dim": [1024, [10]],
    "embed_request_timeout_s": [30, [5]],
    "embed_batch_size": [10, [0]],
    "codex_mode": ["PLAIN", ["fancy", "", 5]],
    "chat_max_turns_per_user": [4, [0]],
    "chat_max_turns_global": [20, [100]],
    "agentic_budget_per_result": [4096, [10]],
    "workspace_max_bytes": [2097152, [1]],
    "workspace_ttl_days": [0, [-1]],
    "chat_examples": [{"enabled": True, "items": [" 架空の例 ", ""]},
                      ["x", {"enabled": "y"}, {"items": "x"}, {"items": ["a"] * 9}, {"items": [1]}]],
    "openai_api_key": [f" {_KEY} ", ["bad\nkey", 5, "\x01"]],
    "ollama_url": ["http://192.0.2.5:11434", ["not a url", 5, "http://u@h:1"]],
    "openai_endpoint_kind": ["Azure", ["bogus", 5]],
    "openai_base_url": ["https://example-res.openai.azure.com/openai/v1/", ["ftp://x", 5, "http://user@x.example"]],
    "openai_auth_header": ["API-KEY", ["token", 5]],
    "openai_api_version": [" 2024-10-21 ", [5]],
    "model_catalog": [{"openai": {"chat": {"allowed": ["a"], "default": "b"}}}, [{"bogus": {}}, {"openai": "x"}]],
}
# 本体の検証の関数を通る不正な値（pydantic の型の検査を抜けて、`admin_settings_put` の中で 422 になるもの）。並びは PUT の検証の順。
_ORDERED_INVALID = [
    ("arms_enabled", ["nope"]), ("legacy_backend", "bogus"), ("rag_llm_render", "maybe"), ("vlm", {"x": 1}),
    ("ollama_allowlist", ["http://x:1"]), ("webhook_allowlist", ["a/b:1"]), ("codex_session_retention_days", -1),
    ("cloud_provider", "bogus"), ("codex_default_model_provider", "bogus"),
    ("depth_base_codex_reasoning", "ultra"), ("embed_provider", "bogus"), ("ollama_embed_url", "not a url"),
    ("embed_dim", 10), ("embed_request_timeout_s", 5), ("embed_batch_size", 0),
    ("codex_mode", "fancy"), ("chat_examples", {"enabled": "y"}), ("openai_api_key", "bad\nkey"), ("ollama_url", "not a url"),
    ("openai_endpoint_kind", "bogus"), ("openai_base_url", "ftp://x"), ("openai_auth_header", "token"),
    ("model_catalog", {"bogus": {}}),
]


def _put(body, **kw) -> dict:
    return {"requests": [["PUT", "/admin/settings", body]], **kw}


def _get(**kw) -> dict:
    return {"requests": [["GET", "/admin/settings"]], **kw}


def _settings_cases() -> dict:
    c: dict = {
        "view_unset": _get(),
        "view_full": _get(settings=FULL, soffice="LibreOffice 7.6.4.1", office_com={"ok": True, "versions": {"excel": "16.0"}},
                          personal_keys_in_use=3, self_issued_active=2),
        "view_broken_base_url": _get(settings={"openai_base_url": 123, "codex_worker_model": "w"}),
        "view_broken_kind": _get(settings={"openai_endpoint_kind": ["x"]}),
        "view_azure_without_worker": _get(settings={"openai_endpoint_kind": "azure",
                                                     "openai_base_url": "https://example-res.openai.azure.com/openai/v1"}),
        "view_retired_provider": _get(settings={"cloud_provider": "gemini"}),
        "view_invalid_choices": _get(settings={"codex_default_model_provider": "bogus",
                                               "vlm": {"provider": "bogus"}, "codex_mode": "fancy"}),
        "view_out_of_range": _get(settings={"chat_max_turns_per_user": 99, "chat_max_turns_global": "x",
                                            "workspace_max_bytes": 1, "workspace_ttl_days": True,
                                            "codex_session_retention_days": -3, "max_review_rounds": 999,
                                            "agentic_budget_per_result": 1}),
        "view_retention_not_int": _get(settings={"codex_session_retention_days": "abc"}),
        "view_examples_hidden": _get(settings={"chat_examples": {"enabled": False, "items": []}}),
        "view_member_403": _get(user=MEMBER),
        "view_401": _get(user="401"),
        "view_settings_read_fails": _get(faults={"get_system_settings": "raise"}),
        "put_empty": _put({}),
        "put_unknown_key_ignored": _put({"not_a_setting": 1, "agentic_max_tools_per_turn": 3}),
        "put_retired_keys_ignored": _put({"codex_worker_model": "worker-a", "max_review_rounds": 5}),
        "put_all_valid": _put({k: v[0] for k, v in PUT_VALUES.items() if k != "personal_api_keys_allowed"}, soffice="LibreOffice 7.6.4.1"),
        "put_all_null_from_full": _put({k: None for k in PUT_VALUES if k != "personal_api_keys_allowed"}, settings=FULL),
        "put_then_get": {"settings": FULL, "requests": [["PUT", "/admin/settings", {"codex_mode": "standard", "vlm": None}],
                                                        ["GET", "/admin/settings"]]},
        "put_member_403": _put({"codex_mode": "plain"}, user=MEMBER),
        "put_libreoffice_present": _put({"legacy_backend": "libreoffice"}, soffice="LibreOffice 7.6.4.1"),
        "put_blank_strings": _put({"legacy_backend": " ", "rag_llm_render": "", "cloud_provider": "",
                                   "openai_api_key": "", "ollama_url": "", "openai_endpoint_kind": "", "openai_base_url": "",
                                   "openai_auth_header": "", "openai_api_version": " ", "codex_default_model_provider": "",
                                   "arms_enabled": [], "vlm": {}, "ollama_allowlist": [], "webhook_allowlist": []},
                                  settings=FULL),
        "put_null_vlm_parts": _put({"vlm": {"provider": None, "model": None, "cloud_allowed": None}}),
        "put_conflict_422": _put({"openai_endpoint_kind": "custom"}, faults={"apply_system_settings_and_revoke_if_disabled": "conflict"}),
        "put_save_fails_500": _put({"codex_mode": "plain", "openai_api_key": _KEY},
                                   faults={"apply_system_settings_and_revoke_if_disabled": "raise"}),
        "put_personal_off_purges": _put({"personal_api_keys_allowed": False}, settings={"personal_api_keys_allowed": True}),
        "put_personal_off_purge_fails": _put({"personal_api_keys_allowed": False},
                                             faults={"purge_personal_api_keys": "raise"}),
        "put_every_bad_key_at_once": _put(dict(_ORDERED_INVALID)),
    }
    for key, (valid, invalids) in PUT_VALUES.items():
        c[f"put_{key}"] = _put({key: valid}, soffice="LibreOffice 7.6.4.1" if key == "legacy_backend" else None)
        c[f"put_{key}_null"] = _put({key: None}, settings=FULL)
        for i, bad in enumerate(invalids):
            c[f"put_{key}_bad{i}"] = _put({key: bad})
    for i, (key, _bad) in enumerate(_ORDERED_INVALID):
        c[f"put_order_from_{key}"] = _put(dict(_ORDERED_INVALID[i:]))
    # 画像として開いたページの区切りの数（全部の鍵をまとめたケースには入れない）
    c["put_pdf_image_section_pages"] = _put({"pdf_image_section_pages": 7})
    c["put_pdf_image_section_pages_null"] = _put({"pdf_image_section_pages": None}, settings={"pdf_image_section_pages": 9})
    for i, bad in enumerate((0, 51, True, "5")):
        c[f"put_pdf_image_section_pages_bad{i}"] = _put({"pdf_image_section_pages": bad})
    c["view_pdf_image_section_pages"] = _get(settings={"pdf_image_section_pages": 9})
    c["view_pdf_image_section_pages_out_of_range"] = _get(settings={"pdf_image_section_pages": 51})
    return c


_ANN = [
    {"id": 1, "author_uid": "admin-a", "title": "掲示その一", "body": "本文", "category": "notice", "pinned": True,
     "published": True, "publish_at": None, "expire_at": None},
    {"id": 2, "author_uid": "admin-a", "title": "予約", "body": "本文", "category": "maintenance", "pinned": False,
     "published": True, "publish_at": "2099-01-01T00:00:00+00:00", "expire_at": None},
    {"id": 3, "author_uid": "admin-a", "title": "終了", "body": "本文", "category": "case", "pinned": False,
     "published": True, "publish_at": "2000-01-01T00:00:00+00:00", "expire_at": "2001-01-01T00:00:00+00:00"},
    {"id": 4, "author_uid": "admin-a", "title": "下書き", "body": "本文", "category": "notice", "pinned": False,
     "published": False, "publish_at": None, "expire_at": "2099-12-31T00:00:00+00:00"},
]
_NEW = {"title": " 新しい掲示 ", "body": " 本文 ", "category": "maintenance", "pinned": True, "published": True,
        "publish_at": "2099-01-01T09:00:00", "expire_at": "2099-02-01T00:00:00+09:00"}


def _announcement_cases() -> dict:
    def r(*reqs, **kw):
        return {"announcements": _ANN, "requests": list(reqs), **kw}
    return {
        "ann_list_default": r(["GET", "/announcements"]),
        "ann_list_all_admin": r(["GET", "/announcements?include_unpublished=true&limit=3&offset=1"]),
        "ann_list_all_member_403": r(["GET", "/announcements?include_unpublished=true"], user=MEMBER),
        "ann_list_bad_limit": r(["GET", "/announcements?limit=0"]),
        "ann_create_ok": r(["POST", "/admin/announcements", _NEW]),
        "ann_create_defaults": r(["POST", "/admin/announcements", {"title": "t", "body": "b", "publish_at": "", "expire_at": None}]),
        "ann_create_member_403": r(["POST", "/admin/announcements", _NEW], user=MEMBER),
        "ann_create_empty_title": r(["POST", "/admin/announcements", {**_NEW, "title": "  "}]),
        "ann_create_empty_body": r(["POST", "/admin/announcements", {**_NEW, "body": ""}]),
        "ann_create_bad_category": r(["POST", "/admin/announcements", {**_NEW, "category": "other"}]),
        "ann_create_bad_publish_at": r(["POST", "/admin/announcements", {**_NEW, "publish_at": "next week"}]),
        "ann_create_bad_expire_at": r(["POST", "/admin/announcements", {**_NEW, "expire_at": "2099/01/01"}]),
        "ann_create_order": r(["POST", "/admin/announcements", {**_NEW, "expire_at": "2098-01-01T00:00:00+00:00"}]),
        "ann_create_audit_fails": r(["POST", "/admin/announcements", _NEW], faults={"audit": "raise"}),
        "ann_create_audit_and_delete_fail": r(["POST", "/admin/announcements", _NEW],
                                              faults={"audit": "raise", "delete_announcement": "raise"}),
        "ann_patch_ok": r(["PATCH", "/admin/announcements/2", {"title": " 改題 ", "published": False, "publish_at": "",
                                                               "expire_at": "2099-03-01T00:00:00+00:00"}]),
        "ann_patch_noop": r(["PATCH", "/admin/announcements/1", {}]),
        "ann_patch_member_403": r(["PATCH", "/admin/announcements/1", {"title": "x"}], user=MEMBER),
        "ann_patch_404": r(["PATCH", "/admin/announcements/99", {"title": "x"}]),
        "ann_patch_empty_title": r(["PATCH", "/admin/announcements/1", {"title": " "}]),
        "ann_patch_empty_body": r(["PATCH", "/admin/announcements/1", {"body": ""}]),
        "ann_patch_bad_category": r(["PATCH", "/admin/announcements/1", {"category": "other"}]),
        "ann_patch_bad_date": r(["PATCH", "/admin/announcements/1", {"publish_at": "x"}]),
        "ann_patch_order": r(["PATCH", "/admin/announcements/1", {"publish_at": "2099-01-01T00:00:00"}],
                             faults={"update_announcement": "order"}),
        "ann_patch_vanished": r(["PATCH", "/admin/announcements/1", {"title": "x"}], faults={"update_announcement": "none"}),
        "ann_patch_audit_fails": r(["PATCH", "/admin/announcements/3", {"pinned": True}], faults={"audit": "raise"}),
        "ann_patch_audit_and_restore_fail": r(["PATCH", "/admin/announcements/3", {"pinned": True}],
                                              faults={"audit": "raise", "restore_announcement_state": "raise"}),
        "ann_delete_ok": r(["DELETE", "/admin/announcements/3"], ["GET", "/announcements"]),
        "ann_delete_member_403": r(["DELETE", "/admin/announcements/3"], user=MEMBER),
        "ann_delete_404": r(["DELETE", "/admin/announcements/99"]),
        "ann_delete_audit_fails": r(["DELETE", "/admin/announcements/1"], faults={"audit": "raise"}),
        "ann_delete_audit_and_restore_fail": r(["DELETE", "/admin/announcements/1"],
                                               faults={"audit": "raise", "restore_announcement": "raise"}),
    }


_KEYS = [
    {"revision": 0, "permissions": ["search"], "display_name": "sample", "id": 1, "key_prefix": "fake-prefix1", "label": "連携その一", "created_by": "admin-a", "revoked_by": None,
     "allowed_worlds": None, "daily_quota": None, "owner_uid": None, "client_op_id": None,
     "created_at": "2026-01-02T03:04:05+00:00", "revoked_at": None, "last_used_at": "2026-01-03T00:00:00+00:00",
     "expires_at": None, "webhook_url": "https://hooks.example.test/path?q=1"},
    {"revision": 0, "permissions": ["search"], "display_name": "sample", "id": 2, "key_prefix": "fake-prefix2", "label": "本人のキー", "created_by": "member-b", "revoked_by": "member-b",
     "allowed_worlds": ["w1"], "daily_quota": 50, "owner_uid": "member-b", "client_op_id": _UUID.lower(),
     "created_at": "2026-01-02T03:04:05+00:00", "revoked_at": "2026-01-04T00:00:00+00:00", "last_used_at": None,
     "expires_at": "2099-01-01T00:00:00+00:00", "webhook_url": None},
]
_CREATE = {"permissions": ["search"], "label": "新しい連携", "allowed_worlds": ["w1", "w1", "w2"], "expires_at": "2099-01-01T00:00:00+00:00",
           "daily_quota": 10, "client_op_id": _UUID, "webhook_url": " https://hooks.example.test/notify "}
_ON = {"user_api_keys_permissions": ["search"], "user_api_keys_allowed": True, "webhook_allowlist": ["hooks.example.test:443"]}


def _key_cases() -> dict:
    def r(*reqs, **kw):
        kw.setdefault("settings", _ON)
        return {"keys": _KEYS, "worlds": {"w1": "ok", "w2": "ok"}, "requests": list(reqs), **kw}
    adm, me = "/ext/v1/admin/keys", "/ext/v1/keys"
    return {
        "key_admin_create_ok": r(["POST", adm, _CREATE]),
        "key_admin_create_minimal": r(["POST", adm, {"permissions": ["search"], "label": "最小"}]),
        "key_admin_create_null_worlds": r(["POST", adm, {"permissions": ["search"], "label": "全部", "allowed_worlds": None, "client_op_id": None,
                                                         "webhook_url": "  "}]),
        "key_admin_create_member_403": r(["POST", adm, _CREATE], user=MEMBER),
        "key_admin_create_unknown_world": r(["POST", adm, _CREATE], worlds={"w1": "ok"}),
        "key_admin_create_resolver_down": r(["POST", adm, _CREATE], worlds={"w1": "error"}),
        "key_admin_create_bad_world_id": r(["POST", adm, {**_CREATE, "allowed_worlds": ["../x"]}]),
        "key_admin_create_past_expiry": r(["POST", adm, {**_CREATE, "expires_at": "2000-01-01T00:00:00"}]),
        "key_admin_create_bad_expiry": r(["POST", adm, {**_CREATE, "expires_at": "someday"}]),
        "key_admin_create_webhook_denied": r(["POST", adm, {**_CREATE, "webhook_url": "https://other.example.test/x"}]),
        "key_admin_create_bad_op_id": r(["POST", adm, {**_CREATE, "client_op_id": "not-a-uuid"}]),
        "key_admin_create_conflict": r(["POST", adm, _CREATE], faults={"insert_api_key": "client_op"}),
        "key_admin_list": r(["GET", adm], call_counts={"1": 12}),
        "key_admin_list_member_403": r(["GET", adm], user=MEMBER),
        "key_admin_revoke_ok": r(["DELETE", f"{adm}/2"]),
        "key_admin_revoke_404": r(["DELETE", f"{adm}/99"]),
        "key_admin_revoke_bad_id": r(["DELETE", f"{adm}/abc"]),
        "key_admin_recover_found": r(["POST", f"{adm}/recover", {"client_op_id": _UUID}]),
        "key_admin_recover_none": r(["POST", f"{adm}/recover", {"client_op_id": "00000000-0000-0000-0000-000000000000"}]),
        "key_admin_recover_bad": r(["POST", f"{adm}/recover", {"client_op_id": "x"}]),
        "key_self_create_ok": r(["POST", me, _CREATE], user=MEMBER),
        "key_self_create_scoped_default": r(["POST", me, {"permissions": ["search"], "label": "範囲"}], user=MEMBER, accessible=["w2", "w1"]),
        "key_self_create_scoped_inside": r(["POST", me, {"permissions": ["search"], "label": "範囲", "allowed_worlds": ["w1"]}], user=MEMBER,
                                           accessible=["w1"]),
        "key_self_create_scoped_outside": r(["POST", me, _CREATE], user=MEMBER, accessible=["w1"]),
        "key_self_create_disallowed": r(["POST", me, _CREATE], user=MEMBER, settings={}),
        "key_self_create_401": r(["POST", me, _CREATE], user="401"),
        "key_self_create_race_disallowed": r(["POST", me, _CREATE], user=MEMBER, faults={"insert_api_key": "disallowed"}),
        "key_self_create_quota": r(["POST", me, _CREATE], user=MEMBER, faults={"insert_api_key": "quota"}),
        "key_self_create_conflict": r(["POST", me, _CREATE], user=MEMBER, faults={"insert_api_key": "client_op"}),
        "key_self_create_past_expiry": r(["POST", me, {**_CREATE, "expires_at": "2000-01-01T00:00:00+00:00"}], user=MEMBER),
        "key_self_create_webhook_denied": r(["POST", me, {**_CREATE, "webhook_url": "http://127.0.0.1:9/x"}], user=MEMBER),
        "key_self_list": r(["GET", me], user=MEMBER),
        "key_self_list_disallowed": r(["GET", me], user=MEMBER, settings={"user_api_keys_allowed": False}),
        "key_self_revoke_ok": r(["DELETE", f"{me}/2"], user=MEMBER),
        "key_self_revoke_not_mine": r(["DELETE", f"{me}/1"], user=MEMBER),
        "key_self_revoke_disallowed": r(["DELETE", f"{me}/2"], user=MEMBER, settings={}),
        "key_self_recover_found": r(["POST", f"{me}/recover", {"client_op_id": _UUID}], user=MEMBER),
        "key_self_recover_none": r(["POST", f"{me}/recover", {"client_op_id": "00000000-0000-0000-0000-000000000000"}],
                                   user=MEMBER),
        "key_self_recover_disallowed": r(["POST", f"{me}/recover", {"client_op_id": _UUID}], user=MEMBER, settings={}),
    }


_EP = "/admin/settings/openai-endpoint-test"
_OL = "/admin/settings/ollama-test"
_AZ = {"openai_endpoint_kind": "azure", "openai_base_url": "https://example-res.openai.azure.com/openai/v1"}
_OLLAMA_CAT = {"model_catalog": {"ollama": {"chat": {"allowed": ["model-a", "model-b"], "default": "model-a"}},
                                 "codex": {"codex": {"allowed": ["model-c"], "default": "model-c"}}},
               "ollama_url": "http://192.0.2.5:11434"}
_TAGS = {"models": [{"name": "model-a:latest"}, {"name": "model-b"}, {"name": "model-c"}, {"name": "bge-m3"}]}


def _probe_cases() -> dict:
    def ep(body, **kw):
        return {"requests": [["POST", _EP, body]], **kw}

    def ol(body, **kw):
        kw.setdefault("settings", _OLLAMA_CAT)
        return {"requests": [["POST", _OL, body]], **kw}
    show_mixed = [["/api/tags", _TAGS], ['"model": "model-a"', {"capabilities": ["completion", "tools"]}],
                  ['"model": "model-b"', {"capabilities": ["completion"]}],
                  ['"model": "model-c"', "x" * 1_048_577]]
    return {
        "ep_openai_ok": ep({}, settings={"openai_api_key": _KEY}),
        "ep_openai_probe_fails": ep({"openai_api_key": "typed-key-not-real"}, probe=[False, "認証に失敗しました"]),
        "ep_openai_no_key": ep({}),
        "ep_openai_inputs_validated": ep({"openai_endpoint_kind": "Azure", "openai_base_url": "https://example-res.openai.azure.com/openai/v1/",
                                          "openai_auth_header": "API-KEY", "openai_api_version": " v1 "},
                                         settings={"openai_api_key": _KEY}),
        "ep_member_403": ep({}, user=MEMBER),
        "ep_bad_provider": ep({"provider": "gemini"}),
        "ep_bad_kind": ep({"openai_endpoint_kind": "bogus"}),
        "ep_bad_base_url": ep({"openai_base_url": "ftp://x"}),
        "ep_bad_auth_header": ep({"openai_auth_header": "token"}),
        "ep_kind_needs_base_url": ep({"openai_endpoint_kind": "custom"}),
        "ep_saved_base_url_broken": ep({}, settings={"openai_base_url": 5, "openai_endpoint_kind": "custom"}),
        "ep_saved_base_url_falsy": ep({}, settings={"openai_base_url": {}}),
        "ep_audit_fails": ep({}, settings={"openai_api_key": _KEY}, faults={"audit": "raise"}),
        "ep_retired_provider": ep({}, settings={"cloud_provider": "gemini", "openai_api_key": _KEY}),
        "ep_codex_ok": ep({"provider": "Codex"}, settings={"openai_api_key": _KEY}),
        "ep_codex_blocked": ep({"provider": "codex"}, settings={"openai_api_key": _KEY, **_AZ}),
        "ep_codex_probe_fails": ep({"provider": "codex"}, settings={"openai_api_key": _KEY}, probe=[False, "到達できません"]),
        "ol_ok": ol({}, http=show_mixed),
        "ol_typed_url": ol({"ollama_url": " http://192.0.2.7:11434 "}, http=show_mixed),
        "ol_default_url": ol({}, settings={}, http=[["/api/tags", {"models": []}]]),
        "ol_member_403": ol({}, user=MEMBER),
        "ol_bad_url": ol({"ollama_url": "not a url"}),
        "ol_saved_url_broken": ol({}, settings={"ollama_url": "::::"}),
        "ol_audit_fails": ol({}, faults={"audit": "raise"}),
        "ol_refused": ol({}),
        "ol_http_error": ol({}, http=[["/api/tags", {"raise": "http:404"}]]),
        "ol_too_large": ol({}, http=[["/api/tags", "x" * 1_048_577]]),
        "ol_not_json": ol({}, http=[["/api/tags", "<html>"]]),
        "ol_malformed_entry": ol({}, http=[["/api/tags", {"models": [*_TAGS["models"], {"x": 1}, "y"]}]]),
        "ol_models_not_list": ol({}, http=[["/api/tags", {"models": "x"}]]),
        "ol_not_dict": ol({}, http=[["/api/tags", [1, 2]]]),
        "ol_show_errors": ol({}, http=[["/api/tags", _TAGS], ["/api/show", {"raise": "http:500"}]]),
        "ol_no_time_left": ol({}, http=show_mixed, consts={"_ENDPOINT_TEST_TIMEOUT_S": 0}),
        "ol_embed_installed": ol({"purpose": "embed"}, http=[["/api/tags", _TAGS], ["/api/show", {"capabilities": ["completion"]}]]),
        "ol_embed_missing": ol({"purpose": "embed"}, http=[["/api/tags", {"models": [{"name": "model-a"}]}]]),
        "ol_bad_purpose": ol({"purpose": "chat"}),
    }


def _status_cases() -> dict:
    return {
        "health_summary_ok": {"requests": [["GET", "/health/summary"]]},
        "health_summary_401": {"requests": [["GET", "/health/summary"]], "user": "401"},
        "health_summary_db_down": {"requests": [["GET", "/health/summary"]], "user": "db_down"},
        "admin_health_ok": {"requests": [["GET", "/admin/health"], ["GET", "/admin/health?refresh=true"]]},
        "admin_health_member_403": {"requests": [["GET", "/admin/health"]], "user": MEMBER},
        "admin_health_401": {"requests": [["GET", "/admin/health"]], "user": "401"},
        "admin_health_db_down": {"requests": [["GET", "/admin/health"]], "user": "db_down"},
        "notifications_admin": {"requests": [["GET", "/notifications"]], "user": ADMIN},
        "notifications_member": {"requests": [["GET", "/notifications"]], "user": MEMBER},
        "notifications_401": {"requests": [["GET", "/notifications"]], "user": "401"},
    }


CASES = {**_status_cases(), **_announcement_cases(), **_settings_cases(), **_probe_cases(), **_key_cases()}
