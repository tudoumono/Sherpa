"""回答のモデルの併用と、回答と埋め込みの独立（5 つの組み合わせ）。
Ollama は偽の HTTP の受け口（127.0.0.1）で受け、Azure への送信は送る所を偽物に替えて数える。DB・本物の AI にはつながない。
設計: docs/design/settings.md「使えるモデル」
"""
from __future__ import annotations

import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from starlette.requests import Request

from sherpa import ai_targets, embeddings, llm, model_catalog, store
from sherpa.ingest import graph_extract
from sherpa.providers import _select_provider
from sherpa.routers import system as system_router
from sherpa.routers.extras import base as extras_base
from sherpa.routers.extras import probes, settings as settings_router, settings_view
from scripts.doctor_parts import cloud_probe, ollama_probe

AZ_URL = "https://example-res.openai.azure.com/openai/v1"
AZ_HOST = "example-res.openai.azure.com"
AZ_KEY = "sk-fake-azure-key-0001"
AZ_CODEX = "codex-deploy-a"
OL_CODEX = "gpt-oss:20b"
OL_EMBED = "bge-m3"


@pytest.fixture(autouse=True)
def _embedding_enabled(monkeypatch):
    """ほかの試験が読み込みのときに入れる「埋め込みを止める」環境変数の影響を受けない。"""
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)


class _Ollama:
    """偽の Ollama。受けた要求の（パス・見出し・本文）を残す。"""

    def __init__(self):
        self.requests: list[tuple[str, dict, dict]] = []
        owner = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, body: dict):
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                owner.requests.append((self.path, dict(self.headers), {}))
                self._reply({"models": [{"name": OL_CODEX}, {"name": f"{OL_EMBED}:latest"}]})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                owner.requests.append((self.path, dict(self.headers), body))
                if self.path == "/api/show":
                    self._reply({"capabilities": ["completion", "tools"]})
                elif self.path == "/v1/embeddings":
                    self._reply({"data": [{"index": i, "embedding": [0.1, 0.2, 0.3]}
                                          for i, _ in enumerate(body.get("input") or [])]})
                else:
                    self._reply({})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def servers():
    made = [_Ollama() for _ in range(3)]
    yield made
    for s in made:
        s.close()


@pytest.fixture
def azure_calls(monkeypatch):
    """Azure へ出ていく要求（埋め込み・接続テスト・診断）を数える。Azure 以外の送信はそのまま通す。"""
    calls: list[tuple[str, object]] = []
    real_post = llm.post_json

    def post_json(url, headers, body, timeout=90):
        if AZ_HOST in str(url):
            calls.append(("post_json", body.get("model")))
            return {"data": [{"index": i, "embedding": [0.5, 0.5]} for i, _ in enumerate(body.get("input") or [])]}
        return real_post(url, headers, body, timeout)

    monkeypatch.setattr(llm, "post_json", post_json)
    monkeypatch.setattr(graph_extract, "_probe",
                        lambda cfg, timeout=None: (calls.append(("probe", cfg.get("model"))) or (True, "")))
    monkeypatch.setattr(graph_extract, "complete_json",
                        lambda system, user, cfg, timeout=None: calls.append(("complete_json", cfg.get("model"))) or "{}")
    return calls


