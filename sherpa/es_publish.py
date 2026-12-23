"""ES 索引の公開（エイリアスの付け替え）と、作り直しの前の空き確認・作りかけの索引の後始末。
取り込みの開始時に埋め込みの接続先を決め、中止すべきかを判定する。ES の部品（`sherpa/es/`）の下請け。ES への呼び出しは部品の下位モジュールの関数を呼び出し時に引く（試験が差し替える先を一つに保つ）。
公開中の索引を消すのは、新しい索引が公開されたと確かめた後だけ。空きが足りなければ古い索引に触れず作り直しを止める。
設計: docs/design/rag.md「ES 索引の構成」
"""
from __future__ import annotations

import logging
import math
import time
import urllib.error

from . import embeddings
from .es import base, indices
from .store import replace_rows
from .store.replace_rows import ReplaceRow

_log = logging.getLogger("sherpa")

REBUILD_FREE_FACTOR = 2  # 作り直しには、空きが古い索引の大きさのこの倍だけ要る（新旧 2 世代が並ぶ間の余裕を含む）
MIN_FREE_BYTES = 10 * 1024 ** 3  # 作り直し・入れ替えの途中で、ES のデータ置き場か埋め込みキャッシュの置き場の空きがこれを切ったら止める
ES_PEAK_FACTOR = 2.5     # 取り込み中の索引は、詰めた後の大きさのこの倍まで一時的に膨らむ
ACTIVATED = "activated"
NOT_ACTIVATED = "not_activated"
UNKNOWN = "unknown"      # 付け替えが効いたか確かめられない（両方の世代を残す）
SENT_KEY = "es_sent"   # 行の `old_things` に、付け替えを送った新しい索引の名前を控える鍵（項目名と重ならない）
_CONFIRM_ATTEMPTS = 3
_CONFIRM_WAIT_SEC = 1.0


def index_has_vectors(world: str) -> bool:
    """既存の索引がベクトルの素性（`_meta.embed_provider`／`dim`）を持つか。索引が無ければ False。読めないときは True（既存を捨てない側に倒す）。"""
    path = f"/{base._index(world)}/_mapping"
    try:
        r = base._req("GET", path)
    except urllib.error.HTTPError as exc:
        return not indices.index_missing(exc, path)
    except Exception:
        return True
    for v in r.values():
        meta = (v.get("mappings") or {}).get("_meta") or {}
        return bool(meta.get("embed_provider") or meta.get("dim"))
    return False


def no_embedding_reason(ec: dict | None, meta_failed: bool, sys_s: dict | None) -> str:
    """検索でベクトルを使えないときの降格理由。`ec` は `cfg()` の返り値、`meta_failed` は索引のメタの取得が 404 以外で失敗したか。
    接続先は決まったが次元が無い（`ec` あり）: メタを読めなかったなら索引の障害＝`es_query_failed`、読めたなら `embedding_cloud_unavailable`。
    接続先が無い（`ec` なし）: Ollama でない設定の不成立は `embedding_cloud_unavailable`、通常の未設定は `embedding_not_configured`。
    """
    if ec is not None:
        return "es_query_failed" if meta_failed else "embedding_cloud_unavailable"
    return "embedding_cloud_unavailable" if embeddings.cloud_selected_but_unavailable(system_settings=sys_s) else "embedding_not_configured"


def embed_feature_matches(ec: dict | None, meta: dict) -> bool:
    """索引の埋め込み素性が今の設定と同じか。次元が未実測（`ec["dim"]` が None）のときは次元を比べない（不明は「違う」でない）。
    次元が未実測でベクトルの素性を持たない索引は、測れないだけなので同じとみなす（再索引を促さない）。
    """
    have = (meta.get("embed_provider"), meta.get("embed_model"), meta.get("dim"), meta.get("embed_algo"), meta.get("quant"))
    if ec is None:
        return have == (None,) * 5
    if have[0] == ec["provider"] == "infinity" and (meta.get("embed_url") != ec["url"] or not meta.get("embed_refs")):
        return False  # 同じ名前のモデルでも、接続先が違う・中身を照合する控えが無い索引は同じとみなさない
    if ec.get("dim") is None:
        return not any(have[:3]) or (have[0], have[1], have[3], have[4]) == (
            ec["provider"], ec["model"], embeddings.EMBEDDING_INPUT_ALGORITHM_ID, embeddings.ES_VECTOR_QUANT)
    return have == (ec["provider"], ec["model"], ec["dim"], embeddings.EMBEDDING_INPUT_ALGORITHM_ID, embeddings.ES_VECTOR_QUANT)


