"""変換の前の判定と、先読みする対象の計画。"""
from __future__ import annotations

import contextlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import encryption
from ..office_observation import _vlm_observation_possible  # noqa: F401
from . import base, guards, human_refresh, convert


def _measured(measured: dict | None, key: str, fn, rp: Path):
    """`measured` が渡されたとき、同じ原本の同じ測定（zip を開く）を 1 回で済ませる。"""
    if measured is None:
        return fn(rp)
    if key not in measured:
        measured[key] = fn(rp)
    return measured[key]


def _convert_summary_line(total: int, converted: int, cache_restored: int, failed: int, unsupported: int,
                          failures: list[dict], document_ir_failures: list[dict], *,
                          content_cache_restored: int = 0) -> str:
    """MD化の段の最後に出す 1 行。失敗は理由ごとの件数（利用者向けの理由名）で内訳を付ける。"""
    from ..failure_reasons import REASON_CATALOG, classify
    counted = {f.get("doc") for f in failures}
    by_code: Counter = Counter(classify(f.get("reason")) for f in failures)
    by_code.update(classify(f.get("reason")) for f in document_ir_failures if f.get("doc") not in counted)
    breakdown = "・".join(f"{REASON_CATALOG[code]['label']} {n}" for code, n in by_code.most_common())
    return (f"MD化が終わりました: 対象 {total} 件・変換 {converted} 件（うちキャッシュから {cache_restored} 件・"
            f"内容一致 {content_cache_restored} 件）"
            f"・失敗 {failed} 件{'（' + breakdown + '）' if breakdown else ''}・対象外 {unsupported} 件")