@pytest.fixture(autouse=True)
def _codex_cli_present(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/codex" if name == "codex" else None)


def _catalog(codex: str | None = None, ollama_codex: str | None = None) -> dict:
    cat: dict = {}
    if codex:
        cat["codex"] = {"codex": {"allowed": [codex], "default": codex}}
    if ollama_codex:
        cat["ollama"] = {"codex": {"allowed": [ollama_codex], "default": ollama_codex}}
    return cat


def _azure() -> dict:
    return {"cloud_provider": "openai", "openai_endpoint_kind": "azure", "openai_base_url": AZ_URL,
            "openai_api_key": AZ_KEY}


def _combos(a: str, b: str) -> dict:
    """5 つの組み合わせ: (全体設定, 回答の接続先ごとの期待 {接続先: (モデル, Ollama の宛先)}, 埋め込みの期待 (提供元, 宛先))。"""
    return {
        "1_azure_azure": ({**_azure(), "model_catalog": _catalog(AZ_CODEX)},
                          {"openai": (AZ_CODEX, None)}, ("openai", None)),
        "2_azure_ollama_embed": ({**_azure(), "embed_provider": "ollama", "ollama_embed_url": b,
                                  "model_catalog": _catalog(AZ_CODEX)},
                                 {"openai": (AZ_CODEX, None)}, ("ollama", b)),
        "3_ollama_same_server": ({"ollama_url": a, "embed_provider": "ollama", "model_catalog": _catalog(None, OL_CODEX)},
                                 {"ollama": (OL_CODEX, a)}, ("ollama", a)),
        "4_ollama_other_server": ({"ollama_url": a, "embed_provider": "ollama", "ollama_embed_url": b,
                                   "model_catalog": _catalog(None, OL_CODEX)},
                                  {"ollama": (OL_CODEX, a)}, ("ollama", b)),
        "5_both_answers": ({**_azure(), "ollama_url": a, "embed_provider": "ollama", "ollama_embed_url": b,
                            "model_catalog": _catalog(AZ_CODEX, OL_CODEX)},
                           {"openai": (AZ_CODEX, None), "ollama": (OL_CODEX, a)}, ("ollama", b)),
    }


COMBOS = ("1_azure_azure", "2_azure_ollama_embed", "3_ollama_same_server", "4_ollama_other_server", "5_both_answers")


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b""})


def _use(monkeypatch, sys_s: dict, user: dict) -> None:
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: dict(sys_s))
    monkeypatch.setattr(store, "get_settings", lambda uid: dict(user))
    monkeypatch.setattr(store, "audit", lambda *a, **k: None)
    monkeypatch.setattr(system_router, "_current_user", lambda request: {"uid": "u1", "role": "admin"})
    monkeypatch.setattr(extras_base, "_current_user", lambda request: {"uid": "admin", "role": "admin"})
    monkeypatch.setattr(extras_base, "_require_admin", lambda u: None)


def _answer_views(monkeypatch, sys_s: dict, provider: str) -> dict:
    """同じ設定で、実際の回答・画面の接続テスト・管理画面の確かめ・診断が答える（モデル, Ollama の宛先）。"""
    user = {"agent": "codex", "codex_model_provider": provider}
    _use(monkeypatch, sys_s, user)
    views: dict = {}
    p = _select_provider(user, sys_s)
    assert p.__class__.__name__ == "CodexProvider", getattr(p, "howto", p)
    views["実際の回答"] = (p.model, p._ollama_base_url)
    t = ai_targets.codex_target(user, sys_s)
    views["システムの確かめ"] = (t.model, t.base)
    got = system_router.settings_test(system_router.TestReq(provider="codex"), _request())
    views["画面の接続テスト"] = (got["model"], p._ollama_base_url if got["ok"] else "NG")
    if provider == "openai":
        admin = probes.admin_openai_endpoint_test(probes.OpenaiEndpointTestReq(provider="codex"), _request())
        assert admin["ok"], admin
        views["管理画面の確かめ"] = (admin["model"], None)
        assert cloud_probe._run_raw_llm_probe("openai", sys_s, purpose="codex") is None
    else:
        usages = ollama_probe._resolve_ollama_usages(sys_s, [user])
        codex_rows = [(u["model"], u["url"]) for u in usages if "Codex(Ollama) 実行モデル" in u["purposes"]]
        assert len(codex_rows) == 1
        views["診断"] = codex_rows[0]
    return views


@pytest.mark.parametrize("combo", COMBOS)
def test_answer_model_and_target_agree_everywhere(combo, servers, azure_calls, monkeypatch):
    a, b, _c = (s.url for s in servers)
    sys_s, answers, _embed = _combos(a, b)[combo]
    for provider, (model, base) in answers.items():
        azure_calls.clear()
        views = _answer_views(monkeypatch, sys_s, provider)
        if provider == "openai":
            assert [m for _k, m in azure_calls] == [model, model, model]   # 画面の接続テスト・管理画面・診断
            views["診断"] = (azure_calls[-1][1], None)
        else:
            assert azure_calls == []
        assert views == {k: (model, base) for k in views}, views


