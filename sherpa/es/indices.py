"""索引の実体・別名・メタ・件数・空きの読み取りと、索引の作成（`ensure_index`）。"""
from __future__ import annotations

import http.client
import re
import time
import urllib.error

from . import base


# ベクトルを持つ索引の作り直しで ES の大きさを抑える（ES はベクトルの写しを、flush の後のマージで初めて捨てる）。
# 索引の設定（`_mapping`）と、Pass2 の終わりの「詰める」（`_compact_building`）の 2 つで効かせる
_ES_TRANSLOG_FLUSH_SIZE = "256mb"
_ES_MERGE_SEGMENTS_PER_TIER = 4


def _mapping(dim, analyzer: str, emeta=None) -> dict:
    """index マッピング。`analyzer`＝kuromoji／standard。`dim` で byte の dense_vector(cosine・`embeddings.vector_to_es_bytes` で縮めた値)、`emeta` で埋め込み素性を `_meta` に記録する。"""
    props = {
        "doc_id": {"type": "keyword"}, "ext": {"type": "keyword"},
        # `corpus_docs.classify_document` の確定判定（"source"＝code／それ以外＝docs。`layer.es_filter` 参照）
        "branch": {"type": "keyword"},
        "top_scope": {"type": "keyword"},
        "scopes": {"type": "keyword"},  # 祖先フォルダ prefix 群（範囲フィルタ＝prefix 一致）
        "line": {"type": "integer"},
        "text": {"type": "text", "analyzer": analyzer},
        # 抽出来歴（派生物の meta.json 由来・表示のみ）。派生 MD 文書のみ付く
        "extraction_method": {"type": "keyword"},  # ooxml / pdf_text / vision
        "confidence": {"type": "float"},  # アームの確信度（0.0〜1.0）
        "has_conflicts": {"type": "boolean"},  # 決定的マージで conflicts が出た文書か
        # rag_chunks 由来チャンクのみ持つ。`chunk_id` は生成側の record 単位キー（ES の `_id` は `_rag_chunk_es_id` で doc_id と束ねる）。
        # `locator` は citation 由来の原本位置で、形が種別ごとに変わるため `enabled:false`（_source には残るが検索対象にしない）
        "chunk_id": {"type": "keyword"},
        "locator": {"type": "object", "enabled": False},
        # 隣接キー（rag チャンクのみ）: 前後チャンク・所属領域（`parent_id`＝親返しが読む）・レコード識別子・見出し経路。全て keyword
        "previous_chunk_id": {"type": "keyword"},
        "next_chunk_id": {"type": "keyword"},
        "parent_id": {"type": "keyword"},
        "logical_record_id": {"type": "keyword"},
        "section_path": {"type": "keyword"},
        # 構造の欄（rag チャンクのみ）: 識別子の完全一致（`es_search` の `exact`）と、record・領域の文脈を引く欄。
        # `identifier_values`＝チャンクに出る識別子の全役割、`record_identity_values`＝そのレコードが定義している識別子、
        # `labels`＝レコードに同居する日本語の値（項目名など）、`region_context`＝所属領域の見出し・シート名
        "identifier_values": {"type": "keyword"},
        "record_identity_values": {"type": "keyword"},
        "labels": {"type": "text", "analyzer": analyzer},
        "region_context": {"type": "text", "analyzer": analyzer},
        # 登録者が `_重要度.txt` で付けた重要度。`importance` はブースト（function_score の term filter）とフィルタ／表示に使う。`importance_reason` は表示専用（`index: False`）
        "importance": {"type": "keyword"},
        "importance_reason": {"type": "keyword", "index": False},
        # ベクトルを取れなかったチャンクだけ "missing" を持つ（`fill_missing_vectors` が後から埋めて "ok" にする）
        "vector_status": {"type": "keyword"},
        # 表の行・本文のまとまりの先頭だけが持つ（設計: docs/design/rag.md「表の行・本文のまとまり」）。どちらも検索の対象にしない
        "vector_text": {"type": "text", "index": False},
        "row_group": {"type": "object", "enabled": False},
        # まとまりの構成行（設計: docs/design/rag.md「表の行・本文のまとまり」）: 先頭以外の行＝先頭の chunk_id、先頭＝構成行の識別子の集合（kNN の exact が引く）と
        # 行ごとの内訳（当たった行へ戻す表示用・検索の対象にしない）。`record_identity_values` には他の行の識別子を混ぜない
        "row_group_head_chunk_id": {"type": "keyword"},
        "row_group_identifier_values": {"type": "keyword"},
        "row_group_identifier_rows": {"type": "object", "enabled": False},
    }
    if dim:
        props["embedding"] = {"type": "dense_vector", "dims": dim, "element_type": "byte", "index": True,
                              "similarity": "cosine"}
    # `index_world()` は新しい物理索引を作って全件入れ、最後にエイリアスを付け替える。作成時は背景 refresh を止め（`-1`）、
    # 最終バッチ（`refresh=true`・`_StreamingBulkSender.finish()`）で一度だけ refresh して全件を可視化し、通常値へ戻す（`_restore_refresh_interval`）
    m = {"settings": {"index": {"refresh_interval": "-1"}}, "mappings": {"properties": props}}
    if dim:
        m["mappings"]["_source"] = {"excludes": ["embedding"]}  # ベクトルは原本の写しに持たない（kNN は索引側で動く・再利用は埋め込みキャッシュから）
        # 取り込み中に flush を増やしてマージを細かく起こし、ES が持ち続けるベクトルの写し（recovery source）を取り込み中に捨てさせる
        m["settings"]["index"].update({"translog.flush_threshold_size": _ES_TRANSLOG_FLUSH_SIZE,
                                       "merge.policy.segments_per_tier": _ES_MERGE_SEGMENTS_PER_TIER,
                                       "merge.policy.max_merge_at_once": _ES_MERGE_SEGMENTS_PER_TIER})
    if emeta:
        m["mappings"]["_meta"] = emeta  # {embed_provider, embed_model, dim, embed_algo, quant}（検索時の素性照合用）
    return m


