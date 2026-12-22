"""システム系の追加エンドポイント（`sherpa/routers/extras/`）の出力を固定する補助（部品へ分ける前後で出力が変わらないことの網）。

試験（test_system_extras_golden.py）と期待値の作り直し・比べ（scripts/golden/system_extras_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- ケース（`_system_extras_golden_cases`）: 全体設定・お知らせ・API キーの行と外の世界の応答を合成で決め、`extras_router` を 1 つだけ
  入れた FastAPI へ TestClient で要求を順に送る。
- 差し替えるのは外部境界と依存先だけ: ログインと管理者の判定（入口の `_current_user`・`_require_admin`）・`sherpa.store` の読み書き
  （メモリの中の偽物）・ヘルスと通知・旧形式変換の道具の検出・取り込みアームの導入状況・道具の導入状況・接続テストの送信
  （`graph_extract._probe`・`sherpa.llm` の 3xx を追わない opener）・監査の下書き（本物を呼んで最後の形を残す）・鍵と秘密の生成・
  資料フォルダの実在の確認・Postgres への接続（呼ばれたら失敗させる）。このモジュール自身の関数は差し替えない。
- 持つ値: 応答の状態コードと本文の生の文字列（鍵の並びを見る）・外部境界の呼ばれた順と引数・`sherpa` のログ。
"""
from __future__ import annotations

import contextlib
import copy
import datetime as _dt
import difflib
import importlib
import itertools
import json
import logging
import os
import re
import secrets
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "system_extras"
CASES_GOLDEN = GOLDEN_DIR / "cases.json"
ROUTES_CASE = "route_table"

# 守ること: ケースの中ではこの接頭辞の環境変数を全部外し、ケースが決めた値だけを置く。
_ENV_PREFIXES = ("SHERPA_", "OPENAI_", "AZURE_", "OLLAMA_", "CODEX_", "ES_", "NEO4J_", "PG", "DATABASE_URL",
                 "GEMINI_", "AWS_", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
_BASE_ENV = {"SHERPA_POWERSHELL_BIN": "/nonexistent/sherpa-no-powershell",
             "SHERPA_SOFFICE_BIN": "/nonexistent/sherpa-no-soffice",
             "CODEX_HOME": "/nonexistent/sherpa-test-codex-home"}
_NOW_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}\+00:00")
FIXED = _dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=_dt.timezone.utc)
ADMIN = {"uid": "admin-a", "role": "admin"}
MEMBER = {"uid": "member-b", "role": "user"}


def part(name: str):
    """部品 `sherpa.routers.extras` の下位モジュール。"""
    return importlib.import_module(f"sherpa.routers.extras.{name}")


def home(name: str):
    """部品の最上位の名前 `name` を持つ下位モジュール（ちょうど 1 つ）。"""
    import pkgutil
    package = importlib.import_module("sherpa.routers.extras")
    found = [m for m in (part(i.name) for i in pkgutil.iter_modules(package.__path__)) if name in vars(m)]
    if len(found) != 1:
        raise KeyError(f"{name}: {[m.__name__ for m in found]}")
    return found[0]


def plain(value: Any) -> Any:
    """記録できる形へ（日時は `dt:` 付きの ISO・集合は並べ替え・鍵の並びは保つ）。"""
    if isinstance(value, _dt.datetime):
        return "dt:" + value.isoformat()
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(plain(v) for v in value)
    if isinstance(value, dict):
        return [[str(k), plain(v)] for k, v in value.items()]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return f"<{type(value).__name__}>"


def _when(value: Any) -> Any:
    return _dt.datetime.fromisoformat(value) if isinstance(value, str) else value


class _Patches:
    """属性の差し替えと戻し。戻すときは読んだ値を書き戻す（入口の転送を通っても置き場所の名前を消さない）。"""

    def __init__(self):
        self._undo: list[Callable[[], None]] = []

    def set(self, obj: Any, name: str, value: Any) -> None:
        old = getattr(obj, name)
        setattr(obj, name, value)
        self._undo.append(lambda: setattr(obj, name, old))

    def undo(self) -> None:
        while self._undo:
            self._undo.pop()()


class _Resp:
    def __init__(self, payload: bytes):
        self._p = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *a):
        return self._p


