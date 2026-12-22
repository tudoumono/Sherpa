"""doc_id から読む先のパスを解決し、安全に開いて行を流し読みする。文書の実在の確認。"""
from __future__ import annotations

import os
import stat
from pathlib import Path

from .... import doc_reach, grep_ocr, grep_tool, path_rules, scope_infer, worlds
from .... import layer as layer_mod
from .... import scope as scope_mod
from .... import text_encoding
from ....ingest import importance, text_kind
from ....safe_open import open_file_nofollow_walk as _open_file_nofollow_walk  # TOCTOU 耐性のファイル open（`safe_open.py`・`ext/doc.py` と共用）
from . import base


def _ocr_origin(doc_id: str) -> str | None:
    """OCR の平文を指す doc_id（`{原本}.ocr.md`・原本は Office／PDF／画像）なら原本の相対パス。そうでなければ None。"""
    origin = grep_ocr.origin_of(doc_id)
    return origin if origin is not None and Path(origin).suffix.lower() in base._OFFICE_MD else None


def _safe_doc_path(world: str, doc_id: str, *, layer=None):
    """doc_id（rel_path）→ `(root, lexical_rel, 読み取り可能な実パス)`（無効／範囲外／秘匿種別は None）。
    - `layer`（省略可・既定 None＝層チェックしない）: 指定時は `classify_document` の確定結果（`layer_mod.in_layer_code`）で層一致も確認する。Office／画像は常に `"docs"` 側。
    - 検査: トラバーサル（`..`／絶対／空セグメント／バックスラッシュ／NUL）拒否、本文種別のみ、解決後に許可ルート（Office＝派生 MD root／その他＝資料フォルダ root）配下に閉じることを realpath で確認（symlink 脱出も拒否）。
    - 拡張子の事前フィルタは持たない。Office／画像（`_OFFICE_MD`）だけ派生 MD root へ分岐して実在確認のみ行い、それ以外は `corpus_docs.classify_document`（`_classify_verdict_reachable`）で最終確定する（grep／ES／list_docs と同じ契約）。
    - rag／legacy の優先順位（`grep_tool.preferred_derived_name`）はここで 1 回だけ解決する。返す `lexical_rel` は doc_id から機械的に導いた値で、呼び出し元（`run_tool` の read_around）は `root`／`lexical_rel` を後段の nofollow walk へそのまま渡し、再解決しない。
    - 順序: 封じ込め・symlink 拒否・regular file 確認を先に行い、通過した実パスに対してだけ `classify_document`（実ファイルを読む）を呼ぶ。
    - symlink 拒否は字面パス（解決済み root＋`lexical_rel` の連結）と `resolve()` 結果を突き合わせ、不一致なら `cand` 自身か祖先に symlink があったとして拒否する（root 内を指す symlink も一律拒否）。
    - OCR の平文（`{原本}.ocr.md`）は、原本の名前で秘匿・重要度の判定を通し、OCR の平文の木から開く（資料の層）。
    """
    if not doc_id or doc_id.startswith("/") or "\\" in doc_id or "\x00" in doc_id:
        return None
    parts = doc_id.split("/")
    if ".." in parts or "" in parts:
        return None
    if any(scope_infer.is_vcs_dir_name(p) for p in parts[:-1]):  # 版管理の記録のフォルダの中は取り込みの対象外
        return None
    ocr_origin = _ocr_origin(doc_id)
    ext = Path(ocr_origin or doc_id).suffix.lower()
    if importance.is_importance_control_path(ocr_origin or doc_id):  # 重要度設定ファイル自体は精読対象外
        return None
    if text_kind.is_sensitive(Path(ocr_origin or doc_id).name, ext):
        # 秘匿名は Office／画像（`classify_document` を通らない）も含めてここで先に弾く
        base._log.warning("read_around: 秘匿名のため対象外にしました（ext=%s）", ext)
        return None
    is_office = ext in base._OFFICE_MD
    if ocr_origin is not None:
        root = grep_ocr.text_root(world)
        lexical_rel = doc_id
    elif is_office:
        # rag（RAG 正本）／md（人間用・legacy 縮退）は別ディレクトリ。`preferred_derived_name` が返す名前が `.rag.md` で終わるかで物理ルートを判別する
        der_rag = worlds.document_layer(world, doc_id, "rag")
        lexical_rel = grep_tool.preferred_derived_name(der_rag, doc_id)
        root = der_rag if lexical_rel.endswith(grep_tool._RAG_SUFFIX) else worlds.document_layer(world, doc_id, "md")
    else:
        root = worlds.world_dir(world)
        lexical_rel = doc_id
    if not root:
        return None
    root = Path(root)
    cand = root / lexical_rel
    try:
        rr = root.resolve()
        rp = cand.resolve()
        if not (rp == rr or rp.is_relative_to(rr)):
            return None
        if rp != rr / lexical_rel:  # 字面パスと不一致＝経路上のどこかに symlink があった
            return None
        if not rp.is_file():  # FIFO／ソケット等の非 regular も拒否
            return None
    except (OSError, RuntimeError):  # Python 3.12 までは循環リンクの解決で RuntimeError
        return None
    is_code = False
    if not is_office:
        from .... import corpus_docs
        # `text_quality` を渡し、文字コードを判別できない原本を対象外にする（grep／scan_report と同じ `_classify_verdict_reachable` 判定を共有）
        verdict = corpus_docs.classify_document(
            doc_id, ext, lambda p=rp, size=4096: corpus_docs._read_head(p, size),
            text_quality=lambda p=rp: corpus_docs._text_quality_for(p))
        if not corpus_docs._classify_verdict_reachable(verdict):
            return None
        is_code = verdict["kind"] == "code"
    if layer is not None and not layer_mod.in_layer_code(is_code, layer):
        return None
    return root, lexical_rel, rp

