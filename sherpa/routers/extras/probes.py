"""管理画面の接続テスト（OpenAI 互換 API の接続先・Ollama の既定接続先）。"""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from sherpa import ai_targets, check_steps, model_catalog, store
from sherpa.routers import ollama_probe
from sherpa.api_models import system

from . import base, settings_check


_ENDPOINT_TEST_TIMEOUT_S = 10  # 接続テスト専用の短いタイムアウト（秒）。到達不能を素早く申告する。
_MODELS_MAX_BYTES = 1_048_576


def openai_model_names(key: str, settings: dict) -> set[str]:
    """指定された接続先のモデル一覧を取得する。"""
    from sherpa import llm

    query = urllib.request.Request(llm.openai_url("models", settings), headers=llm.openai_headers(key, settings))
    llm.assert_openai_io_allowed()
    with llm.urlopen_no_redirect(query, timeout=_ENDPOINT_TEST_TIMEOUT_S) as response:
        raw = response.read(_MODELS_MAX_BYTES + 1)
    if len(raw) > _MODELS_MAX_BYTES:
        raise check_steps.InvalidList()
    try:
        data = json.loads(raw)["data"]
    except (ValueError, TypeError, KeyError):
        raise check_steps.InvalidList() from None
    if not isinstance(data, list):
        raise check_steps.InvalidList()
    names = set()
    for entry in data:
        name = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name.strip():
            raise check_steps.InvalidList()
        if model_catalog.MODEL_NAME_RE.fullmatch(name):
            names.add(name)
    return names


def _check_connection(key: str, pending: dict) -> tuple[bool, str, list]:
    try:
        openai_model_names(key, pending)
    except urllib.error.HTTPError as exc:
        hint = {
            401: "API キーと認証方式を確認してください。",
            403: "モデル一覧を取得する権限を確認してください。",
            404: "接続先 URL、API バージョン、モデル一覧の取得に対応しているかを確認してください。",
        }.get(exc.code, "接続先とモデル一覧の取得権限を確認してください。")
        return False, f"モデル一覧を取得できませんでした（HTTP {exc.code}）。{hint}", check_steps.model_list(exc)
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, http.client.HTTPException) as exc:
        return False, "モデル一覧を取得できませんでした。接続先 URL と通信環境を確認してください。", check_steps.model_list(exc)
    return True, "モデル一覧を取得できました。", check_steps.model_list()


class OpenaiEndpointTestReq(BaseModel):
    """管理画面「接続先」欄の接続テスト（admin 専用・`POST /admin/settings/openai-endpoint-test`）。
    タイムアウトは接続テスト専用に短い（10 秒で「到達できません」を返す）。保存前の入力中の値でその場だけ試し、DB は書かず、秘密は保存も監査もしない。一般ユーザーには接続先 override を与えない。
    """
    provider: str = "openai"  # connection は一覧の取得のみ。openai（既定）と codex はモデルで応答を確認する。
    openai_endpoint_kind: str | None = None
    openai_base_url: str | None = None
    openai_auth_header: str | None = None
    openai_api_version: str | None = None
    openai_api_key: str | None = None  # 入力中の未保存の中央キー。省略時は保存済み中央キー。
    # `codex_model` は受け取らない（カタログ外のモデル名で検証を迂回させない）。provider=codex は常に中央カタログ既定（`model_catalog.codex_model("openai", …)`）で解決する。


@base.extras_router.post("/admin/settings/openai-endpoint-test", tags=["管理者:全体設定"],
                    response_model=system.SettingsTestResponse, response_model_exclude_unset=True)
