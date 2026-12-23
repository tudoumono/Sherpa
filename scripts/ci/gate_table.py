"""`scripts/ci/gate_slice.py` の対応表のうち、重要なファイルの一覧と、出力の固定（ゴールデン）の試験の分。"""
from __future__ import annotations

# 大きさ・依存の向きの検査（scripts/ci/check_sizes.py）とその規則・基準は、自分の単体テストを選ぶ。
SIZE_CHECK_FILES = {
    "scripts/ci/check_sizes.py",
    "scripts/ci/size_growth.py",
    "scripts/ci/arch_rules.toml",
    "scripts/ci/size_baseline.txt",
}

# 認証・権限・秘匿・範囲の土台。固有の試験があっても、API の試験の全件と契約の試験（印 slow は関係する分）を足す。
GUARD_FILES = {
    "sherpa/auth.py", "sherpa/front_auth.py", "sherpa/deps.py", "sherpa/safe_open.py", "sherpa/path_rules.py",
    "sherpa/scope.py", "sherpa/scope_sel.py", "sherpa/ingest/text_kind.py", "sherpa/ext/middleware.py",
}
# ログイン・秘密・外部送信・個人ファイル・データの削除と置き換えに関わるファイル。関係が間接でも、API・結合・画面の試験を
# 合流のゲートへ後回しにしない。この種のファイルを足したら、ここにも足す。
CRITICAL_FILES = GUARD_FILES | {
    # ログイン・監査・秘密
    "sherpa/keys.py", "sherpa/redact_keys.py", "sherpa/store/users.py", "sherpa/store/audit.py", "sherpa/mcp_http/keys.py", "sherpa/store/api_keys.py", "sherpa/store/mcp_keys.py",
    "sherpa/store/_settings_update.py",
    # 外部送信
    "sherpa/llm_hosts.py", "sherpa/connectivity_codex.py", "sherpa/chat_prepare.py",
    "sherpa/embed_request.py", "sherpa/embed_config.py", "sherpa/embed_vectors.py",
    "sherpa/llm.py", "sherpa/embeddings.py", "sherpa/webhooks.py", "sherpa/outbox_sender.py", "sherpa/store/outbox.py",
    "sherpa/proxy_bypass.py", "sherpa/ai_targets.py", "sherpa/infinity.py",
    "sherpa/connectivity.py", "sherpa/connectivity_base.py", "sherpa/providers/codex/sandbox.py",
    "sherpa/external_send_review.py", "sherpa/send_target.py", "sherpa/store/external_send.py",
    # 個人ファイル・共有
    "sherpa/chat_personal.py", "sherpa/mcp_personal.py", "sherpa/parts/read/personal.py", "sherpa/store/workspace_files.py",
    "sherpa/providers/codex/personal_tools.py",
    "sherpa/store/shares.py",
    "sherpa/store/share_content/read.py", "sherpa/store/share_content/snapshot.py", "sherpa/store/share_content/evidence.py",
    # 削除・置き換え
    "sherpa/reconcile.py", "sherpa/world_admin_service.py", "sherpa/es_publish.py", "sherpa/ingest/wipe.py",
    "sherpa/ingest/derived_swap.py", "sherpa/ingest/swap_resume.py", "sherpa/ingest/runs/change_sync.py",
    "sherpa/store/conversations.py", "sherpa/store/ledger_stage.py", "sherpa/startup/maintenance.py", "sherpa/ingest/archive_extract.py",
    "sherpa/ingest/world_neo4j_ops.py", "sherpa/store/documents.py", "sherpa/store/worlds.py", "sherpa/store/replace_rows.py",
    "sherpa/store/destructive_ddl.py", "sherpa/store/usage_deleted.py", "sherpa/es/embed_keep.py",
}

# 出力の固定の道具と、固定する本体（"/" で終わるものは部品の置き場）→ 出力の固定・公開名の一覧の試験。
_RENDER_GOLDEN_TESTS = ("unit/test_render_golden.py",)
_CONTEXT_GOLDEN_TESTS = ("unit/test_context_golden.py", "unit/test_render_golden.py")
_USAGE_GOLDEN_TESTS = ("unit/test_usage_sql_golden.py", "api/test_usage_*.py")
_DOC_READ_GOLDEN_TESTS = ("unit/test_doc_read_golden.py", "unit/test_doc_readers.py",
                          "unit/test_doc_reader_fixes.py", "unit/test_mcp_tool_deadline.py", "unit/test_pdf_page_image.py")
_DOCTOR_GOLDEN_TESTS = ("unit/test_doctor_golden.py", "unit/test_doctor_checks.py",
                        "unit/test_collect_diagnostics.py", "unit/test_required_tools.py", "unit/test_embed_dim_paths.py",
                        "contract/test_doctor_integration.py")
_API_MODELS_GOLDEN_TESTS = ("unit/test_api_models_golden.py", "contract/test_openapi_contract.py", "api/test_mock_api_contract.py")
_SYSTEM_EXTRAS_GOLDEN_TESTS = ("unit/test_system_extras_golden.py", "unit/test_extras_parts_boundary.py",
                               "unit/test_docs_gates.py", "contract/test_openapi_contract.py",
                               "api/test_admin_settings_invalid_provider.py", "api/test_system_settings.py")