# 原本読取ツール（`sherpa/original_read/`）専用の doc_id 解決に許す拡張子（小文字・ドット付き）。`.xlsm` は台帳が文書種別として扱わないため対象外（`.xlsx` のみ）
_XLSX_KINDS = frozenset({".xlsx"})

_DOCX_KINDS = frozenset({".docx"})

_PPTX_KINDS = frozenset({".pptx"})

_PDF_KINDS = frozenset({".pdf"})

# file_head はテキスト・コードのみ（Office／PDF／画像は専用ツール）。`_safe_original_path` は `kinds` がこの定数と同じオブジェクトかで file_head を見分け、実際に読めるかは `_classify_verdict_reachable` に委ねる
_FILE_HEAD_KINDS = frozenset(base._READABLE_EXT - base._OFFICE_MD)

def _safe_original_path(world: str, doc_id: str, scope_paths, *, kinds: frozenset, layer=None):
    """原本読取ツール（xlsx／docx／pptx／pdf／file_head）専用の doc_id → `(root, doc_id, 実パス, stat)` 解決。
    `_safe_doc_path` と同じ検査（トラバーサル拒否・重要度制御ファイル除外・秘匿名除外・realpath 封じ込め・symlink 拒否・regular file）を共有するが、Office／PDF も派生 MD でなく資料フォルダ root の原本へ解決する。
    `kinds`（必須）: このツールが扱える拡張子集合。Office／PDF の 4 ツールは拡張子の一致を見たうえで、実在・文書種別・範囲を `verify_doc_exists` に委ねる。file_head（`kinds is _FILE_HEAD_KINDS`）は Office／PDF／画像を拒み、それ以外は `corpus_docs._classify_verdict_reachable`（`classify_document` 経由）で可否を決める（`verify_doc_exists` は内容 sniff をしないため第 2 段の文書を弾いてしまう）。
    `layer`（省略可）は file_head 専用で、指定時は `layer_mod.in_layer_code` で層一致も見る。
    無効・範囲外・拡張子不一致・秘匿名・重要度制御・traversal・symlink・非 regular・未実在・読み取り不可はすべて `None`。
    戻り値の 4 つ目 `stat` は検査直後の `rp.stat()`。呼び出し元は `open()` までに差し替えられていないかを `os.fstat` の (st_dev, st_ino) と突き合わせる（`_open_verified_original` 参照）。
    """
    if not doc_id or doc_id.startswith("/") or "\\" in doc_id or "\x00" in doc_id:
        return None
    parts = doc_id.split("/")
    if ".." in parts or "" in parts:
        return None
    if any(scope_infer.is_vcs_dir_name(p) for p in parts[:-1]):  # 版管理の記録のフォルダの中は取り込みの対象外
        return None
    ext = Path(doc_id).suffix.lower()
    is_file_head = kinds is _FILE_HEAD_KINDS
    if is_file_head:
        if ext in base._OFFICE_MD:  # 専用ツール（xlsx／docx／pptx／pdf）が扱う——file_head は対象外
            return None
    elif ext not in kinds:
        return None
    if importance.is_importance_control_path(doc_id):
        return None
    if text_kind.is_sensitive(Path(doc_id).name, ext):
        base._log.warning("read_original: 秘匿名のため対象外にしました（ext=%s）", ext)
        return None
    if not scope_mod.in_scope(doc_id, path_rules.rules_for(world).extend_scope(scope_paths)):
        return None
    root = worlds.world_dir(world)
    if not root:
        return None
    root = Path(root)
    cand = root / doc_id
    try:
        rr = root.resolve()
        rp = cand.resolve()
        if not (rp == rr or rp.is_relative_to(rr)):
            return None
        if rp != rr / doc_id:  # 字面パスと不一致＝経路上のどこかに symlink があった
            return None
        if not rp.is_file():  # FIFO／ソケット等の非 regular も拒否
            return None
    except (OSError, RuntimeError):  # Python 3.12 までは循環リンクの解決で RuntimeError
        return None
    from .... import corpus_docs
    if is_file_head:
        # `_safe_doc_path` と同じ理由（文字コードを判別できない原本は対象外）
        verdict = corpus_docs.classify_document(
            doc_id, ext, lambda p=rp, size=4096: corpus_docs._read_head(p, size),
            text_quality=lambda p=rp: corpus_docs._text_quality_for(p))
        if not corpus_docs._classify_verdict_reachable(verdict):
            return None
        is_code = verdict["kind"] == "code"
        if layer is not None and not layer_mod.in_layer_code(is_code, layer):
            return None
    else:
        if not verify_doc_exists(doc_id, world, scope_paths):  # 実在・文書種別・範囲の確定判定を共有
            return None
    try:
        st = rp.stat()
    except OSError:
        return None
    return root, doc_id, rp, st

