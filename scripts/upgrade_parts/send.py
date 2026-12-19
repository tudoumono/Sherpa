"""外部へ送る範囲（診断の 3-1〜3-14）と、外部への送信に変わる経路ごとの当たる人数。
守ること: 出すのは有無・分類・人数だけ。キー・宛先・モデル名・利用者名を出さない。
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from sherpa.store import external_send as es

from . import common, routes

_PLACEHOLDER = ("sk-REPLACE_ME", "REPLACE_ME")
# 外部への送り先が変わる経路は、新版が初めて起きたときに承認待ちになる（移行は止めない）
HELD = "。上げた後、管理者が決めるまで送らずに止まります"
_AZURE = re.compile(r"^https://[^/]+\.(openai\.azure\.com|services\.ai\.azure\.com)(/|$)", re.IGNORECASE)


# ---- DB の読み取り（1 つずつの小さな問い合わせ）

def system_values(conn, keys) -> dict:
    """全体の設定のうち `keys` の値（無い欄は入れない）。"""
    rows = conn.execute("SELECT key, value FROM system_settings WHERE key = ANY(%s)", (list(keys),)).fetchall()
    return {r["key"]: r["value"] for r in rows}


def active_users(conn) -> list[dict]:
    """有効な利用者ごとの AI の選択・接続先・個人の Ollama の宛先の有無・個人ファイルの有無。"""
    return conn.execute(
        "SELECT u.uid, s.agent, s.codex_model_provider, coalesce(s.ollama_url,'') <> '' AS own_ollama, "
        "  EXISTS (SELECT 1 FROM personal_workspace_files f WHERE f.user_id=u.uid AND f.status='uploaded') AS has_files "
        "FROM users u LEFT JOIN user_settings s ON s.user_id=u.uid WHERE u.status='active' ORDER BY u.uid").fetchall()


def admin_row(conn) -> dict | None:
    return conn.execute("SELECT codex_model_provider, coalesce(openai_api_key,'') <> '' AS own_key "
                        "FROM user_settings WHERE user_id='admin'").fetchone()


def active_api_keys(conn) -> tuple[int, int]:
    """有効なキーの総数と権限未設定数。旧スキーマでも読み取りだけで確認する。"""
    has_column = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='api_keys'::regclass "
        "AND attname='permissions' AND NOT attisdropped) AS present").fetchone()["present"]
    pending = "permissions IS NULL" if has_column else "TRUE"
    row = conn.execute(
        f"SELECT count(*) AS n, count(*) FILTER (WHERE {pending}) AS pending "
        "FROM api_keys WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now())").fetchone()
    return row["n"], row["pending"]


def retired_api_calls(conn) -> int:
    return conn.execute("SELECT count(*) AS n FROM audit_log WHERE action='ext_api.answer' "
                        "AND created_at > now() - interval '90 days'").fetchone()["n"]


def personal_key_holders(conn) -> int:
    return conn.execute("SELECT count(*) AS n FROM user_settings WHERE coalesce(openai_api_key,'') <> ''").fetchone()["n"]


def personal_ollama(conn) -> tuple[int, int]:
    r = conn.execute("SELECT count(*) AS n, count(DISTINCT rtrim(ollama_url,'/')) AS d FROM user_settings "
                     "WHERE coalesce(ollama_url,'') <> ''").fetchone()
    return r["n"], r["d"]


# ---- 判定

def _text(v) -> str:
    return v if isinstance(v, str) else ("" if v is None else json.dumps(v))


def key_state(sys_s: dict) -> str:
    """中央のキーの状態（none / real / invalid_endpoint）。値は見ない。"""
    key = _text(sys_s.get("openai_api_key")).strip()
    if not key or key in _PLACEHOLDER:
        return "none"
    kind = sys_s.get("openai_endpoint_kind")
    if isinstance(kind, str) and kind.strip() and kind.strip().lower() not in ("openai", "azure", "custom"):
        return "invalid_endpoint"
    return "real"


def _value(v):
    """利用者の設定の保存値（無い行は空・文字列でない値は不正の印）。"""
    return "" if v is None else (v if isinstance(v, str) else "bad")


def inputs(sys_s: dict, users: list[dict], admin: dict | None) -> dict:
    """送り先を決める DB の値（記録に残す形・利用者は印・キーは状態だけ）。"""
    return {"key": key_state(sys_s), "research": _text(sys_s.get("research_default_provider")),
            "default": _text(sys_s.get("codex_default_model_provider")),
            "users": {common.hid(u["uid"]): [_value(u.get("agent")), _value(u.get("codex_model_provider"))] for u in users},
            "admin": "" if admin is None else _value(admin.get("codex_model_provider"))}


def new_facts(old_facts: dict, *, auth_json=None, sandbox=None, known: bool = False) -> dict:
    """新版の側の事実。Codex CLI は見える前提（見えなければ送らないため、送る側に倒す）。
    `known` のときは、新しい環境で取り直した認証とサンドボックスを使う。認証は、今が真なら真、今も旧も偽なら偽、ほかは決められない。"""
    if not known:
        return {**old_facts, "cli": True}
    auth = True if auth_json is True else (False if auth_json is False and old_facts.get("auth_json") is False else None)
    return {**old_facts, "cli": True, "sandbox": sandbox, "auth_json": auth}


def system(facts: dict, inp: dict, *, new: bool) -> routes.System:
    """事実と DB の値から、送り先を決める事実を作る。値の無い欄は決められない（None）。"""
    return routes.System(cli=True if new else facts.get("cli"), auth_json=facts.get("auth_json"), key=inp.get("key"),
                         research="" if new else inp.get("research"), default=inp.get("default"),
                         sandbox=facts.get("sandbox"))


def evaluate(old_facts: dict, old_in: dict, new_facts_: dict, new_in: dict) -> dict:
    """経路ごとに、当たるか・当たる人数。旧の側は `old_in`（記録に残した値）だけで、新の側は `new_in`（今の値）で決める。"""
    old, new = system(old_facts, old_in, new=False), system(new_facts_, new_in, new=True)
    fam = old_facts.get("family")
    old_users = old_in.get("users")
    out = {r: {"applies": False, "users": 0} for r in es.ROUTES}
    for h, (agent, provider) in sorted(new_in.get("users", {}).items()):
        oa, op = (old_users or {}).get(h, (None, None))
        for r in routes.user_routes(fam, old, new, oa, op, new_agent=agent, new_provider=provider):
            out[r]["applies"] = True
            out[r]["users"] += 1
    for r in routes.user_routes(fam, old, new, "", ""):
        out[r]["applies"] = True  # 後から加わる人（AI を選んでいない）
    out[es.ROUTE_JOBS]["applies"] = routes.jobs_route(fam, old, new, old_in.get("admin"))
    out[es.ROUTE_JOBS]["users"] = None
    return out


def _effective(v: str, choices=("", "ollama", "openai")) -> str:
    return v if v in choices else "不正な値"


def ollama_models(url: str, names: list[str], timeout: float = 6) -> tuple[str, list[bool] | None, int]:
    """Ollama のモデルの一覧だけを聞き、`names`（タグまで含めた名前で照らす）の有無を返す。"""
    req = urllib.request.Request(url.rstrip("/") + "/api/tags", method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return f"一覧を取れない（HTTP {e.code}）", None, 0
    except (OSError, ValueError):
        return "つながらない", None, 0
    try:
        have = {str(m.get("name") or m.get("model")) for m in data["models"]}
    except (KeyError, TypeError, AttributeError):
        return "一覧の形が不正", None, 0

    def full(m: str) -> str:
        return m if ":" in m.rsplit("/", 1)[-1] else m + ":latest"

    return "つながる", [full(n) in have or n in have for n in names], len(have)


def report_items(rep: common.Report, facts: dict, sys_s: dict, users: list[dict], admin, conn, evaluated: dict) -> None:
    """3-1〜3-14 を出す。"""
    sb = facts.get("sandbox")
    rep.put("3-1", {True: common.OK, False: common.NG, None: common.ASK}[sb], "Codex のサンドボックス",
            {True: "有効", False: "無効（新版は個人ファイルだけの質問を断る。Ollama の Codex も止まる）", None: "決められない"}[sb])
    cli = {True: "あり", False: "なし", None: "決められない"}[facts.get("cli")]
    auth = {True: "あり", False: "なし", None: "確かめられない"}[facts.get("auth_json")]
    cfg = {True: "あり", False: "なし", None: "確かめられない"}[facts.get("codex_config_provider")]
    unsure = facts.get("cli") is None or facts.get("auth_json") is None
    rep.put("3-2", common.ASK if unsure else common.INFO, "Codex", f"CLI {cli}・ログイン情報 {auth}・設定ファイルでの接続先の指定 {cfg}")
    base = _text(sys_s.get("openai_base_url"))
    base_kind = "本家" if not base else ("Azure" if _AZURE.match(base) else "その他")
    rep.put("3-3", common.INFO, "中央のキーと接続先",
            f"キー {'なし' if key_state(sys_s) == 'none' else 'あり'}・種別 {_text(sys_s.get('openai_endpoint_kind')) or '未設定'}・URL の分類 {base_kind}")
    old = system(facts, inputs(sys_s, [], None), new=False)
    rep.put("3-4", common.INFO, "簡易回答に使う AI", f"設定 {old.research or '未設定'} → 実効 {routes._simple_dest(old)}")
    autos = {routes._codex_provider("", x, "oct") for x in routes._expand(old)}
    auto = {"openai": "外部", "ollama": "ollama", None: "決められない"}[autos.pop()] if len(autos) == 1 else "決められない"
    rep.put("3-5", common.INFO, "全体の既定の接続先", f"設定 {_effective(old.default) or '未設定'} → 実効 {auto}")
    sim = [u for u in users if routes.norm(u.get("agent")) == "simple"]
    x = evaluated[es.ROUTE_SIMPLE]
    rep.put("3-6", common.OK if not sim else (common.ASK if x["applies"] else common.INFO), "簡易回答の利用者",
            f"{len(sim)} 人（外部へ変わる・決められない人 {x['users']}）" + (HELD if x["applies"] else ""))
    uns = [u for u in users if routes.norm(u.get("agent")) == ""]
    x = evaluated[es.ROUTE_UNSELECTED]
    rep.put("3-7", common.ASK if x["applies"] else common.INFO, "AI を選んでいない利用者",
            f"{len(uns)} 人（外部へ変わる・決められない人 {x['users']}・後から加わる人も{'当たる' if x['applies'] else '当たらない'}）"
            + (HELD if x["applies"] else ""))
    x = evaluated[es.ROUTE_PERSONAL_ONLY]
    files = sum(1 for u in users if u.get("has_files"))
    rep.put("3-8", common.ASK if x["applies"] else common.OK, "個人ファイルだけの質問",
            f"{'中身が外部へ送られる形に変わる' if x['applies'] else '変わらない'}（個人ファイルを持つ人 {files}・当たる人 {x['users']}）"
            + (HELD if x["applies"] else ""))
    x = evaluated[es.ROUTE_JOBS]
    keys, pending = active_api_keys(conn)
    adm = "行なし" if admin is None else (_effective(routes.norm(admin.get("codex_model_provider"))) or "未設定")
    rep.put("3-9", common.ASK if pending or x["applies"] else common.INFO, "外部連携の AI",
            f"admin の個人の接続先 {adm}・{'外部へ変わる' if x['applies'] else '変わらない'}・有効なキー {keys}・権限未設定 {pending}"
            + ("。API公開設定でキーごとに権限を指定してください" if pending else "")
            + (HELD if x["applies"] else ""))
    vlm = sys_s.get("vlm") if isinstance(sys_s.get("vlm"), dict) else {}
    rep.put("3-10", common.INFO, "画像の読み取り / Web 検索",
            f"{vlm.get('provider') or 'ollama'}・外部の許可 {bool(vlm.get('cloud_allowed'))} / {_text(sys_s.get('web_search_allowed')) or '未設定'}")
    rep.put("3-11", common.INFO, "個人のキー",
            f"許可 {_text(sys_s.get('personal_api_keys_allowed')) or '未設定（切）'}・持つ人 {personal_key_holders(conn)}")
    n = retired_api_calls(conn)
    rep.put("3-12", common.OK if n == 0 else common.NG, "撤去した外部 API の利用（90 日）", f"{n} 回")
    _report_ollama(rep, sys_s, old)
    n, d = personal_ollama(conn)
    rep.put("3-14", common.INFO, "個人の Ollama の宛先", f"{n} 人・宛先 {d}（個人指定のある利用者は移行先を確認してください）")


def _catalog_default(sys_s: dict, provider: str, usage: str, fallback: str) -> str:
    cat = sys_s.get("model_catalog") if isinstance(sys_s.get("model_catalog"), dict) else {}
    v = ((cat.get(provider) or {}).get(usage) or {}).get("default") if isinstance(cat.get(provider), dict) else None
    return v if isinstance(v, str) and v else fallback


def _report_ollama(rep: common.Report, sys_s: dict, old: routes.System) -> None:
    url = _text(sys_s.get("ollama_url")) or "http://localhost:11434"
    names = [_catalog_default(sys_s, "ollama", "subsearch", "qwen2.5"),
             _catalog_default(sys_s, "ollama", "embed", "nomic-embed-text"), "bge-m3"]
    state, have, total = ollama_models(url, names)
    uses_ollama = routes._simple_dest(old) == routes.OLLAMA
    if have is None:
        rep.put("3-13", common.ASK if uses_ollama else common.INFO, "Ollama（中央の宛先）", state)
        return
    mark = ["あり" if h else "無し" for h in have]
    rep.put("3-13", common.NG if uses_ollama and not have[0] else common.INFO, "Ollama（中央の宛先）",
            f"つながる・モデル {total} 個・簡易回答のモデル {mark[0]}・設定中の埋め込みのモデル {mark[1]}・bge-m3 {mark[2]}")
