"""派生物の作り直しの入口（`build_derived`）と、1 ファイルだけの変換・差し替え。"""
from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

from ... import derived_suffixes, json_io
from ...store import replace_rows
from ...store.replace_rows import ReplaceRow
from .. import substage
from .. import ocr_switch
from ..derived_carryover import keep_previous_outputs  # noqa: F401
from ..derived_swap import PublishRollbackError, _drop_retired, _move_into, _publish_staging, _remove_path, derived_fail_warn_ratio  # noqa: F401
from . import base, arms_state, human_refresh, ocr_routes, conv_cache, build, refresh


# 公開中の派生物が「どの資料フォルダの内容から作られたか」を刻む印（`derived_generation` 参照）
_WORLD_SIG_MARKER = ".world_sig"


def _layer_dirs(derived) -> tuple[Path, Path, Path, Path, Path, Path]:
    """公開中の md／rag／ir と、それぞれのステージング（`derived` は公開中の md 層）。"""
    published = Path(derived)
    published_rag = base._sibling_layer_dir(published, "rag")
    published_ir = base._sibling_layer_dir(published, "ir")
    return (published, published_rag, published_ir,
            *(d.with_name(d.name + base._STAGING_SUFFIX) for d in (published, published_rag, published_ir)))


def build_derived(wd, derived, *, row: ReplaceRow, progress: Callable[[int, int], None] | None = None,
                  world_sig: str | None = None, world: str | None = None, walk=None) -> dict:
    """公開中の派生物を壊さずに作り直す薄いラッパ（`build_staged` で作り、`publish_staged` で公開する）。

    実体は `_build_derived_into_staging`。途中で例外が起きてもステージングを残さず、公開中の内容には触れない。
    `world_sig` を渡すと、公開する派生物にその中身を作った資料フォルダ署名を刻む（`.world_sig`・`derived_generation` 参照）。
    `world`・`walk` は `_build_derived_into_staging` 参照。
    """
    rep = build_staged(wd, derived, progress=progress, world_sig=world_sig, world=world, walk=walk)
    if not rep.get("error"):
        publish_staged(derived, rep, row=row)
    return rep


def build_staged(wd, derived, *, progress: Callable[[int, int], None] | None = None,
                 world_sig: str | None = None, world: str | None = None, walk=None, on_file=None) -> dict:
    """`build_derived` の公開の前まで。3 層をステージングへ作り切って残す（公開中には触れない）。`error` を返すときと例外ではステージングを残さない。
    公開は `publish_staged`、公開せずに捨てるのは `discard_staging`。`on_file` は `_build_derived_into_staging` 参照。
    設計: docs/design/data.md「全体の取り込みの段の順と公開の窓」
    """
    published, published_rag, published_ir, staging, staging_rag, staging_ir = _layer_dirs(derived)
    all_staging = (staging, staging_rag, staging_ir)
    try:
        rep = build._build_derived_into_staging(wd, derived, progress=progress, world=world,
                                          **({"walk": walk} if walk is not None else {}),
                                          **({"on_file": on_file} if on_file is not None else {}))
    except BaseException:
        for s in all_staging:
            shutil.rmtree(s, ignore_errors=True)
        raise
    if rep.get("error"):                             # 準備段階で失敗＝ステージングも作られていない
        for s in all_staging:
            shutil.rmtree(s, ignore_errors=True)
        return rep
    # OCR は任意観測。有効時だけ、公開前のステージング上でどのラスタを読むかを決定的に分類する（OCR 自体は隔離 worker の仕事）。
    # 公開と同時にルートも入れ替わるため、Evidence とルートが食い違わない。
    if ocr_routes.ocr_enabled():
        route_step = substage.begin("ocr_routes", "OCR の対象を決めています")
        try:
            rep["ocr_routes"] = ocr_routes._write_ocr_routes(staging_ir, staging_rag)
        except Exception as e:                       # OCR は任意＝Canonical の公開を巻き添えにしない
            rep["ocr_routes_error"] = f"{e.__class__.__name__}"
            base._log.warning(
                "OCRルート生成に失敗しました（Canonicalの公開は継続）", exc_info=True)
        route_step.end(failed="ocr_routes_error" in rep)
    if world_sig:
        # `.world_sig` は現行位置のまま md 層ステージングへ刻む（層に属さない world 単位の状態）。
        try:
            json_io.write_text_atomic(staging / _WORLD_SIG_MARKER, world_sig + "\n")
        except OSError as e:                         # 署名が刻めなければ後段は「不明」として動かない
            rep["world_sig_error"] = f"{e.__class__.__name__}"
    # 完了 Gate: 縮退すらできなかった文書（rag/evidence/想定外の失敗）があっても公開して先（全文検索・埋め込み）へ進む。
    # 作れなかった文書は旧い派生物を付随ファイルの一覧ごと引き継ぎ（無ければ欠く）、失敗の一覧に載せる。rag／evidence の失敗は版の印を消すので次の更新が作り直すが、
    # 想定外の失敗（`unhandled_failed`）は印を止めないので、旧い本文はその文書を手で「再変換」するか原本が変わるまで残る。
    # `document_ir_failed` はここに含めない（failed notice へ縮退する正常系。`.document_ir_sig` を確定せず次回 sync が再試行する）。
    failing = {key: rep.get(key) or 0 for key in (
        "rag_failed", "evidence_ir_failed", "unhandled_failed") if rep.get(key)}
    if failing:
        total = rep.get("candidate_total") or 0
        rep["derived_partial"] = dict(failing)
        rep["derived_partial_many"] = total <= 0 or sum(failing.values()) > total * derived_fail_warn_ratio()
        rep["derived_kept_previous"] = keep_previous_outputs(
            rep, {"md": published, "rag": published_rag, "ir": published_ir},
            {"md": staging, "rag": staging_rag, "ir": staging_ir}, lambda rel: _publish_targets(derived, rel)[1])
        base._log.warning("一部の文書の派生物を作れませんでした（旧い写しを残して公開し、次の更新で作り直します）: %s・候補 %d 件・旧い写しを残した %d 件",
                     ",".join(f"{k}={v}" for k, v in sorted(failing.items())), total, len(rep["derived_kept_previous"]))
    return rep