def update_embed_target(ec: dict | None, meta: dict) -> tuple[dict | None, str | None]:
    """1 文書の更新で使う埋め込みの接続先と、更新できない理由 `(ec, error)`。
    次元が未実測なら、ベクトルのある索引は `embedding_dim_unknown`（測れるまで触らない）、無い索引は BM25 のまま（ec=None）。素性が違えば `embed_config_changed`。
    """
    if ec is not None and ec.get("dim") is None:
        if any(meta.get(k) for k in ("embed_provider", "embed_model", "dim")):
            return ec, "embedding_dim_unknown"
        ec = None
    return ec, None if embed_feature_matches(ec, meta) else "embed_config_changed"


def resolve_embed_target(world: str, settings: dict, system_settings: dict | None) -> tuple[dict | None, bool, bool]:
    """取り込みの開始時に埋め込みの接続先を決めて embed ログへ 1 行残す。返値 `(ec, abort, keep_cache)`。
    `ec` は次元が確定した接続先（無ければ None＝BM25 のみ）。`abort` は何も作る前に取り込みを中止すべきとき:
    Ollama でない設定が成立しない、または接続先は Ollama に決まったが次元を測れず、ベクトルのある既存索引がある（読めないときも）。
    接続先が決まって次元だけ測れないとき `keep_cache` が真（埋め込みキャッシュを消さない）。中止でも続行でも、接続先を次元なし（dim=None）で残す。
    """
    ec = embeddings.cfg(settings, system_settings=system_settings)
    if ec is None:
        embeddings.log_target(None, world)
        return None, embeddings.cloud_selected_but_unavailable(system_settings=system_settings), False
    embeddings.log_target(ec, world)
    if ec.get("dim") is None:
        return None, index_has_vectors(world), True
    return ec, False, False


def discard_building(world: str) -> None:
    """作りかけの物理索引を消す（エイリアスと古い索引には触れない）。消す直前にエイリアスの指す先を確かめ、公開中の索引・確かめられない場合は消さない。"""
    name = indices._building.pop(world, None)
    if not name or name == base._index(world):
        return
    targets = indices._alias_targets(world)
    if targets is None or name in targets:
        _log.warning("es_index: 公開中か確かめられない索引は消しません: %s", name)
        return
    try:
        base._req("DELETE", "/" + name)
    except Exception as e:
        if not indices.index_missing(e, "/" + name):
            _log.warning("es_index: 作りかけの索引を消せませんでした（次回の作り直しで掃除します）: %s", name)


def set_write_block(idx: str, on: bool) -> bool:
    """物理索引 `idx` の書き込み禁止を設定（`on`）・解除する。ES が受け付けたとき True（読み取りと `_meta` の更新は禁止の間も通る）。"""
    try:
        if on:
            r = base._req("PUT", f"/{idx}/_block/write")
        else:
            r = base._req("PUT", f"/{idx}/_settings", {"index.blocks.write": None})
    except Exception as e:
        _log.warning("es_index: 書き込み禁止を%sできませんでした: %s: %s", "設定" if on else "解除", idx, type(e).__name__)
        return False
    return not (isinstance(r, dict) and r.get("acknowledged") is False)