def test_admin_ollama_test_checks_tools_of_ollama_answer_model(servers, azure_calls, monkeypatch):
    a, b, _c = (s.url for s in servers)
    sys_s, _answers, _embed = _combos(a, b)["5_both_answers"]
    _use(monkeypatch, sys_s, {})
    got = probes.admin_ollama_test(probes.OllamaTestReq(ollama_url=a), _request())
    assert got["ok"] and OL_CODEX not in got["missing"]
    shown = [body["model"] for path, _h, body in servers[0].requests if path == "/api/show"]
    assert shown == [OL_CODEX]   # Azure のデプロイ名は Ollama へ問い合わせない
    assert azure_calls == []


def test_empty_ollama_codex_cell_behaves_as_before(monkeypatch, servers):
    a = servers[0].url
    assert model_catalog.get_catalog({})["ollama"]["codex"] == {"allowed": [], "default": ""}
    user = {"agent": "codex", "codex_model_provider": "ollama"}
    # 欄が空: Ollama の回答は codex/codex を使う
    sys_s = {"ollama_url": a, "model_catalog": _catalog(OL_CODEX)}
    _use(monkeypatch, sys_s, user)
    assert _select_provider(user, sys_s).model == OL_CODEX
    assert ai_targets.codex_target(user, sys_s).model == OL_CODEX
    # 欄が空で codex/codex も組み込みの既定のまま: 今と同じ文で止める
    sys_s = {"ollama_url": a}
    _use(monkeypatch, sys_s, user)
    p = _select_provider(user, sys_s)
    assert p.__class__.__name__ == "_UnwiredProvider"
    assert p.howto == ("管理画面の「使えるモデル」で Codex の列に Ollama のモデル名（例 gpt-oss:20b）を登録してください"
                       "（既定の OpenAI 向けの名前のままでは動きません）")


def test_azure_answer_ignores_ollama_cell(monkeypatch):
    user = {"agent": "codex", "codex_model_provider": "openai"}
    sys_s = {**_azure(), "model_catalog": _catalog(None, OL_CODEX)}
    _use(monkeypatch, sys_s, user)
    p = _select_provider(user, sys_s)
    assert p.__class__.__name__ == "_UnwiredProvider" and "デプロイ名" in p.howto


def test_ollama_codex_cell_uses_codex_name_rule():
    ok = model_catalog.validate_catalog({"ollama": {"codex": {"allowed": ["gpt-oss:20b"], "default": "gpt-oss:20b"}}})
    assert ok == {"ollama": {"codex": {"allowed": ["gpt-oss:20b"], "default": "gpt-oss:20b"}}}
    with pytest.raises(ValueError, match="64文字以内"):
        model_catalog.validate_catalog({"ollama": {"codex": {"allowed": ["m" * 65], "default": ""}}})
    model_catalog.validate_catalog({"ollama": {"chat": {"allowed": ["m" * 65], "default": ""}}})


# ===== 回答と埋め込みの独立 =====

def _embed_view(sys_s: dict) -> tuple:
    """埋め込みの送り先と、索引に刻む印の材料（提供元・モデル・次元）。"""
    c = embeddings.cfg(None, system_settings=sys_s, probe=False, index_dim=1024)
    return (c["provider"], c.get("url"), c["model"], c["dim"]) if c else None


