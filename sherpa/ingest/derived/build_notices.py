"""派生物の作り直しで出す失敗の知らせの公開と、変換結果キャッシュを使った知らせの保存・復元。"""
from __future__ import annotations

from pathlib import Path

from ... import json_io
from .. import mem_guard
from . import base, build_cache, build_evidence, build_run, conv_cache, convert, plan


def _write_prov(run: build_run._BuildRun, md_path, arm_name, result, **kw):
    """来歴サイドカーを書く（いまの 1 ファイルの変換が足した来歴 `run.pending_meta` を加える）。"""
    convert._write_provenance(md_path, arm_name, result, extra_meta=run.pending_meta, **kw)


def _publish_failed_size_notice(run: build_run._BuildRun, rp: Path, rel: str, reason_code: str, detail: dict | None = None) -> None:
    """変換前（フルロード前）に諦めるサイズ/セル数系ガード（`size_exceeded`/`cell_count_exceeded`/`uncompressed_size_exceeded`）の共通処理。

    failed notice を発行し `failed`/`published_notice_count`/`conversion_failures` へ計上する（呼び出し側はこの後 `continue` する）。
    `detail` は実測値（測定セル数/バイト数と上限）で、Evidence の `coverage.detail` へ載せる。
    """
    from .. import arms as _arms
    from .. import legacy_provenance
    plan._log_expected_failure(reason_code, rel, detail)
    failed_evidence = legacy_provenance.build_unavailable_evidence(
        rp, status="failed", reason_code=reason_code, detail=detail)
    notice_md = build_evidence._generate_evidence(run, rp, rel, prebuilt_evidence=failed_evidence)
    if notice_md is not None:
        dst = run.dr / (rel + ".md")
        dst.parent.mkdir(parents=True, exist_ok=True)
        json_io.write_text_atomic(dst, notice_md)
        notice_result = _arms.ArmResult(
            md=notice_md,
            method="source_failure_notice",
            confidence=1.0,
            notes=["coverage_status=failed", f"reason_code={reason_code}"],
        )
        _write_prov(run, dst, "evidence_notice", notice_result)
        run.published_notice_count += 1
    run.failed += 1
    run.conversion_failures.append({"doc": rel, "reason": reason_code})


def _restore_password_notice(run: build_run._BuildRun, rp: Path, rel: str) -> bool:
    """前回「パスワード付き」と確かめた原本（大きさ・更新時刻が同じ）なら、作り済みの知らせを戻して True。"""
    key, hit = build_cache._conv_cache_primary_hit(run, rp, rel)
    if key is None or hit is None or not hit[0].get("password_protected"):
        return False
    rep_delta, content_dir = hit
    if not conv_cache._conv_cache_restore(content_dir, rel, run.dr, run.dr_rag, run.dr_ir):
        return False
    build_run._conv_cache_apply_rep_delta(run, rep_delta)
    run.published_notice_count += 1
    run.failed += 1
    run.conversion_failures.append({"doc": rel, "reason": "password_protected"})
    base._log.info("パスワード付きのため変換できません（前回確かめ済み・資料名だけが検索に出ます）: %s", rel)
    return True


def _store_password_notice(run: build_run._BuildRun, rp: Path, rel: str, rep_before: dict) -> None:
    """パスワード付きと確かめた結果（知らせ一式）を、原本が変わるまで使い回せるよう変換結果キャッシュへ保存する。"""
    key = build_cache._source_key(run, rp, rel)
    if key is None:
        return
    rep_delta = build_run._conv_cache_rep_delta(run, rep_before)
    if any(rep_delta.get(k) for k in conv_cache._CONV_CACHE_FAILED_DELTA_KEYS):
        return
    rep_delta["human_md_sig"] = None
    rep_delta["password_protected"] = True
    conv_cache._conv_cache_store(run.conv_cache_root, rel, key, rep_delta, run.dr, run.dr_rag, run.dr_ir)


def _previous_legacy_failed_count(run: build_run._BuildRun, rel: str, key: str) -> int:
    """同じ原本（同じ鍵）で、前回までに続けて記録した変換の失敗の回数。"""
    meta = json_io.read_json(conv_cache._conv_cache_slot(run.conv_cache_root, rel)[0], default=None)
    if not isinstance(meta, dict) or meta.get("key") != key:
        return 0
    info = (meta.get("rep_delta") or {}).get("legacy_failure")
    if not isinstance(info, dict) or info.get("reason") != "legacy_conversion_failed":
        return 0
    return info["limit"] if isinstance(info.get("limit"), int) else 0


def _store_legacy_failure_notice(run: build_run._BuildRun, rp: Path, rel: str, rep_before: dict, reason: str) -> None:
    """旧形式の変換の時間切れ・メモリの上限超え・失敗の結果（知らせ一式と、そのときの上限）を、原本が変わるまで使い回せるよう変換結果キャッシュへ保存する。"""
    key = build_cache._source_key(run, rp, rel)
    if key is None:
        return
    rep_delta = build_run._conv_cache_rep_delta(run, rep_before)
    if any(rep_delta.get(k) for k in conv_cache._CONV_CACHE_FAILED_DELTA_KEYS):
        return
    from ..arms.legacy_convert import base as legacy_convert_base
    if reason == "legacy_conversion_failed":
        limit = 1 + _previous_legacy_failed_count(run, rel, key)
    else:
        limit = legacy_convert_base._timeout_sec() if reason == "legacy_conversion_timeout" else mem_guard.soffice_limit_bytes()
        if limit is None:
            return
    rep_delta["human_md_sig"] = None
    rep_delta["legacy_failure"] = {"reason": reason, "limit": limit}
    conv_cache._conv_cache_store(run.conv_cache_root, rel, key, rep_delta, run.dr, run.dr_rag, run.dr_ir)


def _restore_legacy_failure_notice(run: build_run._BuildRun, rel: str, hit: tuple) -> bool:
    """前回「時間切れ」「メモリの上限超え」「変換の失敗」と確かめた原本（大きさ・更新時刻が同じ）なら、作り済みの知らせを戻して True。変換はやり直さない。"""
    rep_delta, content_dir = hit
    if not conv_cache._conv_cache_restore(content_dir, rel, run.dr, run.dr_rag, run.dr_ir):
        return False
    build_run._conv_cache_apply_rep_delta(run, rep_delta)
    run.published_notice_count += 1
    run.failed += 1
    reason = rep_delta["legacy_failure"]["reason"]
    run.legacy_conversion_failures.append({"doc": rel, "reason": reason})
    base._log.info("旧形式の変換は前回%sため、原本が変わるまでやり直しません（資料名だけが検索に出ます）: %s",
              {"memory_exceeded": "メモリの上限を超えた", "legacy_conversion_failed": "変換に失敗した"}.get(reason, "時間切れになった"), rel)
    return True