def publish_staged(derived, rep: dict, *, row: ReplaceRow, keep_retired: bool = False) -> None:
    """`build_staged` が残したステージングの 3 層を公開中へ差し替える。差し替えられなかった層があれば `rep["error"]` に書く。ステージングは残さない。
    `keep_retired` なら退避した旧公開分を残す（消すのは `drop_retired`）。"""
    published, published_rag, published_ir, staging, staging_rag, staging_ir = _layer_dirs(derived)
    all_staging = (staging, staging_rag, staging_ir)
    # 3 層それぞれ独立に改名 2 回で差し替える。跨ぎでの原子性は無く、1 層だけ失敗した場合は次回 sync の drift 検知/全再構築が自己修復する。
    # 1 層の失敗が他層の公開試行を止めない（`try/except` を層ごとに独立させる）。
    publish_failures: list[str] = []
    publish_step = substage.begin("publish", "読める写しを公開しています")
    for staging_dir, published_dir, item in (
        (staging_ir, published_ir, "ir"), (staging_rag, published_rag, "rag"), (staging, published, "md"),
    ):
        try:
            _publish_staging(staging_dir, published_dir, row=row, item=item, keep_retired=keep_retired)
        except OSError as e:
            # `_publish_staging` は後半 rename 失敗時に旧公開中（retired）を published へロールバックする。
            # ロールバックも失敗した場合は published が不在のまま（旧内容は retired に残る・`_recover_interrupted_swap` 参照）。
            publish_failures.append(f"{published_dir.name}:{e.__class__.__name__}")
    # 成功した層は staging が rename 済みで no-op。失敗した層だけ、公開できなかった新内容がここで掃除される。
    for s in all_staging:
        shutil.rmtree(s, ignore_errors=True)
    publish_step.end(failed=bool(publish_failures))
    if publish_failures:
        rep["error"] = "derived_publish_failed:" + ",".join(publish_failures)


def drop_retired(derived, *, row: ReplaceRow) -> None:
    """`publish_staged(keep_retired=True)` が残した 3 層の退避を消し、層を「古いものを消した」にする。"""
    published, published_rag, published_ir = _layer_dirs(derived)[:3]
    for published_dir, item in ((published_ir, "ir"), (published_rag, "rag"), (published, "md")):
        _drop_retired(published_dir, row=row, item=item)