def reset_merge_policy(idx: str) -> None:
    """索引 `idx` のマージの段（`_mapping` が作り直しのために細かくした値）を ES の既定へ戻す。失敗しても先へ進む。"""
    try:
        base._req("PUT", f"/{idx}/_settings", {"index": {"merge.policy.segments_per_tier": None,
                                                          "merge.policy.max_merge_at_once": None}})
    except Exception:
        base._log.warning("es_index: 複製のマージの段を既定へ戻せませんでした（先へ進みます）: %s", idx)


def complete_response(result) -> bool:
    """部分応答の件数や標本を全件の値として使わない。"""
    if not isinstance(result, dict) or result.get("timed_out") or result.get("terminated_early") or result.get("error"):
        return False
    shards = result.get("_shards", {})
    return isinstance(shards, dict) and shards.get("failed", 0) == 0


def doc_stats(idx: str) -> tuple[int, int] | None:
    """物理索引 `idx` の主シャードの `(断片の数, 削除済みの断片の数)`（`_stats/docs`）。取れなければ None。"""
    try:
        result = base._req("GET", f"/{idx}/_stats/docs")
        if not complete_response(result):
            return None
        docs = result["indices"][idx]["primaries"]["docs"]
        counts = docs["count"], docs["deleted"]
        return counts if all(type(n) is int and n >= 0 for n in counts) else None
    except Exception:
        return None


def index_missing(e: BaseException, path: str) -> bool:
    """ES が 404 で「索引が無い」「別名が無い」と答えた例外か（本文を `base._index_not_found` で見る）。本文の無い 404・読めない本文は False。"""
    if not isinstance(e, urllib.error.HTTPError) or e.code != 404:
        return False
    try:
        return base._index_not_found(path, e.read())
    except (OSError, http.client.HTTPException):
        return False


def _index_meta_read(world: str, idx: str | None = None, *, timeout: float | None = None) -> tuple[dict | None, bool]:
    """`_index_meta` の本体。`(メタ, 読めなかったか)`。索引が無い（ES の 404）は `(None, False)`、それ以外の取得失敗は `(None, True)`。"""
    path = f"/{idx or base._index(world)}/_mapping"
    try:
        r = base._req("GET", path) if timeout is None else base._req("GET", path, timeout=timeout)
        if not isinstance(r, dict) or len(r) != 1:
            return None, True
        meta = next(iter(r.values()))["mappings"].get("_meta", {})
        return (meta, False) if isinstance(meta, dict) else (None, True)
    except urllib.error.HTTPError as exc:
        return None, not index_missing(exc, path)
    except Exception:
        return None, True


def _index_meta(world: str, idx: str | None = None) -> dict | None:
    """index に記録した埋め込み素性（`_meta`）。取得失敗（GET 例外・到達不可等）は `None`、index はあるが `_meta` が無い正当な不在は `{}` で区別する。
    既存 `_meta` を読み直して書き戻す PUT 系（`confirm_human_md_meta`／`_confirm_content_sig`／`_wipe_after_bulk_failure`）は `None` のとき PUT をスキップする（`_meta` は丸ごと置換のため、一時失敗で既存値を消さない）。
    """
    return _index_meta_read(world, idx)[0]


