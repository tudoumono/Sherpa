"""ファイルごとの変換結果のキャッシュ（原本のパスの鍵と、内容一致の索引）。"""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from pathlib import Path

from ... import json_io
from .. import mem_guard
from ..office_observation import _build_figure_texts, _build_observation_set  # noqa: F401
from . import base, arms_state, sigs, evidence_build


# ---- per-file 変換結果キャッシュ ----
# 途中死からの再実行で 0 から変換し直さないよう、変換本体（アーム実行＋Evidence/RAG 生成）の結果を再ビルドを跨いで保持する
# （旧形式変換の `legacy_convert.cache.cache_root_for` と同型）。キー＝(原本の resolved path・st_size・st_mtime_ns・変換パイプライン署名・その文書の OCR 観測の中身)。
# ヒットしたら実変換を丸ごとスキップし、キャッシュ済みの派生一式をステージングへコピーする。
# 失敗ファイル（notice へ縮退したもの）は対象外で、次回 sync が必ず再試行する。
_CONV_CACHE_DIRNAME = "_conv_cache"
_CONV_CACHE_CONTENT_INDEX = "content_index.sqlite3"
# per-file キャッシュがミラーする sidecar 種別（`_LAYER_FOR_SIDECAR_SUFFIX` の部分集合）。
# `.derived.json` は復元後に `_write_derived_sidecar_manifest` が毎回書き直し、`.ocr_route.json` は `build_derived` が資料フォルダ単位で書くため対象外。
_CONV_CACHE_SIDECAR_SUFFIXES = (
    ".md", ".md.meta.json", ".evidence.json", ".context.json", ".rag.md", ".rag_chunks.jsonl",
)
# rep_delta のうち「MD 自体は成功したが一部書込が失敗した」ことを示すカウンタ。
# いずれかが非ゼロの結果はキャッシュへ保存せず、既存キャッシュも復元時に拒否する（失敗を焼き付けず、次回 sync で再試行させる）。
_CONV_CACHE_FAILED_DELTA_KEYS = ("document_ir_failed", "evidence_ir_failed", "rag_failed")


def _conv_cache_root_for(derived_md_dir) -> Path:
    """派生 MD dir と同階層の per-file 変換結果キャッシュ dir。`md`/`rag`/`ir` の兄弟に置くため、改名 2 回の差し替えに巻き込まれず再ビルドを跨いで残る。"""
    return Path(derived_md_dir).parent / _CONV_CACHE_DIRNAME


def _current_conv_cache_pipeline_sig() -> str:
    """per-file キャッシュのヒット判定に使う変換パイプライン全体の署名。

    既存の各層版マーカー（`_current_arms_sig`／`_current_document_ir_sig`／`_current_human_md_sig`／`_current_rag_sig`）を束ねるだけ。
    いずれかが変われば全ファイルがキャッシュミスになる。
    """
    return (f"arms={arms_state._current_arms_sig()};"
            f"document_ir={sigs._current_document_ir_sig()};"
            f"human_md={sigs._current_human_md_sig()};"
            f"rag={sigs._current_rag_sig()}")


def _conv_cache_source_key(rp: Path, pipeline_sig: str) -> str | None:
    """キャッシュキー（原本の resolved path・st_size・st_mtime_ns・st_ctime_ns・パイプライン署名）。

    `st_ctime_ns` を含めるのは、同じ size・mtime のまま中身を上書きされた原本を検知するため（`ingest/source_scan.py` の資料フォルダ署名と同じ材料）。
    全ファイルハッシュまでは取らない。`rp.resolve()`/`rp.stat()` が失敗したらキャッシュ対象外として None（実変換へフォールバック）。
    """
    try:
        resolved = str(rp.resolve())
        st = rp.stat()
    except OSError:
        return None
    pipeline_sig = _conv_cache_pipeline_sig_for(rp, pipeline_sig)
    return f"{resolved}|{st.st_size}|{st.st_mtime_ns}|{st.st_ctime_ns}|{pipeline_sig}"


