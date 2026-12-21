"""登録したモデルごとに、直近の動作確認で失敗した項目だけを表示する。"""
from fastapi.testclient import TestClient

from sherpa import store
from sherpa.api import app
from sherpa.routers.extras import ai_registry, method_assignments


def test_latest_model_check_names_failures_without_retaining_responses(auth_disabled):
    client = TestClient(app)
    settings = store.get_system_settings()
    connections = ai_registry.registry(settings)
    addr = "http://localhost:11439"
    model = ai_registry.Model(name="demo", chat=True, image=True, embed=True)
    connections[addr] = {"name": "試験用", "models": [model.model_dump()]}
    ids = ["codex.codex", "codex.sample_tools", "codex.image", "api.embed"]

    def record(statuses):
        rows = [{"id": cid, "status": status, "label": "非表示の項目名", "reason": "非表示の応答"}
                for cid, status in zip(ids, statuses)]
        method_assignments.record(settings, addr, model, ids, {"run_id": "example", "results": rows}, "admin")
        return client.get("/admin/ai").json()

    try:
        store.set_system_settings("admin", {"ai_registry": connections})
        result = record(["ok", "ng", "ng", "skipped"])
        assert result["checks"][addr]["demo"] == "ng"
        assert result["check_failures"][addr]["demo"] == ["道具", "画像"]
        audit = store.list_audit(action="admin.model.check", limit=1)[0]
        assert audit["detail"] == {"run_id": "example", "status": "ng", "failed_ids": ["codex.sample_tools", "codex.image"],
                                   "causes": {"codex.sample_tools": "unknown", "codex.image": "unknown"}}
        assert "非表示" not in str(result["check_diagnostics"])
        result = record(["ng", "ok", "ok", "ng"])
        assert result["check_failures"][addr]["demo"] == ["回答", "埋め込み"]
        result = record(["ok"] * 4)
        assert result["checks"][addr]["demo"] == "ok" and addr not in result["check_failures"]
        store.audit("admin", "admin.model.check", "connectivity", audit["resource_id"],
                    detail={"status": "ng", "run_id": "legacy"})
        result = client.get("/admin/ai").json()
        assert result["checks"][addr]["demo"] == "ng" and addr not in result["check_failures"]
        store.audit("admin", "admin.ops.result", "connectivity", "legacy", detail={
            "results": [{"id": "codex.codex", "status": "ng", "reason": "モデルまたは宛先が見つからない（404）"}]})
        old = client.get("/admin/ai").json()["check_diagnostics"][addr]["demo"]
        assert "404" in old[0]["title"] and "特定できません" in old[0]["hint"]
    finally:
        store.set_system_settings("admin", {"ai_registry": settings.get("ai_registry")})