class _FakeOpener:
    """Ollama への送信（`sherpa.llm` の opener）の偽物。`http` の [部分一致, 応答] の先頭から選ぶ（応答 `{"raise": 種類}` は失敗）。"""

    def __init__(self, world: "World", name: str):
        self.world, self.name = world, name

    def open(self, req, timeout=None):
        if isinstance(req, urllib.request.Request):
            url, data, method = req.full_url, req.data, req.get_method()
            headers = sorted(k.lower() for k, _ in req.header_items())
        else:
            url, data, method, headers = str(req), None, "GET", []
        body = json.loads(data) if data else None
        self.world.log("http", self.name, method, url, body, headers,
                       round(timeout, 0) if isinstance(timeout, float) else timeout)
        target = url + " " + json.dumps(body, ensure_ascii=False)
        for part, value in self.world.spec.get("http", ()):
            if part in target:
                if isinstance(value, dict) and set(value) == {"raise"}:
                    raise _http_error(value["raise"])
                return _Resp(value.encode() if isinstance(value, str) else json.dumps(value).encode())
        raise _http_error("refused")


def _http_error(kind: str) -> BaseException:
    if kind == "refused":
        return urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
    if kind.startswith("http:"):
        return urllib.error.HTTPError("http://example.invalid/", int(kind[5:]), "error", {}, None)
    return TimeoutError("timed out")


class World:
    """1 ケースの外の世界。`spec` の行と応答を返し、呼ばれた順に `events` へ記録する。"""

    def __init__(self, spec: dict):
        self.spec = spec
        self.faults: dict = dict(spec.get("faults", {}))
        self.events: list[list] = []
        self.settings: dict = copy.deepcopy(spec.get("settings", {}))
        self.announcements: dict[int, dict] = {}
        for row in spec.get("announcements", []):
            row = {**row}
            for k in ("publish_at", "expire_at", "created_at", "updated_at"):
                row[k] = _when(row.get(k, FIXED if k in ("created_at", "updated_at") else None))
            self.announcements[row["id"]] = row
        self.keys: list[dict] = [{**r, **{k: _when(r.get(k)) for k in ("created_at", "revoked_at", "last_used_at",
                                                                         "expires_at")}}
                                 for r in spec.get("keys", [])]
        self.pending: list[dict] = []
        self.generated = 0

    def log(self, *event: Any) -> None:
        self.events.append(plain(list(event)))

    def fault(self, name: str, store_mod) -> None:
        kind = self.faults.get(name)
        if kind is None:
            return
        errors = {"raise": RuntimeError, "conflict": store_mod.OpenAIEndpointSettingsConflict,
                  "order": store_mod.AnnouncementOrderError, "client_op": store_mod.ClientOpIdConflictError,
                  "disallowed": store_mod.UserApiKeysDisallowedError, "quota": store_mod.SelfIssuedQuotaExceededError}
        raise errors[kind](f"fault injected ({name})")