def _conv_cache_pipeline_sig_for(rp: Path, pipeline_sig: str) -> str:
    """原本種別固有の署名を含む、この原本の変換キャッシュ署名。"""
    if rp.suffix.lower() == ".pdf":
        return f"{pipeline_sig};pdf_human_md={sigs._current_pdf_human_md_sig()}"
    return pipeline_sig


def _conv_cache_content_hash(rp: Path) -> str | None:
    """原本 bytes の SHA-256。読めなければ内容一致キャッシュを使わない。"""
    digest = hashlib.sha256()
    try:
        with rp.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                digest.update(block)
    except OSError:
        return None
    return "sha256:" + digest.hexdigest()


def _conv_cache_index_connect(cache_root: Path, *, create: bool) -> sqlite3.Connection | None:
    """内容ハッシュから現行スロットを引く二次索引。無い旧キャッシュは読み取り時に作らない。"""
    path = cache_root / _CONV_CACHE_CONTENT_INDEX
    if not create and not path.is_file():
        return None
    try:
        if create:
            cache_root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=5.0)
        if create:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS slots ("
                "content_hash TEXT NOT NULL, pipeline_sig TEXT NOT NULL, source_ext TEXT NOT NULL, "
                "rel TEXT NOT NULL UNIQUE, PRIMARY KEY (content_hash, pipeline_sig, source_ext, rel))")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS slots_lookup "
                "ON slots (content_hash, pipeline_sig, source_ext)")
        return conn
    except (OSError, sqlite3.Error):
        base._log.warning("変換結果キャッシュの内容索引を開けませんでした", exc_info=True)
        return None


def _conv_cache_index_put(cache_root: Path, rel: str, content_hash: str,
                          pipeline_sig: str, source_ext: str) -> bool:
    """rel の二次索引を最新の内容だけへ付け替える（best-effort）。"""
    conn = _conv_cache_index_connect(cache_root, create=True)
    if conn is None:
        return False
    try:
        with conn:
            conn.execute("DELETE FROM slots WHERE rel = ?", (rel,))
            conn.execute(
                "INSERT INTO slots (content_hash, pipeline_sig, source_ext, rel) VALUES (?, ?, ?, ?)",
                (content_hash, pipeline_sig, source_ext, rel))
        return True
    except sqlite3.Error:
        base._log.warning("変換結果キャッシュの内容索引を更新できませんでした: %s", rel, exc_info=True)
        return False
    finally:
        conn.close()


def _conv_cache_index_remove(cache_root: Path, rel: str) -> None:
    """rel を内容索引から外す（索引が無い旧キャッシュでは no-op）。"""
    conn = _conv_cache_index_connect(cache_root, create=False)
    if conn is None:
        return
    try:
        with conn:
            conn.execute("DELETE FROM slots WHERE rel = ?", (rel,))
    except sqlite3.Error:
        base._log.warning("変換結果キャッシュの内容索引を削除できませんでした: %s", rel, exc_info=True)
    finally:
        conn.close()


def _conv_cache_slot(cache_root: Path, rel: str) -> tuple[Path, Path]:
    """`rel` のキャッシュスロット（メタ JSON・内容ディレクトリ）。1 rel につき最新 1 件のみ保持する。"""
    return cache_root / (rel + ".key.json"), cache_root / (rel + ".d")


def _conv_cache_lookup(cache_root: Path, rel: str, want_key: str) -> tuple[dict, Path] | None:
    """キャッシュヒットなら `(rep_delta, content_dir)` を返す。ミス/壊れ/鍵不一致は None。

    `rep_delta` に失敗カウンタ（`_CONV_CACHE_FAILED_DELTA_KEYS`）が非ゼロで残っている実体、および復元する `{rel}.md.meta.json` が
    失敗の知らせ（`failure_notice_reason` が理由を返すもの）の実体はミス扱いにする（パスワード付きと確かめ済みの知らせは例外＝原本が変わるまで使い回す）。
    """
    meta_path, content_dir = _conv_cache_slot(cache_root, rel)
    meta = json_io.read_json(meta_path, default=None)
    if not isinstance(meta, dict) or meta.get("key") != want_key:
        return None
    return _conv_cache_validate_slot(meta, content_dir, rel)