# 索引名の付け方（設計: docs/design/rag.md「ES 索引の構成」）。検索・単一文書の更新が使う名前（`_index(world)`）は**エイリアス**で、
# 実体は `<エイリアス名>-g<世代>` の物理索引。全再構築は新しい世代を作って全件入れ、終わってからエイリアスを原子的に付け替える。
# 0.18 以前の「エイリアス名と同じ名前の実の索引」は、付け替えと同じ 1 回の `_aliases` で消して置き換える。
_PHYSICAL_SUFFIX_RE = re.compile(r"-g\d+$")
_building: dict[str, str] = {}  # 資料フォルダ ID → 作成中の物理索引名（`ensure_index` が入れ、`index_world` が付け替え・破棄のときに取り出す）


def _new_physical_name(world: str) -> str:
    return f"{base._index(world)}-g{time.time_ns() // 1_000_000}"


def _physical_base(name: str) -> str:
    """物理索引名からエイリアス名を返す（世代の接尾辞が無ければそのまま）。"""
    return _PHYSICAL_SUFFIX_RE.sub("", name)


def _alias_targets(world: str) -> list[str] | None:
    """エイリアス `_index(world)` が指す物理索引。エイリアスでない（実の索引・無し＝ES の 404）は []、取得失敗は None。"""
    alias = base._index(world)
    path = f"/_alias/{alias}"
    try:
        res = base._req("GET", path)
    except urllib.error.HTTPError as e:
        return [] if index_missing(e, path) else None
    except Exception:
        return None
    if not isinstance(res, dict) or not res:
        return None
    if any(not isinstance(v, dict) or not isinstance(v.get("aliases"), dict)
           or alias not in v["aliases"] for v in res.values()):
        return None
    return sorted(res)


def _concrete_indices(world: str) -> list[str] | None:
    """この資料フォルダの実の索引（エイリアス名と同名の旧索引と、世代付きの物理索引）。取得失敗は None。"""
    alias = base._index(world)
    path = f"/_cat/indices/{alias}*?format=json&h=index&expand_wildcards=all"
    try:
        rows = base._req("GET", path)
    except urllib.error.HTTPError as e:
        return [] if index_missing(e, path) else None
    except Exception:
        return None
    if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("index"), str) or not row["index"].strip()
            for row in rows):
        return None
    names = [row["index"] for row in rows]
    return sorted(n for n in names if n == alias or (n.startswith(alias + "-g") and _physical_base(n) == alias))


def _index_kind(world: str) -> str | None:
    """`"alias"`（0.19 の形）／`"index"`（エイリアス名と同名の実の索引＝0.18 以前）／`"none"`／取得失敗 None。"""
    targets = _alias_targets(world)
    if targets is None:
        return None
    if targets:
        return "alias"
    names = _concrete_indices(world)
    if names is None:
        return None
    return "index" if base._index(world) in names else "none"


def _es_free_bytes() -> int | None:
    """ES のデータ置き場の空き（`/_nodes/stats/fs` の available・ノードが複数なら最も少ないもの）。取れなければ None。"""
    try:
        res = base._req("GET", "/_nodes/stats/fs")
    except Exception:
        return None
    nodes = res.get("nodes") if isinstance(res, dict) else None
    vals = [((n.get("fs") or {}).get("total") or {}).get("available_in_bytes")
            for n in (nodes.values() if isinstance(nodes, dict) else []) if isinstance(n, dict)]
    vals = [v for v in vals if isinstance(v, int)]
    return min(vals) if vals else None


def _store_bytes(names: list) -> int | None:
    """索引の大きさの合計（`_cat/indices` の store.size）。1 つでも取れなければ None。"""
    try:
        rows = base._req("GET", f"/_cat/indices/{','.join(names)}?format=json&h=index,store.size&bytes=b&expand_wildcards=all")
    except Exception:
        return None
    sizes = {r.get("index"): r.get("store.size") for r in rows if isinstance(r, dict)} if isinstance(rows, list) else {}
    try:
        return sum(int(sizes[n]) for n in names)
    except (KeyError, TypeError, ValueError):
        return None


def _restore_refresh_interval(world: str, idx: str | None = None) -> None:
    """`_mapping()` が索引作成時に立てた `refresh_interval:-1` を、bulk 全件成功後にクラスタ既定（"1s"）へ戻す（`null` を渡すと既定に復帰する）。
    失敗しても完全性には影響しない（最終バッチの `refresh=true` で全件可視化済み）。次回の `index_world()` が作り直す。
    """
    try:
        base._req("PUT", f"/{idx or base._index(world)}/_settings", {"index": {"refresh_interval": None}})
    except Exception:
        base._log.warning("es_index: refresh_interval の復帰に失敗しました（次回 reindex で上書きされます）: world=%s", world)