def clone_index(src: str, dst: str) -> bool:
    """書き込み禁止にした `src` を、書き込み可の `dst` へ複製し、`dst` が使えるようになる（yellow 以上）まで待つ。複製できたとき True。"""
    try:
        r = base._req("POST", f"/{src}/_clone/{dst}", {"settings": {"index.blocks.write": None}})
        if isinstance(r, dict) and r.get("acknowledged") is False:
            return False
        h = base._req("GET", f"/_cluster/health/{dst}?wait_for_status=yellow&timeout=30s")
    except Exception as e:
        _log.warning("es_index: 索引を複製できませんでした: %s -> %s: %s", src, dst, type(e).__name__)
        return False
    return not (isinstance(h, dict) and h.get("timed_out"))


def _confirm_activated(world: str, new_idx: str) -> str:
    """付け替えの応答が届かなかったとき、エイリアスの指す先を引き直して効いたかを確かめる（回数を区切る）。
    指す先がちょうど `new_idx` なら `ACTIVATED`、読めて `new_idx` を含まなければ `NOT_ACTIVATED`、新旧の両方を指す・読めないなら `UNKNOWN`。
    """
    for attempt in range(_CONFIRM_ATTEMPTS):
        targets = indices._alias_targets(world)
        if targets is not None:
            if targets == [new_idx]:
                return ACTIVATED
            return UNKNOWN if new_idx in targets else NOT_ACTIVATED
        if attempt + 1 < _CONFIRM_ATTEMPTS:
            time.sleep(_CONFIRM_WAIT_SEC)
    return UNKNOWN


def _swap_actions(alias: str, targets: list[str], new_idx: str, *, drop_concrete: bool) -> list:
    """付け替えの action の並び。外す側は「その索引を指していること」を条件にする（遅れて届いた古い要求は効かない）。"""
    actions: list = [{"remove": {"index": t, "alias": alias, "must_exist": True}} for t in targets]
    if drop_concrete:
        actions.append({"remove_index": {"index": alias}})
    actions.append({"add": {"index": new_idx, "alias": alias}})
    return actions


def _send_swap(world: str, actions: list) -> bool:
    """付け替えを送る。ES がはっきり断った（4xx）とき True。応答が届かない・`acknowledged:false`・5xx は断られたとは見なさない（False）。"""
    try:
        r = base._req("POST", "/_aliases", {"actions": actions})
        if isinstance(r, dict) and r.get("acknowledged") is False:
            _log.warning("es_index: エイリアスの付け替えが確認されませんでした（効いたかを確かめます）: %s", world)
    except urllib.error.HTTPError as e:
        _log.warning("es_index: エイリアスの付け替えの応答を受け取れませんでした（効いたかを確かめます）: %s: HTTP %s", world, e.code)
        return 400 <= e.code < 500
    except Exception as e:
        _log.warning("es_index: エイリアスの付け替えの応答を受け取れませんでした（効いたかを確かめます）: %s: %s", world, type(e).__name__)
    return False


def activate_index(world: str, new_idx: str, *, row: ReplaceRow) -> str:
    """エイリアスを `new_idx` へ原子的に付け替え、エイリアスがちょうど `new_idx` を指すと確かめてから古い物理索引を消す。0.18 以前の実の索引は同じ `_aliases` の中で消して置き換える。
    返り値は `ACTIVATED`／`NOT_ACTIVATED`（ES がはっきり断った）／`UNKNOWN`（効いたか確かめられない＝新旧どちらも消さない）。
    付け替えの前に入れ替えの行へ古い索引の名前と「入れ替えた」、送る新しい索引の名前（`SENT_KEY`）を書く。古い索引を消し終えたら「古いものを消した」にする。
    設計: docs/design/operations.md「止まった取り込みの見え方」
    """
    alias = base._index(world)
    if new_idx == alias:
        return ACTIVATED
    with base.watch_unconfirmed() as unconfirmed:
        targets = indices._alias_targets(world)
        names = indices._concrete_indices(world)
    if targets is None or names is None or unconfirmed:
        return NOT_ACTIVATED
    drop_concrete = not targets and alias in names
    actions = _swap_actions(alias, targets, new_idx, drop_concrete=drop_concrete)
    old = sorted({*targets, *([alias] if drop_concrete else [])})
    replace_rows.before_swap(row, world, "es", old=old)   # 古い索引の名前と「入れ替えた」を、付け替えの前に行へ書く
    replace_rows.note_old(row, world, SENT_KEY, [new_idx])   # 送った新しい索引の名前。遅れて効くかもしれないので、次の回が消す前に決着を付ける
    refused = _send_swap(world, actions)
    state = _confirm_activated(world, new_idx)
    if state != ACTIVATED:
        if state == NOT_ACTIVATED and refused:
            replace_rows.forget_old(row, world, SENT_KEY)
            return NOT_ACTIVATED
        indices._building.pop(world, None)  # 成否が不明＝作りかけとして消さない
        return UNKNOWN
    indices._building.pop(world, None)
    replace_rows.forget_old(row, world, SENT_KEY)
    removed = True
    for t in targets:
        if t == new_idx:
            continue
        try:
            base._req("DELETE", "/" + t)
        except Exception:
            removed = False
            _log.warning("es_index: 古い索引を消せませんでした（次回の作り直しで掃除します）: %s", t)
    if removed:
        replace_rows.after_old_removed(row, world, "es")
    return ACTIVATED