def admin_openai_endpoint_test(req: OpenaiEndpointTestReq, request: Request):
    """OpenAI 互換 API の接続先（管理画面「接続先」欄）を、保存前の入力中の値でその場だけ試す（admin 専用・1 回だけ最小リクエスト・DB は書かない）。
    `PUT /admin/settings` と同じ検証（種別・URL 妥当性・userinfo 禁止・kind が openai 以外なら base_url 必須）を通信前に行い、不正な入力は 422 で接続しない。
    provider=connection は入力中の接続先でモデル一覧（GET models）を取得し、モデルの応答は試さない。provider=openai（既定）と codex は中央設定のモデルで応答を確認し、codex は接続先のブロック判定も行う。
    実行を監査する（`openai_endpoint.tested`・記録は actor・provider・endpoint_kind・host のみで、キー・生 URL・エラー本文は含めない）。監査の書き込みに失敗したら接続せず 500 で中断する（fail-closed）。
    """
    from sherpa import agent_constructs, keys, llm, model_catalog
    from sherpa.ingest import graph_extract
    u = base._current_user(request)
    base._require_admin(u)
    prov = (req.provider or "openai").lower()
    if prov not in ("openai", "codex", "connection"):
        raise HTTPException(422, "provider は openai / codex / connection のいずれか")
    sys_s = store.get_system_settings()
    # PUT と同じ検証を通信前に行う（不正なら 422・ネットワークへは出さない）。
    pending = dict(sys_s)
    if req.openai_endpoint_kind is not None:
        pending["openai_endpoint_kind"] = settings_check._validate_openai_endpoint_kind(req.openai_endpoint_kind)
    if req.openai_base_url is not None:
        pending["openai_base_url"] = settings_check._validate_openai_base_url(req.openai_base_url)
    if req.openai_auth_header is not None:
        pending["openai_auth_header"] = settings_check._validate_openai_auth_header(req.openai_auth_header)
    if req.openai_api_version is not None:
        pending["openai_api_version"] = settings_check._validate_openai_api_version(req.openai_api_version)
    # `pending["openai_base_url"]` は保存済み値を継承した場合、非文字列（falsy な `{}`/`[]`/`0`/`False` を含む）もありうる。ここは「kind が base_url を要求するのに未設定」という欠落だけを検出する事前チェックで、`None`/空文字列だけを欠落とみなし、それ以外は通して下の再検証ブロック（不正値でも deny 監査を残してから 422 にする）に任せる。
    _raw_pending_base_url = pending.get("openai_base_url")
    _base_url_missing = _raw_pending_base_url is None or _raw_pending_base_url == ""
    try:
        llm.assert_openai_endpoint_consistent(
            pending.get("openai_endpoint_kind") or "openai",
            "" if _base_url_missing else "x")
    except ValueError as e:
        raise HTTPException(422, str(e))
    # 監査は probe（実 API 呼び出し）より前に行う。書き込み失敗は 500 に変換する（fail-closed・キー・生 URL・エラー本文は含めない）。
    # 接続先が有効かは `keys.openai_key_target`（保存・通常の実行と共有する唯一の判定）だけで決める。不正なら host 表現を作らず固定文字列へ倒して probe は実行しない。
    base_url_valid = keys.openai_key_target(pending) is not None
    if base_url_valid:
        eff_kind = llm.openai_endpoint_kind(pending)
        eff_host = llm._redact_url_for_error(llm.openai_base_url(pending)) or "(不正な保存値)"
    else:
        eff_kind = eff_host = "(不正な保存値)"
    # 保存済みのキーはキーを向けた接続先にだけ送る（比べられない保存値は違うとみなす）。
    key_required = (base_url_valid and not (req.openai_api_key or "").strip()
                    and not keys.key_usable_for(keys.central_key_target(sys_s), pending))
    deny_reason = ("invalid_base_url" if not base_url_valid
                   else "key_required_for_changed_target" if key_required else None)
    try:
        store.audit(u["uid"], "openai_endpoint.tested", "system_settings", None,
                    detail={"provider": prov, "endpoint_kind": eff_kind, "host": eff_host},
                    outcome="deny" if deny_reason else "success",
                    reason=deny_reason,
                    severity="warning" if deny_reason else "info")
    except Exception:
        base._log.critical("audit write failed for openai_endpoint.tested (fail-closed) – probe を実行しません")
        raise HTTPException(500, "接続テストの監査記録に失敗したため中断しました")
    if not base_url_valid:
        raise HTTPException(422, "保存されている接続先 URL が不正です。管理画面で接続先を設定し直してください")
    if key_required:
        return {"ok": False, "provider": prov, "model": "",
                "detail": "接続先を変えたときは API キーも入力してください（保存済みのキーは変更前の接続先にだけ使います）"}
    # 中央のみ（個人キー・個人モデルは見ない＝`user_settings=None`）。この直後の probe（実 API 呼び出し）に使うため strict=True で解決する（課金を伴う接続テストを寛容なキー解決で実送信しない）。
    try:
        keys.selected_cloud_provider(sys_s, strict=True)  # 入力中のキーでも廃止済み保存値では送信しない。
        # 保存済みのキーは上の判定と同じ相手（入力中の接続先）で解決する
        central_key = req.openai_api_key or keys.resolve_api_key(
            "openai", None, system_settings=pending, strict=True)
    except keys.InvalidCloudProviderConfigError as e:
        return {"ok": False, "provider": prov, "model": "", "detail": str(e)}
    if prov == "codex":
        from sherpa.providers import _codex_openai_compat_block_reason
        codex_model = model_catalog.codex_model("openai", pending)
        reason = _codex_openai_compat_block_reason(
            {}, explicit_openai_api_key=central_key, system_settings=pending)
        if reason is not None:
            return {"ok": False, "provider": "codex", "model": codex_model, "detail": reason}
        ok, detail = graph_extract._probe({"provider": "openai", "key": central_key, "model": codex_model,
                                          "openai_endpoint_override": pending},
                                         timeout=_ENDPOINT_TEST_TIMEOUT_S)
        return {"ok": ok, "provider": "codex", "model": codex_model,
                "detail": "接続OK" if ok else detail}
    if not agent_constructs.is_real_api_key(central_key):
        return {"ok": False, "provider": prov, "model": "", "detail": keys.NO_CENTRAL_KEY_MESSAGE}
    if prov == "connection":
        ok, detail, stages = _check_connection(central_key, pending)
        return {"ok": ok, "provider": prov, "model": "", "detail": detail, "stages": stages}
    model = model_catalog.resolve_model("openai", "chat", None, system_settings=pending)
    ok, detail = graph_extract._probe({"provider": "openai", "key": central_key, "model": model,
                                      "openai_endpoint_override": pending},
                                     timeout=_ENDPOINT_TEST_TIMEOUT_S)
    return {"ok": ok, "provider": "openai", "model": model, "detail": "接続OK" if ok else detail}