# ---- 1 ファイルの再変換 ----
# 設計: docs/design/rag.md「失敗した資料のやり直し」
# 公開中の md／rag／ir のうち 1 つの rel に属するファイル（`.derived.json` は最後に置き換えるので別に扱う）。
_REL_FILE_SUFFIXES = {
    "ir": derived_suffixes.IR,
    "rag": derived_suffixes.RAG,
    "md": derived_suffixes.MD,
}


def is_conversion_target(rp: Path) -> bool:
    """変換のループが扱う原本か（拡張子が候補にあり、秘匿名・ロックファイルでない）。"""
    ext = Path(rp).suffix.lower()
    return (ext in (base.OFFICE_EXT | base.RASTER_EVIDENCE_EXT | arms_state.convertible_exts())
            and not human_refresh._is_skipped_original(Path(rp), ext))


def published_world_sig(derived) -> str | None:
    """公開中の派生に刻まれた資料フォルダ署名（`.world_sig`）。読めなければ None。"""
    try:
        return (Path(derived) / _WORLD_SIG_MARKER).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def drop_conversion_cache(derived, rel: str, *, row: ReplaceRow) -> bool:
    """`rel` の変換のキャッシュ（ファイルごとの変換結果と旧形式の変換）を消す。消せなければ False。"""
    from ..arms.legacy_convert import convert, cache
    dr = Path(derived)
    meta_path, content_dir = conv_cache._conv_cache_slot(conv_cache._conv_cache_root_for(dr), rel)
    try:
        meta_path.unlink(missing_ok=True)
        conv_cache._conv_cache_index_remove(conv_cache._conv_cache_root_for(dr), rel)
        for d in (content_dir, content_dir.with_name(content_dir.name + ".tmp")):
            if d.exists():
                shutil.rmtree(d)
    except OSError:
        base._log.warning("変換のキャッシュを消せませんでした: %s", rel, exc_info=True)
        return False
    if Path(rel).suffix.lower() in convert.LEGACY_EXT_MAP:
        return cache.drop_cache_entry(cache.cache_root_for(dr), rel)
    return True


def _staging_dirs(derived) -> tuple[Path, Path, Path]:
    """`_build_derived_into_staging` が使う md／rag／ir のステージング。"""
    try:
        published = Path(derived).resolve()
    except OSError:
        published = Path(derived)
    return tuple(d.with_name(d.name + base._STAGING_SUFFIX) for d in (
        published, base._sibling_layer_dir(published, "rag"), base._sibling_layer_dir(published, "ir")))


def discard_staging(derived) -> None:
    """ステージングを捨てる（公開中には触れない）。"""
    for d in _staging_dirs(derived):
        shutil.rmtree(d, ignore_errors=True)


def derive_one(wd, derived, rp: Path, rel: str, *, row: ReplaceRow, world: str | None = None) -> dict:
    """1 ファイルだけを、全体の作り直しと同じファイルごとの処理でステージングへ変換する（公開中には触れない）。

    続けて呼び出し元が `publish_one`（公開）か `discard_staging`（破棄）を呼ぶ。返値は `build_derived` と同じ形の要約。
    """
    try:
        rep = build._build_derived_into_staging(wd, derived, world=world, only=[(Path(rp), rel)])
    except BaseException:
        discard_staging(derived)
        raise
    if rep.get("error"):
        discard_staging(derived)
    return rep


_RECONVERT_BACKUP_SUFFIX = ".reconvert-bak"