def _conv_cache_validate_slot(meta: dict, content_dir: Path, rel: str) -> tuple[dict, Path] | None:
    """スロットのメタと内容が揃い、成功結果として再利用できるときだけ返す。"""
    rep_delta = meta.get("rep_delta")
    if not isinstance(rep_delta, dict) or not content_dir.is_dir():
        return None
    if any(rep_delta.get(k) for k in _CONV_CACHE_FAILED_DELTA_KEYS):
        return None
    files = meta.get("files")
    if isinstance(files, list) and not all(isinstance(f, str) and (content_dir / f).is_file() for f in files):
        return None                                       # 中身が欠けた枠（消す途中で止まった等）は当たりにしない
    cached_meta = json_io.read_json(content_dir / "md" / (rel + ".md.meta.json"), default=None)
    legacy_failure = rep_delta.get("legacy_failure")
    if legacy_failure is not None and not _legacy_failure_still_valid(legacy_failure):
        return None
    if (evidence_build.failure_notice_reason(cached_meta) is not None
            and not rep_delta.get("password_protected") and legacy_failure is None):
        return None
    return rep_delta, content_dir


def _conv_cache_content_lookup(cache_root: Path, content_hash: str, pipeline_sig: str,
                               source_ext: str, *, exclude_rel: str | None = None) -> tuple[dict, Path, str] | None:
    """内容・処理署名・拡張子が一致する現行スロットを返す。古い索引行は見つけた時点で外す。"""
    conn = _conv_cache_index_connect(cache_root, create=False)
    if conn is None:
        return None
    stale: list[str] = []
    try:
        # 全件は取り出さない（同じ内容の写しが多いと、写しの数の二乗になる）
        rows = conn.execute(
            "SELECT rel FROM slots WHERE content_hash = ? AND pipeline_sig = ? AND source_ext = ? ORDER BY rel",
            (content_hash, pipeline_sig, source_ext))
        for (slot_rel,) in rows:
            if exclude_rel is not None and slot_rel == exclude_rel:
                continue
            meta_path, content_dir = _conv_cache_slot(cache_root, slot_rel)
            meta = json_io.read_json(meta_path, default=None)
            if (not isinstance(meta, dict) or meta.get("content_hash") != content_hash
                    or meta.get("pipeline_sig") != pipeline_sig or meta.get("source_ext") != source_ext):
                stale.append(slot_rel)
                continue
            hit = _conv_cache_validate_slot(meta, content_dir, slot_rel)
            if hit is not None:
                rows.close()
                if stale:
                    with conn:
                        conn.executemany("DELETE FROM slots WHERE rel = ?", ((rel,) for rel in stale))
                return hit[0], hit[1], slot_rel
            stale.append(slot_rel)
        if stale:
            with conn:
                conn.executemany("DELETE FROM slots WHERE rel = ?", ((rel,) for rel in stale))
    except sqlite3.Error:
        base._log.warning("変換結果キャッシュの内容索引を読めませんでした", exc_info=True)
    finally:
        conn.close()
    return None


def _conv_cache_register_content(cache_root: Path, rel: str, content_hash: str,
                                 pipeline_sig: str, source_ext: str, *, force_index: bool = False) -> bool:
    """一次ヒットした旧スロットへ内容情報を補い、二次索引へ登録する。"""
    meta_path, _content_dir = _conv_cache_slot(cache_root, rel)
    meta = json_io.read_json(meta_path, default=None)
    if not isinstance(meta, dict):
        return False
    rep_delta = meta.get("rep_delta")
    if not isinstance(rep_delta, dict) or rep_delta.get("password_protected") or rep_delta.get("legacy_failure"):
        return False
    metadata_matches = (meta.get("content_hash") == content_hash
                        and meta.get("pipeline_sig") == pipeline_sig
                        and meta.get("source_ext") == source_ext)
    if metadata_matches and not force_index:
        return True
    try:
        if not _conv_cache_index_put(cache_root, rel, content_hash, pipeline_sig, source_ext):
            return False
        if not metadata_matches:
            json_io.write_json_atomic(meta_path, {
                **meta, "content_hash": content_hash, "pipeline_sig": pipeline_sig, "source_ext": source_ext,
            })
        return True
    except OSError:
        base._log.warning("旧い変換結果キャッシュを内容索引へ登録できませんでした: %s", rel, exc_info=True)
        return False