def delete_world(world: str, *, row: ReplaceRow) -> bool:
    """資料フォルダの索引を全部削除する（エイリアスの指す物理索引・作りかけの物理索引・0.18 以前の実の索引。無ければ無視）。wipe の派生物伝播で呼ぶ。"""
    names = indices._concrete_indices(world)
    if names is None:
        return False
    replace_rows.before_swap(row, world, "es", old=names)
    ok = True
    for n in names:
        try:
            base._req("DELETE", "/" + n)
        except urllib.error.HTTPError as e:
            ok = ok and indices.index_missing(e, "/" + n)  # 既に無い＝成功扱い
        except Exception:
            ok = False
    if ok:
        replace_rows.after_old_removed(row, world, "es")
    return ok


def delete_orphan(alias: str, *, row: ReplaceRow) -> None:
    """孤児の索引（エイリアス名 `alias` とその物理索引）を全部消す（掃除の行 `ES_CLEANUP_PREFIX + alias` を持つ呼び出し専用）。一覧を取れない・消せない索引があれば例外にする。"""
    try:
        rows = base._req("GET", f"/_cat/indices/{alias}*?format=json&h=index&expand_wildcards=all")
    except urllib.error.HTTPError as e:
        if not indices.index_missing(e, f"/_cat/indices/{alias}*"):
            raise
        rows = []
    names = sorted(r["index"] for r in rows or [] if isinstance(r, dict) and indices._physical_base(r.get("index", "")) == alias)
    replace_rows.before_swap(row, row.world, "es", old=names)
    for n in names:
        try:
            base._req("DELETE", "/" + n)
        except urllib.error.HTTPError as e:
            if not indices.index_missing(e, "/" + n):
                raise
    replace_rows.after_old_removed(row, row.world, "es")


def settle_sent(world: str, *, row: ReplaceRow | None) -> bool:
    """前の回が送った付け替え（行に控えた新しい索引）に決着を付ける。決着が付いた（控えが無い・効いていた・送り直して効いた・索引がもう無い）なら True。
    ①控えた名前 S を読む ②S が無ければ控えを外す ③別名がちょうど `[S]` を指すなら効いていた ④別名がどの索引も指していなければ、送り直さずに S を消す ⑤それ以外は同じ付け替えを `must_exist` 付きで送り直す。
    確かめられなければ（`base.watch_unconfirmed` の中で ES の状態を確かめられなかったときも）False。
    外す相手の無い付け替えは送り直さない（条件を付けられず、遅れて届いた元の要求が後から効く）。
    設計: docs/design/operations.md「止まった取り込みの見え方」
    """
    if row is None or row._offline is not None:
        return True
    cur = replace_rows.read_row(row.id)
    sent = (cur.old_things.get(SENT_KEY) if cur else None) or []
    if not sent:
        return True
    new_idx = sent[0]
    with base.watch_unconfirmed() as unconfirmed:
        targets = indices._alias_targets(world)
        names = indices._concrete_indices(world)
    if targets is None or names is None or unconfirmed or base.unconfirmed_now():
        return False
    alias = base._index(world)
    if new_idx not in names or targets == [new_idx]:
        replace_rows.forget_old(row, world, SENT_KEY)
        return True
    drop_concrete = not targets and alias in names
    if not targets and not drop_concrete:
        try:
            base._req("DELETE", "/" + new_idx)
        except Exception as e:
            if not indices.index_missing(e, "/" + new_idx):
                return False
        replace_rows.forget_old(row, world, SENT_KEY)
        return True
    _send_swap(world, _swap_actions(alias, targets, new_idx, drop_concrete=drop_concrete))
    if _confirm_activated(world, new_idx) != ACTIVATED:
        return False
    replace_rows.forget_old(row, world, SENT_KEY)
    return True


