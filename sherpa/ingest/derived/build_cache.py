"""派生物の作り直しで使う、変換結果キャッシュの照合と保存（1 回分の状態 `run` を受け取る）。"""
from __future__ import annotations

from pathlib import Path

from ... import json_io
from . import build_run, conv_cache


def _conv_cache_store_if_eligible(run: build_run._BuildRun, fs: build_run._FileState) -> None:
    """直前に処理した rel（`fs`）を per-file キャッシュへ保存する。

    両方の成功終着点（raster／通常変換）から呼ぶ共通処理。`conv_cache_key` が None（`ext not in conv`）なら no-op。
    `converted` として計上した経路でも、Evidence/RAG/IR の一時書込（OSError）だけが失敗して `*_failed` が増えている場合は
    保存しない（保存すると次回 sync がキャッシュヒットで失敗を再生し続けるため）。
    """
    if fs.conv_cache_key is None or fs.conv_cache_rep_before is None:
        return
    if fs.rel in run.source_failure_notices:        # 失敗の知らせに縮退した結果は保存しない（次回の変換でやり直す）
        return
    rep_delta = build_run._conv_cache_rep_delta(run, fs.conv_cache_rep_before)
    if any(rep_delta.get(k) for k in conv_cache._CONV_CACHE_FAILED_DELTA_KEYS):
        return
    rep_delta["human_md_sig"] = fs.human_md_sig_for_rel
    conv_cache._conv_cache_store(
        run.conv_cache_root, fs.rel, fs.conv_cache_key, rep_delta, run.dr, run.dr_rag, run.dr_ir,
        content_hash=fs.conv_cache_content_hash, pipeline_sig=fs.conv_cache_sig_for_rel, source_ext=fs.ext)


def _source_key(run: build_run._BuildRun, rp: Path, rel: str) -> str | None:
    """この回の署名で作る一次のパス鍵。"""
    return conv_cache._conv_cache_source_key(rp, run.conv_cache_pipeline_sig)


def _content_hash(run: build_run._BuildRun, rp: Path, rel: str) -> str | None:
    """先読み計画と本体で、同じ stat の原本ハッシュを共有する。"""
    from .. import md_prefetch
    stat = md_prefetch.source_stat(rp)
    memo = run.content_hash_memo.get(rel)
    if memo is not None and memo[0] == stat:
        return memo[1]
    value = conv_cache._conv_cache_content_hash(rp)
    run.content_hash_memo[rel] = (stat, value)
    return value


def _conv_cache_primary_hit(run: build_run._BuildRun, rp: Path, rel: str):
    """一次のパス鍵を照合する。返値 `(キー, ヒット|None)`。"""
    key = _source_key(run, rp, rel)
    return key, (conv_cache._conv_cache_lookup(run.conv_cache_root, rel, key) if key is not None else None)


def _conv_cache_any_hit(run: build_run._BuildRun, rp: Path, rel: str, *, retire_stale: bool = False):
    """一次を優先し、外れたときだけ内容一致の二次索引を照合する。"""
    key, primary = _conv_cache_primary_hit(run, rp, rel)
    sig = conv_cache._conv_cache_pipeline_sig_for(rp, run.conv_cache_pipeline_sig)
    source_ext = rp.suffix.lower()
    if primary is not None:
        meta = json_io.read_json(conv_cache._conv_cache_slot(run.conv_cache_root, rel)[0], default=None)
        content_hash = meta.get("content_hash") if isinstance(meta, dict) else None
        if not isinstance(content_hash, str):
            content_hash = _content_hash(run, rp, rel)
        if isinstance(content_hash, str):
            conv_cache._conv_cache_register_content(
                run.conv_cache_root, rel, content_hash, sig, source_ext,
                force_index=run.conv_cache_index_rebuild)
        return key, primary, None, content_hash, sig
    content_hash = _content_hash(run, rp, rel)
    content_hit = (conv_cache._conv_cache_content_lookup(
        run.conv_cache_root, content_hash, sig, source_ext) if content_hash is not None else None)
    if retire_stale and (content_hit is None or content_hit[2] != rel):
        conv_cache._conv_cache_index_remove(run.conv_cache_root, rel)
    return key, None, content_hit, content_hash, sig


def _conv_cache_hit_only(run: build_run._BuildRun, rp: Path, rel: str):
    found = _conv_cache_any_hit(run, rp, rel)
    return found[1] if found[1] is not None else found[2]


def _retire_changed_slot_index(run: build_run._BuildRun, rp: Path, rel: str) -> None:
    """入口ガードで変換へ進まない場合も、内容が変わった rel を旧内容の一致先から外す。"""
    key = _source_key(run, rp, rel)
    meta = json_io.read_json(conv_cache._conv_cache_slot(run.conv_cache_root, rel)[0], default=None)
    if isinstance(meta, dict) and meta.get("key") != key:
        conv_cache._conv_cache_index_remove(run.conv_cache_root, rel)