# 旧形式の変換の失敗は、同じ原本でこの回数続けて失敗したときだけ、原本が変わるまでやり直さない（一時的な失敗は次の更新で再試行する）。
_LEGACY_FAILED_SKIP_AFTER = 2


def _legacy_failure_still_valid(info) -> bool:
    """前回の旧形式の変換の「時間切れ」「メモリの上限超え」「変換の失敗」の記録を、今も使い回してよいか。時間切れの設定・メモリの上限を前回より広げていれば、もう一度試す。"""
    from ..arms.legacy_convert import base as legacy_convert_base
    if isinstance(info, dict) and info.get("reason") == "legacy_conversion_failed":
        return isinstance(info.get("limit"), int) and info["limit"] >= _LEGACY_FAILED_SKIP_AFTER
    if not isinstance(info, dict) or not isinstance(info.get("limit"), (int, float)):
        return False
    if info.get("reason") == "legacy_conversion_timeout":
        return legacy_convert_base._timeout_sec() <= info["limit"]
    if info.get("reason") == "memory_exceeded":
        current = mem_guard.soffice_limit_bytes()
        return current is not None and current <= info["limit"]
    return False


def _link_or_copy(src, dst) -> None:
    """`src` を `dst` へハードリンクする。リンクできない（別ファイルシステム・権限・未対応の置き場）ときはそのファイルだけコピーする。

    設計: docs/design/rag.md「変換結果の保存と戻し」。
    リンク先とは中身を共有するので、キャッシュに入るファイルは差し替え方式（`json_io.write_*_atomic`）で書くこと。
    """
    src, dst = Path(src), Path(dst)
    dst.unlink(missing_ok=True)
    if not src.is_symlink():
        try:
            os.link(src, dst)
            return
        except OSError:
            base._log.debug("ハードリンクできないためコピーします: %s", src, exc_info=True)
    shutil.copy2(src, dst)


def _conv_cache_restore(content_dir: Path, rel: str, dr: Path, dr_rag: Path, dr_ir: Path) -> bool:
    """キャッシュ内容一式を 3 層のステージングへ戻す（ハードリンク・作れなければコピー。成功時 True）。失敗（OSError）したら呼び出し元は実変換へフォールバックする。"""
    roots = {"md": dr, "rag": dr_rag, "ir": dr_ir}
    try:
        (content_dir / "ir" / (rel + ".document.json")).unlink(missing_ok=True)   # 旧版が残した読み手の無いファイル（公開側と実体を共有していて、残すとディスクが返らない）
        for suffix in _CONV_CACHE_SIDECAR_SUFFIXES:
            src = content_dir / base._LAYER_FOR_SIDECAR_SUFFIX[suffix] / (rel + suffix)
            if not src.is_file():
                continue
            dst = roots[base._LAYER_FOR_SIDECAR_SUFFIX[suffix]] / (rel + suffix)
            dst.parent.mkdir(parents=True, exist_ok=True)
            _link_or_copy(src, dst)
        assets_src = content_dir / "rag" / (rel + ".assets")
        if assets_src.is_dir():
            assets_dst = dr_rag / (rel + ".assets")
            shutil.rmtree(assets_dst, ignore_errors=True)
            shutil.copytree(assets_src, assets_dst, copy_function=_link_or_copy)
        return True
    except OSError:
        base._log.warning(
            "変換結果キャッシュの復元に失敗しました（実変換へフォールバックします）: %s", rel, exc_info=True)
        return False