_READ_TOOLS_GOLDEN_TESTS = ("unit/test_read_tools_golden.py", "unit/test_kb_tools_parts_boundary.py",
                            "unit/test_agentic_search.py", "unit/test_doc_readers.py", "unit/test_doc_reader_fixes.py",
                            "unit/test_personal_file_tools.py", "unit/test_mcp_server.py", "unit/test_codex_citations.py",
                            "unit/test_tool_call_log.py", "unit/test_graph_tools.py", "unit/test_es_reading.py",
                            "unit/test_read_parts_boundary.py")
_STARTUP_GOLDEN_TESTS = ("unit/test_startup_golden.py", "unit/test_api_surface.py", "unit/test_startup_parts_boundary.py",
                         "unit/test_auth_defaults.py", "unit/test_codex_session_retention_sweep.py",
                         "unit/test_chat_run_journal.py", "unit/test_ext_api_logging.py",
                         "api/test_lifespan.py", "api/test_workspace_ttl.py", "api/test_announcements.py",
                         "api/test_conversation_delete_sessions.py", "api/test_system_settings.py",
                         "api/test_usage_turn_metrics.py")
_WORLDS_ROUTER_GOLDEN_TESTS = ("unit/test_worlds_router_golden.py", "unit/test_world_admin_parts_boundary.py", "unit/test_api_surface.py",
                               "contract/test_openapi_contract.py")
_UPGRADE_TESTS = ("unit/test_upgrade_routes.py", "unit/test_upgrade_external.py", "unit/test_upgrade_ready.py", "unit/test_upgrade_code_check.py",
                  "unit/test_upgrade_before.py", "unit/test_upgrade_embed_keep.py", "integration/test_upgrade_check_db.py")
GOLDEN_TESTS_OF = {
    "scripts/golden/graph_golden.py": ("unit/test_world_graph_golden.py",),
    "scripts/golden/derived_golden.py": ("unit/test_derived_golden.py",),
    "scripts/golden/es_golden.py": ("unit/test_es_bulk_golden.py",),
    "scripts/golden/read_tools_golden.py": ("unit/test_read_tools_golden.py",),
    "scripts/golden/evidence_golden.py": ("unit/test_evidence_golden.py",),
    "scripts/golden/worker_golden.py": ("integration/test_worker_golden.py",),
    "scripts/golden/render_golden.py": ("unit/test_render_golden.py",),
    "sherpa/ingest/rag_render/": _RENDER_GOLDEN_TESTS,
    "scripts/golden/context_golden.py": ("unit/test_context_golden.py",),
    "sherpa/ingest/doc_context/": _CONTEXT_GOLDEN_TESTS,
    "scripts/golden/usage_golden.py": ("unit/test_usage_sql_golden.py", "api/test_usage_golden.py"),
    "sherpa/store/usage_agg/": _USAGE_GOLDEN_TESTS,
    "scripts/golden/doc_read_golden.py": ("unit/test_doc_read_golden.py",),
    "sherpa/original_read/": _DOC_READ_GOLDEN_TESTS,
    "scripts/golden/doctor_golden.py": ("unit/test_doctor_golden.py",),
    "scripts/checks/doctor_checks.py": _DOCTOR_GOLDEN_TESTS,
    "scripts/doctor_parts/": _DOCTOR_GOLDEN_TESTS,
    "scripts/migration/upgrade_check.py": _UPGRADE_TESTS,
    "scripts/upgrade_parts/": _UPGRADE_TESTS,
    "scripts/golden/api_models_golden.py": ("unit/test_api_models_golden.py",),
    "sherpa/api_models/": _API_MODELS_GOLDEN_TESTS,
    "scripts/golden/system_extras_golden.py": ("unit/test_system_extras_golden.py",),
    "sherpa/routers/extras/": _SYSTEM_EXTRAS_GOLDEN_TESTS,
    "sherpa/parts/read/kb_tools/": _READ_TOOLS_GOLDEN_TESTS,
    "sherpa/grep_tool.py": ("unit/test_read_tools_golden.py",),
    "sherpa/redact_keys.py": (*_READ_TOOLS_GOLDEN_TESTS, *_DOC_READ_GOLDEN_TESTS, "unit/test_*redact*.py"),
    "scripts/golden/startup_golden.py": ("unit/test_startup_golden.py",),
    "sherpa/api.py": _STARTUP_GOLDEN_TESTS,
    "sherpa/startup/": _STARTUP_GOLDEN_TESTS,
    "scripts/golden/worlds_router_golden.py": ("unit/test_worlds_router_golden.py",),
    "sherpa/routers/world_admin/": _WORLDS_ROUTER_GOLDEN_TESTS,
    "scripts/golden/function_golden.py": ("unit/test_function_golden.py",),
    "sherpa/store/turn_metrics.py": ("unit/test_function_golden.py",),
    "sherpa/folder_tree.py": ("unit/test_function_golden.py",),
    "sherpa/corpus_docs.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/activity.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/ocr_router.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/ocr_engine.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/ocr_input.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/ocr_worker.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/world_neo4j.py": ("unit/test_function_golden.py",),
    "sherpa/graph_tools.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/arms/ooxml_arm.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/turn_finish.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/turn_files.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/turn_record.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/turn_refs.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/codex_attempt.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/turn_loop.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/turn_prepare.py": ("unit/test_function_golden.py",),
}
