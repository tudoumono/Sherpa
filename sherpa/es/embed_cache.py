"""埋め込みのキャッシュ（SQLite）の読み書きと掃除。"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

from .. import embeddings, es_publish, worlds
from . import base


# 埋め込みキャッシュのストア（SQLite の KV 1 ファイル）。資料フォルダ全体のベクトルを dict で持たず、フラッシュに含まれるキーだけを SELECT／INSERT する
# （メモリ有界・1 回のフラッシュの I/O がキー数に比例）。`embed_cache.i8.sqlite3`（表 `kv3`・ES へ渡すのと同じ 1 次元 1 バイトの BLOB）があればそれだけを使う。
# 無ければ 0.19.5 の `embed_cache.f32.sqlite3`（表 `kv2`・float32 の BLOB）、0.19.4 以前の `embed_cache.sqlite3`（表 `kv`・JSON）の順に、残っている方を
# 今まで通り読み書きし（読んだ値は `embeddings.quantize_vector` で縮めて返す）、どれも無ければ i8 を作る。
_EMBED_CACHE_DB_NAME = "embed_cache.sqlite3"
_EMBED_CACHE_F32_NAME = "embed_cache.f32.sqlite3"
_EMBED_CACHE_I8_NAME = "embed_cache.i8.sqlite3"
_EMBED_CACHE_TABLES = {"i8": "kv3", "f32": "kv2", "json": "kv"}
_EMBED_CACHE_SQL_CHUNK = 500  # 1 回の IN 節に含める上限（SQLite の変数上限への余裕）
_VACUUM_MIN_RECLAIM_RATIO = 0.25  # 空きページが DB のこの割合以上あるときだけ圧縮する
_VACUUM_WORK_FACTOR = 2           # 圧縮の作業には DB の大きさのこの倍の空きが要りうる
# 残す一覧: 埋め込みの素性を替えた回に使わなかった鍵。管理者が手放すまで剪定で消さない（`sherpa.es.embed_keep`）
_KEPT_DDL = "CREATE TABLE IF NOT EXISTS kept (key TEXT PRIMARY KEY) WITHOUT ROWID"
_LIVE_DDL = "CREATE TABLE IF NOT EXISTS live (key TEXT PRIMARY KEY) WITHOUT ROWID"


class _EmbedConn(sqlite3.Connection):
    """どの形式の DB を開いたか（`kind`＝i8／f32／json・表名）を持つ接続。"""
    table = "kv3"
    kind = "i8"


def _embed_cache_legacy_path(world: str) -> Path:
    return worlds.semantic_dir(world) / _EMBED_CACHE_DB_NAME


def _embed_cache_f32_path(world: str) -> Path:
    return worlds.semantic_dir(world) / _EMBED_CACHE_F32_NAME


def _embed_cache_i8_path(world: str) -> Path:
    return worlds.semantic_dir(world) / _EMBED_CACHE_I8_NAME


def _embed_cache_kind(p: Path) -> str:
    return {_EMBED_CACHE_I8_NAME: "i8", _EMBED_CACHE_F32_NAME: "f32"}.get(p.name, "json")


def _embed_cache_db_path(world: str) -> Path:
    """資料フォルダの埋め込みキャッシュ（SQLite・1 ファイル）の場所。i8 があればそれ、無ければ残っている f32・JSON の順、どれも無ければ i8。"""
    for p in (_embed_cache_i8_path(world), _embed_cache_f32_path(world), _embed_cache_legacy_path(world)):
        if p.exists():
            return p
    return _embed_cache_i8_path(world)


def _embed_cache_connect(world: str, *, create: bool) -> _EmbedConn | None:
    """埋め込みキャッシュ DB へ接続する。`create=False`（読み取り専用）で DB ファイルが無ければ接続せず None（空 DB を作らない）。WAL を有効化する。接続・初期化の失敗（権限等）は None（呼び出し元は miss／書込失敗として扱う）。"""
    p = _embed_cache_db_path(world)
    kind = _embed_cache_kind(p)
    if not create and not p.exists():
        return None
    for attempt in (0, 1):
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(p), timeout=30, factory=_EmbedConn)
            conn.kind = kind
            conn.table = _EMBED_CACHE_TABLES[kind]
            try:
                if kind == "f32":
                    conn.execute("PRAGMA page_size=65536")  # 新しいファイルを作るときだけ効く（1 行が約 6KB のため大きなページにする）
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(f"CREATE TABLE IF NOT EXISTS {conn.table} "
                             f"(key TEXT PRIMARY KEY, vec {'TEXT' if kind == 'json' else 'BLOB'} NOT NULL)")
            except sqlite3.Error:
                conn.close()
                raise
            return conn
        except sqlite3.DatabaseError as exc:
            # 壊れた DB ファイル（"file is not a database" 等）は、書込側（`create=True`）だけが本体と WAL／SHM を 1 回だけ捨てて作り直す（キャッシュは再 embed で戻る）。読取側は miss 扱いのまま
            if create and attempt == 0 and not isinstance(exc, sqlite3.OperationalError):
                base._embed_log.warning("es_index: embed キャッシュDBが壊れているため作り直す（world=%s・%s）",
                                   world, type(exc).__name__)
                _delete_embed_cache(world)
                continue
            return None
        except sqlite3.Error:
            return None
    return None


def _sql_chunks(items: list, size: int = _EMBED_CACHE_SQL_CHUNK):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _first_row(conn: _EmbedConn, sql: str):
    """`sql` の 1 行目。表が無ければ None。守ること: それ以外の読み取りの失敗（ロック・権限など）は「無い」とみなさずに通す。"""
    try:
        return conn.execute(sql).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return None
        raise


def _has_kept(conn: _EmbedConn) -> bool:
    """残す一覧（表 `kept`）に 1 件でもあるか。表が無ければ False。"""
    return _first_row(conn, "SELECT 1 FROM kept LIMIT 1") is not None


def _switch_target(conn: _EmbedConn) -> str | None:
    """公開を待っている切り替え（`kept_next`）の、切り替え先の素性。待っていなければ None。"""
    row = _first_row(conn, "SELECT target FROM switch_to")
    return row[0] if row else None


def _read_vectors(conn, keys, dim, out):
    for chunk in _sql_chunks(keys):
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(f"SELECT key, vec FROM {conn.table} WHERE key IN ({placeholders})", chunk).fetchall()
        for k, raw in rows:
            if conn.kind == "i8":
                v = embeddings.quantized_from_bytes(raw, dim)  # 長さが次元でない BLOB は miss
            elif conn.kind == "f32":
                v = embeddings.vector_from_bytes(raw, dim)  # 長さが次元×4 でない BLOB は miss
                v = embeddings.quantize_vector(v) if v is not None else None
            else:
                try:
                    v = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                v = embeddings.quantize_vector(v) if isinstance(v, list) and len(v) == dim else None
            if v is not None:
                out[k] = v


def _embed_cache_lookup_batch(world: str, keys: list, dim: int, *, in_use: bool = False) -> dict:
    """自分の側のキャッシュを引き、無い分は同じモデルと確かめられた別の側から複製する。"""
    from ..publication import cache

    out = _lookup_local(world, keys, dim, in_use=in_use)
    if len(out) < len(keys):
        missing = [key for key in keys if key not in out]
        out.update(cache.copy_missing(world, missing, dim))
    return out


def _lookup_local(world: str, keys: list, dim: int, *, in_use: bool) -> dict:
    """`keys` のうちキャッシュ済み・形状検証 OK（次元一致）のものだけ、1 次元 1 バイトに縮めた `array('b')` で返す（壊れ／型ズレは miss）。`_EMBED_CACHE_SQL_CHUNK` 件ずつ `SELECT ... WHERE key IN (...)` で引く。DB 接続・クエリの失敗も miss 扱い（呼び出し元は再 embed へ）。
    `in_use`（公開中の索引へ入れる分＝部分更新・足し直し）なら、残す一覧（`kept`・`kept_next`）に当たったキーを、引いたのと同じトランザクションで
    一覧から外す（使っている分を手放しで消さない）。全体の作り直しでは外さない（公開に成功した後に直す）。
    """
    if not keys:
        return {}
    conn = _embed_cache_connect(world, create=False)
    if conn is None:
        return {}
    out: dict = {}
    kept = False
    try:
        kept = in_use and (_has_kept(conn) or _switch_target(conn) is not None)
        if kept:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(_KEPT_DDL)
        _read_vectors(conn, keys, dim, out)
        if kept:
            for chunk in _sql_chunks(list(out)):
                for table in ("kept", "kept_next") if _switch_target(conn) is not None else ("kept",):
                    conn.execute(f"DELETE FROM {table} WHERE key IN ({','.join('?' * len(chunk))})", chunk)
            conn.commit()
    except sqlite3.Error:
        if kept:
            return {}  # 一覧から外せなかった分は使わない（手放しで消えうる）
    finally:
        conn.close()
    return out


def _embed_cache_write_batch(world: str, new_vectors: dict, quantized: dict | None = None) -> None:
    """新規ベクトル（API から受けた float）を DB へ upsert する（1 トランザクション・呼び出しごとに commit）。i8 には `embeddings.quantize_vector` で縮めて書く（縮め済みの値は `quantized` で渡す）。フラッシュ済み分が次回キャッシュヒットすることで再開性を担保する（`_embed_fill` 参照）。
    書込失敗（ENOSPC・DB 接続不能を含む OSError）は呼び出し元へ伝播させる（握りつぶすと永続化されていないバッチを成功扱いにしてしまう）。
    """
    if not new_vectors:
        return
    for attempt in (0, 1):
        conn = _embed_cache_connect(world, create=True)
        if conn is None:
            raise OSError(f"embed cache DB へ接続できません（world={world}）")
        if conn.kind == "i8":
            qs = quantized or {}
            rows = [(k, q.tobytes()) for k, q in
                    ((k, qs.get(k) or embeddings.quantize_vector(v)) for k, v in new_vectors.items()) if q is not None]
        elif conn.kind == "f32":
            rows = [(k, embeddings.vector_to_bytes(v)) for k, v in new_vectors.items()]
        else:
            rows = [(k, json.dumps(embeddings.vector_to_json(v))) for k, v in new_vectors.items()]
        try:
            with conn:
                conn.executemany(f"INSERT OR REPLACE INTO {conn.table}(key, vec) VALUES (?, ?)", rows)
            return
        except sqlite3.DatabaseError as exc:
            # ページ破損は書込で初めて発覚する。書込側が 1 回だけ作り直す。OperationalError（ENOSPC・ロック・権限）は破損ではないので消さずに伝播する
            if attempt == 0 and not isinstance(exc, sqlite3.OperationalError):
                conn.close()
                base._embed_log.warning("es_index: embed キャッシュDBが壊れているため作り直す（world=%s・%s）",
                                   world, type(exc).__name__)
                _delete_embed_cache(world)
                continue
            raise OSError(str(exc)) from exc
        except sqlite3.Error as exc:
            raise OSError(str(exc)) from exc
        finally:
            conn.close()


def _delete_embed_cache(world: str) -> None:
    """埋め込み無効／現存チャンク無し時のキャッシュ全消去。DB 本体＋WAL／SHM を消す（失敗はベストエフォート）。"""
    for p in (_embed_cache_i8_path(world), _embed_cache_f32_path(world), _embed_cache_legacy_path(world)):
        for f in (p, p.with_name(p.name + "-wal"), p.with_name(p.name + "-shm")):
            try:
                f.unlink()
            except OSError:
                pass


def _live_keys_reset(world: str) -> None:
    """今回の索引作りで生きているチャンクの鍵を溜める表（キャッシュ DB 内の `live`）を空にする。鍵を Python のメモリに持たず、剪定を SQL の差で行うための表。"""
    conn = _embed_cache_connect(world, create=True)
    if conn is None:
        raise OSError(f"embed cache DB へ接続できません（world={world}）")
    try:
        with conn:
            conn.execute("DROP TABLE IF EXISTS live")
            conn.execute(_LIVE_DDL)
    except sqlite3.Error as exc:
        raise OSError(str(exc)) from exc
    finally:
        conn.close()


def _live_keys_add(world: str, keys) -> None:
    """生きている鍵を `live` 表へ足す（`_EMBED_FLUSH_CHUNKS` 件ずつ呼ぶ）。失敗は呼び出し元へ伝播させる。"""
    rows = [(k,) for k in keys]
    if not rows:
        return
    conn = _embed_cache_connect(world, create=True)
    if conn is None:
        raise OSError(f"embed cache DB へ接続できません（world={world}）")
    try:
        with conn:
            conn.execute(_LIVE_DDL)
            conn.executemany("INSERT OR IGNORE INTO live(key) VALUES (?)", rows)
    except sqlite3.Error as exc:
        raise OSError(str(exc)) from exc
    finally:
        conn.close()


def _live_keys_count(world: str) -> int | None:
    """今回の Pass1 で見た異なる埋め込み入力の数。読めなければ None。"""
    conn = _embed_cache_connect(world, create=False)
    if conn is None:
        return None
    try:
        return int(conn.execute("SELECT count(*) FROM live").fetchone()[0])
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _prune_embed_cache(world: str, valid_keys=None) -> None:
    """埋め込みの素性を替えない全体の作り直しの最終剪定。`live` 表に無く、残す一覧（`kept`）にも無い鍵を消し、今回使った鍵を `kept` から外す
    （SQL の差で行い、鍵の集合を Python に持たない）。`live` も `kept` も空なら DB ごと削除する。
    `valid_keys` を渡すとそれを `live` 表に入れ直してから剪定する（呼び出し側が先に `_live_keys_add` で溜めたなら省略）。
    設計: docs/design/rag.md「埋め込みのキャッシュの残し方」
    取れなかったチャンクの鍵はキャッシュに無いだけなので不足は異常にしない（後から `fill_missing_vectors` が足す）。
    `index_world()` から 1 回だけ呼ぶ（`_embed_fill()` は doc グループごとに複数回呼ばれるため、呼ぶたびに剪定すると前のグループ分を消す）。削除失敗は呼び出し元へ伝播させる。
    """
    if valid_keys is not None:
        _live_keys_reset(world)
        keys = list(valid_keys)
        for chunk in _sql_chunks(keys):
            _live_keys_add(world, chunk)
    if not _embed_cache_db_path(world).exists():
        return  # キャッシュ自体が無い＝剪定するものが無い
    conn = _embed_cache_connect(world, create=False)
    if conn is None:
        # DB が存在するのに接続できない（権限・ロック・破損）＝障害。OSError で打ち切らせる（黙って戻ると新しい索引の作成へ進んでしまう）
        raise OSError(f"embed cache DB へ接続できません（world={world}）")
    try:
        has_live = _first_row(conn, "SELECT 1 FROM live LIMIT 1") is not None   # 表が無ければ、生きている鍵は 1 件も溜まっていない
        if not has_live and not _has_kept(conn):
            conn.close()
            _delete_embed_cache(world)
            return
        conn.execute(_LIVE_DDL)
        conn.execute(_KEPT_DDL)
        with conn:
            conn.execute("DELETE FROM kept WHERE key IN (SELECT key FROM live)")
            conn.execute(f"DELETE FROM {conn.table} WHERE key NOT IN (SELECT key FROM live) AND key NOT IN (SELECT key FROM kept)")
            conn.execute("DROP TABLE live")
    except sqlite3.Error as exc:
        raise OSError(str(exc)) from exc
    else:
        _vacuum_if_worth(world, conn)
    finally:
        conn.close()


def _prepare_switch(world: str, target: str) -> None:
    """埋め込みの素性を `target` へ替える全体の作り直しで、公開の前に、残す予定の鍵（今回使わなかった全部）を `kept_next` に控える。
    守ること: 公開に成功するまで、何も消さず `kept` も変えない（失敗して元の設定へ戻したとき、前の分も今使っている分も残る）。書けなければ OSError。
    """
    if not _embed_cache_db_path(world).exists():
        return
    conn = _embed_cache_connect(world, create=False)
    if conn is None:
        raise OSError(f"embed cache DB へ接続できません（world={world}）")
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(_LIVE_DDL)
            conn.execute(_KEPT_DDL)
            for table in ("kept_next", "switch_to"):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.execute("CREATE TABLE kept_next (key TEXT PRIMARY KEY) WITHOUT ROWID")
            conn.execute(f"INSERT INTO kept_next(key) SELECT key FROM {conn.table} WHERE key NOT IN (SELECT key FROM live)")
            conn.execute("CREATE TABLE switch_to (target TEXT NOT NULL)")
            conn.execute("INSERT INTO switch_to(target) VALUES (?)", (target,))
    except sqlite3.Error as exc:
        raise OSError(str(exc)) from exc
    finally:
        conn.close()


def _switch_pending(world: str) -> bool:
    """公開を待っている切り替えの控えが残っているか。控えを確かめられなければ OSError（無いとみなさない）。"""
    if not _embed_cache_db_path(world).exists():
        return False
    conn = _embed_cache_connect(world, create=False)
    if conn is None:
        raise OSError(f"embed cache DB へ接続できません（world={world}）")
    try:
        return _switch_target(conn) is not None
    except sqlite3.Error as exc:
        raise OSError(str(exc)) from exc
    finally:
        conn.close()


def _settle_switch(world: str, published: str | None) -> None:
    """切り替えの控えに決着を付ける。公開中の索引の素性 `published` が切り替え先なら、控えた鍵を残す一覧へ入れ、使った鍵を外す。違えば（公開していない）控えを捨てる。
    控えが無ければ何もしない。控えを確かめられない・書けなければ OSError。
    """
    if not _embed_cache_db_path(world).exists():
        return
    conn = _embed_cache_connect(world, create=False)
    if conn is None:
        raise OSError(f"embed cache DB へ接続できません（world={world}）")
    try:
        target = _switch_target(conn)
        if target is None:
            return
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if published == target:
                conn.execute("INSERT OR IGNORE INTO kept(key) SELECT key FROM kept_next")
                conn.execute("DELETE FROM kept WHERE key IN (SELECT key FROM live)")
            for table in ("kept_next", "switch_to", "live"):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
    except sqlite3.Error as exc:
        raise OSError(str(exc)) from exc
    finally:
        conn.close()


def _vacuum_if_worth(world: str, conn: _EmbedConn) -> None:
    """剪定の後の圧縮（VACUUM）。空きページが DB の `_VACUUM_MIN_RECLAIM_RATIO` 以上あり、置き場の空きが
    「DB の `_VACUUM_WORK_FACTOR` 倍＋途中で止める下限（`es_publish.MIN_FREE_BYTES`）」以上あるときだけ圧縮する。
    空きが足りなければ見送って WARNING を残す。VACUUM の失敗は警告に留める（次の剪定でもう一度判定する）。
    """
    try:
        page_size, pages, free_pages = (conn.execute(f"PRAGMA {name}").fetchone()[0]
                                        for name in ("page_size", "page_count", "freelist_count"))
        if pages <= 0 or free_pages < pages * _VACUUM_MIN_RECLAIM_RATIO:
            return
        need = pages * page_size * _VACUUM_WORK_FACTOR + es_publish.MIN_FREE_BYTES
        free = shutil.disk_usage(_embed_cache_db_path(world).parent).free
        if free < need:
            base._embed_log.warning("es_index: embed キャッシュの圧縮を見送りました（置き場の空きが足りない・world=%s・空き %.1f GB・必要 %.1f GB）",
                                    world, free / 1024 ** 3, need / 1024 ** 3)
            return
        conn.execute("VACUUM")
    except (sqlite3.Error, OSError) as exc:
        base._embed_log.warning("es_index: embed キャッシュの VACUUM に失敗（world=%s・%s）——次回 sync で再試行",
                                world, type(exc).__name__)


def _chunk_key(ec: dict, text: str) -> str:
    """埋め込みキャッシュのキー＝(プロバイダ|モデル|次元|前処理アルゴリズム版|本文) の SHA1。素性が変われば別キーになり自動で再 embed される。"""
    from ..publication import binding, cache

    return cache.prefix(binding.current()) + hashlib.sha1(
        f"{ec['provider']}|{ec['model']}|{ec['dim']}|{embeddings.EMBEDDING_INPUT_ALGORITHM_ID}|{text}"
        .encode("utf-8")
    ).hexdigest()


def _embed_cache_delete_keys(world: str, keys: list) -> int:
    """埋め込みのキャッシュから `keys` を消す（best-effort・消した件数）。"""
    if not keys:
        return 0
    conn = _embed_cache_connect(world, create=False)
    if conn is None:
        return 0
    n = 0
    try:
        with conn:
            for chunk in _sql_chunks(list(keys)):
                placeholders = ",".join("?" * len(chunk))
                n += conn.execute(f"DELETE FROM {conn.table} WHERE key IN ({placeholders})", chunk).rowcount
    except sqlite3.Error:
        base._embed_log.warning("es_index: 埋め込みのキャッシュのキーを消せませんでした（world=%s）", world)
    finally:
        conn.close()
    return n