def list_kb_indices() -> list:
    """現存する Sherpa の KB 索引名（`sherpa-kb-*`）一覧。ES に届かないときは例外にする（空と区別する）。"""
    rows = base._req("GET", "/_cat/indices/sherpa-kb-*?format=json&h=index")
    return [r["index"] for r in (rows or []) if r.get("index")]


def orphan_indices(valid_worlds) -> list:
    """孤児 ES 索引の一覧: `sherpa-kb-*` のうち、登録資料フォルダの現行索引名のいずれにも一致しないもののエイリアス名（世代の接尾辞を除く）。
    `valid_worlds` は確実に取得できた登録 ID 集合（不確実なら呼ばない）。ES に届かなければ例外。消すのは `delete_orphan`。
    """
    keep = {base.physical_index(name) for w in (valid_worlds or []) for name in (w, "publication:B:" + w)}
    return sorted({_physical_base(i) for i in list_kb_indices()} - keep)


# 直近の `ensure_index()` が失敗した理由（資料フォルダ ID → エラー名）。`index_world()` が取り出して結果の `error` にする（`ensure_index()` の戻り値は bool のまま）。
_create_error: dict[str, str] = {}


def ensure_index(world: str, dim=None, emeta=None) -> bool:
    """新しい世代の物理索引を作る（作った名前は `_building`）。日本語アナライザ（kuromoji）を作れない 400 は標準へ切り替えず失敗にする（理由は `_create_error`＝`analyzer_unavailable`）。`dim`／`emeta` で kNN 用。"""
    name = _new_physical_name(world)
    _create_error.pop(world, None)
    try:
        base._req("PUT", "/" + name, _mapping(dim, "kuromoji", emeta))
        _building[world] = name
        return True
    except urllib.error.HTTPError as e:
        try:
            txt = e.read().decode("utf-8", "replace").lower()
        except Exception:
            txt = ""
        if e.code == 400 and any(w in txt for w in ("kuromoji", "analyzer", "tokenizer")):
            _create_error[world] = "analyzer_unavailable"
        return False
    except Exception:
        return False


def count(world: str, idx: str | None = None) -> int | None:
    return query_count(idx or base._index(world))


def scroll_page(result: dict) -> list:
    """検索中断や不完全なページを「全件取得済み」と取り違えない。"""
    if not complete_response(result):
        from ..es_query import PartialResult
        raise PartialResult("ES の応答が完全ではありません（時間切れまたは一部の分割で失敗）")
    if not isinstance(result.get("hits"), dict):
        raise ValueError("incomplete_search")
    page = result["hits"].get("hits")
    if not isinstance(page, list) or any(not isinstance(hit, dict) for hit in page):
        raise ValueError("incomplete_search")
    return page


def query_count(idx: str, query: dict | None = None) -> int | None:
    """索引全体または指定条件の件数。部分応答は確認不能。"""
    try:
        path = f"/{idx}/_count"
        result = base._req("GET", path) if query is None else base._req("POST", path, {"query": query})
        n = result.get("count") if complete_response(result) else None
        return n if type(n) is int and n >= 0 else None
    except Exception:
        return None


def store_bytes(world: str) -> int | None:
    """この資料フォルダの索引（世代の物理索引を含む）が ES のディスクに占める大きさ（バイト）。取得失敗は None。"""
    names = _concrete_indices(world)
    if names is None:
        return None
    if not names:
        return 0
    try:
        rows = base._req("GET", f"/_cat/indices/{','.join(names)}?format=json&bytes=b&h=index,pri.store.size")
        if sorted(row["index"] for row in rows) != sorted(names):
            return None
        sizes = [int(row["pri.store.size"]) for row in rows]
        return sum(sizes) if min(sizes) >= 0 else None
    except Exception:
        return None


def fs_stats() -> dict | None:
    """ES がデータを置いているファイルシステムの `{"total": バイト, "free": バイト}`（ES 自身の報告・複数ノードは最小の空き）。取得失敗は None。"""
    try:
        res = base._req("GET", "/_nodes/stats/fs", timeout=base._AVAILABLE_TIMEOUT * 3)
        best = None
        for node in (res.get("nodes") or {}).values():
            tot = ((node.get("fs") or {}).get("total") or {})
            t, f = int(tot["total_in_bytes"]), int(tot["available_in_bytes"])
            if best is None or f < best["free"]:
                best = {"total": t, "free": f}
        return best
    except Exception:
        return None