def _open_verified_original(root: Path, doc_id: str, expected_st) -> tuple:
    """`_safe_original_path` が検査した `doc_id` を、`root`（信頼済みアンカー）から `_open_file_nofollow_walk`（各階層を `O_DIRECTORY|O_NOFOLLOW` で 1 段ずつ辿る）で開き直し、検査直後の `expected_st` と dev／inode が一致することを確認する。
    最終要素だけの `O_NOFOLLOW` では祖先ディレクトリの symlink 差し替えを防げないため、各段を辿る。fstat 突合は仕上げの二重の安全弁。
    戻り値 `(f, error)`。成功時 `f` は open 済みバイナリファイルで、所有権は `original_read` の読み取り関数へ引き継がれる。失敗時 `(None, {"error": ...})`。
    """
    rel_parts = Path(doc_id).parts
    if not rel_parts:
        return None, {"error": "読み取りに失敗しました", "error_code": "read_io_failed"}
    try:
        fd = _open_file_nofollow_walk(root, rel_parts)
    except OSError:
        return None, {"error": "読み取りに失敗しました", "error_code": "read_io_failed"}
    try:
        post = os.fstat(fd)
        if not stat.S_ISREG(post.st_mode):
            os.close(fd)
            return None, {"error": "読み取りに失敗しました", "error_code": "read_io_failed"}
        if (post.st_dev, post.st_ino) != (expected_st.st_dev, expected_st.st_ino):
            os.close(fd)
            return None, {"error": "読み取りに失敗しました", "error_code": "read_io_failed"}
        f = os.fdopen(fd, "rb")
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None, {"error": "読み取りに失敗しました", "error_code": "read_io_failed"}
    return f, None

def _close_quiet_local(f) -> None:
    """`_open_verified_original` が開いたが `original_read` の読み取り関数へ渡さずに終わる分岐で fd を漏らさず閉じる。"""
    try:
        f.close()
    except OSError:
        pass