@pytest.mark.parametrize("combo", COMBOS)
def test_embed_goes_only_where_expected_without_keys(combo, servers, azure_calls, monkeypatch):
    a, b, c = servers
    sys_s, _answers, (kind, url) = _combos(a.url, b.url)[combo]
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: dict(sys_s))
    cfg = embeddings.cfg(None, system_settings=sys_s, probe=False, index_dim=3)
    assert cfg["provider"] == kind and cfg.get("url") == url
    vecs, failure = embeddings.reach_with_failure(["本文"], cfg)
    assert failure is None and vecs
    to_ollama = {s.url: [r for r in s.requests if "embed" in r[0]] for s in servers}
    if kind == "openai":
        assert azure_calls == [("post_json", cfg["model"])]
        assert not any(to_ollama.values())
    else:
        assert azure_calls == []
        assert [u for u, reqs in to_ollama.items() if reqs] == [url]
    for s in servers:
        for _path, headers, _body in s.requests:
            names = {h.lower() for h in headers}
            assert not names & {"authorization", "api-key"}, headers


@pytest.mark.parametrize("combo", COMBOS[1:])
def test_answer_changes_do_not_move_embed(combo, servers, monkeypatch):
    a, b, c = (s.url for s in servers)
    sys_s, _answers, _embed = _combos(a, b)[combo]
    before = _embed_view(sys_s)
    changed = {**sys_s, "model_catalog": _catalog("other-deploy", "qwen3:8b")}
    if sys_s.get("ollama_embed_url"):
        changed["ollama_url"] = c   # 埋め込みの宛先を明示していれば、中央の回答の宛先を替えても動かない
    assert _embed_view(changed) == before
    # 個人の Ollama の宛先は回答だけに効く
    user = {"agent": "codex", "codex_model_provider": "ollama", "ollama_url": c}
    _use(monkeypatch, changed, user)
    if "ollama" in _answers:
        p = _select_provider(user, changed)
        assert p._ollama_base_url == c and p._openai_api_key is None
    assert embeddings.cfg(user, system_settings=changed, probe=False, index_dim=1024)["url"] == before[1]


def test_ollama_down_sends_nothing_to_azure(azure_calls, monkeypatch):
    dead = "http://127.0.0.1:9"
    sys_s = {**_azure(), "ollama_url": dead, "embed_provider": "ollama", "ollama_embed_url": dead,
             "model_catalog": _catalog(AZ_CODEX, OL_CODEX), "embed_request_timeout_s": 10}
    user = {"agent": "codex", "codex_model_provider": "ollama"}
    _use(monkeypatch, sys_s, user)
    monkeypatch.setattr(embeddings, "_sleep", lambda seconds: None)
    vecs, failure = embeddings.reach_with_failure(["本文"], embeddings.cfg(None, system_settings=sys_s, probe=False))
    assert vecs is None and failure is not None
    p = _select_provider(user, sys_s)
    assert p._ollama_base_url == dead and p._openai_api_key is None and p.model == OL_CODEX
    got = system_router.settings_test(system_router.TestReq(provider="codex"), _request())
    assert got["ok"] is False
    assert azure_calls == []


# ===== 「自動」のまま埋め込みが替わる保存を断る =====

def _put(monkeypatch, sys_s: dict | Exception, body: dict, *, worlds=("w1",)):
    saved: list = []
    audits: list = []
    def _settings(**kw):
        if isinstance(sys_s, Exception):
            raise sys_s
        return dict(sys_s)
    monkeypatch.setattr(store, "get_system_settings", _settings)
    if isinstance(worlds, Exception):
        def _fail():
            raise worlds
        monkeypatch.setattr(store, "list_document_worlds", _fail)
    else:
        monkeypatch.setattr(store, "list_document_worlds", lambda: list(worlds))
    monkeypatch.setattr(store, "apply_system_settings_and_revoke_if_disabled",
                        lambda uid, updates, secret_keys=frozenset(): saved.append(dict(updates)))
    monkeypatch.setattr(store, "audit", lambda *a, **k: audits.append(k))
    monkeypatch.setattr(extras_base, "_current_user", lambda request: {"uid": "admin", "role": "admin"})
    monkeypatch.setattr(extras_base, "_require_admin", lambda u: None)
    monkeypatch.setattr(settings_view, "_admin_settings_view", lambda: {"ok": True})
    req = settings_router.SystemSettingsReq(**body)
    try:
        settings_router.admin_settings_put(req, _request())
    except Exception as e:  # HTTPException
        return getattr(e, "status_code", None), getattr(e, "detail", None), saved, audits
    return 200, None, saved, audits


