"""管理者が選んだ動作確認の実行と、監査記録からの履歴参照。"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import http.client
import json
import logging
import threading
import time
import uuid
from datetime import UTC, datetime

from . import check_steps, app_version, connectivity, connectivity_tools, infinity_checks, infinity_keys, model_diagnostics, ops_resources, store
from .connectivity_base import endpoint_of
from .es import base
from .ingest import connectivity_relay, world_neo4j
from .llm_hosts import PreflightRejected
from .mcp_http import endpoint
from .providers.codex import tool_env

running = threading.Lock()
_MODEL_IDS = {"codex.codex", "codex.sample_tools", "codex.image", "api.embed", "api.sandbox",
              *(item["id"] for item in infinity_checks.ITEMS)}


class Busy(Exception):
    pass


def _conditions(settings):
    tracked = ("cloud_provider", "research_default_provider", "codex_default_model_provider",
               "embed_provider", "embed_dim", "ocr_enabled", "legacy_backend", "openai_endpoint_kind")
    conditions = {key: settings.get(key) for key in tracked}
    conditions.update(version=app_version.current(), mcp=endpoint_of(endpoint.mcp_url()),
                      elasticsearch=endpoint_of(base._url()), neo4j=endpoint_of(world_neo4j.default_neo4j_uri()))
    for key in ("ollama_url", "ollama_embed_url", "openai_base_url"):
        conditions[key] = endpoint_of(settings.get(key))
    options = {key: settings.get(key) for key in ("model_catalog", "codex_image_input", "openai_api_version",
               "openai_auth_header", "embed_request_timeout_s", "search_embed_timeout_s", "embed_batch_size",
               "embed_parallel", "ai_registry", "openai_base_url", "ollama_url", "ollama_embed_url")}
    if disabled := tool_env.disabled_names(settings):
        options[tool_env.DISABLED_KEY] = sorted(disabled)
    if marks := infinity_keys.marks(settings):
        options[infinity_keys.SETTING] = marks
    payload = json.dumps([conditions, options], sort_keys=True).encode()
    conditions["revision"] = hashlib.sha256(payload).hexdigest()
    return conditions


_SEARCH_LABELS = {
    "elasticsearch": "Elasticsearch への接続と稼働状態",
    "neo4j": "Neo4j への接続と認証",
    "store_roundtrip_es": "確認用の文を登録・検索・更新・削除し、消失を確認",
    "store_roundtrip_graph": "確認用のノードを作り、関係を探索・更新・削除して消失を確認",
    "tools_es": "公開中の索引と MCP で同じ資料の本文を確認",
    "tools_graph": "公開中のグラフの保存形式と MCP での起点・影響先を確認",
}


def catalog() -> list[dict]:
    entries = []
    for path in ("api", "mcp", "ingest", "codex", "worker"):
        if path == "worker":
            rows = [{"id": k, "label": label + "の稼働状態"} for k, label in ops_resources.WORKERS.items()]
        elif path == "mcp":
            rows = connectivity_tools.rows_incomplete("")
        else:
            rows = connectivity.selected_checks(path)
        for row in rows:
            cid = row["id"]
            group = "縮退" if cid.startswith("degrade_") else "総合" if cid == "codex_tools" else "機能別"
            if cid == "codex_tools":
                row["label"] = "Codex から本番の MCP 窓口で資料一覧を取得（本文は機能別で確認）"
            entries.append({"group": group, "id": f"{path}.{cid}", "label": _SEARCH_LABELS.get(cid, row["label"]), "path": path,
                            "may_charge": cid in {"embed", "tools_embed", "store_roundtrip_vector"} or path == "codex",
                            "temporary_write": cid.startswith("store_roundtrip_")})
    from . import mcp_samples
    for cid, label in mcp_samples.LABELS.items():
        entries.append({"group": "機能別", "id": f"mcp.{cid}", "label": label, "path": "mcp",
                        "may_charge": False, "temporary_write": True})
    entries.append({"group": "機能別", "id": "worker.answer_loop", "path": "worker",
                    "label": "回答ワーカーの受付処理から返事を受け取る（AI の回答生成は対象外）",
                    "may_charge": False, "temporary_write": True})
    for cid, label in (
        ("image", "見本画像を OCR で読み取り、見本の語と照合"),
        ("pdf", "見本のスキャン PDF の 1 ページ目を画像化し、OCR で読み取った語を照合"),
    ):
        entries.append({"group": "機能別", "id": f"ocr.{cid}", "label": label, "path": "ocr",
                        "may_charge": False, "temporary_write": True})
    for name, (label, use, _) in tool_env.LABELS.items():
        entries.append({"group": "機能別", "id": f"tools.{name}", "label": f"{label} で{use}", "path": "tools",
                        "may_charge": False, "temporary_write": True})
    return sorted(entries, key=lambda item: ("総合", "機能別", "縮退").index(item["group"]))


def investigation_checks(items):
    """運用アシスタントから提案・実行できる確認だけを返す。"""
    return [item for item in items if item.get("temporary_write") is False]


def _group(path, ids, paid, uid, settings, run_settings):
    if path == infinity_checks.KIND:
        return infinity_checks.run(ids, settings)
    if path == "ocr":
        from . import ocr_diagnostics
        return ocr_diagnostics.run(ids, settings)
    if path == "tools":
        from .providers.codex import tool_checks
        return tool_checks.probe(ids, settings=settings)
    if path == "worker":
        from .answer_diagnostic import probe
        return [probe() if cid == "answer_loop" else ops_resources.worker_check(cid) for cid in ids]
    if path == "mcp":
        from . import mcp_samples, ops_search_checks
        samples = [mcp_samples.run(cid, uid) for cid in ids if cid in mcp_samples.LABELS]
        live = [cid for cid in ids if cid not in mcp_samples.LABELS]
        return samples + (ops_search_checks.run(live, paid, uid) if live else [])
    if path == "ingest":
        return connectivity_relay.request_and_wait(paid, ids=ids)
    return connectivity.run_checks(paid, path=path, ids=ids, settings=settings, run_settings=run_settings)


def checked_rows(path, items, paid, uid, settings, run_settings):
    """実行経路の例外は未確認として返す。許可判定と監査書き込みは呼び出し側で行う。"""
    try:
        return list(_run_group(path, items, paid, uid, settings, run_settings))
    except (PermissionError, PreflightRejected):
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        logging.getLogger(__name__).warning("動作確認を完了できません path=%s error=%s", path, type(exc).__name__)
        target = infinity_checks.result_target(**settings[infinity_checks.TARGET]) if path == infinity_checks.KIND else {}
        return [{**target, "id": item["id"], "label": item["label"], "path": path, "status": "incomplete",
                 "reason": "実行元から確認結果を取得できませんでした", "failed_stage": "結果の取得",
                 "stages": [], "host": None, "note": None, "route": None, "elapsed_ms": None,
                 "paid": paid and item.get("may_charge", False)} for item in items]


def _run_group(path, items, paid, uid, settings, run_settings):
    ids = [item["id"].split(".", 1)[1] for item in items]
    started = time.monotonic()
    rows = _group(path, ids, paid, uid, settings, run_settings)
    elapsed = int((time.monotonic() - started) * 1000)
    by_id = {row["id"]: row for row in rows}
    for item, cid in zip(items, ids):
        row = by_id.get(cid, {"status": "incomplete", "reason": "実行元から確認結果を取得できません"})
        status = row["status"]
        host = endpoint_of(row.get("host"))
        if path == "mcp" and not host:
            host = endpoint_of(endpoint.mcp_url())
        note = row.get("note")
        if item["id"] in model_diagnostics.CHECKS and status == "ng":
            code = model_diagnostics.identify(row.get("reason"))
            note = model_diagnostics.GUIDE[code][1]
        stages = row.get("stages", [])
        if not stages and path == "ingest":
            stages = [check_steps.step(item["label"], status, row.get("reason") or "実行元に段階別の記録がありません。")]
        if path == "ingest" and row.get("stages") and stages[0]["label"] != "取り込みワーカーとの連絡":
            stages = [check_steps.step("取り込みワーカーとの連絡", "ok", "確認結果を受け取りました。"), *stages]
        failed_stage = row.get("failed_stage") or next(
            (stage["label"] for stage in stages if stage["status"] in ("ng", "incomplete")), cid)
        yield {"stages": stages,
               **({"recheck_ref": row["recheck_ref"]} if item["id"] == "mcp.tools_es" and row.get("recheck_ref") else {}),
               **({"target": row["target"]} if row.get("target") else {}),
               "host": host, "id": item["id"], "label": item["label"], "status": status, "path": path,
               "elapsed_ms": row.get("elapsed_ms") or (elapsed if len(items) == 1 else 0),
               "reason": row.get("reason"), "note": note, "route": row.get("route"),
               "paid": row.get("paid", False), "failed_stage": failed_stage if status in ("ng", "incomplete") else None}


def validate_model_ids(ids):
    if not set(ids) <= _MODEL_IDS:
        raise ValueError("モデルの確認項目を選び直してください")


def select_items(ids, *, model=False):
    """`model` は登録モデルを指定した確認。相手のモデルが要る項目は、システム全体の確認では選べない。"""
    items = catalog() + (infinity_checks.ITEMS if model else [])
    selected = [item for item in items if item["id"] in ids]
    if not selected or len(selected) != len(set(ids)):
        raise ValueError("確認項目を選び直してください")
    return selected


def run_checks(ids: list[str], include_paid: bool, uid: str, *, settings=None, run_settings=None):
    selected = select_items(ids, model=settings is not None)
    if not running.acquire(blocking=False):
        raise Busy()
    try:
        started = time.monotonic()
        source = "model" if settings is not None else "system"
        if settings is None:
            settings = store.get_system_settings()
        conditions = _conditions(settings)
        run = {"run_id": uuid.uuid4().hex, "started_at": datetime.now(UTC).isoformat(),
               "conditions": {**conditions, "source": source, "include_paid": include_paid}}
        store.audit(uid, "admin.ops.start", "connectivity", run["run_id"], detail={**run, "ids": list(dict.fromkeys(ids))})
        results = []
        for path in dict.fromkeys(item["path"] for item in selected):
            items = [item for item in selected if item["path"] == path]
            results.extend(checked_rows(path, items, include_paid, uid, settings, run_settings))
        run.update(results=results, elapsed_ms=int((time.monotonic() - started) * 1000))
        store.audit(uid, "admin.ops.result", "connectivity", run["run_id"], detail=run)
        return run
    finally:
        running.release()


def run_model_checks(ids: list[str], settings: dict, include_paid: bool, uid: str, *, run_settings=None):
    validate_model_ids(ids)
    return run_checks(ids, include_paid, uid, settings=settings, run_settings=run_settings)


def valid_result(row):
    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not isinstance(row.get("status"), str):
        return False
    steps = row.get("stages", [])
    return isinstance(steps, list) and all(isinstance(step, dict) for step in steps)


def history(run_id: str | None = None, *, warnings=None):
    current = _conditions(store.get_system_settings())["revision"]
    runs = []
    for row in store.list_audit(action="admin.ops.result", resource_id=run_id, limit=30):
        detail = row.get("detail")
        if (not isinstance(detail, dict) or not isinstance(detail.get("results"), list)
                or not isinstance(detail.get("conditions", {}), dict)
                or not all(valid_result(r) for r in detail["results"])):
            if warnings is not None:
                warnings.append("読み取れない実行履歴があります。")
            continue
        run = dict(detail)
        run.setdefault("run_id", row.get("resource_id"))
        run.setdefault("started_at", row.get("created_at"))
        revision = run.setdefault("conditions", {}).get("revision")
        results = run["results"]
        if not revision:
            results = [{**r, "id": "codex.sample_tools"} if r["id"] == "codex.codex_tools" else r for r in results]
        runs.append({**run, "results": results, "settings_changed": revision != current if revision else None})
    return runs


def main():
    parser = argparse.ArgumentParser(description="管理者用の動作確認。ID を省略すると一覧を表示します。")
    parser.add_argument("ids", nargs="*")
    parser.add_argument("--include-paid", action="store_true")
    parser.add_argument("--port", type=int, required=False)
    parser.add_argument("--history", action="store_true", help="管理画面と同じ直近30回の履歴を表示")
    args = parser.parse_args()
    if args.history and (args.ids or args.include_paid):
        parser.error("--history は確認 ID や --include-paid と併用できません")
    if not args.ids and not args.history:
        print(json.dumps(catalog(), ensure_ascii=False, indent=2))
        return 0
    if not args.port or not 1 <= args.port <= 65535:
        parser.error("実行時は --port でサーバーのローカルポートを指定してください")
    session = getpass.getpass("管理者のセッション（非表示）: ")
    conn = http.client.HTTPConnection("127.0.0.1", args.port, timeout=900)
    try:
        headers = {"Cookie": "sherpa_session=" + session}
        if args.history:
            conn.request("GET", "/admin/ops/checks", headers=headers)
        else:
            body = json.dumps({"ids": args.ids, "include_paid": args.include_paid})
            headers["Content-Type"] = "application/json"
            conn.request("POST", "/admin/ops/checks", body, headers)
        response = conn.getresponse()
        if response.status != 200:
            raise SystemExit(f"動作確認を実行できませんでした（HTTP {response.status}）")
        run = json.load(response)
        if args.history:
            if run.get("warning"):
                raise SystemExit(run["warning"])
            print(json.dumps(run["history"], ensure_ascii=False, indent=2))
            return 0
        print(json.dumps(run, ensure_ascii=False, indent=2))
        return int(any(row["status"] != "ok" for row in run["results"]))
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        raise SystemExit("管理APIの応答を確認できません。ポートと稼働状態を確認し、停止中は ./sherpactl doctor を使ってください。") from None
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