def _store_fakes(w: World, store) -> dict[str, Callable]:
    """`sherpa.store` の読み書きの偽物（名前 → 関数）。"""

    def rec(name: str, value_fn: Callable):
        def _fn(*args, **kw):
            w.log("store." + name, list(args), kw)
            if w.faults.get(name) == "none":
                return None
            w.fault(name, store)
            return value_fn(*args, **kw)
        return _fn

    def ann_copy(i):
        row = w.announcements.get(i)
        return dict(row) if row else None

    def create(uid, title, body, **kw):
        new_id = max([99, *w.announcements]) + 1
        w.announcements[new_id] = {"id": new_id, "author_uid": uid, "title": title, "body": body, **kw,
                                   "created_at": FIXED, "updated_at": FIXED}
        return dict(w.announcements[new_id])

    def update(i, **kw):
        row = w.announcements.get(i)
        if row is None:
            return None
        for k, v in kw.items():
            if v is not None or k in ("publish_at", "expire_at"):
                row[k] = v
        return dict(row)

    def apply(uid, updates, secret_keys=frozenset()):
        for k, v in updates.items():
            if v is None:
                w.settings.pop(k, None)
            else:
                w.settings[k] = v

    def list_keys(owner_uid=None):
        return [dict(r) for r in w.keys if owner_uid is None or r.get("owner_uid") == owner_uid]

    def insert(key_hash, prefix, label, created_by, **kw):
        return {"id": 7, "key_prefix": prefix, "label": label, "created_at": FIXED, **kw}

    def revoke(key_id, uid, owner_uid=None):
        for r in w.keys:
            if r["id"] == key_id and (owner_uid is None or r.get("owner_uid") == owner_uid):
                return {**r, "revoked_at": r.get("revoked_at") or FIXED}
        return None

    def recover(client_op_id, uid, created_by=None, owner_uid=None):
        for r in w.keys:
            if r.get("client_op_id") == client_op_id:
                return {**r, "revoked_at": FIXED}
        return None

    return {
        "list_worlds_db": lambda: [],
        "get_system_settings": rec("get_system_settings", lambda: dict(w.settings)),
        "get_settings": rec("get_settings", lambda uid: {}),
        "list_document_worlds": rec("list_document_worlds", lambda: list(w.spec.get("document_worlds", []))),
        "count_users_with_personal_keys": rec("count_users_with_personal_keys",
                                              lambda: w.spec.get("personal_keys_in_use", 0)),
        "count_self_issued_active_api_keys": rec("count_self_issued_active_api_keys",
                                                 lambda: w.spec.get("self_issued_active", 0)),
        "apply_system_settings_and_revoke_if_disabled": rec("apply_system_settings_and_revoke_if_disabled", apply),
        "purge_personal_api_keys": rec("purge_personal_api_keys", lambda actor=None: None),
        "list_announcements": rec("list_announcements", lambda limit=20, offset=0, published_only=True: [
            dict(r) for r in w.announcements.values() if r["published"] or not published_only][offset:offset + limit]),
        "create_announcement": rec("create_announcement", create),
        "get_announcement": rec("get_announcement", ann_copy),
        "update_announcement": rec("update_announcement", update),
        "delete_announcement": rec("delete_announcement", lambda i: w.announcements.pop(i, None) and None),
        "restore_announcement_state": rec("restore_announcement_state", lambda i, before: None),
        "restore_announcement": rec("restore_announcement", lambda before: None),
        "audit": rec("audit", lambda *a, **k: None),
        "insert_api_key": rec("insert_api_key", insert),
        "list_api_keys": rec("list_api_keys", list_keys),
        "count_ext_api_calls_by_key": rec("count_ext_api_calls_by_key",
                                          lambda ids: {int(k): v for k, v in w.spec.get("call_counts", {}).items()}),
        "revoke_api_key": rec("revoke_api_key", revoke),
        "revoke_unconfirmed_key_by_client_op_id": rec("revoke_unconfirmed_key_by_client_op_id", recover),
    }


