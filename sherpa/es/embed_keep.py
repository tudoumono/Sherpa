"""前の埋め込みを残す一覧（`kept`）の状態・手放し・見積もりと、同じ名前で中身の違うモデルを混ぜない確かめ。
設計: docs/design/rag.md「埋め込みのキャッシュの残し方」
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import sqlite3

from .. import embedding_choice, embeddings, es_publish, llm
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
        ec["provider"], ec["model"], ec["dim"], embeddings.EMBEDDING_INPUT_ALGORITHM_ID, embeddings.ES_VECTOR_QUANT,
        *([ec["url"]] if ec["provider"] == "infinity" else []))
    return json.dumps(values, ensure_ascii=False)


def published_feature(meta: dict | None) -> str | None:
    """公開中の索引の印 `meta` の埋め込みの素性（`feature` と同じ形）。索引が無ければ None。"""
    if meta is None:
        return None
    names = ("embed_provider", "embed_model", "dim", "embed_algo", "quant",
             *(["embed_url"] if meta.get("embed_provider") == "infinity" else []))
    return json.dumps([meta.get(k) for k in names], ensure_ascii=False)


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
    ident = f"{ec['provider']}|{ec['model']}|{ec['dim']}|{embeddings.EMBEDDING_INPUT_ALGORITHM_ID}"
    return f"{ident}|{_dest_sig(ec)}" if ec["provider"] == "infinity" else ident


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
        return _target_row(conn, ident)
    finally:
        conn.close()


def _target_row(conn, ident: str) -> tuple[str, list] | None:
    try:
        row = conn.execute("SELECT sig, refs FROM target WHERE ident = ?", (ident,)).fetchone()
    except sqlite3.Error:
        return None
    refs = _split_refs(row[1]) if row else None
    return (row[0], refs) if refs else None


def _split_refs(raw) -> list | None:
    """つないで保存した決まった文のベクトルを 1 件ずつに戻す。形が違えば None。"""
    if not isinstance(raw, bytes) or len(raw) % len(REF_TEXTS):
        return None
    n = len(raw) // len(REF_TEXTS)
    refs = [embeddings.quantized_from_bytes(raw[i * n:(i + 1) * n], n) for i in range(len(REF_TEXTS))]
    return refs if all(r is not None for r in refs) else None


def _same_refs(news: list, olds: list) -> bool:
    return len(news) == len(olds) and all(
        a is not None and len(a) == len(b) and _cosine(a, b) >= _SAME_MIN_COSINE for a, b in zip(news, olds))


def same_target(world: str, ec: dict, conn) -> bool:
    """今の側のキャッシュと、開いてある別の側のキャッシュ `conn` が、同じモデルのものと、保存済みの決まった文で確かめられるか。"""
    ident = _ident(ec)
    mine, other = _read_target(world, ident), _target_row(conn, ident)
    return bool(mine and other) and _same_refs(mine[1], other[1])


def index_refs(world: str, ec: dict, *, has_vectors: bool) -> str | None:
    """索引の `_meta.embed_refs` に刻む、決まった文のベクトル。控えが無ければ、ベクトルの無い索引のときだけ今の宛先で作る
    （ベクトルがあるのに控えが無いと、同じモデルで作ったと言えない）。後回しでは送れないので、公開中の索引の素性が同じときだけその控えを引き継ぐ。"""
    row = _read_target(world, _ident(ec))
    if row is None and embedding_choice.deferred():
        meta, failed = indices._index_meta_read(world)
        same = not failed and meta is not None and es_publish.embed_feature_matches(ec, meta)
        return meta["embed_refs"] if same and _stored_refs(meta["embed_refs"]) else None
    if row is None and not has_vectors:
        _compare(world, ec, [], [])
        row = _read_target(world, _ident(ec))
    return base64.b64encode(b"".join(r.tobytes() for r in row[1])).decode() if row else None


def with_refs(text: str, ec: dict) -> tuple[list, dict]:
    """`text` と決まった文を 1 回の要求で送るための `(文, 接続設定)`。件数の設定が小さくても分けない（別の要求では同じモデルが答えたと言えない）。"""
    return [text, *REF_TEXTS], {**ec, "batch": embeddings._BATCH}


def _stored_refs(stored) -> list | None:
    """索引に刻んだ `stored`（`index_refs`）を決まった文のベクトルに戻す。無い・壊れていれば None。"""
    try:
        return _split_refs(base64.b64decode(stored, validate=True))
    except (TypeError, ValueError):
        return None


def refs_match(stored, vectors: list) -> bool:
    """索引に刻んだ `stored`（`index_refs`）と、今の宛先の決まった文のベクトルが同じモデルのものか。`stored` が無い・壊れていれば False。"""
    olds = _stored_refs(stored)
    return bool(olds) and _same_refs([embeddings.quantize_vector(embeddings.to_vector(v)) for v in vectors], olds)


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
    Infinity の索引にベクトルを持つ文が無ければ（後回しの後）、索引に刻んだ決まった文の控えを返す。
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
    if not hits and ec["provider"] == "infinity":
        return list(zip(REF_TEXTS, _stored_refs(meta.get("embed_refs")) or []))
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
            raise mismatch(world, ec)
    write_target(world, ec, q[len(texts):])
    return None


def mismatch(world: str, ec: dict) -> EmbedModelMismatch:
    """違うモデルと分かったことをログに残し、送出する例外を返す。"""
    base._embed_log.warning("es_index: 同じ名前で中身の違うモデルのようです。更新を止めます（world=%s・%s）",
                            world, embeddings.describe(ec))
    return EmbedModelMismatch(world)


def send_refs(world: str, ec: dict, verdict: str | None) -> list | None:
    """送信ごとに比べる、決まった文の縮めたベクトル。`NEW` なら今の宛先で作り（まだ保存しない）、ほかは保存した印から読む。無ければ None。"""
    if verdict != NEW:
        row = _read_target(world, _ident(ec))
        return row[1] if row else None
    q = [embeddings.quantize_vector(embeddings.to_vector(v)) for v in embeddings.embed(list(REF_TEXTS), ec, world=world) or []]
    return q if q and all(v is not None for v in q) else None


def checked_send(ec: dict, olds: list) -> tuple:
    """作成中に中身が替わったモデルを見つける送り方。`(決まった文の分だけ件数を空けた接続設定, 送信の包み, 違ったら印の入るリスト)`。
    守ること: 1 回の要求は件数の設定を超えない。入りきらなければ決まった文を減らし、上限が 1 件なら本文の直後に別の要求で確かめる。
    """
    limit = ec.get("batch", embeddings._BATCH)
    n = max(1, min(len(REF_TEXTS), limit - 1))
    refs = list(REF_TEXTS[:n])
    differed: list = []

    def wrap(part, send):
        if limit > 1:
            got = send(refs + part)
        else:
            body = send(part)
            after = send(refs) if body is not None else None
            got = [*after, *body] if after is not None else None
        if got is None:
            return None
        if not _same_refs([embeddings.quantize_vector(embeddings.to_vector(v)) for v in got[:n]], olds[:n]):
            differed.append(True)
            return None
        return got[n:]

    return {**ec, "batch": max(1, limit - n)}, wrap, differed


def check_target(world: str, ec: dict, hits: dict, key_text: dict) -> str | None:
    """新しい分を送る前に、今の宛先が前と同じモデルかを確かめ終える。違えば `EmbedModelMismatch`。
    返値は None（確かめた・確かめ不要）・`NEW`（比べる相手が無い）・`UNCHECKED`（確かめられない）。
    ① 印が今の宛先と同じなら None（Infinity は同じ名前のまま中身が替わりうるので、同じ宛先でも②で比べる） ② 印が違えば、決まった文を計算し直して前のベクトルと比べる
    ③ 素性の行が無ければ、キャッシュに当たった文があれば 3 件まで比べる、無ければ（キャッシュが空のときも）公開中の索引
       （素性が同じときだけ）の文で比べる。索引の素性が違う・索引が無いなら `NEW`、読めなければ `UNCHECKED`。
    """
    sig = _dest_sig(ec)
    if sig is None:
        return None
    row = _read_target(world, _ident(ec))
    if row is not None:
        return None if row[0] == sig and ec["provider"] != "infinity" else _compare(world, ec, [], row[1])
    if hits:
        keys = [k for k in key_text if k in hits][:_CHECK_N]
        return _compare(world, ec, [key_text[k] for k in keys], [hits[k] for k in keys])
    samples = _index_samples(world, ec)
    if samples is None:
        return UNCHECKED
    if not samples:
        return NEW
    texts = [t for t, _o in samples]   # 決まった文は `_compare` が必ず送るので、重ねて渡さない
    return _compare(world, ec, [] if texts == list(REF_TEXTS) else texts, [o for _t, o in samples])
