"""版と DB の形・動かし方・モデルと埋め込み・止める前に空にするもの（診断の 1・2・4・5 の項目）。
守ること: 名前・パス・宛先・モデル名（既知の公開名を除く）を出さない。
"""
from __future__ import annotations

import collections
from pathlib import Path

from . import common, sizes

# §2 の、新版が使うのに 9/5 の版の形に足りない 6 列
NEEDED_COLUMNS = (("conversation_shares", "refreshed_at"), ("conversations", "forked_at"),
                  ("conversations", "forked_from_user_id"), ("usage_events", "conversation_id"),
                  ("usage_events", "elapsed_ms"), ("usage_events", "meta"))
_KNOWN_PROVIDERS, _KNOWN_USAGES = ("openai", "ollama", "codex"), ("chat", "embed", "codex", "render")


def missing_columns(conn) -> int:
    rows = conn.execute("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema='public' "
                        "AND table_name = ANY(%s)", (sorted({t for t, _ in NEEDED_COLUMNS}),)).fetchall()
    have = {(r["table_name"], r["column_name"]) for r in rows}
    return sum(1 for c in NEEDED_COLUMNS if c not in have)


def source_fk(conn) -> str | None:
    r = conn.execute("SELECT confdeltype::text AS t FROM pg_constraint "
                     "WHERE conname='conversations_source_conversation_id_fkey'").fetchone()
    return r["t"] if r else None


def api_key_index_ok(conn) -> bool:
    r = conn.execute("SELECT count(*) AS n FROM pg_indexes WHERE indexname='api_keys_client_op_id_unique' "
                     "AND indexdef ILIKE '%lower(%'").fetchone()
    return r["n"] == 1


def worlds_inside(conn, root: Path) -> tuple[int, int]:
    """原本が旧の作業フォルダの中にある資料フォルダの数 / 全部の数。"""
    r = conn.execute("SELECT count(*) FILTER (WHERE left(root_path, length(%s)) = %s) AS i, count(*) AS n FROM worlds",
                     (str(root) + "/", str(root) + "/")).fetchone()
    return r["i"], r["n"]


def queues(conn) -> tuple[int, int, int, int]:
    """取り込みの待ち・実行中、外部連携の待ち・実行中。"""
    a = conn.execute("SELECT count(*) FILTER (WHERE status='queued') AS q, count(*) FILTER (WHERE status='extracting') AS r "
                     "FROM ingest_runs").fetchone()
    b = conn.execute("SELECT count(*) FILTER (WHERE status='queued') AS q, count(*) FILTER (WHERE status='running') AS r "
                     "FROM codex_jobs").fetchone()
    return a["q"], a["r"], b["q"], b["r"]


def counts(conn) -> dict:
    """利用者・会話・本文・共有・個人ファイル・依頼の仕分けの利用明細・資料フォルダ・資料の件数。"""

    def one(sql: str):
        return conn.execute(sql).fetchone()["n"]

    u = conn.execute("SELECT count(*) FILTER (WHERE status='active') AS a, count(*) FILTER (WHERE status<>'active') AS s, "
                     "count(*) FILTER (WHERE role='admin') AS m FROM users").fetchone()
    return {"users": [u["a"], u["s"], u["m"]],
            "conversations": one("SELECT count(*) AS n FROM conversations"),
            "messages": one("SELECT count(*) AS n FROM messages"),
            "shares": one("SELECT count(*) AS n FROM conversation_shares"),
            "files": one("SELECT count(*) AS n FROM personal_workspace_files WHERE status='uploaded'"),
            "intent": one("SELECT count(*) AS n FROM usage_events WHERE kind='intent'"),
            "worlds": one("SELECT count(*) AS n FROM worlds"),
            "documents": one("SELECT count(*) AS n FROM documents")}


def retired_catalog_cells(catalog) -> int:
    """「使えるモデル」の撤去した名前の欄の数。"""
    if not isinstance(catalog, dict):
        return 0
    n = 0
    for p, usages in catalog.items():
        for u in (usages if isinstance(usages, dict) else {}):
            n += p not in _KNOWN_PROVIDERS or u not in _KNOWN_USAGES
    return n