def _conv_cache_restore_content(content_dir: Path, cached_rel: str, rel: str,
                                dr: Path, dr_rag: Path, dr_ir: Path) -> bool:
    """内容一致スロットのパス非依存物を共有し、パス依存物を rel 用に作り直す。戻せなければ False（実変換へ戻る）。"""
    from .. import evidence_ir; from ..rag_render import api; from ..doc_context import storage

    targets = (
        dr / (rel + ".md"), dr / (rel + ".md.meta.json"),
        dr_rag / (rel + ".rag.md"), dr_rag / (rel + ".rag_chunks.jsonl"),
        dr_ir / (rel + ".evidence.json"), dr_ir / (rel + ".context.json"),
    )
    assets_dst = dr_rag / (rel + ".assets")
    try:
        evidence_src = content_dir / "ir" / (cached_rel + ".evidence.json")
        if not evidence_src.is_file():
            return False
        for suffix in (".md", ".md.meta.json"):
            src = content_dir / "md" / (cached_rel + suffix)
            if src.is_file():
                dst = dr / (rel + suffix)
                dst.parent.mkdir(parents=True, exist_ok=True)
                _link_or_copy(src, dst)
        evidence_dst = dr_ir / (rel + ".evidence.json")
        evidence_dst.parent.mkdir(parents=True, exist_ok=True)
        _link_or_copy(evidence_src, evidence_dst)
        assets_src = content_dir / "rag" / (cached_rel + ".assets")
        shutil.rmtree(assets_dst, ignore_errors=True)
        if assets_src.is_dir():
            shutil.copytree(assets_src, assets_dst, copy_function=_link_or_copy)
        extracted = evidence_ir.read_json_file(evidence_dst)
        observation_set = _build_observation_set(extracted, rel, assets_dst)
        rendered = api.render(
            extracted, source_name=rel, observation_set=observation_set,
            figure_texts=_build_figure_texts(extracted, assets_dst))
        rag_md = dr_rag / (rel + ".rag.md")
        rag_md.parent.mkdir(parents=True, exist_ok=True)
        json_io.write_text_atomic(rag_md, evidence_build._stamp_rule_only_rag_markdown(rendered.markdown))
        api.write_chunks_atomic(dr_rag / (rel + ".rag_chunks.jsonl"), rendered.chunks)
        storage.write_json_atomic(dr_ir / (rel + ".context.json"), rendered.context, extracted)
        return True
    except Exception:
        base._log.warning(
            "内容一致の変換結果キャッシュを戻せませんでした（実変換へフォールバックします）: %s", rel,
            exc_info=True)
        _remove_restored(targets, assets_dst)
        return False


def _remove_restored(targets: tuple, assets_dst: Path) -> None:
    """内容一致の復元で置いた派生物を消す（実変換へ戻る前）。"""
    for target in targets:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
    shutil.rmtree(assets_dst, ignore_errors=True)


def remove_document_json(derived_md_dir) -> tuple[int, int]:
    """公開中の `ir/` と変換結果キャッシュに残る `*.document.json` を消す。`(消した件数, 解放した大きさ)`。ハードリンクで同じ実体を共有するものは 1 つと数える。"""
    count = freed = 0
    seen: set = set()
    for root in (base._sibling_layer_dir(Path(derived_md_dir), "ir"), _conv_cache_root_for(derived_md_dir)):
        if not root.is_dir():
            continue
        for p in root.rglob("*.document.json"):
            try:
                st = p.stat()
                p.unlink()
            except OSError:
                continue
            count += 1
            if (st.st_dev, st.st_ino) not in seen:
                seen.add((st.st_dev, st.st_ino))
                freed += st.st_size
    return count, freed