_OLLAMA_AUTO = {"ollama_url": "http://127.0.0.1:11434"}


def test_saving_azure_key_refused_when_auto_embed_would_leave_ollama(monkeypatch):
    status, detail, saved, audits = _put(monkeypatch, _OLLAMA_AUTO, {"openai_api_key": AZ_KEY})
    assert status == 422 and "先に埋め込みの接続先を選んでください" in detail
    assert saved == []
    assert audits and audits[0].get("reason") == "embed_target_would_change"


def test_saving_stops_when_current_settings_cannot_be_read(monkeypatch):
    status, _d, saved, _a = _put(monkeypatch, RuntimeError("db down"), {"openai_api_key": AZ_KEY})
    assert status == 500 and saved == []


def test_saving_explicit_cloud_without_key_is_refused_too(monkeypatch):
    status, detail, saved, _a = _put(monkeypatch, _OLLAMA_AUTO, {"cloud_provider": "openai"})
    assert status == 422 and saved == []


def test_unreadable_document_ledger_counts_as_having_documents(monkeypatch):
    status, _d, saved, _a = _put(monkeypatch, _OLLAMA_AUTO, {"openai_api_key": AZ_KEY}, worlds=RuntimeError("db down"))
    assert status == 422 and saved == []


@pytest.mark.parametrize("embed_provider", ["ollama", "auto"])
def test_saving_with_explicit_embed_target_passes(monkeypatch, embed_provider):
    status, _d, saved, _a = _put(monkeypatch, _OLLAMA_AUTO,
                                 {"openai_api_key": AZ_KEY, "embed_provider": embed_provider})
    assert status == 200 and saved and saved[0]["openai_api_key"] == AZ_KEY


def test_explicit_ollama_embed_keeps_index_material(monkeypatch):
    before = _embed_view(_OLLAMA_AUTO)
    status, _d, saved, _a = _put(monkeypatch, _OLLAMA_AUTO, {"openai_api_key": AZ_KEY, "embed_provider": "ollama"})
    assert status == 200
    after = ai_targets.settings_after(_OLLAMA_AUTO, saved[0])
    assert _embed_view(after) == before


def test_no_documents_or_azure_environment_is_unchanged(monkeypatch):
    status, _d, saved, _a = _put(monkeypatch, _OLLAMA_AUTO, {"openai_api_key": AZ_KEY}, worlds=())
    assert status == 200 and saved
    azure_now = {**_azure(), "model_catalog": _catalog(AZ_CODEX)}
    status, _d, saved, _a = _put(monkeypatch, azure_now, {"openai_api_key": "sk-fake-azure-key-0002"})
    assert status == 200 and saved
    status, _d, saved, _a = _put(monkeypatch, _OLLAMA_AUTO, {"model_catalog": _catalog(None, OL_CODEX)})
    assert status == 200 and saved


def test_admin_can_still_move_embed_to_cloud_in_the_order_the_message_tells(monkeypatch):
    """案内の順番（埋め込みを Ollama に固定 → キーを保存 → 「回答と同じクラウド」に戻す）なら、埋め込みも替えられる。"""
    from sherpa import ai_targets
    monkeypatch.setattr(ai_targets, "_embed_provider_of",
                        lambda s: "ollama" if s.get("embed_provider") == "ollama" or not s.get("openai_api_key") else "openai")
    monkeypatch.setattr("sherpa.store.list_document_worlds", lambda: ["w"])
    start = {}
    pinned = {"embed_provider": "ollama"}
    with_key = {**pinned, "openai_api_key": "k"}
    assert ai_targets.embed_switch_blocked(start, {"openai_api_key": "k"})
    assert not ai_targets.embed_switch_blocked(start, pinned)
    assert not ai_targets.embed_switch_blocked(pinned, with_key)
    assert not ai_targets.embed_switch_blocked(with_key, {"openai_api_key": "k"})
