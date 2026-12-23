"""前の埋め込みを残す一覧（`kept`）の状態・手放し・見積もりと、同じ名前で中身の違うモデルを混ぜない確かめ。
設計: docs/design/rag.md「埋め込みのキャッシュの残し方」
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3

from .. import embeddings, es_publish, llm
from . import base, embed_cache, indices

_SAME_MIN_COSINE = 0.98   # 比べる組が、全部この値以上で近ければ同じモデルとみなす
_CHECK_N = 3
_KEY_OVERHEAD_BYTES = 64  # 1 行あたりの鍵と SQLite の行の分（おおよそ）
_TARGET_DDL = ("CREATE TABLE IF NOT EXISTS target (ident TEXT PRIMARY KEY, sig TEXT NOT NULL, refs BLOB NOT NULL) "
               "WITHOUT ROWID")
REF_TEXTS = (  # 宛先が替わったときに比べる決まった文（日本語・英語・コードの断片）
    "受注の確定後に在庫を引き当て、出荷の予定日を決める。",
    "The monthly report lists overdue invoices by customer.",
    "def total(items):\n    return sum(i.price * i.qty for i in items)",
)
NEW = "new"              # 比べる相手が無い: 最初の送信に決まった文を混ぜ、その結果で印を書く（`write_target`）
UNCHECKED = "unchecked"  # 確かめられない: この回は新しい分を送らない


class KeepInUse(Exception):
    """設定と公開中の索引が食い違う（切り替えの途中・戻す更新の前）か、どちらかが分からないので手放せない。"""


class EmbedModelMismatch(Exception):
    """同じ接続先の種類・モデル名・次元で、キャッシュの分と今の宛先の結果が違う（中身の違うモデル）。"""


def _db_size(world: str) -> int:
    p = embed_cache._embed_cache_db_path(world)
    n = 0
    for f in (p, p.with_name(p.name + "-wal")):
        try:
            n += f.stat().st_size
        except OSError:
            pass
    return n


def _counts(world: str) -> tuple[int, int, str] | None:
    """`(全部の件数, 残している件数, 形式)`。キャッシュが無ければ None。開けなければ OSError。"""
    if not embed_cache._embed_cache_db_path(world).exists():
        return None
    conn = embed_cache._embed_cache_connect(world, create=False)
    if conn is None:
        raise OSError(f"embed cache DB へ接続できません（world={world}）")
    try:
        total = int(conn.execute(f"SELECT count(*) FROM {conn.table}").fetchone()[0])
        kept = 0
        if embed_cache._has_kept(conn):
            kept = int(conn.execute(f"SELECT count(*) FROM kept JOIN {conn.table} USING (key)").fetchone()[0])
        return total, kept, conn.kind
    except sqlite3.Error as exc:
        raise OSError(str(exc)) from exc
    finally:
        conn.close()


def kept_status(world: str) -> dict:
    """残している件数・おおよその大きさ（バイト）・全部の件数。キャッシュが無ければ全部 0。"""
    c = _counts(world)
    if c is None:
        return {"kept": 0, "kept_bytes": 0, "total": 0}
    total, kept, _kind = c
    return {"kept": kept, "kept_bytes": (_db_size(world) * kept // total) if total else 0, "total": total}


def plan(world: str, dim: int) -> dict:
    """今使っている件数と、次元 `dim` へ替えたときに増えるキャッシュのおおよその大きさ（バイト）。"""
    c = _counts(world)
    if c is None:
        return {"rows": 0, "added_bytes": 0}
    total, kept, kind = c
    rows = total - kept
    per = {"i8": dim, "f32": dim * 4}.get(kind, dim * 10)
    return {"rows": rows, "added_bytes": rows * (per + _KEY_OVERHEAD_BYTES)}


def feature(ec: dict | None) -> str:
    """設定 `ec` で作った索引に刻まれる埋め込みの素性を、1 つの文字列にしたもの（埋め込みなしも 1 つの素性）。"""
    values = (None,) * 5 if ec is None else (
        ec["provider"], ec["model"], ec["dim"], embeddings.EMBEDDING_INPUT_ALGORITHM_ID, embeddings.ES_VECTOR_QUANT)
    return json.dumps(values, ensure_ascii=False)


def published_feature(meta: dict | None) -> str | None:
    """公開中の索引の印 `meta` の埋め込みの素性（`feature` と同じ形）。索引が無ければ None。"""
    if meta is None:
        return None
    return json.dumps([meta.get(k) for k in ("embed_provider", "embed_model", "dim", "embed_algo", "quant")], ensure_ascii=False)


def settle(world: str, index_meta: dict | None) -> None:
    """前の切り替えの控えが残っていれば、公開中の索引の印 `index_meta` を見て決着を付ける（`kept_status` が、手放しで消える件数と同じになる）。"""
    embed_cache._settle_switch(world, published_feature(index_meta))


def release(world: str, ec: dict | None, index_meta: dict | None) -> int:
    """残している分を消して件数を返す。今の設定 `ec` と公開中の索引の印 `index_meta` が同じときだけ消す。
    守ること: 食い違う・どちらかが分からないときは `KeepInUse` を出し、何も消さない。呼び出し元は、この資料フォルダに終わっていない更新
    （結果の分からない付け替えを含む）が無いことを、更新と同じ資料フォルダの錠（`store.db.world_lock`）を取って確かめ、終わるまで持ち続ける。
    """
    if index_meta is None or (ec is not None and not isinstance(ec.get("dim"), int)):
        raise KeepInUse("unknown")
    if not es_publish.embed_feature_matches(ec, index_meta):
        raise KeepInUse("switching")
    if not embed_cache._embed_cache_db_path(world).exists():
        return 0
    settle(world, index_meta)
    conn = embed_cache._embed_cache_connect(world, create=False)
    if conn is None:
        raise OSError(f"embed cache DB へ接続できません（world={world}）")
    try:
        if not embed_cache._has_kept(conn):
            return 0
        conn.execute("BEGIN IMMEDIATE")
        n = conn.execute(f"DELETE FROM {conn.table} WHERE key IN (SELECT key FROM kept)").rowcount
        conn.execute("DELETE FROM kept")
        conn.commit()
    except sqlite3.Error as exc:
        raise OSError(str(exc)) from exc
    else:
        embed_cache._vacuum_if_worth(world, conn)
    finally:
        conn.close()
    base._embed_log.info("es_index: 残していた前の埋め込みを手放しました（world=%s・%d 件）", world, n)
    return n


def _ident(ec: dict) -> str:
    return f"{ec['provider']}|{ec['model']}|{ec['dim']}|{embeddings.EMBEDDING_INPUT_ALGORITHM_ID}"


def _dest_sig(ec: dict) -> str | None:
    """宛先から作ったハッシュ値（宛先そのものは残さない）。決められなければ None。"""
    try:
        if ec.get("provider") == "openai":
            dest = llm.openai_url("embeddings", system_settings=ec.get("system_settings"))
        else:
            dest = str(ec.get("url") or "")
    except (RuntimeError, ValueError, TypeError):
        return None
    return hashlib.sha256(f"{ec.get('provider')}|{dest}".encode()).hexdigest()


def _read_target(world: str, ident: str) -> tuple[str, list] | None:
    """素性 `ident` の宛先の印と決まった文のベクトル。無い・読めない・形の違う行は None。"""
    conn = embed_cache._embed_cache_connect(world, create=False)
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT sig, refs FROM target WHERE ident = ?", (ident,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row or not isinstance(row[1], bytes) or len(row[1]) % len(REF_TEXTS):
        return None
    n = len(row[1]) // len(REF_TEXTS)
    refs = [embeddings.quantized_from_bytes(row[1][i * n:(i + 1) * n], n) for i in range(len(REF_TEXTS))]
    return (row[0], refs) if all(r is not None for r in refs) else None


def deferred_hits(world: str, ec: dict, keys: list) -> dict:
    """延期中は、保存した印で宛先の一致を確認できる分だけ再利用する。"""
    sig = _dest_sig(ec)
    row = _read_target(world, _ident(ec))
    if sig is None or row is None or row[0] != sig:
        return {}
    return embed_cache._embed_cache_lookup_batch(world, keys, ec["dim"], in_use=True)


def write_target(world: str, ec: dict, refs: list) -> None:
    """今の宛先の印と、縮めた決まった文のベクトル `refs` を書く（書けなくても進む＝次の回でまた確かめる）。"""
    sig = _dest_sig(ec)
    if sig is None or len(refs) != len(REF_TEXTS) or any(r is None for r in refs):
        return
    conn = embed_cache._embed_cache_connect(world, create=True)
    if conn is None:
        return
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(target)")}
        if cols and "refs" not in cols:
            conn.execute("DROP TABLE target")   # 形の違う前の表は読めないので作り直す
        conn.execute(_TARGET_DDL)
        with conn:
            conn.execute("INSERT OR REPLACE INTO target(ident, sig, refs) VALUES (?, ?, ?)",
                         (_ident(ec), sig, b"".join(r.tobytes() for r in refs)))
    except sqlite3.Error:
        base._embed_log.warning("es_index: 埋め込みの宛先の印を書けませんでした（world=%s）", world)
    finally:
        conn.close()


def _cosine(a, b) -> float:
    dot = math.fsum(x * y for x, y in zip(a, b))
    na = math.sqrt(math.fsum(x * x for x in a))
    nb = math.sqrt(math.fsum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _index_samples(world: str, ec: dict) -> list | None:
    """公開中の索引の素性が今の設定と同じなら、ベクトルを持つ文を 3 件まで `[(文, キャッシュのベクトルか索引の断片 ID)]`。
    素性が違う・索引が無い・ベクトルを持つ文が無いなら []。索引や文を読めない・索引が無いと確かめられなければ None。
    """
    meta, failed = indices._index_meta_read(world)
    if failed:
        return None
    if meta is None or not es_publish.embed_feature_matches(ec, meta):
        return []
    try:
        res = base._req("POST", f"/{base._index(world)}/_search",
                        {"size": _CHECK_N, "_source": ["text", "vector_text"], "query": {"exists": {"field": "embedding"}}})
        hits = indices.scroll_page(res)
    except Exception:
        return None
    if not all(isinstance(h.get("_source"), dict) for h in hits):
        return None
    rows = [(h.get("_id"), (h.get("_source") or {}).get("vector_text") or (h.get("_source") or {}).get("text")) for h in hits]
    rows = [(i, t) for i, t in rows if isinstance(i, str) and isinstance(t, str) and t]
    if len(rows) != len(hits):
        return None
    keys = [embed_cache._chunk_key(ec, t) for _i, t in rows]
    cached = embed_cache._embed_cache_lookup_batch(world, keys, ec["dim"])
    return [(t, cached.get(k, i)) for (i, t), k in zip(rows, keys)]


def _index_cosine(world: str, doc_id: str, q) -> float | None:
    """索引の断片 `doc_id` のベクトルと `q` の余弦（索引は同じ縮め方の byte・cosine なので、点数＝(1＋余弦)/2）。読めなければ None。"""
    try:
        res = base._req("POST", f"/{base._index(world)}/_search", {
            "size": 1, "_source": False,
            "knn": {"field": "embedding", "query_vector": q.tolist(), "k": 1, "num_candidates": 1,
                    "filter": {"ids": {"values": [doc_id]}}}})
        hits = indices.scroll_page(res)
        return 2 * float(hits[0]["_score"]) - 1 if hits and hits[0].get("_id") == doc_id else None
    except Exception:
        return None


def _compare(world: str, ec: dict, texts: list, olds: list) -> str | None:
    """`texts` と決まった文を今の宛先で 1 回で計算し直し、縮めてから `olds`（縮めたベクトルか索引の断片 ID）と比べる。
    ① 届かない・比べられなければ `UNCHECKED` ② 1 組でも余弦 0.98 未満なら `EmbedModelMismatch` ③ 全部近ければ印を書いて None。
    `olds` が `texts` より長ければ、残りは決まった文の前のベクトル。
    """
    fresh = embeddings.embed(list(texts) + list(REF_TEXTS), ec, world=world)
    if not fresh or len(fresh) != len(texts) + len(REF_TEXTS):
        return UNCHECKED
    q = [embeddings.quantize_vector(embeddings.to_vector(v)) for v in fresh]
    if any(v is None for v in q):
        return UNCHECKED
    for new, old in zip(q, olds):
        cos = _index_cosine(world, old, new) if isinstance(old, str) else _cosine(new, old)
        if cos is None:
            return UNCHECKED
        if cos < _SAME_MIN_COSINE:
            base._embed_log.warning("es_index: 同じ名前で中身の違うモデルのようです。更新を止めます（world=%s・%s）",
                                    world, embeddings.describe(ec))
            raise EmbedModelMismatch(world)
    write_target(world, ec, q[len(texts):])
    return None


def check_target(world: str, ec: dict, hits: dict, key_text: dict) -> str | None:
    """新しい分を送る前に、今の宛先が前と同じモデルかを確かめ終える。違えば `EmbedModelMismatch`。
    返値は None（確かめた・確かめ不要）・`NEW`（比べる相手が無い）・`UNCHECKED`（確かめられない）。
    ① 印が今の宛先と同じなら None ② 印が違えば、決まった文を計算し直して前のベクトルと比べる
    ③ 素性の行が無ければ、キャッシュに当たった文があれば 3 件まで比べる、無ければ（キャッシュが空のときも）公開中の索引
       （素性が同じときだけ）の文で比べる。索引の素性が違う・索引が無いなら `NEW`、読めなければ `UNCHECKED`。
    """
    sig = _dest_sig(ec)
    if sig is None:
        return None
    row = _read_target(world, _ident(ec))
    if row is not None:
        return None if row[0] == sig else _compare(world, ec, [], row[1])
    if hits:
        keys = [k for k in key_text if k in hits][:_CHECK_N]
        return _compare(world, ec, [key_text[k] for k in keys], [hits[k] for k in keys])
    samples = _index_samples(world, ec)
    if samples is None:
        return UNCHECKED
    if not samples:
        return NEW
    return _compare(world, ec, [t for t, _o in samples], [o for _t, o in samples])
