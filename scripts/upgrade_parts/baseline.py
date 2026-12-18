"""突き合わせの基準を作り、新版の起動の後の DB と比べる。
守ること: 行の中身は DB の中でハッシュ値にする。記録に残すのは件数とハッシュ値と、利用者 ID などの印だけ。
          基準を取るときから、新版に残る列だけでハッシュ値を作る。
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path

from psycopg import sql

from . import common

# 仕事の表は本文の列と状態をハッシュ値から外し、件数と状態を見る
JOB_TABLE, JOB_EXCLUDED = "codex_jobs", ("query", "answer", "sources", "unconfirmed_items", "investigation", "status")
JOB_TERMINAL = ("completed", "failed", "cancelled")
# 期限が切れて消える・状態が変わる表（期限の列・ハッシュ値から外す列）
EXPIRING = {"personal_workspace_files": ("expires_at", ("status", "deleted_at")), "announcements": ("expire_at", ()),
            "auth_sessions": ("expires_at", ("last_seen_at", "revoked_at"))}
# 期限のある表のうち、新しい行が増えるのは想定した違い（ログイン）
ADDED_OK = ("auth_sessions",)
# 鎖の検証で見る表（行は 1 つで、監査ログが延びるたびに変わる）
COVERED = ("audit_chain_head",)
# 全体の設定は欄ごとに比べる（新版が足す欄は想定した違い）
SETTINGS = "system_settings"
# 削除した会話の合計の行（新版が書く利用明細の種類）
DELETED_KIND = "chat-deleted"
# 新版が行を足すだけの表（件数が増えるのは想定した違い）
GROWING = ("turn_metrics", "turn_tool_stats", "turn_call_stats", "schema_version")
# 新版が行を足し続ける表（旧にあった番号までを比べる）
APPEND_ONLY = {"audit_log": "id"}
_DROP_COL = re.compile(r"ALTER TABLE (\w+)|DROP COLUMN (?:IF EXISTS )?(\w+)", re.IGNORECASE)


def dropped_columns(schema) -> dict[str, set]:
    """新版の定義で落とす列（表ごと）。"""
    from sherpa.store import destructive_ddl
    out: dict[str, set] = {}
    for st in destructive_ddl.statements(schema):
        table = None
        for m in _DROP_COL.finditer(st):
            if m.group(1):
                table = m.group(1).lower()
            elif table:
                out.setdefault(table, set()).add(m.group(2).lower())
    return out


def keep_tables(classes: dict) -> list[str]:
    return sorted(t for t, c in classes.items() if c == "keep")


def table_columns(conn, table: str) -> list[str]:
    rows = conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s "
                        "ORDER BY ordinal_position", (table,)).fetchall()
    return [r["column_name"] for r in rows]


def existing_tables(conn) -> set[str]:
    return {r["t"] for r in conn.execute("SELECT tablename AS t FROM pg_tables WHERE schemaname='public'").fetchall()}


def rows_hash(conn, table: str, cols: list[str], where: sql.Composable | None = None) -> tuple[int, str]:
    """行の順に依らない、件数とハッシュ値の合計（DB の中で計算する）。"""
    q = sql.SQL("SELECT count(*) AS n, coalesce(sum(('x' || substr(md5(t::text), 1, 15))::bit(60)::bigint::numeric), 0)::text AS h "
                "FROM (SELECT {} FROM {} {}) t").format(
        sql.SQL(", ").join(sql.Identifier(c) for c in cols), sql.Identifier(table), where or sql.SQL(""))
    r = conn.execute(q).fetchone()
    return r["n"], r["h"]


def _digest(items) -> str:
    h = hashlib.sha256()
    for it in items:
        h.update(repr(it).encode("utf-8"))
    return h.hexdigest()


def owner_map(conn) -> str:
    """利用者 → 会話の番号の対応のハッシュ値。"""
    rows = conn.execute("SELECT user_id, array_agg(id ORDER BY id) AS ids FROM conversations GROUP BY user_id").fetchall()
    return _digest(sorted((common.hid(r["user_id"]), list(r["ids"])) for r in rows))


def invite_map(conn) -> str:
    """共有 → 招待された人の対応のハッシュ値。"""
    rows = conn.execute("SELECT share_id, array_agg(invitee_user_id ORDER BY invitee_user_id) AS u "
                        "FROM conversation_share_invites GROUP BY share_id").fetchall()
    return _digest(sorted((r["share_id"], [common.hid(x) for x in r["u"]]) for r in rows))


def usage_totals(conn) -> dict:
    """利用明細の、種類・提供元・モデルごとの件数とトークンの合計（モデル名は印にする）。"""
    rows = conn.execute(
        "SELECT kind, provider, coalesce(model,'') AS model, count(*) AS n, sum(coalesce(input_tokens,0))::text AS i, "
        "sum(coalesce(cached_input_tokens,0))::text AS c, sum(coalesce(output_tokens,0))::text AS o, "
        "sum(coalesce(reasoning_output_tokens,0))::text AS r, sum(calls)::text AS k "
        "FROM usage_events GROUP BY 1,2,3").fetchall()
    return {f"{r['kind']}|{r['provider']}|{common.hid(r['model'])}": [r["n"], r["i"], r["c"], r["o"], r["r"], r["k"]] for r in rows}


def expiring_rows(conn, table: str, cols: list[str], expire_col: str) -> dict:
    """期限のある表の、行ごとのハッシュ値と期限（番号は印にする）。"""
    q = sql.SQL("SELECT id::text AS id, md5(ROW({c})::text) AS h, {e}::text AS e FROM {t}").format(
        e=sql.Identifier(expire_col), c=sql.SQL(", ").join(sql.Identifier(c) for c in cols), t=sql.Identifier(table))
    return {common.hid(f"{table}:{r['id']}"): [r["h"], r["e"]] for r in conn.execute(q).fetchall()}


def setting_hashes(conn) -> dict:
    """全体の設定の欄ごとの、値のハッシュ値（値そのものは残さない）。"""
    return {r["key"]: r["h"] for r in conn.execute(
        "SELECT key, md5(coalesce(value::text, 'null')) AS h FROM system_settings").fetchall()}


def key_columns(conn, table: str) -> list[str]:
    """表の主キーの列（無ければ空）。"""
    rows = conn.execute("SELECT a.attname AS c FROM pg_index i JOIN pg_attribute a ON a.attrelid=i.indrelid "
                        "AND a.attnum = ANY(i.indkey) WHERE i.indrelid = to_regclass(%s) AND i.indisprimary "
                        "ORDER BY array_position(i.indkey, a.attnum)", (f"public.{table}",)).fetchall()
    return [r["c"] for r in rows]


def keyed_rows(conn, table: str, cols: list[str], keys: list[str]) -> dict:
    """主キーごとの行のハッシュ値（キーもハッシュ値にする）。"""
    q = sql.SQL("SELECT md5(ROW({k})::text) AS k, md5(ROW({c})::text) AS h FROM {t}").format(
        k=sql.SQL(", ").join(sql.Identifier(c) for c in keys), c=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
        t=sql.Identifier(table))
    return {r["k"]: r["h"] for r in conn.execute(q).fetchall()}


def job_status(conn) -> dict:
    return {r["s"]: r["n"] for r in conn.execute("SELECT status AS s, count(*) AS n FROM codex_jobs GROUP BY 1").fetchall()}


def verify_chain(conn) -> dict:
    """監査ログの鎖の検証（`verify_audit_chain` の計算だけを写したもの・定義の変更を走らせない）。"""
    from sherpa.store.audit import _AUDIT_CANON_FIELDS, _audit_entry_hash
    head = conn.execute("SELECT last_id, last_hash, cnt, chain_start_id FROM audit_chain_head WHERE singleton").fetchone()
    prev, checked, first_id, last_id, last_hash = None, 0, None, None, None
    with conn.cursor(name="upgrade_check_audit") as cur:
        cur.itersize = 2000
        cur.execute("SELECT id, actor_user_id, action, resource_type, resource_id, detail, outcome, reason, severity, "
                    "request_id, session_id, ip_hash, user_agent, before_state, after_state, created_at, prev_hash, entry_hash "
                    "FROM audit_log WHERE entry_hash IS NOT NULL ORDER BY id")
        for r in cur:
            if r["prev_hash"] != prev:
                return {"ok": False, "reason": "prev_hash_mismatch", "checked": checked}
            if r["entry_hash"] != _audit_entry_hash(r["prev_hash"], {k: r[k] for k in _AUDIT_CANON_FIELDS}):
                return {"ok": False, "reason": "entry_hash_mismatch", "checked": checked}
            prev, checked = r["entry_hash"], checked + 1
            first_id = r["id"] if first_id is None else first_id
            last_id, last_hash = r["id"], r["entry_hash"]
    if head is None:
        return {"ok": checked == 0, "reason": None if checked == 0 else "missing_head", "checked": checked}
    if checked != head["cnt"] or (checked and (last_id != head["last_id"] or last_hash != head["last_hash"]
                                               or first_id != head["chain_start_id"])):
        return {"ok": False, "reason": "head_mismatch", "checked": checked}
    return {"ok": True, "reason": None, "checked": checked, "last_id": last_id, "last_hash": last_hash}


def disk_files(users_dir: Path, conn) -> dict:
    """個人ファイルの台帳（今あるもの）ごとの、実物の中身のハッシュ値と期限（印で持つ）。"""
    rows = conn.execute("SELECT user_id, rel_path, expires_at::text AS e FROM personal_workspace_files "
                        "WHERE status='uploaded'").fetchall()
    out = {}
    for r in rows:
        p = users_dir / r["user_id"] / "workspace" / "files" / r["rel_path"]
        try:
            sha = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() and not p.is_symlink() else None
        except OSError:
            sha = None
        out[common.hid(f"{r['user_id']}/{r['rel_path']}")] = [sha, r["e"]]
    return out


def build(conn, classes: dict, schema, users_dir: Path) -> dict:
    """突き合わせの基準を作る。"""
    drops, have = dropped_columns(schema), existing_tables(conn)
    tables: dict = {}
    for t in keep_tables(classes):
        if t not in have or t in COVERED:
            continue
        if t == SETTINGS:
            tables[t] = {"cols": ["key", "value"], "keys": setting_hashes(conn)}
            continue
        cols = [c for c in table_columns(conn, t) if c not in drops.get(t, set())]
        if t == JOB_TABLE:
            cols = [c for c in cols if c not in JOB_EXCLUDED]
        if t in EXPIRING:
            exp, extra = EXPIRING[t]
            tables[t] = {"cols": [c for c in cols if c not in extra], "rows": expiring_rows(
                conn, t, [c for c in cols if c not in extra], exp)}
            continue
        if t in GROWING and key_columns(conn, t):
            keys = key_columns(conn, t)
            tables[t] = {"cols": cols, "keys_cols": keys, "keyed": keyed_rows(conn, t, cols, keys)}
            continue
        entry: dict = {"cols": cols}
        if t in APPEND_ONLY:
            key = APPEND_ONLY[t]
            entry["upto"] = conn.execute(sql.SQL("SELECT max({}) AS m FROM {}").format(
                sql.Identifier(key), sql.Identifier(t))).fetchone()["m"]
        entry["n"], entry["h"] = rows_hash(conn, t, cols, _upto(t, entry.get("upto")))
        tables[t] = entry
    out = {"tables": tables, "dropped": {t: sorted(c) for t, c in drops.items()}}
    if "conversations" in have:
        out["owners"] = owner_map(conn)
    if "conversation_share_invites" in have:
        out["invites"] = invite_map(conn)
    if "usage_events" in have:
        out["usage"] = usage_totals(conn)
    if JOB_TABLE in have:
        out["job_status"] = job_status(conn)
    if "audit_chain_head" in have:
        out["audit"] = verify_chain(conn)
    if "personal_workspace_files" in have:
        out["files"] = disk_files(users_dir, conn)
    return out


def _upto(table: str, upto) -> sql.Composable | None:
    if table not in APPEND_ONLY:
        return None
    if upto is None:
        return sql.SQL("WHERE false")
    return sql.SQL("WHERE {} <= {}").format(sql.Identifier(APPEND_ONLY[table]), sql.Literal(upto))


# ---- 比べる

def _past(e: str | None, now: datetime) -> bool:
    if not e:
        return False
    try:
        return datetime.fromisoformat(e.replace(" ", "T")) <= now
    except ValueError:
        return False


def compare(base: dict, conn, users_dir: Path, now: datetime) -> tuple[list, list]:
    """基準と今の DB を比べ、（想定した違い, 想定していない違い）を返す。どちらも件数と表の名前だけ。"""
    expected, unexpected = [], []
    have = existing_tables(conn)
    for t, b in sorted(base["tables"].items()):
        if t not in have:
            unexpected.append(f"{t}: 表が無い")
            continue
        now_cols = set(table_columns(conn, t))
        missing = [c for c in b["cols"] if c not in now_cols]
        if missing:
            unexpected.append(f"{t}: 旧にあった列が {len(missing)} 個無い")
            continue
        if "rows" in b:
            _compare_expiring(t, b, conn, now, expected, unexpected)
            continue
        if "keys" in b:
            _compare_settings(b["keys"], setting_hashes(conn), expected, unexpected)
            continue
        if "keyed" in b:
            _compare_keyed(t, b, conn, expected, unexpected)
            continue
        n, h = rows_hash(conn, t, b["cols"], _upto(t, b.get("upto")))
        if (n, h) == (b["n"], b["h"]):
            continue
        if t in GROWING and n >= b["n"]:
            expected.append(f"{t}: 集計の補完で {n - b['n']} 行増えた")
        else:
            unexpected.append(f"{t}: 行が違う（旧 {b['n']} 行・今 {n} 行）")
    _compare_maps(base, conn, have, expected, unexpected)
    _compare_files(base, users_dir, conn, now, expected, unexpected)
    return expected, unexpected


def _compare_expiring(t, b, conn, now, expected, unexpected) -> None:
    exp, _ = EXPIRING[t]
    cur = expiring_rows(conn, t, b["cols"], exp)
    gone = changed = 0
    for k, (h, e) in b["rows"].items():
        if cur.get(k, [None])[0] == h:
            continue
        if _past(e, now):
            gone += 1
        else:
            changed += 1
    if gone:
        expected.append(f"{t}: 期限が切れた {gone} 行")
    if changed:
        unexpected.append(f"{t}: {changed} 行が違うか無い")
    added = len(set(cur) - set(b["rows"]))
    if added:
        (expected if t in ADDED_OK else unexpected).append(f"{t}: 旧に無い行が {added} 行ある")


def _compare_keyed(t, b, conn, expected, unexpected) -> None:
    cur = keyed_rows(conn, t, b["cols"], b["keys_cols"])
    changed = sum(1 for k, h in b["keyed"].items() if cur.get(k) != h)
    added = len(set(cur) - set(b["keyed"]))
    if changed:
        unexpected.append(f"{t}: 旧にあった {changed} 行が違うか無い")
    if added:
        expected.append(f"{t}: 集計の補完で {added} 行増えた")


def _compare_settings(old: dict, cur: dict, expected, unexpected) -> None:
    changed = sorted(k for k in old if cur.get(k) != old[k])
    added = sorted(set(cur) - set(old))
    if changed:
        unexpected.append(f"全体の設定: 旧の欄が {len(changed)} 個違うか無い（{', '.join(changed)}）")
    if added:
        expected.append(f"全体の設定: 新版が足した欄 {len(added)} 個（{', '.join(added)}）")


def _compare_maps(base, conn, have, expected, unexpected) -> None:
    if "owners" in base and owner_map(conn) != base["owners"]:
        unexpected.append("会話の持ち主の対応が違う")
    if "invites" in base and invite_map(conn) != base["invites"]:
        unexpected.append("共有の招待の対応が違う")
    if "usage" in base:
        cur = usage_totals(conn)
        diff = sorted(k for k in set(cur) | set(base["usage"]) if cur.get(k) != base["usage"].get(k))
        deleted = [k for k in diff if k.split("|")[0] == DELETED_KIND and k not in base["usage"]]
        if deleted:
            expected.append(f"利用明細: 削除した会話の合計の行 {sum(cur[k][0] for k in deleted)} 行（集計の合計は変わらない）")
        diff = [k for k in diff if k not in deleted]
        if diff:
            unexpected.append(f"利用明細: 種類・提供元・モデルの組 {len(diff)} 個の件数かトークンが違う（種類 {sorted({d.split('|')[0] for d in diff})}）")
    if "job_status" in base:
        cur, old = job_status(conn), base["job_status"]
        moved = sum(old.get(s, 0) - cur.get(s, 0) for s in JOB_TERMINAL)
        same_total = sum(cur.values()) == sum(old.values())
        if not same_total or any(cur.get(s, 0) > old.get(s, 0) for s in JOB_TERMINAL) or cur.get("expired", 0) - old.get("expired", 0) != moved:
            unexpected.append("外部連携の仕事: 件数か状態が違う")
        elif moved:
            expected.append(f"外部連携の仕事: 保存期間が過ぎて本文を消した {moved} 件")
    if "audit" in base:
        v = verify_chain(conn)
        if not v["ok"]:
            unexpected.append(f"監査ログの鎖が切れている（{v['reason']}）")
        elif base["audit"].get("ok") and base["audit"].get("last_id") is not None:
            row = conn.execute("SELECT entry_hash FROM audit_log WHERE id=%s", (base["audit"]["last_id"],)).fetchone()
            if not row or row["entry_hash"] != base["audit"]["last_hash"]:
                unexpected.append("監査ログの鎖が旧の最後の値から続いていない")


def _compare_files(base, users_dir, conn, now, expected, unexpected) -> None:
    if "files" not in base:
        return
    cur = disk_files(users_dir, conn)
    gone = bad = 0
    for k, (sha, e) in base["files"].items():
        if cur.get(k, [None])[0] == sha:
            continue
        if k not in cur and _past(e, now):
            gone += 1
        else:
            bad += 1
    if gone:
        expected.append(f"個人ファイル: 期限が切れた {gone} 件")
    if bad:
        unexpected.append(f"個人ファイル: 持ち主か中身が違うか無い {bad} 件")