def _open_doc_stream(world: str, doc_id: str, sp, layer) -> tuple:
    """`doc_id` を安全に解決し、読み取り用に open 済みのバイナリファイルオブジェクトを返す（`read_around`／`read_doc`／`doc_outline` が共有する土台）。
    範囲・層フィルタと symlink TOCTOU 対策（`_safe_doc_path` の結果を信頼アンカーに、`lexical_rel` を `_open_file_nofollow_walk` で 1 段ずつ open）を 3 ツールで共通にする。
    戻り値 `(f, error)`。成功時 `f` は呼び出し元が close する（ストリーミング走査の間じゅう開いておく）。失敗時 `(None, {"error": ...})`。全文の一括ロードはせず、`grep_tool._CappedStreamReader`／`_logical_lines` で bounded に走査する（`_stream_doc_lines` 参照）。
    """
    rules = path_rules.rules_for(world)
    origin = _ocr_origin(doc_id) or doc_id  # OCR の平文は原本の名前で範囲・除外を判定する
    if rules.excluded(origin):  # 管理者が検索から外している資料は、名前を挙げられても読まない（理由は伝える）
        return None, path_rules.excluded_result()
    if not scope_mod.in_scope(origin, rules.extend_scope(sp)):  # 範囲外は読まない
        return None, {"error": "指定 doc_id は対象範囲外です"}
    resolved = _safe_doc_path(world, doc_id, layer=layer)
    if resolved is None:
        return None, {"error": "doc_id が無効、または読み取り対象外です"}
    root, lexical_rel, _validated_path = resolved
    rel_parts = Path(lexical_rel).parts
    if not rel_parts:
        return None, {"error": "読み取りに失敗しました"}
    try:
        fd = _open_file_nofollow_walk(root, rel_parts)
    except OSError:
        # 読取 I/O 失敗は固定理由コード（`error_code`）を付ける（`run_tool` 境界が `backend_failures["read_io"]` へ反映する）
        return None, {"error": "読み取りに失敗しました", "error_code": "read_io_failed"}
    fd_owned = True
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None, {"error": "読み取りに失敗しました"}
        f = os.fdopen(fd, "rb")
        fd_owned = False  # 以後の close は呼び出し元（`f.close()`）が引き受ける
    except OSError:
        return None, {"error": "読み取りに失敗しました", "error_code": "read_io_failed"}
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
    return f, None

def _stream_doc_lines(f):
    """open 済み `f`（`_open_doc_stream` が返すバイナリファイル）を `_READ_AROUND_FILE_CAP_BYTES`／`_READ_LINE_MAX_BYTES` で bounded にストリーミング走査し、`(reader, 行イテレータ, encoding_caution)` を返す。
    符号化の判定と行分割（`_logical_lines`＝`str.splitlines()` と同じ論理行）は grep と共有し、検索・精読・引用の行番号を揃える。呼び出し元はイテレータを消費し終えた後に `reader.truncated`／`reader.line_overflowed` を見て `file_truncated` を判定する。
    `encoding_caution`: 符号化が不確実（`quality_of` が "partial"）なら短い注意文、それ以外は `None`（fd のキャッシュを使い、二重 open を避ける）。
    """
    from .... import corpus_docs
    import io
    if isinstance(f, io.BytesIO):
        reader = grep_tool._CappedStreamReader(f, line_max_bytes=base._READ_LINE_MAX_BYTES, encoding="utf-8")
        return reader, grep_tool._logical_lines(reader, base._READ_AROUND_FILE_CAP_BYTES, encoding="utf-8"), None
    enc, ratio, majority_garbled = text_encoding.detect_fd_quality(f.fileno())
    reader = grep_tool._CappedStreamReader(f, line_max_bytes=base._READ_LINE_MAX_BYTES, encoding=enc)
    caution = corpus_docs.encoding_caution_for_ratio(ratio, majority_garbled)
    return reader, grep_tool._logical_lines(reader, base._READ_AROUND_FILE_CAP_BYTES, encoding=enc), caution


def verify_doc_exists(doc_id: str, world: str, scope_paths) -> bool:
    """doc_id が資料フォルダ内に文書として実在するかを確認する（`sources`＝出典フッターの DL リンク・graph card の裏付け doc を機械検証で絞る用途）。次の 2 つを全て満たす必要がある。
    (1) 実在・文書種別・取り込みが外すもの（版管理フォルダ・秘匿名・重要度設定ファイル）でないこと: `doc_reach.doc_reachable`（原本ダウンロードと共有）。画像は派生 MD の有無でなくこの分類で許可する（「本文を読めるか」と「文書として実在するか」は別の問い）。
    (2) 範囲: `scope_mod.in_scope(doc_id, scope_paths)` も満たすこと（多層防御）。全体は `scope.ALL`・空（未選択）は常に偽。
    """
    rules = path_rules.rules_for(world)
    if rules.excluded(doc_id) or not scope_mod.in_scope(doc_id, rules.extend_scope(scope_paths)):  # 管理者の除外は出典・精読の確かめでも通さない
        return False
    return doc_reach.doc_reachable(doc_id, world)