def _deps_fakes(w: World) -> list[tuple[Any, str, Any]]:
    """`sherpa.store` 以外の外部境界と依存先の偽物（[モジュール, 名前, 値]）。"""
    import psycopg

    from sherpa import health, llm, notifications, required_tools, worlds
    from sherpa.ext import audit, auth as ext_auth
    from sherpa.ingest import arms as ingest_arms
    from sherpa.ingest import graph_extract
    from sherpa.ingest.arms.legacy_convert import office_probe, soffice

    def rec(name: str, value_fn: Callable):
        def _fn(*args, **kw):
            w.log(name, list(args), kw)
            if w.faults.get(name):
                raise RuntimeError(f"fault injected ({name})")
            return value_fn(*args, **kw)
        return _fn

    real_start_audit = audit.start_audit

    def start_audit(request, actor, action, resource_type, resource_id=None):
        w.log("ext_api.start_audit", actor, action, resource_type, resource_id)
        pending = real_start_audit(request, actor, action, resource_type, resource_id=resource_id)
        w.pending.append(pending)
        return pending

    def generate_key():
        w.generated += 1
        return f"fake-generated-key-{w.generated:04d}-not-a-real-key"

    def resolve_world(wid, **kw):
        w.log("worlds.resolve_external_world", wid)
        state = w.spec.get("worlds", {}).get(wid, "not_found")
        if state == "error":
            raise worlds.ExternalResolverError("registry down")
        return worlds.ExternalWorldResolution(state, None)

    def pg_connect(*a, **k):
        w.log("psycopg.connect")
        raise RuntimeError("no database in this golden")

    probe = w.spec.get("probe", [True, "ok"])
    return [
        (health, "summary", rec("health.summary", lambda force=False: w.spec.get(
            "health_summary", {"status": "ok", "checked_at": "2026-01-02T03:04:05+00:00"}))),
        (health, "snapshot", rec("health.snapshot", lambda force=False: {
            "status": "ok", "checked_at": "2026-01-02T03:04:05+00:00", "components": [{"id": "pg", "status": "ok"}]})),
        (health, "ai_snapshot", rec("health.ai_snapshot", lambda uid, force=False: [{"id": "ai", "status": "ok"}])),
        (health, "search_snapshot", rec("health.search_snapshot", lambda uid, force=False: [{"id": "es", "status": "ok"}])),
        (notifications, "list_notifications", rec("notifications.list_notifications",
                                                  lambda *, is_admin, uid=None: [{"kind": "run", "admin": is_admin}])),
        (required_tools, "snapshot", rec("required_tools.snapshot", lambda force=False: [{"id": "tool", "installed": True}])),
        (ingest_arms, "arm_availability", rec("arms.arm_availability", lambda: {
            name: name != "vision" for name in ingest_arms.known_arm_names()})),
        (soffice, "soffice_available", rec("legacy_convert.soffice_available",
                                            lambda: w.spec.get("soffice") is not None)),
        (soffice, "soffice_version", rec("legacy_convert.soffice_version", lambda: w.spec.get("soffice"))),
        (office_probe, "powershell_available", rec("legacy_convert.powershell_available", lambda: False)),
        (office_probe, "office_com_healthz", rec("legacy_convert.office_com_healthz", lambda: w.spec.get("office_com"))),
        (graph_extract, "_probe", rec("graph_extract._probe", lambda cfg, timeout=None: tuple(probe))),
        (llm, "_NO_REDIRECT_OPENER", _FakeOpener(w, "opener")),
        (llm, "_NO_REDIRECT_NO_PROXY_OPENER", _FakeOpener(w, "opener_no_proxy")),
        (audit, "start_audit", start_audit),
        (ext_auth, "_generate_key", generate_key),
        (secrets, "token_urlsafe", lambda n=None: f"fake-webhook-secret-{n}"),
        (worlds, "resolve_external_world", resolve_world),
        (worlds, "accessible_world_ids", rec("worlds.accessible_world_ids", lambda uid: w.spec.get("accessible"))),
        (psycopg, "connect", pg_connect),
    ]