class OllamaTestReq(BaseModel):
    """管理画面「ローカル AI（Ollama）の既定接続先」の接続テスト（admin 専用・`POST /admin/settings/ollama-test`）。保存前の入力中の値でその場だけ試し、DB は書かない。"""
    ollama_url: str | None = None  # 空・省略時は保存済みの接続先（用途が回答なら中央の接続先・無ければ既定 localhost）。
    purpose: str | None = Field(default=None, pattern="^embed$")  # embed＝埋め込みの接続先を試し、埋め込みのモデルがあるかも確かめる


_OLLAMA_TEST_MAX_BYTES = 1_048_576
_OLLAMA_SHOW_MAX_MODELS = 8  # 道具の呼び出しへの対応を確かめるモデル数の上限


@base.extras_router.post("/admin/settings/ollama-test", tags=["管理者:全体設定"],
                    response_model=system.AdminOllamaTestResponse, response_model_exclude_unset=True)
def admin_ollama_test(req: OllamaTestReq, request: Request):
    """ローカル AI（Ollama）の既定接続先を、保存前の入力中の値でその場だけ試す（admin 専用・`/api/tags` を 1 回と、簡易回答・Codex のモデルへ `/api/show` を数回読む・DB は書かない・プロキシを通さず直接つなぐ）。
    実行を監査する（`ollama_endpoint.tested`・記録は host:port のみ）。監査の書き込みに失敗したら接続せず 500 で中断する。
    """
    import json as _json
    import time
    import urllib.request

    from sherpa import keys, llm
    u = base._current_user(request)
    base._require_admin(u)
    sys_s = store.get_system_settings()
    # ① 接続先を決めて形式を検証する（入力中の値 → 保存済みの中央 → 既定 localhost・不正なら通信しない）
    url = (settings_check._validate_central_ollama_url(req.ollama_url)
           or str(keys.resolve_ollama_url(None, system_settings=sys_s, purpose=req.purpose) or "").strip())
    hp = llm._canonical_host_port(url)
    if hp is None:
        raise HTTPException(422, "保存されている Ollama の接続先が不正です。接続先を入力し直してください")
    host = llm.format_host_port(hp[0], hp[1])
    # ② 接続の前に監査する（host:port だけ）
    try:
        store.audit(u["uid"], "ollama_endpoint.tested", "system_settings", None,
                    detail={"host": host, **({"purpose": "embed"} if req.purpose else {})}, outcome="success", severity="info")
    except Exception:
        base._log.critical("audit write failed for ollama_endpoint.tested (fail-closed) – probe を実行しません")
        raise HTTPException(500, "接続テストの監査記録に失敗したため中断しました")
    # ③ /api/tags を読む
    received = False
    try:
        with llm.no_proxy_requests(), llm.urlopen_no_redirect(
                llm.ollama_url(url, "/api/tags", extra_allowed={hp}, system_settings=sys_s),
                timeout=_ENDPOINT_TEST_TIMEOUT_S) as r:
            raw = r.read(_OLLAMA_TEST_MAX_BYTES + 1)
        received = True
        if len(raw) > _OLLAMA_TEST_MAX_BYTES:
            raise ValueError("response too large")
        data = _json.loads(raw)
        listed = data.get("models") if isinstance(data, dict) else None
        if not isinstance(listed, list) or not all(isinstance(m, dict) and isinstance(m.get("name"), str)
                                                   and m["name"].strip() for m in listed):
            raise TypeError("models is not a list")
    except Exception as e:
        return {"ok": False, "host": host, "models": [], "missing": [], "no_tools": [],
                "detail": ollama_probe.test_hint(e, hp[1]), "stages": check_steps.model_list(e, received=received)}
    names = sorted({str(m.get("name")) for m in listed if isinstance(m, dict) and m.get("name")})
    if req.purpose:
        return ollama_probe.embed_test_result(url, hp, host, names, sys_s, _ENDPOINT_TEST_TIMEOUT_S, _OLLAMA_TEST_MAX_BYTES)
    # ④ 使えるモデル一覧の Ollama のモデルと突き合わせる（タグ無しは `:latest` とみなす）
    wanted = ollama_probe.wanted_models(sys_s, hp)
    have = set(names)
    missing = ai_targets.missing_models(wanted, have)
    # ⑤ 道具の呼び出しが要るモデル（Ollama で答える Codex の欄）のうち取得済みのものへ `/api/show` を送り、`tools` を持たないものを挙げる
    catalog = model_catalog.get_catalog(sys_s)
    needs_tools: set[str] = set()
    defaults: set[str] = set()
    for provider, usage in ((model_catalog.codex_model_provider_key("ollama", sys_s), "codex"),):
        cell = (catalog.get(provider) or {}).get(usage) or {}
        needs_tools.update(m for m in (cell.get("allowed") or []) if m)
        default = cell.get("default") or model_catalog.hardcoded_fallback(provider, usage)
        if default:
            needs_tools.add(default)
            defaults.add(default)
    targets = sorted((m for m in needs_tools if ai_targets.model_installed(m, have)),
                     key=lambda m: (m not in defaults, m))
    no_tools: list[str] = []
    started = time.monotonic()
    for m in targets[:_OLLAMA_SHOW_MAX_MODELS]:
        left = _ENDPOINT_TEST_TIMEOUT_S - (time.monotonic() - started)
        if left <= 0:
            break
        try:
            show_req = urllib.request.Request(
                llm.ollama_url(url, "/api/show", extra_allowed={hp}, system_settings=sys_s),
                data=_json.dumps({"model": m}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with llm.no_proxy_requests(), llm.urlopen_no_redirect(show_req, timeout=left) as r:
                raw = r.read(_OLLAMA_TEST_MAX_BYTES + 1)
            if len(raw) > _OLLAMA_TEST_MAX_BYTES:
                continue
            caps = _json.loads(raw).get("capabilities")
        except Exception:
            continue
        if isinstance(caps, list) and "tools" not in caps:
            no_tools.append(m)
    return {"ok": True, "host": host, "models": names, "missing": missing, "no_tools": sorted(no_tools),
            "detail": "接続OK", "stages": check_steps.model_list()}