def report_shape(rep: common.Report, root: Path, conn) -> dict:
    """1-1・1-2。保証した更新元に合うかを返す。"""
    try:
        v = (root / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        v = ""
    ok_v = v.startswith(("0.19.8", "0.20.0"))
    rep.put("1-1", common.OK if ok_v else common.NG, "版",
            v if ok_v else ("読めません" if not v else f"{v}（保証した更新元は 0.19.8 系と 0.20.0）"))
    miss, fk, ix = missing_columns(conn), source_fk(conn), api_key_index_ok(conn)
    ok_s = miss == 0 and fk == "n" and ix
    rep.put("1-2", common.OK if ok_s else common.NG, "DB の形",
            "足りない列 0・参照元の形と索引の形が合う" if ok_s
            else f"足りない列 {miss}・参照元 {fk or '無し'}・索引 {'合う' if ix else '合わない'}（古い版で作られた形。先に相談）")
    return {"app_version": v, "shape_ok": ok_s}


def report_operation(rep: common.Report, root: Path, env: dict, facts: dict, conn) -> None:
    """2-1〜2-6。"""
    units = facts.get("units") or 0
    rep.put("2-1", common.ASK if units else common.INFO, "常駐", f"systemd（動いているユニット {units}）" if units else "systemd ではない")
    rep.put("2-2", common.INFO, "箱の名前", "2 つの設定は一致")
    keys = ("SHERPA_USERS_DIR", "SHERPA_DERIVED_DIR", "SHERPA_OBSERVATION_DIR", "SHERPA_BACKUP_DIR")
    rep.put("2-3", common.INFO, "置き場の書き方", f"絶対パス {sum(1 for k in keys if env.get(k, '').startswith('/'))} / 4（残りは作業フォルダの中）")
    rep.put("2-4", common.INFO, "本番の設定", "あり" if env.get("SHERPA_ENV") == "production" else "なし")
    px = any(env.get(k) for k in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy"))
    rep.put("2-5", common.INFO, "プロキシ", "あり" if px else "なし")
    i, n = worlds_inside(conn, root)
    rep.put("2-6", common.OK if i == 0 else common.NG, "原本が旧の作業フォルダの中", f"{i}/{n}" + ("" if i == 0 else "（旧を片付けると消える）"))


def render_inherit(catalog) -> int:
    """清書のモデルが空で、旧の抽出の欄に独自の名前がある接続先の数（新版が引き継ぐ）。"""
    if not isinstance(catalog, dict):
        return 0
    n = 0
    for usages in catalog.values():
        u = usages if isinstance(usages, dict) else {}
        render = (u.get("render") or {}).get("default") if isinstance(u.get("render"), dict) else None
        extract = (u.get("extract") or {}).get("default") if isinstance(u.get("extract"), dict) else None
        n += not render and extract not in (None, "", "gpt-5.5", "qwen2.5")
    return n


def ocr_counts(conn) -> tuple:
    """OCR の仕事と取り置きの件数（表が無ければ None）。"""
    have = {r["t"] for r in conn.execute("SELECT tablename AS t FROM pg_tables WHERE schemaname='public' "
                                         "AND tablename IN ('ocr_jobs','ocr_result_cache')").fetchall()}

    def one(t: str):
        return conn.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] if t in have else None

    return one("ocr_jobs"), one("ocr_result_cache")


def report_models(rep: common.Report, sys_s: dict, env: dict, project: str, conn=None) -> dict:
    """4-1〜4-6。埋め込みの次元は推し量らず、設定と索引の実物の両方を出す。"""
    cat = sys_s.get("model_catalog") if isinstance(sys_s.get("model_catalog"), dict) else {}
    rep.put("4-1", common.INFO, "撤去した名前の欄", f"{retired_catalog_cells(cat)}（新版が読み替える）")
    rep.put("4-2", common.INFO, "清書の機能 / モデルの引き継ぎ", f"{sys_s.get('rag_llm_render', '未設定（切）')} / 対象 {render_inherit(cat)}")
    cx = ((cat.get("codex") or {}).get("codex") or {}).get("default") if isinstance(cat.get("codex"), dict) else None
    shape = "未設定" if not cx else ("モデル名と同じ形" if str(cx).startswith("gpt-") else "独自の名前")
    rep.put("4-3", common.INFO, "回答のモデルの名前", shape)
    em = ((cat.get("openai") or {}).get("embed") or {}).get("default") if isinstance(cat.get("openai"), dict) else None
    em_s = em if em in ("text-embedding-3-large", "text-embedding-3-small") else ("未設定" if not em else "独自の名前")
    dim = sys_s.get("embed_dim")
    rep.put("4-4", common.INFO, "埋め込み（設定）",
            f"接続先 {sys_s.get('embed_provider') or '自動'}・モデル {em_s}・次元 {dim if dim not in (None, '') else '空欄（1536）'}")
    jobs, cache = ocr_counts(conn) if conn is not None else (None, None)
    rep.put("4-5", common.INFO, "OCR", f"{sys_s.get('ocr_enabled', '未設定（切）')}・仕事 {jobs if jobs is not None else '表なし'}・取り置き {cache if cache is not None else '表なし'}")
    url = sizes.es_url(env, project)
    m = sizes.es_get(url, "/sherpa-kb-*/_mapping?filter_path=*.mappings._meta.mapping_version,*.mappings._meta.dim,"
                          "*.mappings._meta.embed_provider,*.mappings._meta.embed_model")
    dims, vers, metas = collections.Counter(), collections.Counter(), []
    for v in (m or {}).values():
        meta = ((v or {}).get("mappings") or {}).get("_meta") or {}
        dims[meta.get("dim")] += 1
        vers[meta.get("mapping_version")] += 1
        metas.append(meta)
    rep.put("4-6", common.INFO, "索引（実物）",
            "・".join(f"{d}次元×{n}" for d, n in sorted(dims.items(), key=str)) + " / " +
            "・".join(f"版{v}×{n}" for v, n in sorted(vers.items(), key=str)) if m else "ベクトルなしか不明")
    judge, text = embed_match(new_embed_config(sys_s), metas)
    rep.put("4-7", judge, "埋め込みの設定と索引の実物", text)
    return {"setting_dim": dim, "index_dims": {str(k): n for k, n in dims.items()}}


def new_embed_config(sys_s: dict):
    """新版がこの設定で使う埋め込み（接続先の種類・モデル・次元）。決められなければ "error"。"""
    from sherpa import embeddings
    try:
        return embeddings.cfg(system_settings=sys_s, probe=False)
    except Exception:  # noqa: BLE001
        return "error"


def embed_match(ec, metas: list[dict]) -> tuple[str, str]:
    """保存された設定（新版の実効値）と、ベクトルのある索引の印を比べる。違えば上げた後の最初の更新で全件の再計算になる。
    モデルの名前は出さない（違うかどうかだけ）。"""
    vec = [m for m in metas if m.get("dim") is not None]
    if not vec:
        return common.INFO, "ベクトルのある索引はありません"
    if ec == "error":
        return common.ASK, "設定から埋め込みを決められません"
    if ec is None:
        return common.NG, f"新版の設定では埋め込みを使わない（ベクトルのある索引 {len(vec)} 本）"
    diff = collections.Counter()
    for m in vec:
        diff["接続先の種類"] += m.get("embed_provider") != ec.get("provider")
        diff["モデル"] += m.get("embed_model") != ec.get("model")
        diff["次元"] += ec.get("dim") is not None and m.get("dim") != ec.get("dim")
    bad = {k: n for k, n in diff.items() if n}
    dims = sorted({m.get("dim") for m in vec}, key=str)
    if bad:
        return common.NG, ("・".join(f"{k}が違う索引 {n} 本" for k, n in bad.items())
                           + f"（設定の次元 {ec.get('dim') or '不明'}・索引の次元 {dims}。上げた後の最初の更新で全件を計算し直す）")
    if ec.get("dim") is None:
        return common.ASK, f"接続先の種類とモデルは合う・設定の次元を測っていない（索引の次元 {dims}）"
    return common.OK, f"接続先の種類・モデル・次元 {ec.get('dim')} が合う（索引 {len(vec)} 本）"


def report_queues(rep: common.Report, conn) -> bool:
    """5-1〜5-6。待ちが残っていれば False。"""
    iq, ir, jq, jr = queues(conn)
    rep.put("5-1", common.OK if iq == ir == 0 else common.NG, "取り込みの待ち / 実行中", f"{iq} / {ir}" + ("" if iq == ir == 0 else "（止める前に 0 にする）"))
    rep.put("5-2", common.OK if jq == jr == 0 else common.NG, "外部連携の待ち / 実行中", f"{jq} / {jr}" + ("" if jq == jr == 0 else "（止める前に 0 にする）"))
    c = counts(conn)
    rep.put("5-3", common.INFO, "利用者（有効 / 停止 / 管理者）", " / ".join(map(str, c["users"])))
    rep.put("5-4", common.INFO, "会話 / 本文 / 共有 / 個人ファイル", f"{c['conversations']} / {c['messages']} / {c['shares']} / {c['files']}")
    rep.put("5-5", common.INFO, "依頼の仕分けの利用明細", f"{c['intent']} 行")
    rep.put("5-6", common.INFO, "資料フォルダ / 資料", f"{c['worlds']} / {c['documents']}")
    return iq == ir == jq == jr == 0