def drop_stale_physicals(world: str, *, row: ReplaceRow | None = None) -> bool:
    """エイリアスが指していない物理索引（前回落ちた作りかけ）を消す。`row` があれば、消す前に前の回の付け替えに決着を付ける（付かなければ何も消さず False）。
    一覧を取れなければ（`base.watch_unconfirmed` の中で ES の状態を確かめられなかったときも）何も消さず False。"""
    if not settle_sent(world, row=row):
        return False
    with base.watch_unconfirmed() as unconfirmed:
        targets = indices._alias_targets(world)
        names = indices._concrete_indices(world)
    if targets is None or names is None or unconfirmed or base.unconfirmed_now():
        return False
    alias = base._index(world)
    for n in names:
        if n == alias or n in targets:
            continue
        try:
            base._req("DELETE", "/" + n)
        except urllib.error.HTTPError as e:
            if not indices.index_missing(e, "/" + n):
                return False
        except Exception:
            return False
    return True


def space_need(old_bytes: int, new_peak_bytes: float | None = None, *, copies: float = REBUILD_FREE_FACTOR,
               other_bytes: float = 0) -> int:
    """索引を作る・入れ替えるのに要る置き場の空き。取り込み前の見積もりと、実行時の確かめの両方がこれを使う。
    「古い索引の `copies` 倍」と「新しい索引の取り込み中の最大＋`MIN_FREE_BYTES`」の大きい方に、同じ置き場のほかの増分 `other_bytes` を足す。
    新しい索引の見込みが無ければ、古い索引の `ES_PEAK_FACTOR` 倍で見る。
    """
    peak = old_bytes * ES_PEAK_FACTOR if new_peak_bytes is None else new_peak_bytes
    return int(math.ceil(max(old_bytes * copies, peak + MIN_FREE_BYTES) + other_bytes))


def rebuild_space_shortfall(world: str) -> dict | None:
    """作り直しに要る ES の空き（`space_need`）が足りないとき、足りない量を返す（古い索引には触れない）。足りていれば、または空き・大きさを取れなければ None。
    取り込みの実行中なら、ディスクの空きが少ないときと同じ止め方（`background.LowDiskStop`）で止める。
    """
    names = indices._concrete_indices(world)
    if not names:
        return None
    size = indices._store_bytes(names)
    free = indices._es_free_bytes()
    if size is None or free is None:
        return None
    need = space_need(size)
    if free >= need:
        return None
    short = {"free_bytes": free, "need_bytes": need, "shortfall_bytes": need - free}
    from .ingest import background, substage
    msg = (f"検索の索引を作り直す空きが足りないため取り込みを止めました（空き {free / 1024 ** 3:.1f} GB・"
           f"あと約 {(need - free) / 1024 ** 3:.1f} GB 必要）。今の検索の索引はそのまま残しています")
    _log.warning("es_index: %s: world=%s", msg, world)
    if background.in_run() or background.in_followup():
        substage.begin("low_disk", msg, logger=logging.getLogger("sherpa.embed"))
        raise background.LowDiskStop(free)
    return short


def read_ingest_no(world: str) -> int:
    """索引の `_meta.ingest_no`（書かれていない・読めないときは 0）。"""
    return int((indices._index_meta(world) or {}).get("ingest_no") or 0)