def _publish_targets(derived, rel: str) -> tuple[dict, list]:
    """`publish_one` が置き換える公開中の層の場所と、rel の分の名前の並び（ir→rag→md、`.derived.json` は最後）。"""
    staging_md = _staging_dirs(derived)[0]
    published = staging_md.with_name(staging_md.name[: -len(base._STAGING_SUFFIX)])
    roots = {"md": published, "rag": base._sibling_layer_dir(published, "rag"),
             "ir": base._sibling_layer_dir(published, "ir")}
    names = [(layer, rel + suffix) for layer in ("ir", "rag", "md") for suffix in _REL_FILE_SUFFIXES[layer]]
    names.insert(len(_REL_FILE_SUFFIXES["ir"]) + len(_REL_FILE_SUFFIXES["rag"]), ("rag", rel + derived_suffixes.ASSETS))
    # 回答時に描いたページ画像（pdf_page_image の置き場所）も、差し替えで古い原本の分を残さない
    names.insert(len(_REL_FILE_SUFFIXES["ir"]) + len(_REL_FILE_SUFFIXES["rag"]) + 1, ("rag", rel + derived_suffixes.PAGES))
    names.append(("ir", rel + refresh._DERIVED_MANIFEST_SUFFIX))
    return roots, names


def restore_reconvert_backups(derived, rel: str, *, row: ReplaceRow) -> int:
    """前の差し替えが途中で止まって残った rel の控え（`*.reconvert-bak`）を、公開中の場所へ戻す（戻した数を返す）。

    控えがあれば、その場所の今のものを消して控えを元の名前へ戻す。失敗は OSError のまま伝える。
    """
    roots, names = _publish_targets(derived, rel)
    restored = 0
    for layer, name in names:
        dst = roots[layer] / name
        bak = dst.with_name(dst.name + _RECONVERT_BACKUP_SUFFIX)
        if bak.exists() or bak.is_symlink():
            _remove_path(dst)
            bak.rename(dst)
            restored += 1
    return restored


def publish_one(derived, rel: str, *, row: ReplaceRow) -> None:
    """`derive_one` がステージングに作った rel の分で、公開中の md／rag／ir のその rel の分だけを置き換える。

    ① OCR が有効ならステージング上でルートを作る ② 層ごと（ir→rag→md、`.derived.json` は最後）に、公開中のものを
    同じ場所の控えへ改名してから新しい出力を移す（新しい出力に無いものは控えに退くだけで消える）
    ③ 途中で失敗したら、移した分を消して控えを全部元へ戻してから OSError を伝える（戻せなければ `PublishRollbackError`）
    ④ 成功したら控えを消す ⑤ ステージングを捨てる。層は ② の前に「入れ替えた」、④ の後に「古いものを消した」にする。
    """
    staging_md, staging_rag, staging_ir = _staging_dirs(derived)
    roots, names = _publish_targets(derived, rel)
    staged = {"md": staging_md, "rag": staging_rag, "ir": staging_ir}
    moved: list[tuple[Path, Path | None]] = []          # (公開中の場所, 控え〔元が無ければ None〕)
    try:
        if ocr_switch.routes_wanted(derived):
            try:
                ocr_routes._write_ocr_routes(staging_ir, staging_rag)
            except Exception:                        # OCR は任意＝変換の公開を巻き添えにしない
                base._log.warning("OCRルート生成に失敗しました（変換の公開は継続）: %s", rel, exc_info=True)
        for layer in staged:
            replace_rows.before_swap(row, row.world, layer)
        try:
            for layer, name in names:
                src, dst = staged[layer] / name, roots[layer] / name
                bak = dst.with_name(dst.name + _RECONVERT_BACKUP_SUFFIX)
                _remove_path(bak)
                had = dst.exists() or dst.is_symlink()
                if had:
                    dst.rename(bak)
                moved.append((dst, bak if had else None))
                if src.exists():
                    _move_into(src, dst)
        except OSError:
            base._log.warning("1 ファイルの差し替えに失敗したため前の状態へ戻します: %s", rel, exc_info=True)
            failed_restore = []
            for dst, bak in reversed(moved):
                try:
                    _remove_path(dst)
                    if bak is not None:
                        bak.rename(dst)
                except OSError:
                    failed_restore.append(str(dst))
            if failed_restore:
                base._log.error("1 ファイルの差し替えの途中の状態を前へ戻せませんでした: %s", rel)
                raise PublishRollbackError(f"rollback failed: {len(failed_restore)}")
            raise
        for _dst, bak in moved:
            if bak is not None:
                try:
                    _remove_path(bak)
                except OSError:
                    base._log.warning("差し替えの控えを消せませんでした: %s", bak, exc_info=True)
        for layer in staged:
            replace_rows.after_old_removed(row, row.world, layer)
    finally:
        discard_staging(derived)
