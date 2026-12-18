"""変換の結果のキャッシュ（原本の mtime/size と方式を鍵に、再ビルドをまたいで再変換を省く）。

設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import os
from pathlib import Path

from sherpa import json_io

from . import base, convert, office_probe, settings, soffice


# キャッシュ（原本 mtime/size キーで再変換を省く・derived/{world}/_legacy_cache）

_CACHE_DIRNAME = "_legacy_cache"


def cache_root_for(derived_md_dir) -> Path:
    """派生MD dir（derived/{world}/md）と同階層の legacy 変換キャッシュ dir（derived/{world}/_legacy_cache）。

    `build_derived` は md/ を全消去して作り直すが、キャッシュはその兄弟に置くので再ビルドをまたいで残る。world 削除時は derived/{world} 木ごと消える。
    """
    parent = Path(derived_md_dir).parent
    # generation layout では `derived/{world}/md-generations/<id-or-stage>` が派生MD dir。キャッシュは generation の外へ出し、公開切替・古い generation の掃除をまたいで再利用する。
    if parent.name == "md-generations":
        parent = parent.parent
    return parent / _CACHE_DIRNAME


def _source_key(src: Path) -> str:
    """キャッシュの変更検知キー（backend:mode:size:mtime_ns）。

    原本が変わるか、バックエンドを切り替えたら再変換する（backend を含めないと、切替後も旧バックエンド産のキャッシュがヒットし続け、provenance と実際の変換元が食い違う）。office_com は動作形態（`office_com_mode()`＝http／direct）でも変換元が変わるため、backend が office_com のときだけ実効モードもキーへ混ぜる。
    """
    st = src.stat()
    backend = settings.legacy_backend_name()
    mode = office_probe.office_com_mode() if backend == "office_com" else ""
    return f"{backend}:{mode}:{st.st_size}:{st.st_mtime_ns}"


def ensure_ooxml(src, rel: str, cache_root):
    """旧形式 `src` の変換済み OOXML を用意し `(ooxml_path, notes)` を返す。変換不可/失敗は None。

    キャッシュ（`cache_root/{rel}{target_ext}`）が原本の mtime/size と一致すれば再利用し、さもなくばバックエンドで変換して保存する。`notes` は provenance（meta.json）へ足す来歴（`legacy_backend=<name>`・soffice バージョン）。
    冒頭で `take_conversion_failure_reason()` を読み捨てる（直前の無関係な呼び出しの残留理由を混ぜない）。`convert_to_ooxml()` を呼んだ場合だけ、その失敗理由が改めてセットされる。
    """
    base.take_conversion_failure_reason()
    src = Path(src)
    target_ext = convert.LEGACY_EXT_MAP.get(src.suffix.lower())
    if target_ext is None:
        return None  # 対象外の拡張子
    cache_path = Path(cache_root) / (rel + target_ext)
    key_path = Path(str(cache_path) + ".key")
    try:
        want = _source_key(src)
    except OSError:
        return None
    # キャッシュヒット（原本 unchanged）＝再変換しない。
    if cache_valid(cache_path, key_path, want):
        return cache_path, _notes()
    data = convert.convert_to_ooxml(src, target_ext)
    if data is None:
        return None
    if not store_cache(cache_path, key_path, data, want):
        return None
    return cache_path, _notes()


def cache_valid(cache_path: Path, key_path: Path, want: str) -> bool:
    """変換キャッシュが原本の鍵（`_source_key`）と一致するか。"""
    if not (cache_path.is_file() and key_path.is_file()):
        return False
    try:
        return key_path.read_text(encoding="utf-8").strip() == want
    except OSError:
        return False


def store_cache(cache_path: Path, key_path: Path, data: bytes, want: str) -> bool:
    """変換結果→鍵の順に差し替え方式で書く（鍵が見えるときは必ず対応する中身がある）。書けなければ False。"""
    try:
        json_io.write_bytes_atomic(cache_path, data)
        json_io.write_text_atomic(key_path, want)
    except OSError:
        return False
    return True


def drop_cache_entry(cache_root, rel: str) -> bool:
    """`rel` の旧→新変換キャッシュ（`ensure_ooxml` が書く OOXML/`.key`）を落とす（明示的な再変換用）。

    次回の `ensure_ooxml` で、原本 mtime/size が不変でもキャッシュヒットさせず `convert_to_ooxml` を再実行させる（壊れた変換結果を再利用し続けない）。対象拡張子（`LEGACY_EXT_MAP`）でなければ no-op（False）。キャッシュが元々無い場合も成功扱い（True）。
    """
    target_ext = convert.LEGACY_EXT_MAP.get(Path(rel).suffix.lower())
    if target_ext is None:
        return False
    cache_path = Path(cache_root) / (rel + target_ext)
    key_path = Path(str(cache_path) + ".key")
    try:
        cache_path.unlink(missing_ok=True)
        key_path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def _source_rel(cache_root: Path, path: Path) -> str | None:
    """キャッシュのファイル（変換結果か `.key`）から原本の rel。キャッシュの形でなければ None。"""
    rel = path.relative_to(cache_root).as_posix()
    if rel.endswith(".key"):
        rel = rel[:-len(".key")]
    for target_ext in set(convert.LEGACY_EXT_MAP.values()):
        if rel.endswith(target_ext):
            src_rel = rel[:-len(target_ext)]
            if convert.LEGACY_EXT_MAP.get(Path(src_rel).suffix.lower()) == target_ext:
                return src_rel
    return None


def prune_cache(cache_root, live_rels: set[str]) -> int:
    """原本の rel が `live_rels`（今ある原本・展開済みのアーカイブの中身を含む）に無い変換キャッシュを消し、消したファイルの数を返す。

    守ること: 資料フォルダ全体の走査を読めないもの無しに終えたときだけ呼ぶ。
    """
    root = Path(cache_root)
    if not root.is_dir():
        return 0
    removed = 0
    for dirpath, _dirs, files in os.walk(root, topdown=False):
        here = Path(dirpath)
        for name in files:
            path = here / name
            src_rel = _source_rel(root, path)
            if src_rel is None or src_rel in live_rels:
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
        if here != root:
            try:
                here.rmdir()
            except OSError:
                pass
    return removed


def _notes() -> list[str]:
    """provenance（meta.json）へ足す来歴。backend 名＋変換元エンジンのバージョン要約。libreoffice なら `soffice=<version>`、office_com なら healthz の各 Office バージョン要約（`office_com_versions=word=16.0,excel=16.0`）。"""
    backend = settings.legacy_backend_name()
    notes = [f"legacy_backend={backend}"]
    if backend == "libreoffice":
        ver = soffice.soffice_version()
        if ver:
            notes.append(f"soffice={ver}")
    elif backend == "office_com":
        summary = office_probe._office_com_versions_summary()
        if summary:
            notes.append(f"office_com_versions={summary}")
    return notes
