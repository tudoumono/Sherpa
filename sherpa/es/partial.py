"""資料フォルダの更新の ES の段: 変わった文書だけを、公開中の索引の複製の中で入れ替える（ES の部分更新）。
全体の作り直し（`build.index_world`）へ戻す境目もここで決める。
設計: docs/design/rag.md「ES の部分更新」
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

from .. import embedding_choice
from .. import corpus_docs, embeddings, es_publish, worlds
from ..ingest import importance, substage
from ..store import es_marks, replace_rows
from ..store.replace_rows import ReplaceRow
from . import base, indices, freshness, build, bulk, doc_replace, doc_marks, rag_chunks, embed_fill, checkpoints, missing_vectors

# 全体の作り直しへ戻す境目（設計: docs/design/rag.md「ES の部分更新」の表。分母と式もそこに書く）
CHANGED_DOCS_MAX = 0.10       # 入れ替える文書（増えた＋変わった＋消えた＋ベクトルを取り直す rel）÷ 公開中の索引の文書（控えの rel）
DELETED_CHUNKS_MAX = 0.25     # 公開中の索引の docs.deleted ÷（docs.count＋docs.deleted）
PARTIAL_FAILURES_MAX = 2      # 部分更新が続けて失敗した回数
UNREACHABLE = "es_unreachable"   # 道を決める間に ES の状態を確かめられなかった（5xx・時間切れ・接続の失敗・索引が無い以外の 404）ときの失敗の名前
RESOURCE_ERRORS = frozenset({bulk.OVERLOADED, "memory_short", "insufficient_space", UNREACHABLE})   # 資源の不足・ES を確かめられなかったことによる失敗（全体へ移らず、続けて失敗した回数にも数えない）


def threshold_reason(*, changed: int, published: int, deleted: int, live: int, failures: int) -> str | None:
    """境目を超えていれば全体の作り直しへ戻す理由。超えていなければ None。"""
    if failures >= PARTIAL_FAILURES_MAX:
        return "partial_failed_twice"
    if deleted and deleted / (live + deleted) >= DELETED_CHUNKS_MAX:
        return "deleted_chunks"
    if changed and (not published or changed / published >= CHANGED_DOCS_MAX):
        return "changed_docs"
    return None


@dataclass
class _Decision:
    """道の決め方の結果。`current` は今の文書 `{rel: (印, 文書)}`、`changed` は増えた・変わった rel、`removed` は消えた rel、
    `resend` は変わっていないが前に取れなかったベクトルを取り直す rel。"""
    mode: str = "full"
    reason: str | None = None
    marks: es_marks.MarkSet | None = None
    src: str | None = None
    ec: dict | None = None
    res_map: dict = field(default_factory=dict)
    current: dict = field(default_factory=dict)
    changed: list = field(default_factory=list)
    removed: list = field(default_factory=list)
    resend: list = field(default_factory=list)

    def full(self, reason: str) -> _Decision:
        self.mode, self.reason = "full", reason
        return self

    def defer(self, reason: str) -> _Decision:
        self.mode, self.reason = "deferred", reason
        return self

    def info(self) -> dict:
        """回の記録（`extraction_snapshot.es.update`）に残す、選んだ道と理由・件数。"""
        out: dict = {"mode": self.mode}
        if self.reason:
            out["reason"] = self.reason
        if (self.mode == "partial" or self.reason == "changed_docs") and self.marks is not None:
            out["changed"] = len(self.changed) + len(self.removed)
            out["published"] = len(self.marks.docs)
        if (self.mode == "partial" or self.reason == "changed_docs") and self.resend:
            out["resend"] = len(self.resend)
        return out


def _version_reason(world: str, meta: dict, row: ReplaceRow) -> str | None:
    """公開中の索引の版の印・設定の値・埋め込みの接続先のうち、今と違うものの理由。"""
    drift = freshness.version_drift(world, meta, render_only=True)
    if drift is not None:
        return f"version:{drift}"
    if meta.get("settings_sig") != replace_rows.settings_sig(row, "es"):
        return "version:settings_sig"
    return None


def _current_marks(world: str, content_sig: str) -> tuple[dict, dict]:
    """今の文書ごとの印 `{rel: (印, 文書)}` と重要度の解決結果。ES に入れない文書は含めない。"""
    wd = worlds.world_dir(world)
    derived, rag_exts = worlds.derived_rag_dir(world), rag_chunks._rag_chunk_source_exts()
    res_map = importance.resolve_for_world(world, root=wd, sig=content_sig) if wd else {}
    out: dict = {}
    for d in corpus_docs.iter_world_documents(world, include_rag=True, root=wd):
        mark = doc_marks.doc_mark(world, d, derived, rag_exts, res_map)
        if mark is not None:
            out[d["name"]] = (mark, d)
    return out, res_map


def _missing_vector_rels(idx: str) -> set:
    """索引 `idx` でベクトル無し（`vector_status: missing`）の断片を持つ文書の rel。"""
    rels: set = set()

    def page(hits: list) -> bool:
        rels.update((h.get("_source") or {}).get("doc_id") for h in hits)
        return False

    doc_replace._scroll_each(idx, missing_vectors._MISSING_QUERY, ["doc_id"], page)
    rels.discard(None)
    return rels


def _decide(world: str, content_sig: str, row: ReplaceRow) -> _Decision:
    """部分更新で入れてよいか決める。
    ① 控えがある ② 前の回の残りを片付け、控えの索引が公開中の索引（別名の先 1 つ）と同じ ③ 版の印・設定の値・埋め込みの接続先・件数が同じ
    ④ 続けて失敗した回数と削除済みの断片の割合が境目の内 ⑤ 今の文書の印を控えと比べ、変わった文書の割合が境目の内
    ⑥ ベクトルを取り直す文書を足しても、入れ替える文書の割合が境目の内
    """
    dec = _Decision()
    if not base.available():
        return dec.defer("unavailable")
    try:
        dec.marks = es_marks.read(world, row=row)
    except Exception:
        base._log.warning("es_index: 部分更新の控えを読めませんでした（更新を見送ります）: world=%s", world, exc_info=True)
        return dec.defer("marks_unreadable")
    if dec.marks is None:
        return dec.full("marks_missing")
    if not es_publish.drop_stale_physicals(world, row=row):
        return dec.defer("cleanup_failed")
    targets = indices._alias_targets(world)
    if targets is None or len(targets) > 1:
        return dec.defer("index_unreadable")
    if targets != [dec.marks.index_name]:
        return dec.full("marks_stale")
    dec.src = targets[0]
    meta = indices._index_meta(world, dec.src)
    if meta is None:
        return dec.defer("index_unreadable")
    if reason := _version_reason(world, meta, row):
        return dec.defer(reason) if reason == "version:unconfirmed" else dec.full(reason)
    sys_s = base._embed_system_settings_snapshot()
    ec = embeddings.cfg(base._settings(None), system_settings=sys_s)
    if ec is None and embeddings.cloud_selected_but_unavailable(system_settings=sys_s):
        return dec.full("version:embedding_cloud_unavailable")
    dec.ec, err = es_publish.update_embed_target(ec, meta)
    if err:
        return dec.full(f"version:{err}")
    n, stats = indices.count(world, dec.src), indices.doc_stats(dec.src)
    if n is None:
        return dec.defer("count_unreadable")
    if stats is None:
        return dec.defer("stats_unavailable")
    if meta.get("doc_count") != n:
        return dec.full("count_mismatch")
    published = len(dec.marks.docs)
    if reason := threshold_reason(changed=0, published=published, deleted=stats[1], live=stats[0], failures=dec.marks.failures):
        return dec.full(reason)
    substage.begin("es_plan", "変わった文書を調べています", logger=base._embed_log)
    dec.current, dec.res_map = _current_marks(world, content_sig)
    old = dec.marks.docs
    dec.changed = sorted(r for r, (m, _d) in dec.current.items() if r not in old or old[r].mark != m)
    dec.removed = sorted(set(old) - set(dec.current))
    if reason := threshold_reason(changed=len(dec.changed) + len(dec.removed), published=published,
                                  deleted=stats[1], live=stats[0], failures=dec.marks.failures):
        return dec.full(reason)
    if dec.ec is not None and not embedding_choice.deferred():
        try:
            missing = _missing_vector_rels(dec.src)
        except Exception:
            base._log.warning("es_index: ベクトルの無い断片を調べられませんでした（更新を見送ります）: world=%s", world, exc_info=True)
            return dec.defer("missing_scan_failed")
        dec.resend = sorted((missing & set(dec.current)) - set(dec.changed))
        if reason := threshold_reason(changed=len(dec.changed) + len(dec.removed) + len(dec.resend), published=published,
                                      deleted=stats[1], live=stats[0], failures=dec.marks.failures):
            return dec.full(reason)
    dec.mode = "partial"
    return dec


def _plan_of(world: str, dec: _Decision, progress) -> doc_replace._Plan:
    """入れ替える文書（増えた・変わった・ベクトルを取り直す文書は列挙済みの文書から読み、消えた文書は古い断片を消すだけ）の計画。"""
    wd = Path(worlds.world_dir(world) or ".")
    docs = [doc_replace._DocPlan(rel, wd / rel, d=dec.current[rel][1]) for rel in sorted({*dec.changed, *dec.resend})]
    docs += [doc_replace._DocPlan(rel, wd / rel, removed=True) for rel in dec.removed]
    return doc_replace._Plan(docs=docs, res_map=dec.res_map, whole=True, progress=progress, guard=embed_fill._EmbedGuard(world))


def _failed(error: str, run: build._EmbedRun | None = None) -> dict:
    """部分更新の失敗の結果。`run` を渡すと、全体の作り直しの失敗と同じく埋め込みの数え（`embed_metrics`）を載せる。"""
    out = {"available": True, "indexed": 0, "chunks": 0, "error": error}
    if run is not None:
        out["embed_metrics"] = run.metrics(error)
        if run.calls_made:
            out["embed_elapsed_ms"] = round(run.elapsed_ms)
    return out


def _embed_run(dec: _Decision, plan: doc_replace._Plan) -> build._EmbedRun:
    """部分更新の埋め込みの数えを、全体の作り直しと同じ形（`build._EmbedRun`）にする。"""
    run = build._EmbedRun(dec.ec)
    run.measure, run.elapsed_ms, run.calls_made = plan.measure, plan.embed_ms, plan.embed_calls > 0
    run.reused_total, run.embedded_total = plan.reused, plan.embedded
    return run


def _run_partial(world: str, dec: _Decision, content_sig: str, progress, row: ReplaceRow) -> dict | build.Held:
    """部分更新の付け替えの前まで。① 空き（複製と差分）を確かめる ② 公開中の索引を複製する ③ 複製の中で変わった文書を入れ替え、消えた文書の断片を消す
    ④ 複製の `_meta` に今の署名と取り込みの番号を刻み、全体と文書ごとの件数を確かめる。付け替え（⑤⑥）を待つ索引を返す。失敗なら結果。
    ②〜④で止まったら複製を捨てる。止める要求は送る単位の前ごとと公開の前に確かめる。取り込みの run の中で空きが足りなければ `background.LowDiskStop`。
    守ること: 公開中の索引には断片を書かない・消さない。
    """
    checkpoints._stop_point()
    plan = _plan_of(world, dec, progress)
    es_publish.set_write_block(dec.src, False)
    size = indices._store_bytes([dec.src])
    share = len(plan.docs) / max(len(dec.marks.docs), 1)
    extra = math.ceil(size * share * es_publish.ES_PEAK_FACTOR) if size else 0
    if err := checkpoints._replace_space_point(world, size, embedding=dec.ec is not None, extra=extra):
        return _failed(err, _embed_run(dec, plan))
    substage.begin("es_bulk", "全文索引の変わった文書を入れ替えています", total=len(plan.docs), logger=base._embed_log,
                   note=checkpoints._free_space_note(world))
    new_idx, err = doc_replace._build_clone(world, dec.src, dec.ec, content_sig, plan, stamp=row, stop_point=True)
    if err:
        return _failed(err, _embed_run(dec, plan))
    return build.Held(world, new_idx, lambda: _publish_partial(world, new_idx, dec, plan, row))


def _publish_partial(world: str, new_idx: str, dec: _Decision, plan: doc_replace._Plan, row: ReplaceRow) -> dict:
    """⑤ 別名を複製へ付け替える ⑥ 片付けと控えの書き直しをして結果を返す。"""
    substage.begin("es_swap", "全文索引を確定し、付け替えています", logger=base._embed_log)
    try:
        if err := doc_replace._swap_in(world, new_idx, row):
            return _failed(err, _embed_run(dec, plan))
        doc_replace._tidy_after_swap(world, new_idx, dec.ec, plan)
        doc_replace._record_marks(world, dec.src, new_idx, plan, row, reset_failures=True)
        return _result(world, new_idx, dec, plan)
    finally:
        substage.end()


def _result(world: str, idx: str, dec: _Decision, plan: doc_replace._Plan) -> dict:
    """部分更新の後の結果。全体の作り直し（`build.index_world`）と同じ欄を、資料フォルダ全体の値で返す（控えと公開した索引から数える）。"""
    docs = dict(dec.marks.docs)
    for d in plan.docs:
        if d.entry is None:
            docs.pop(d.rel, None)
        else:
            docs[d.rel] = d.entry
    degraded = [{"doc": r, "reason": m.degraded} for r, m in sorted(docs.items()) if m.degraded]
    with_vec = doc_replace._count(idx, {"exists": {"field": "embedding"}}) or 0
    missing = missing_vectors.count_missing_vectors(world) or 0
    run = _embed_run(dec, plan)
    out = {"available": True, "indexed": sum(m.indexed for m in docs.values()), "chunks": plan.total or 0,
           "vectors": bool(dec.ec is not None and with_vec), "embedded": plan.embedded, "reused": plan.reused,
           "rag_degraded": len(degraded), "embed_metrics": run.metrics()}
    if degraded:
        out["rag_degraded_docs"] = degraded
        by_reason: dict = {}
        for e in degraded:
            by_reason[e["reason"]] = by_reason.get(e["reason"], 0) + 1
        out["rag_degraded_by_reason"] = by_reason
    if missing:
        out["vectors_missing"] = missing
    if dec.ec is not None and missing and not with_vec and not embedding_choice.deferred():
        out["embed_degraded"] = True
    if run.calls_made:
        out["embed_elapsed_ms"] = round(run.elapsed_ms)
    base._embed_log.info("es_index: 全文検索の変わった文書を入れ替えました: world=%s・入れ替えた文書 %d 件・消した断片 %d 件・索引の断片 %d 件",
                         world, len(plan.docs), plan.deleted, plan.total or 0)
    return out


def _attempt(world: str, content_sig: str, progress, row: ReplaceRow) -> tuple:
    """道を決め、部分更新なら付け替えの前まで入れる。`(道の決め方, 結果か付け替えを待つ索引)`。全体の作り直しへ移るときの 2 つ目は None。
    道を決める間に ES が 429 で断った・`MemoryError` のときは全体へ移らず、資源の不足の失敗を返す。
    道を決める間に ES の状態を確かめられなかった（`base.watch_unconfirmed`・接続を断られたときを含む）ときも全体へ移らず `UNREACHABLE` を返す。
    接続を断られただけ（全く届かない）なら結果の `available` は False。
    """
    dec = _Decision(mode="partial")
    try:
        with bulk.watch_refusals() as refused, base.watch_unconfirmed() as unconfirmed:
            dec = _decide(world, content_sig, row)
        if not refused and not unconfirmed and dec.mode != "deferred":
            return dec, (_run_partial(world, dec, content_sig, progress, row) if dec.mode == "partial" else None)
        dec.mode = "partial"
        if refused or unconfirmed:
            dec.reason = None
        if refused:
            return dec, _failed(bulk.OVERLOADED)
        return dec, {**_failed(UNREACHABLE), **({"available": False} if unconfirmed and unconfirmed.only_refused() else {})}
    except MemoryError:
        es_publish.discard_building(world)
        dec.mode, dec.reason = "partial", None
        return dec, _failed("memory_short")


def update_world(world: str, *, content_sig: str, progress=None, row: ReplaceRow) -> dict:
    """資料フォルダの更新の ES の段。境目の内なら変わった文書だけを公開中の索引の複製の中で入れ替え、外なら全体を作り直す（`build.index_world`）。
    返値は `build.index_world` と同じ形に、選んだ道 `update`（`{mode, reason?, changed?, published?, resend?}`）を足したもの。
    ① 道を決め、部分なら入れる（`_attempt`）② 全体なら作り直す。資源の不足（ES が 429 で断った・`MemoryError`）と、道を決める間に ES の状態を
    確かめられなかったときは全体へ移らず、続けて失敗した回数にも数えない（空きの不足は `background.LowDiskStop` で止める）。それ以外の部分更新の失敗は回数を 1 つ進める。
    設計: docs/design/rag.md「ES の部分更新」
    """
    res, held = build_world(world, content_sig=content_sig, progress=progress, row=row)
    return res if held is None else held.finish()


def build_world(world: str, *, content_sig: str, progress=None, row: ReplaceRow,
                early: build._EmbedRun | None = None) -> tuple[dict | None, build.Held | None]:
    """`update_world` の付け替えの前まで。`(結果, None)` か `(None, 付け替えを待つ索引)`。待つ索引の `finish` が付け替えて `update_world` と同じ結果を返す。
    `early`（先に送った分の数え・`embed_early`）は、全体の作り直しの結果に合算する。
    設計: docs/design/data.md「全体の取り込みの段の順と公開の窓」
    """
    try:
        dec, res = _attempt(world, content_sig, progress, row)
        if res is None:
            res, held = build.build_index(world, content_sig=content_sig, progress=progress, row=row,
                                          **({"early": early} if early is not None else {}))
            if held is None:
                return {**res, "update": dec.info()}, None
            return None, build.Held(world, held.new_idx, lambda: {**held.finish(), "update": dec.info()})
    finally:
        substage.end()
    if isinstance(res, build.Held):
        return None, build.Held(world, res.new_idx, lambda: _noted(world, dec, row, res.finish()))
    return _noted(world, dec, row, res), None


def _noted(world: str, dec: _Decision, row: ReplaceRow, res: dict) -> dict:
    """部分更新の結果に道を添える。資源の不足でない失敗なら、続けて失敗した回数を 1 つ進める。"""
    if res.get("error") and res["error"] not in RESOURCE_ERRORS:
        try:
            es_marks.note_failure(world, dec.src, row=row)
        except Exception:
            base._log.warning("es_index: 部分更新の失敗の回数を残せませんでした: world=%s", world, exc_info=True)
    return {**res, "update": dec.info()}