def _log_expected_failure(code: str, rel: str, detail: dict | None = None) -> None:
    """変換前に諦める文書（パスワード付き・大きさ/セル数の上限）の知らせを、利用者が読める 1 行で残す。"""
    d = detail or {}
    if code == "password_protected":
        base._log.info("パスワード付きのため変換できません（中身は読めないので、資料名だけが検索に出ます）: %s", rel)
    elif code == "size_exceeded":
        base._log.warning("ファイルが大きすぎるため変換しません（資料名だけが検索に出ます）: %s", rel)
    elif code == "cell_count_exceeded":
        base._log.warning("セル数が多すぎるため変換しません（上限 %s セル・このファイル約 %s セル・資料名だけが検索に出ます）: %s",
                     d.get("cap_cells"), d.get("measured_cells"), rel)
    elif code == "uncompressed_size_exceeded":
        mib = 1024 * 1024
        cap, measured = d.get("cap_bytes"), d.get("measured_bytes")
        base._log.warning("展開後のサイズが大きすぎるため変換しません（上限 %s MiB・このファイル約 %s MiB・資料名だけが検索に出ます）: %s",
                     cap // mib if isinstance(cap, int) else "-", measured // mib if isinstance(measured, int) else "-", rel)
    elif code == "legacy_conversion_timeout":
        base._log.warning("旧形式の変換が時間切れになりました（資料名だけが検索に出ます）: %s", rel)
    elif code == "memory_exceeded":
        base._log.warning("旧形式の変換がメモリの上限を超えました（資料名だけが検索に出ます・原本が変わるまでやり直しません）: %s", rel)
    elif code == "legacy_conversion_failed":
        base._log.warning("旧形式の変換に失敗しました（資料名だけが検索に出ます）: %s", rel)
    elif code == "conversion_failed":
        base._log.warning("変換できませんでした（中身が空か、読み取れる内容がありません）: %s", rel)
    elif code == "malformed_structure":
        base._log.warning("ファイルの中身が壊れていて読み取れません（資料名だけが検索に出ます）: %s", rel)
    else:
        base._log.warning("読み取れなかったため変換しません（種類: %s・資料名だけが検索に出ます）: %s", code, rel)


def _precheck_target(rp: Path, ext: str, conv, measured: dict | None = None,
                     *, password_protected: bool | None = None) -> tuple[str, str | None, dict | None]:
    """候補 1 件の変換前の判定。`("unsupported"|"guard"|"ok", 理由コード, 実測値)` を返す。

    `ext not in conv`＝未対応、サイズ/セル数/非圧縮サイズの入口ガードに掛かれば `guard`。ループ本体と先読みの計画が同じ判定を使う。
    `measured` は `_prefetch_heavy` と共有する測定結果の置き場（同じ原本の zip を 2 度開かない）。
    `password_protected` は変換結果キャッシュの一次の鍵（パス・大きさ・更新時刻）が当たったときに、キャッシュに残した判定を渡す
    （渡せば原本を開いて確かめない。None なら原本を読んで確かめる）。
    """
    if ext not in conv:
        return "unsupported", None, None
    if ext in base.OFFICE_EXT and guards._office_size_exceeded(rp, ext):
        return "guard", "size_exceeded", None
    if ext in base.OFFICE_EXT and (password_protected if password_protected is not None
                              else encryption.is_password_protected(rp, ext)):
        return "guard", "password_protected", None
    if ext in base.CONVERTIBLE_EXT:
        uncompressed = _measured(measured, "uncompressed", guards._office_uncompressed_total_bytes, rp)
        if uncompressed is not None and uncompressed > guards._OFFICE_UNCOMPRESSED_CAP_BYTES:
            return ("guard", "uncompressed_size_exceeded",
                    {"measured_bytes": uncompressed, "cap_bytes": guards._OFFICE_UNCOMPRESSED_CAP_BYTES})
    if ext == ".xlsx":
        # 圧縮爆弾ガード: st_size は圧縮後サイズのため、zip 内 dimension だけ見てセル数を見積もり、欠落/不正なら `<c ` の実カウントへフォールバックする。
        estimated_cells = _measured(measured, "cells", guards._xlsx_estimated_cell_count, rp)
        if estimated_cells is None:
            estimated_cells = guards._xlsx_actual_cell_count(rp, guards._XLSX_CELL_CAP)
        if estimated_cells is not None and estimated_cells > guards._XLSX_CELL_CAP:
            return "guard", "cell_count_exceeded", {"measured_cells": estimated_cells, "cap_cells": guards._XLSX_CELL_CAP}
    return "ok", None, None


# 先読みの子へ渡さない重いファイルの目安（どれかを超えたら親が 1 件ずつ直列で処理する）
_PREFETCH_MAX_FILE_BYTES = 10 * 1024 * 1024
_PREFETCH_MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_PREFETCH_MAX_XLSX_CELLS = 50_000


def _prefetch_heavy(rp: Path, ext: str, measured: dict | None = None) -> bool:
    """原本・非圧縮の合計・xlsx のセル数のどれかが先読みの目安を超えるか。測れないものは超えない扱い（本体ループが同じ原本を扱う）。
    `measured` は `_precheck_target` と共有する測定結果の置き場。"""
    try:
        if rp.stat().st_size > _PREFETCH_MAX_FILE_BYTES:
            return True
    except OSError:
        return False
    if ext in base.CONVERTIBLE_EXT:
        uncompressed = _measured(measured, "uncompressed", guards._office_uncompressed_total_bytes, rp)
        if uncompressed is not None and uncompressed > _PREFETCH_MAX_UNCOMPRESSED_BYTES:
            return True
    if ext == ".xlsx":
        cells = _measured(measured, "cells", guards._xlsx_estimated_cell_count, rp)
        if cells is None:
            cells = guards._xlsx_actual_cell_count(rp, _PREFETCH_MAX_XLSX_CELLS)
        if cells is not None and cells > _PREFETCH_MAX_XLSX_CELLS:
            return True
    return False


_PLAN_CHUNK = 2048   # 計画のスレッドへ一度に渡す件数（結果を溜めすぎない）


def _plan_candidate(rp: Path, rel: str, ext: str, *, conv, cache_hit) -> tuple[bool, tuple | None, int | None]:
    """先読み候補 1 件の I/O を伴う確認。スレッドで並列に呼ぶ。返値 `(先読みの対象か, (原本の stat, 入口ガードの判定), 原本サイズ)`。

    変換キャッシュに当たるものはここで外す（先読みしない点は入口ガードに掛かっても同じなので、zip を開かない）。
    判定の失敗は外す扱い（本体ループが同じ判定で扱う）。
    """
    from .. import md_prefetch
    try:
        if cache_hit(rp, rel) is not None:
            return False, None, None
        src = md_prefetch.source_stat(rp)
        measured: dict = {}
        verdict = _precheck_target(rp, ext, conv, measured)
        memo = (src, verdict) if src is not None else None
        if verdict[0] != "ok" or _prefetch_heavy(rp, ext, measured):
            return False, memo, None
        return True, memo, src[0] if src is not None else None
    except Exception:
        return False, None, None


def _legacy_prefetch_items(targets, *, candidate, conv, cache_hit, content_key=None) -> list[tuple[Path, str]]:
    """旧形式の先変換の対象（本体ループの順）。ループ本体と同じ判定（候補・秘匿/ノイズ・入口ガード・変換結果キャッシュのヒット）を通ったものだけ。
    `content_key` を渡すと、同じ（拡張子, 内容）は先頭だけを対象にする（後続は先頭の変換結果キャッシュを内容一致で使う）。
    """
    items = []
    seen: set[tuple[str, str]] = set()
    for rp, rel in targets:
        ext = rp.suffix.lower()
        if ext not in base.LEGACY_OFFICE_EXT or ext not in candidate or ext not in conv or human_refresh._is_skipped_original(rp, ext):
            continue
        try:
            if _precheck_target(rp, ext, conv)[0] != "ok" or cache_hit(rp, rel) is not None:
                continue
        except Exception:
            continue                                      # 判定の失敗は本体ループが同じ判定で扱う
        key = content_key(rp, rel) if content_key is not None else None
        if key is not None:
            if (ext, key) in seen:
                continue
            seen.add((ext, key))
        items.append((rp, rel))
    return items


def _prefetch_jobs(targets, *, candidate, conv, enabled, cache_hit, content_key=None,
                   assets_root=None, threads: int = 1,
                   precheck_memo: dict | None = None) -> list:
    """先読みする対象。ループ本体と同じ判定（候補・ガード・変換キャッシュのヒット）を通り、ooxml／pdf_text が受理する前段変換なしのファイルだけ。
    重いファイル（`_prefetch_heavy`）は子へ渡さない。

    ① 候補を絞る（拡張子・秘匿名・ノイズ）② キャッシュ照合・入口ガード・重さの確認を `threads` 本のスレッドで並列に行う（I/O 待ち）
    ③ 受理するアームの選択は親スレッドで直列に行う（PDF の品質判定が PDFium を使うためスレッドに載せない）。`jobs` は `targets` の順。
    `precheck_memo` を渡すと、本体ループが使い回せるよう `{rel: (原本の stat, 入口ガードの判定)}` を入れる（本体ループは stat が同じときだけ使う）。
    `assets_root` を渡すと、VLM の補足観測が起きない（xlsx は Office 表示補完も無効）ファイルは子で描画まで行う（`Job.render`）。判定はここで 1 回だけ。
    """
    from .. import office_native_display
    from ..md_prefetch import PREFETCH_ARMS, Job
    prefetchable = base.CONVERTIBLE_EXT | base.PDF_EXT
    render_ok = assets_root is not None and not _vlm_observation_possible()
    native_display = office_native_display.config().enabled if render_ok else True
    cands = []
    for rp, rel in targets:
        ext = rp.suffix.lower()
        if ext in candidate and ext in prefetchable and not human_refresh._is_skipped_original(rp, ext):
            cands.append((rp, rel, ext))

    def _check(c):
        return _plan_candidate(c[0], c[1], c[2], conv=conv, cache_hit=cache_hit)

    jobs = []
    with contextlib.ExitStack() as stack:
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=threads)) if threads > 1 else None
        for i in range(0, len(cands), _PLAN_CHUNK):
            chunk = cands[i:i + _PLAN_CHUNK]
            for (rp, rel, ext), (ok, memo, size) in zip(
                    chunk, pool.map(_check, chunk) if pool is not None else map(_check, chunk)):
                key = content_key(rp, rel) if ok and content_key is not None else None
                if memo is not None and precheck_memo is not None:
                    precheck_memo[rel] = (*memo, key)
                if not ok:
                    continue
                try:
                    arm = convert._select_arm(rp, enabled)
                except Exception:
                    continue                              # 判定の失敗は本体ループが同じ判定で扱う
                if arm is not None and arm.name in PREFETCH_ARMS:
                    render = render_ok and not (ext == ".xlsx" and native_display)
                    jobs.append(Job(
                        rel=rel, path=str(rp), arm_name=arm.name, ext=ext, render=render,
                        assets_dir=str(assets_root / (rel + ".assets")) if render else None, size=size,
                        content_key=f"{ext}\0{key}" if key is not None else None))
    return jobs