def _conv_cache_store(cache_root: Path, rel: str, key: str, rep_delta: dict,
                      dr: Path, dr_rag: Path, dr_ir: Path, *, content_hash: str | None = None,
                      pipeline_sig: str | None = None, source_ext: str | None = None) -> None:
    """この rel の変換結果一式（成功時のみ呼ばれる）をキャッシュへ保存する（best-effort）。

    一時 dir へハードリンク（作れなければコピー）してから改名する。メタ JSON（鍵・rep_delta）は内容の改名が終わった後に書く（鍵一致だけがヒット判定の根拠のため）。
    失敗しても取り込みは継続する。
    """
    roots = {"md": dr, "rag": dr_rag, "ir": dr_ir}
    meta_path, content_dir = _conv_cache_slot(cache_root, rel)
    tmp_dir = content_dir.with_name(content_dir.name + ".tmp")
    try:
        _conv_cache_index_remove(cache_root, rel)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        wrote_any = False
        files: list[str] = []
        for suffix in _CONV_CACHE_SIDECAR_SUFFIXES:
            layer = base._LAYER_FOR_SIDECAR_SUFFIX[suffix]
            src = roots[layer] / (rel + suffix)
            if not src.is_file():
                continue
            dst = tmp_dir / layer / (rel + suffix)
            dst.parent.mkdir(parents=True, exist_ok=True)
            _link_or_copy(src, dst)
            files.append(f"{layer}/{rel}{suffix}")
            wrote_any = True
        assets_src = dr_rag / (rel + ".assets")
        if assets_src.is_dir():
            shutil.copytree(assets_src, tmp_dir / "rag" / (rel + ".assets"), copy_function=_link_or_copy)
            wrote_any = True
        if not wrote_any:                     # 何も書かれなかった rel はキャッシュする意味が無い
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return
        meta_path.unlink(missing_ok=True)     # 守ること: 中身を入れ替える前に古い鍵を消す（途中で止まった枠を古い鍵で当てない）
        shutil.rmtree(content_dir, ignore_errors=True)
        tmp_dir.rename(content_dir)
        meta = {"key": key, "rep_delta": rep_delta, "files": files}
        if content_hash is not None and pipeline_sig is not None and source_ext is not None:
            if _conv_cache_index_put(cache_root, rel, content_hash, pipeline_sig, source_ext):
                meta.update(content_hash=content_hash, pipeline_sig=pipeline_sig, source_ext=source_ext)
        json_io.write_json_atomic(meta_path, meta)
    except OSError:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        base._log.warning(
            "変換結果キャッシュの保存に失敗しました（次回 sync も実変換します）: %s", rel, exc_info=True)


def _conv_cache_drop(cache_root: Path, rel: str) -> None:
    """この rel のキャッシュの枠を消す。鍵を最初に消す（途中で止まっても、鍵だけ残って中身が欠けた枠が当たらないように）。"""
    meta_path, content_dir = _conv_cache_slot(cache_root, rel)
    try:
        meta_path.unlink(missing_ok=True)
    except OSError:
        return
    _conv_cache_index_remove(cache_root, rel)
    shutil.rmtree(content_dir, ignore_errors=True)
    shutil.rmtree(content_dir.with_name(content_dir.name + ".tmp"), ignore_errors=True)


def _conv_cache_dropper(wd: Path, dr: Path):
    """軽い作り直しで公開側を書き換えた rel のキャッシュの枠を消す関数 `(rel, 原本) -> None` を返す。

    設計: docs/design/rag.md「変換結果の保存と戻し」。`store.world_lock` を保持した呼び出し元から、作り直しが成功した rel にだけ使う。
    枠の鍵が今の署名で作った鍵と一致する枠は今の版の中身なので残し、一致しない枠だけ消す
    （古い inode を持ったまま当たらない枠はディスクを二重に食う）。原本と派生物の置き場が重なるときは何もしない。
    """
    cache_root = _conv_cache_root_for(dr)
    dr_rag, dr_ir = base._sibling_layer_dir(dr, "rag"), base._sibling_layer_dir(dr, "ir")
    wd = Path(wd).resolve()
    if (not cache_root.is_dir()
            or any(base._within(a, wd) or base._within(wd, a) for a in (dr, dr_rag, dr_ir, cache_root))):
        return lambda rel, rp: None
    sig = _current_conv_cache_pipeline_sig()

    def drop(rel: str, rp: Path) -> None:
        meta = json_io.read_json(_conv_cache_slot(cache_root, rel)[0], default=None)
        if (isinstance(meta, dict) and meta.get("key") is not None
                and meta.get("key") == _conv_cache_source_key(rp, sig)):
            return
        _conv_cache_drop(cache_root, rel)

    return drop


def _conv_cache_prune(cache_root: Path, seen_rels: set) -> None:
    """今回の原本一覧（`seen_rels`）に無い rel のキャッシュを削除する。per-file ループを完走したときだけ呼ぶ（途中死した場合は剪定しない）。"""
    if not cache_root.is_dir():
        return
    for meta_path in cache_root.rglob("*.key.json"):
        rel = meta_path.relative_to(cache_root).as_posix()[: -len(".key.json")]
        if rel in seen_rels:
            continue
        _conv_cache_drop(cache_root, rel)