class _LogTap(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.seen: list[list] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.seen.append([record.name, record.levelname, _NOW_RE.sub("<now>", record.getMessage())])


@contextlib.contextmanager
def world(spec: dict):
    """`spec` の外の世界を組み、終わったら差し替えと環境変数を全部戻す。"""
    from fastapi import HTTPException

    from sherpa import store

    base = part("base")
    w = World(spec)
    patches = _Patches()
    saved_env = dict(os.environ)
    for name in [n for n in os.environ if n.startswith(_ENV_PREFIXES)]:
        del os.environ[name]
    os.environ.update(_BASE_ENV)
    os.environ.update(spec.get("env", {}))
    logger = logging.getLogger("sherpa")
    tap, saved_level = _LogTap(), logger.level
    logger.addHandler(tap)
    logger.setLevel(logging.WARNING)
    w.logs = tap.seen
    user = spec.get("user", ADMIN)

    def current_user(request, **kw):
        w.log("current_user", user if isinstance(user, str) else user["uid"])
        if user == "401":
            raise HTTPException(401, "ログインが必要です")
        if user == "db_down":
            raise RuntimeError("auth database unreachable")
        return dict(user)

    def require_admin(u):
        w.log("require_admin", u.get("role"))
        if u.get("role") != "admin":
            raise HTTPException(403, "管理者権限が必要です")
        return u

    try:
        patches.set(base, "_current_user", current_user)
        patches.set(base, "_require_admin", require_admin)
        for name, fn in _store_fakes(w, store).items():
            patches.set(store, name, fn)
        for obj, name, value in _deps_fakes(w):
            patches.set(obj, name, value)
        for name, value in spec.get("consts", {}).items():
            patches.set(home(name), name, value)
        yield w
    finally:
        patches.undo()
        logger.removeHandler(tap)
        logger.setLevel(saved_level)
        os.environ.clear()
        os.environ.update(saved_env)


def _client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(part("base").extras_router)
    return TestClient(app, raise_server_exceptions=False)


def _ordered_events(events: list) -> list:
    """同一要求内で並行する診断だけ、記録の順を固定する。"""
    parallel = {"health.snapshot", "health.ai_snapshot", "health.search_snapshot"}
    out = []
    for concurrent, group in itertools.groupby(events, key=lambda event: event[0] in parallel):
        out.extend(sorted(group, key=lambda event: event[0]) if concurrent else group)
    return out


def case_run(spec: dict) -> dict:
    """ケースの要求を順に送った結果（応答ごとの状態コードと本文・呼ばれた順・ログ）。"""
    client = _client()
    responses: list = []
    with world(spec) as w:
        for method, path, *rest in spec["requests"]:
            body = rest[0] if rest else None
            w.log("request", method, path)
            r = client.request(method, path, **({"json": body} if body is not None else {}))
            for pending in w.pending:
                w.log("audit_pending", pending)
            w.pending.clear()
            responses.append([r.status_code, _NOW_RE.sub("<now>", r.text)])
        events, logs = _ordered_events(w.events), list(w.logs)
    return {"responses": responses, "events": events, "logs": logs}


def route_table() -> list:
    """`extras_router` のルートの並び（メソッド・パス・名前・タグ・応答の型・状態コード・応答の説明の鍵）。"""
    out = []
    for route in part("base").extras_router.routes:
        model = getattr(route, "response_model", None)
        out.append([sorted(route.methods), route.path, route.name, list(route.tags),
                    getattr(model, "__name__", None), route.status_code, [str(k) for k in (route.responses or {})],
                    [p.name for p in route.dependant.query_params + route.dependant.header_params]])
    return out


# ---- ケースの一覧・期待値 ----

def _cases() -> dict:
    import _system_extras_golden_cases as cases
    return cases.CASES


def all_cases() -> list[str]:
    return [ROUTES_CASE, *_cases()]


def case_payload(name: str) -> Any:
    if name == ROUTES_CASE:
        return {"routes": route_table()}
    return case_run(_cases()[name])


def read_golden(path: Path = CASES_GOLDEN) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _compact(value: Any, depth: int = 0) -> str:
    """ケース → 鍵 → 列の 1 要素を 1 行にした JSON（差分を行で読める・ファイルを膨らませない）。"""
    pad = " " * (depth + 1)
    if isinstance(value, dict) and depth < 2 and value:
        body = ",\n".join(f"{pad}{json.dumps(k, ensure_ascii=False)}: {_compact(v, depth + 1)}" for k, v in value.items())
        return "{\n" + body + "\n" + " " * depth + "}"
    if isinstance(value, list) and depth == 2 and value:
        body = ",\n".join(pad + json.dumps(v, ensure_ascii=False) for v in value)
        return "[\n" + body + "\n" + " " * depth + "]"
    return json.dumps(value, ensure_ascii=False)


def write_golden(data: dict, path: Path = CASES_GOLDEN) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_compact(data) + "\n", encoding="utf-8")


def diff_lines(old: Any, new: Any, name: str) -> list[str]:
    a = json.dumps(old, ensure_ascii=False, indent=1).splitlines()
    b = json.dumps(new, ensure_ascii=False, indent=1).splitlines()
    return [line.rstrip("\n") for line in difflib.unified_diff(a, b, f"old/{name}", f"new/{name}", n=2, lineterm="")]


def import_check(repo: Path) -> None:
    """`repo` の sherpa が読まれていることを確かめる（比べる側の木の取り違えを防ぐ）。"""
    import sherpa
    for mod in (sherpa, part("base")):
        if not Path(mod.__file__).resolve().is_relative_to(repo.resolve()):
            raise SystemExit(f"{mod.__name__} が {repo} から読まれていません: {mod.__file__}")

