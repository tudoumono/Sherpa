"""環境の診断の実行（必要な道具の確認・全項目の実行・コマンドの入口）。"""
from __future__ import annotations

from . import base, stores, consumption, cloud_probe, ollama_probe, codex_checks


# ---------------------------------------------------------------------------
# 統合
# ---------------------------------------------------------------------------

_CODEX_ACCESSORY_TOOL_IDS = frozenset({"bwrap", "ripgrep"})


def check_required_tools(*, detailed: bool = False, settings: dict | None = None) -> list[base.CheckResult]:
    """外部の道具の導入状況（管理画面の「必要な道具」と同じ `sherpa.required_tools.snapshot()`）。
    入っていない道具は使う機能が使えないだけなので NG にせず SKIP（入れ方を添える）。"""
    try:
        from sherpa import required_tools
        rows = required_tools.snapshot(force=True)
    except Exception:
        return [base.CheckResult("required_tools", "必要な道具", "skip", "導入状況を確認できませんでした")]
    out: list[base.CheckResult] = []
    checks = {}
    ids = [r["id"] for r in rows if "available" in r]
    if detailed and ids:
        from sherpa.providers.codex import tool_checks
        checks = {r["id"]: r for r in tool_checks.probe(ids, settings=settings)}
    for r in rows:
        label = f"道具: {r['label']}"
        uses = "・".join(r["used_by"])
        if r["id"] in checks:
            result = checks[r["id"]]
            status = {"skipped": "skip", "incomplete": "ng"}.get(result["status"], result["status"])
            reason = result["reason"]
            if status == "ng" and r["available"]:
                reason += f"。{uses}の実行権限と依存を確認してください。{r['how_to_install']}"
            out.append(base.CheckResult(f"tool_{r['id']}", label, status, reason))
        elif r["installed"]:
            ver = f" {r['version']}" if r.get("version") else ""
            out.append(base.CheckResult(f"tool_{r['id']}", label, "ok", f"入っています{ver}（{uses}）"))
        elif r.get("unknown"):
            out.append(base.CheckResult(f"tool_{r['id']}", label, "skip", f"確認できません（{r['detail']}）"))
        else:
            extra = f"［{r['detail']}］" if r.get("detail") else ""
            # Codex の付属物（bwrap・rg）は欠けても Codex 調査自体は選べる＝警告だけで「使えません」と断定しない。
            effect = "" if r["id"] in _CODEX_ACCESSORY_TOOL_IDS else f"（{uses}が使えません）"
            out.append(base.CheckResult(f"tool_{r['id']}", label, "skip",
                                    f"入っていません{extra}{effect}。入れ方: {r['how_to_install']}"))
    return out


def run_all(*, probe_cloud: bool) -> list[base.CheckResult]:
    with base._log_redaction_active():
        results: list[base.CheckResult] = []

        pg = stores.check_postgres()
        results.append(pg)
        results.append(stores.check_neo4j())
        es = stores.check_es_connect()
        results.append(es)
        results.append(stores.check_es_kuromoji(es.status == "ok"))

        settings_check, sys_s = stores._load_system_settings(pg.status == "ok")
        results.append(settings_check)
        users_check, rows = stores._load_active_user_configs(pg.status == "ok")
        results.append(users_check)

        # `llm_sys_s`（接続先が確定できないときは `None`）は openai/Codex の
        # OpenAI 側（`_check_codex_azure_compat` 経由の実送信を含む）の全ての送信を伴う確認
        # （`check_selected_provider_key`／`check_cloud_llm_probes`／`check_codex`）へ渡す＝
        # 接続先が不正な間はこれらを一律 SKIP にする（`_openai_endpoint_status` docstring 参照）。
        # `_disabled_agent_configs`／Ollama／`_codex_required`（Codex が必須かどうかの判定自体は
        # 接続先の妥当性と無関係）は元の `sys_s` をそのまま使う。
        endpoint_status = consumption._openai_endpoint_status(sys_s)
        results.append(base.CheckResult(consumption._OPENAI_ENDPOINT_CID, consumption._OPENAI_ENDPOINT_LABEL,
                                    endpoint_status["status"], endpoint_status["detail"]))
        llm_sys_s = endpoint_status["effective_sys_s"]

        results.append(consumption.check_selected_provider_key(llm_sys_s, rows))
        results.append(consumption._disabled_agent_configs(sys_s, rows))

        results.extend(cloud_probe.check_cloud_llm_probes(llm_sys_s, rows, probe_cloud))

        job_settings = stores._read_codex_job_settings(pg.status == "ok")
        codex_required, codex_needs_openai_auth, codex_note = consumption._codex_required(sys_s, rows, job_settings)
        # `sys_s`／`rows` 自体が読めているのに `effective_agent()` が例外を投げるケースだけを
        # 対象にする（`sys_s is None`／`rows is None` は `_codex_required` の早期 fail-closed
        # 分岐が既に処理済み＝その根本原因は `system_settings_read`／`user_settings_read` 側の
        # 独立した NG として別途表面化するため、ここで重ねて判定不能扱いにしない）。
        codex_indeterminate = (sys_s is not None and rows is not None
                               and consumption._agent_resolution_indeterminate(sys_s, rows))
        results.extend(ollama_probe.check_ollama_probes(sys_s, rows))
        results.extend(codex_checks.check_codex(llm_sys_s, rows, codex_required, codex_needs_openai_auth,
                                    codex_note, probe_cloud, indeterminate=codex_indeterminate))
        results.append(codex_checks.check_codex_sandbox(codex_required))
        results.append(codex_checks.check_mcp_http(codex_required))
        results.append(codex_checks.check_answer_worker())
        results.extend(check_required_tools(detailed=sys_s is not None, settings=sys_s))

        return results


def main(argv: list[str] | None = None) -> int:
    results = run_all(probe_cloud=base.probe_cloud_enabled())
    print(base.format_report(results))
    return 1 if any(r.status == "ng" for r in results) else 0
