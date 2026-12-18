"""直接 grep ツール（read-only）。world の 1 つのフォルダ木を行単位で全文検索し、根拠つき（`doc_id`＝rel_path＋`span`）のヒットを返す。
RAG（ES/Neo4j）を経由しない素の grep 経路。`doc_id` は world root 相対パス（グラフの来歴・DL キーと一致）。
設計: docs/design/rag.md「読み取り部品の道具」
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections import deque
from pathlib import Path

from . import grep_ocr
from . import layer as layer_mod
from . import scope_infer
from . import text_encoding
from .doc_kinds import CODE_EXT
from .env_int import env_int
from .grep_clip import (  # noqa: F401
    _HIT_CONTEXT_LINES, _assemble_lines, _clip_utf8_bytes,
    _match_char, clip_hit_text, match_span,
)
from .ingest import text_kind

_log = logging.getLogger("sherpa")

# 決定的 MD（Office/PDF 由来）とソース原文。grep は両方を対象にする。
_MD_EXT = {".md", ".markdown"}
# Evidence IR 由来の検索向け Markdown（`ingest/rag_render/api.py::render`）。
_RAG_SUFFIX = ".rag.md"
# 拡張子だけで確実にテキストと分かる集合。この集合の所属だけで「コード」とも「対象外」とも見なさない。
# コードか資料か・読めるかの最終確定は `grep_search` 本体の `corpus_docs.classify_document` に集約する。
# 集合に無い拡張子（未登録・拡張子なし）も走査候補から除外せず、内容がテキストと判定できるかで決める。
_TEXT_EXT = _MD_EXT | CODE_EXT | {".txt"} | text_kind.CODE_EXT | text_kind.DOCUMENT_EXT

# world 識別子は英数字＋限定記号のみ（`/`・`..` 不可）。
_WORLD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # fullmatch 専用


# 1 ファイルの走査上限（バイト）。`_CappedStreamReader` が bounded chunk でストリーミング走査するため、メモリはこの値にもファイル実サイズにも比例しない。
# 走査コスト・時間の安全弁。
_GREP_FILE_CAP_BYTES = env_int("SHERPA_GREP_FILE_CAP_BYTES", 64 * 1024 * 1024, 65536, 64 * 1024 * 1024)
# MD の見出し節引用は節全体になり得るため、ヒット 1 件あたりの引用テキストを UTF-8 バイト上限でクリップする。
_GREP_HIT_TEXT_MAX_BYTES = 64 * 1024


# ストリーミング走査の読み取り単位（バイト）。cap にもファイル実サイズにも依存しない。
_SCAN_CHUNK_BYTES = 64 * 1024
# 1 行あたりの保持上限（バイト）。改行が来ないまま伸びる単一行でメモリが増え続けないための上限で、超えた行は一部を破棄して次の改行まで読み進める（行番号の同期は保つ）。
# read 側（`agentic_search`）は `_CappedStreamReader` に独立の定数（`_READ_LINE_MAX_BYTES`）を渡す。
_GREP_LINE_MAX_BYTES = 2 * 1024 * 1024

# 隣接ヒット窓の重複排除（`grep_search` 内 `seen`）に使う小さな有界窓。重複が起こり得るのは直近の窓どうしだけ。
_SEEN_RECENT_MAX = 16


# `str.splitlines()` が行の区切りとみなす文字（`\n` は読み取り側で除いてあるので含めない）。
_LOGICAL_BREAK_RE = re.compile("[\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


class _LongLine:
    """上限を超えた 1 行を、メモリを有界に保ったまま最後まで見る。先頭の `line_max` バイトと、語の長さぶん重ねた区切り窓を順に `matcher` で調べ、一致した区切りを返す。"""

    def __init__(self, line_max: int, seam: int, matcher, encoding: str = "utf-8"):
        self._line_max = line_max
        self._encoding = "utf-8" if encoding == "utf-8-sig" else encoding
        self._seam = seam
        self._matcher = matcher
        self._head = b""
        self._win = b""
        self._hit_head = False
        self._hit_win: bytes | None = None
        self.overflowed = False  # 行の途中に行区切りがあり窓を使えない（窓では行番号が狂う）。先頭だけを返す
        self._scan_tail = b""

    def _has_inner_break(self, part: bytes) -> bool:
        """これまでに渡した全部の片（窓の側も含む）に、行末の CR 以外の論理改行があるか。多バイトの区切り文字が片の境目をまたぐ分は直前の 3 バイトを重ねて拾う。"""
        data = self._scan_tail + part
        self._scan_tail = data[-3:]
        text = text_encoding.decode(data, self._encoding)
        return bool(_LOGICAL_BREAK_RE.search(text[:-1] if text.endswith("\r") else text))

    def feed(self, part: bytes) -> None:
        if self.overflowed:
            return
        broke = bool(part) and self._has_inner_break(part)
        if len(self._head) < self._line_max:
            take = part[: self._line_max - len(self._head)]
            self._head += take
            part = part[len(take):]
            if len(self._head) == self._line_max and not broke:
                self._hit_head = bool(self._matcher(self._head))
                self._win = self._head[-self._seam:]
        if broke:
            self.overflowed = True
            return
        if not part or self._hit_head or self._hit_win is not None:
            return
        self._win += part
        if len(self._win) >= self._line_max:
            if self._matcher(self._win):
                self._hit_win = self._win
            self._win = self._win[-self._seam:]

    @property
    def windowed(self) -> bool:
        return self._hit_win is not None and not self._hit_head

    def finish(self) -> bytes:
        if self.overflowed:
            return self._head
        if not self._hit_head and self._hit_win is None and self._win and self._matcher(self._win):
            self._hit_win = self._win
        return self._head if self._hit_win is None or self._hit_head else self._hit_win


class _CappedStreamReader:
    """open 済みバイナリファイル `f` を bounded chunk で読み、`cap` バイトまでの行（改行を含まない生バイト列）を順に yield する。
    メモリは `_SCAN_CHUNK_BYTES`・`line_max_bytes`・繰り越し中の未確定バイト列だけで頭打ち。
    `long_line_matcher`（バイト列→一致したか）を渡すと、`line_max_bytes` を超えた行も最後まで見て、語が先頭に無ければ一致した区切り（`seam_bytes` 重ねた窓）を、その行として返す（行番号は変わらない）。渡さないと超えた分は捨てる。
    属性は列挙の進行に伴って更新される:
    - `total_read`: これまでに読んだ総バイト数。
    - `truncated`: `total_read > cap` になった時点で True（ちょうど cap のファイルは False）。
    - `last_line_windowed`: 直前に返した行が、上限超えの行から切り出した窓か。
    - `line_overflowed`: 1 行が `line_max_bytes` を超えて、見ていない範囲を残したら True（`long_line_matcher` ありで最後まで見たときは立たない。ただし行の途中（先頭の保持部より後ろも含む）に CR などの行区切りを含む超過行は窓で行番号が狂うため、先頭だけを返して立てる）。
    """

    def __init__(self, f, line_max_bytes: int | None = None, *, long_line_matcher=None, seam_bytes: int = 0, encoding: str = "utf-8"):
        self._f = f
        self._encoding = encoding  # 超過行の論理改行を、本体の行分割（`_logical_lines`）と同じ符号化で判定する
        self.total_read = 0
        self.truncated = False
        self.line_overflowed = False
        self.last_line_windowed = False  # 直前に返した行が、上限超えの行の途中の窓（行頭からの文字位置が分からない）
        # `None` は呼び出し時点の `_GREP_LINE_MAX_BYTES` を使う（`__init__` 実行時に解決）。
        self._line_max_bytes = _GREP_LINE_MAX_BYTES if line_max_bytes is None else line_max_bytes
        self._matcher = long_line_matcher
        self._seam = max(1, min(seam_bytes, self._line_max_bytes // 2))

    def _long(self) -> _LongLine:
        return _LongLine(self._line_max_bytes, self._seam, self._matcher, self._encoding)

    def lines(self, cap: int):
        budget = cap + 1
        carry = b""
        line_max = self._line_max_bytes
        long: _LongLine | None = None  # 改行が来ないまま上限を超えて読み進めている行
        while budget > 0:
            chunk = self._f.read(min(_SCAN_CHUNK_BYTES, budget))
            if not chunk:
                break
            budget -= len(chunk)
            self.total_read += len(chunk)
            if self.total_read > cap:
                self.truncated = True
            data = carry + chunk
            carry = b""
            start = 0
            while True:
                nl = data.find(b"\n", start)
                if long is not None:
                    long.feed(data[start:] if nl == -1 else data[start:nl])
                    if nl == -1:
                        start = len(data)
                        break
                    line_done = long.finish()
                    self.last_line_windowed = long.windowed
                    self.line_overflowed = self.line_overflowed or long.overflowed
                    yield line_done
                    long = None
                    start = nl + 1
                    continue
                if nl == -1:
                    break
                line_bytes = data[start:nl]
                self.last_line_windowed = False
                if len(line_bytes) > line_max:
                    if self._matcher is not None:
                        one = self._long()
                        one.feed(line_bytes)
                        line_bytes = one.finish()
                        self.last_line_windowed = one.windowed
                        self.line_overflowed = self.line_overflowed or one.overflowed
                    else:
                        # 同じ chunk 内で改行が見つかった場合も、1 行の保持上限を一律に適用する。
                        line_bytes = line_bytes[:line_max]
                        self.line_overflowed = True
                yield line_bytes
                start = nl + 1
            tail = data[start:]
            if len(tail) > line_max:
                if self._matcher is not None:
                    long = self._long()
                    long.feed(tail)
                    tail = b""
                else:
                    tail = tail[:line_max]
                    self.line_overflowed = True
            carry = tail
        # cap で打ち切られた場合、未完の行は丸ごと破棄する（中途行を誤ヒットさせない）。EOF に達した場合は最終行として残す。
        if not self.truncated:
            if long is not None:
                line_done = long.finish()
                self.last_line_windowed = long.windowed
                self.line_overflowed = self.line_overflowed or long.overflowed
                yield line_done
            elif carry:
                self.last_line_windowed = False
                yield carry


def _logical_lines(reader, cap: int, encoding: str = "utf-8"):
    """ストリーム読みの生バイト行（`\n` 区切り）→ `str.splitlines()` と同一の論理行の列。
    read_around/read_doc も `splitlines()` で行を数えるため、ヒットの行番号と精読の行番号が一致する。
    `\n` 区切りの生バイト行を個別に decode → `splitlines()` して連結した結果は、全体を decode → `splitlines()` した結果と一致する。空セグメントは空行 1 本として数える。
    `encoding` は `text_encoding` の判定結果。`utf-8-sig` は先頭セグメントでだけ BOM を落とす。
    """
    rest_encoding = "utf-8" if encoding == "utf-8-sig" else encoding
    first = True
    for raw_line in reader.lines(cap=cap):
        decoded = text_encoding.decode(raw_line, encoding if first else rest_encoding)
        first = False
        yield from (decoded.splitlines() or [""])


def valid_world(v: str) -> bool:
    """world 識別子の許容文字（worlds/scope/api が共用する単一の検証）。`fullmatch()` を使う（末尾の LF を通さない）。"""
    return bool(_WORLD_RE.fullmatch(v or ""))


def strip_derived_suffix(name: str) -> str:
    """派生ファイルの物理名（rel）→ 原本 rel。`.rag.md` → 一般の `.md` の順に、最初に一致した 1 つだけを剥がす。"""
    if name.endswith(_RAG_SUFFIX):
        return name[: -len(_RAG_SUFFIX)]
    if name.endswith(".md"):
        return name[:-3]
    return name


def preferred_derived_name(rag_root: Path, rel: str) -> str:
    """原本 rel（拡張子込み）→ 検索/精読対象の派生ファイル名。`{rel}.rag.md` が `rag_root` に実在すればそちら、無ければ `{rel}.md`（legacy 側の実在確認は呼び出し元）。
    返す名前が `.rag.md` で終わるかで、呼び出し元は物理ルート（`rag_root` か md 層）を判別する。
    `grep_search` と `parts/read/kb_tools/doc_paths._safe_doc_path` が共有し、常に同じ 1 ファイルを見る。
    """
    if (rag_root / (rel + _RAG_SUFFIX)).is_file():
        return rel + _RAG_SUFFIX
    return rel + ".md"


class GrepDeadlineExceeded(Exception):
    """`grep_search(deadline=...)` がツリー列挙中に期限を超えたことを示す（呼び出し元が翻訳する）。"""


_DEADLINE_CHECK_ENTRIES = 256  # ツリー列挙中に `deadline` を再確認する間隔
_DEADLINE_CHECK_LINES = 256  # 1 ファイルの行走査ループ中に `deadline` を再確認する間隔


def _count_unreadable_dir(stats: dict | None):
    """`os.walk` の `onerror`。読めなかったフォルダを `stats["unreadable_dirs"]` に数える。"""
    def _on_error(_err: OSError) -> None:
        if stats is not None:
            stats["unreadable_dirs"] = stats.get("unreadable_dirs", 0) + 1
    return _on_error


def _walk_pruned(root: Path, stats: dict | None = None):
    """`root` 配下の全エントリ（ファイル・フォルダ）を返す。版管理の記録のフォルダ（`scope_infer.VCS_DIR_NAMES`）には入らない。シンボリックリンクは辿らない。
    読めなかったフォルダは `stats["unreadable_dirs"]` に数える。"""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_count_unreadable_dir(stats)):
        dirnames[:] = [d for d in dirnames if not scope_infer.is_vcs_dir_name(d)]
        base = Path(dirpath)
        for name in dirnames:
            yield base / name
        for name in filenames:
            yield base / name


def _resolve_entry(p: Path, rootr: Path, is_derived: bool, der_rag, scope_paths, rules=None) -> str | None:
    """走査対象のファイル `p` → 検索結果の `doc_id`（rel）。対象外（ファイルでない・重要度の設定ファイル・派生 MD の選ばれなかった側・秘匿名・範囲外・管理者の除外）は None。ファイルの中身は読まない。
    OCR の平文の木（`is_derived` が `grep_ocr.OCR_ROOT`）は接尾 `.ocr.md` を剥がした原本の名前で同じ判定を通す。"""
    from . import scope  # 遅延 import（循環回避）
    from .ingest import importance  # 遅延 import（循環回避）
    ext = p.suffix.lower()
    # 派生ツリー（Office/PDF の決定的 MD）は拡張子で絞る。原本ツリーは絞らず、可否は `classify_document` に委ねる。
    ok_ext = (ext in _MD_EXT) if is_derived else True
    if not (p.is_file() and not p.is_symlink() and ok_ext):
        return None
    try:
        rel = p.resolve().relative_to(rootr).as_posix()
    except ValueError:
        return None
    if is_derived == grep_ocr.OCR_ROOT:
        rel = grep_ocr.origin_of(rel)
        if rel is None:
            return None
    if importance.is_importance_control_path(rel):  # 重要度設定ファイル自体は検索対象外
        return None
    if is_derived == grep_ocr.OCR_ROOT:
        if text_kind.is_sensitive_doc_id(rel):
            return None
    elif is_derived and (rel.endswith(_RAG_SUFFIX) or rel.endswith(".md")):
        # `.rag.md` と legacy `{原本rel}.md` は同じ原本の 2 つの物理ファイルになり得る。`preferred_derived_name()` が選ぶ側だけを検索対象にする（二重ヒットを作らない）。
        origin_rel = strip_derived_suffix(rel)
        if preferred_derived_name(der_rag, origin_rel) != rel:
            return None
        rel = origin_rel
        # 秘匿名は派生 MD の物理名から復元した原本名で判定する（派生ツリーの走査には `classify_document` の秘匿除外が掛からないため）。
        if text_kind.is_sensitive_doc_id(origin_rel):
            _log.warning("grep_search: 秘匿名のため派生MDを対象外にしました（ext=%s）",
                         Path(origin_rel).suffix.lower())
            return None
    if not scope.in_scope(rel, scope_paths):  # 範囲外の文書はそもそも読まない
        return None
    if rules is not None and rules.excluded(rel):  # 管理者の除外は利用者の範囲に関わらず読まない（rg の候補にも純 Python 走査にも効く）
        return None
    return rel


def _prepare_roots(world: str, roots, ocr: bool = False):
    """`(roots_spec, wd, der_rag)`。`roots_spec` は `(root, is_derived)` のリスト（derived＝Office→決定的 MD の置き場・rel は元 Office に対応＝末尾 .md を剥がす）。
    `ocr` なら OCR の平文の木を `(root, grep_ocr.OCR_ROOT)` で最後に足す。"""
    from . import worlds  # 遅延 import（循環回避）
    if roots is not None:
        return [(Path(r), False) for r in roots], None, None
    wd = worlds.world_dir(world)
    roots_spec = [(wd, False)] if wd else []
    # アーカイブ展開先（`worlds.archives_dir`）も原本ツリーと同じ規律（`is_derived=False`）で grep 対象にする。
    der_archives = worlds.archives_dir(world)
    if der_archives.is_dir():
        roots_spec.append((der_archives, False))
    # rag と md は別ディレクトリのため、両方を is_derived ルートとして歩く。優先判定（`preferred_derived_name`）は `der_rag` を固定で参照する。
    der_rag = worlds.derived_rag_dir(world)
    if der_rag.is_dir():
        roots_spec.append((der_rag, True))
    der_md = worlds.derived_md_dir(world)
    if der_md.is_dir():
        roots_spec.append((der_md, True))
    ocr_root = grep_ocr.text_root(world) if ocr else None
    if ocr_root is not None:
        roots_spec.append((ocr_root, grep_ocr.OCR_ROOT))
    return roots_spec, wd, der_rag


def _add_unreadable_dirs(stats: dict | None, n: int) -> None:
    if stats is not None and n:
        stats["unreadable_dirs"] = stats.get("unreadable_dirs", 0) + n


def _discover_candidates(terms: list, roots_spec: list, world: str, *, cacheable: bool, offset: int,
                         budget, deadline: float | None = None, stats: dict | None = None, scope_paths=None):
    """rg で候補のファイルを集める。候補 `{パス: {語の添字: 行}}` を返す。
    ① `scope_paths` が部分選択なら、起点は根のまま、rg には範囲に当たるファイルだけを含める条件（`-g`）で渡す。木の署名・除外の計画・候補の保存の鍵も範囲ごとにする。-g に書けない名前の範囲は範囲なしと同じに根から全体を歩く（`doc_id` の範囲の絞り込みは呼び出し元が行う）
    ② `offset` 付きの呼び出しは、同じ（検索語・roots・範囲・資料フォルダの状態）で保存済みの候補一覧があればそれを切り出して使う
    ③ 無ければ原本の木と派生 MD の木を rg で走査する（Office／PDF／画像と、`.rag.md` がある文書だけの `md/` のフォルダは歩かない＝`rg_prune`・非 ASCII の語は CP932・EUC-JP のバイト列も同じ走査で探す）④ 候補一覧を保存する
    読めなかったフォルダの数は `stats["unreadable_dirs"]` に足す（保存した候補一覧にも持たせる）。
    rg を使えない・失敗したときは `rg_search.RgUnavailable`、期限切れは `GrepDeadlineExceeded`。
    """
    from . import rg_prune, rg_search, scope, search_cache
    sp = scope.normalize_scope_paths(scope_paths)
    if scope.is_none(sp):  # 未選択は何も歩かない
        return {}
    if scope.is_all(sp):
        sp, prefixes = None, None
    else:
        prefixes = rg_search.scope_prefixes(sp)
        if prefixes is None:  # -g に書けない名前の範囲は絞らず、全体と同じに根から歩く（範囲の絞り込みは `_resolve_entry` が行う）
            sp = None
    orig_roots = [r for r, d in roots_spec if not d and r.is_dir()]
    der_roots = [r for r, d in roots_spec if d and r.is_dir()]
    key = sig = None
    if cacheable:
        key = hashlib.sha1(json.dumps([terms, [[str(r), d] for r, d in roots_spec], *([sp] if sp else [])],
                                      ensure_ascii=False).encode("utf-8")).hexdigest()
        try:
            sig = search_cache.tree_signature(orig_roots + der_roots, deadline=deadline,
                                              **({"scope_paths": sp} if sp else {}))
        except scope_infer.ScopeWalkDeadlineExceeded as e:
            raise GrepDeadlineExceeded("grep 走査がデッドラインを超えました") from e
        if sig is None:  # 範囲の途中にリンクがある等＝候補の保存を使わず毎回 rg を走らせる
            key = None
        elif offset > 0:
            saved = search_cache.pages_get(world, key, sig)
            if saved is not None:
                _add_unreadable_dirs(stats, int(saved.get("unreadable_dirs") or 0))
                return {p: {int(i): ln for i, ln in d.items()} for p, d in saved["cand"].items()}
    first_only = len(terms) == 1
    bad_dirs: list = []
    skip_exts: tuple = ()
    try:
        if sig is not None:  # 資料フォルダの署名があるときだけ、rg に歩かせない場所を決める（`rg_prune`）
            pl = rg_prune.plan(world, orig_roots, der_roots, sig, budget, scope=sp)
            skip_exts = tuple(pl["skip_exts"])
            der_roots = rg_prune.derived_roots(der_roots, pl)
        cand: dict = {}
        for root_list, derived in ((orig_roots, False), (der_roots, True)):
            if not root_list:
                continue
            for path, hit in rg_search.discover(terms, root_list, derived=derived, budget=budget,
                                                first_only=first_only,
                                                exclude_exts=() if derived else skip_exts,
                                                prefixes=prefixes, unreadable_dirs=bad_dirs).items():
                slot = cand.setdefault(path, {})
                for i, ln in hit.items():
                    slot.setdefault(i, ln)
    except rg_search.RgDeadlineExceeded as e:
        raise GrepDeadlineExceeded("grep 走査がデッドラインを超えました") from e
    n_bad_dirs = len(set(bad_dirs))
    _add_unreadable_dirs(stats, n_bad_dirs)
    if key is not None:
        search_cache.pages_put(world, key, sig, {"cand": cand, "unreadable_dirs": n_bad_dirs})
    return cand


def _candidate_entries(cand: dict, roots_spec: list, der_rag, scope_paths, want: int | None = None,
                       deadline: float | None = None, rules=None):
    """rg の候補 `cand`（`{パス: {語の添字: 行}}`）を（根の順・Path の順）に並べ、検索対象になるファイルだけ `(パス, rel, is_derived, 当たった語の添字)` で返す。
    `want` があれば、その語に当たったファイルだけ。ファイルの中身は読まない。`deadline` があれば `_DEADLINE_CHECK_ENTRIES` 件ごとに確認し、超過で `GrepDeadlineExceeded`。
    """
    n = 0
    for root, is_derived in roots_spec:
        if not root.is_dir():
            continue
        rootr = root.resolve()
        prefix = str(root) + os.sep
        # 並びは `Path` の順と同じ（部品ごとの文字列の比較）。`Path` は開く順に 1 件ずつ作る。
        mine = sorted(((pth.split(os.sep), pth, hit) for pth, hit in cand.items()
                       if pth.startswith(prefix) and (want is None or want in hit)), key=lambda e: e[0])
        for _parts, pth, hit in mine:
            p = Path(pth)
            n += 1
            if deadline is not None and n % _DEADLINE_CHECK_ENTRIES == 0 and time.monotonic() > deadline:
                raise GrepDeadlineExceeded("grep 走査がデッドラインを超えました")
            rel = _resolve_entry(p, rootr, is_derived, der_rag, scope_paths, rules)
            if rel is not None:
                yield p, rel, is_derived, hit


def _walk_entries(roots_spec: list, der_rag, scope_paths, rules, deadline: float | None) -> list:
    """純 Python 走査と同じ順（根の順・Path の順）で、検索対象になるファイルを `(パス, rel, is_derived)` で集める。ファイルの中身は読まない（優先の並べ替え用）。"""
    out: list = []
    for root, is_derived in roots_spec:
        if deadline is not None and time.monotonic() > deadline:
            raise GrepDeadlineExceeded("grep 走査がデッドラインを超えました")
        if not root.is_dir():
            continue
        rootr = root.resolve()
        walked = []
        for i, p in enumerate(_walk_pruned(root)):
            if (deadline is not None and i > 0 and i % _DEADLINE_CHECK_ENTRIES == 0
                    and time.monotonic() > deadline):
                raise GrepDeadlineExceeded("grep 走査がデッドラインを超えました")
            walked.append(p)
        for p in sorted(walked):
            rel = _resolve_entry(p, rootr, is_derived, der_rag, scope_paths, rules)
            if rel is not None:
                out.append((p, rel, is_derived))
    return out


def _prioritized_entries(entries, roots_spec: list, der_rag, scope_paths, rules, deadline: float | None) -> list:
    """管理者の優先: 開く順を「優先の下 → それ以外」にする（それぞれの中は従来の順）。選抜は発見順の先頭なので、優先のヒットが先に埋まる。
    `entries` が None なら純 Python 走査と同じ順で集める。"""
    found = list(entries) if entries is not None else _walk_entries(roots_spec, der_rag, scope_paths, rules, deadline)
    return sorted(found, key=lambda e: 0 if rules.priority(e[1]) else 1)


class _Selection:
    """ヒットの選抜: 発見順の先頭 `heap_cap` 件（満杯になったら以後は採用しない）。
    OCR の当たりは本文とは別の枠（`ocr_cap` 件）に入れ、超えた分は `ocr_more` に数える（`OCR_MORE_COUNT_MAX` まで）。"""

    def __init__(self, max_hits: int, offset: int, ocr_cap: int = 0):
        self.heap: list[dict] = []
        self.max_hits = max_hits
        self.offset = max(0, offset)  # 負値は 0 扱い
        # `heap_cap`: offset 分だけ余分に選抜し、末尾で `[offset:offset+max_hits]` を切り出す。
        self.heap_cap = max_hits + self.offset
        self.ocr: list[dict] = []
        self.ocr_cap = ocr_cap
        self.ocr_more = 0
        self.ocr_phase = False  # OCR の平文を開いている間は本文の満杯で止めない

    def offer(self, hit: dict) -> None:
        if hit.get("source") == "ocr":
            if len(self.ocr) < self.ocr_cap:
                self.ocr.append(hit)
            else:
                self.ocr_more += 1
            return
        if self.max_hits > 0 and len(self.heap) < self.heap_cap:
            self.heap.append(hit)

    def closed(self) -> bool:
        """以後のヒットが採用され得ないか（選抜が満杯。OCR の平文の間は数える上限に達したか）。"""
        if self.ocr_phase:
            return self.ocr_more >= grep_ocr.OCR_MORE_COUNT_MAX
        return bool(self.heap) and len(self.heap) >= self.heap_cap


class _TermScan:
    """1 つの検索語の走査の文脈。開いたファイルの判定と走査が、期限・層・選抜・打切りの申告先をここから読む。"""

    def __init__(self, q: str, *, deadline: float | None, layer, classify_cache, truncated_docs, stats,
                 sel: _Selection, corpus_docs):
        self.q = q
        self.ql = q.lower()
        self.deadline = deadline
        self.layer = layer
        self.classify_cache = classify_cache
        self.truncated_docs = truncated_docs
        self.stats = stats
        self.sel = sel
        self.corpus_docs = corpus_docs

    def check_deadline(self) -> None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise GrepDeadlineExceeded("grep 走査がデッドラインを超えました")

    def count_unreadable(self) -> None:
        if self.stats is not None:
            self.stats["unreadable_files"] = self.stats.get("unreadable_files", 0) + 1


def _entry_verdict(p: Path, rel: str, is_derived: bool, ctx: _TermScan) -> tuple[bool, str | None] | None:
    """開く前の判定（読めるか・符号化・サイズ）。飛ばすなら None、通すなら `(is_code, encoding_caution)`。派生 MD は判定を省く。"""
    is_code = False
    encoding_caution = None  # 対象外にしない「一部が化けている」ヒットへの注意文
    if not is_derived:
        # `corpus_docs.classify_document` の判定を実行ゲートにする（拡張子の許可リストではなくこれが最終判定）。
        # 内容判定に必要なヘッダが読めない文書はこの 1 件だけ skip する。`_TEXT_EXT` 外の拡張子だけが、ここで先頭数 KB の内容判定（1 ファイル 1 回）を要する。`_safe_doc_path` と同じ判定式（`corpus_docs._classify_verdict_reachable`）を共有する。
        # `text_quality` を渡すと、文字コードを判別できない原本は grep からも除外される。「一部が化けている」（`encoding_partial`）は対象のまま、各ヒットへ注意文（`encoding_caution`）を付ける。
        verdict = ctx.corpus_docs.classify_file(p, rel, Path(rel).suffix.lower(), cache=ctx.classify_cache)
        if not ctx.corpus_docs._classify_verdict_reachable(verdict):
            if verdict.get("kind") == "unreadable":  # 内容判定に必要なヘッダを読めなかった＝探せていないファイル
                ctx.count_unreadable()
            return None
        if verdict.get("encoding_partial"):
            encoding_caution = ctx.corpus_docs._ENCODING_CAUTION["partial"]
        # 軽量テキスト枠と登録アナライザ対象（`kind=="code"`）は、台帳・グラフと同じ基準（`text_kind.MAX_BYTES`＝8MiB・`corpus_docs._text_oversize` と同じ判定式）でサイズ超過を grep からも除外する。
        # 黙って消さず `truncated_docs` へ伝える（ヒットが無い文書も含む）。登録拡張子コード・Office 派生 MD・`.md`/`.txt` は対象外。
        if (verdict["kind"] == "code"
                or verdict.get("doctype") in (text_kind.CODE_DOCTYPE_LABEL, text_kind.DOCUMENT_DOCTYPE_LABEL)):
            try:
                oversize = p.stat().st_size > text_kind.MAX_BYTES
            except OSError:
                oversize = False
            if oversize:
                if ctx.truncated_docs is not None and rel not in ctx.truncated_docs:
                    ctx.truncated_docs.append(rel)
                return None
        is_code = verdict["kind"] == "code"
    return is_code, encoding_caution


class _FileHits:
    """1 ファイルのヒットを選抜へ供する入れ物。同じ span の重複は直近の窓（`seen`）で除く。"""

    def __init__(self, p: Path, rel: str, encoding_caution: str | None, ctx: _TermScan, source: str | None = None):
        self.p = p
        self.rel = rel
        self.source = source
        self.out_ext = Path(rel).suffix.lower()  # doc_id（元ファイル）の拡張子で表示
        self.encoding_caution = encoding_caution
        self.ctx = ctx
        # `seen`（隣接ヒット窓の同一 span 重複排除）は `maxlen` 付き `deque` の小さな有界窓にする（重複は直近の窓どうしでしか起きないため、ヒット総数に比例させない）。
        self.seen: deque = deque(maxlen=_SEEN_RECENT_MAX)

    def add(self, hit_line: int, s: int, e: int, text: str, clipped: bool = False, char: int | None = None) -> None:
        key = (str(self.p), s, e)
        if key in self.seen:
            return
        self.seen.append(key)
        # 見つけ次第 top-K ヒープへ供する。`file_truncated` はファイルの走査を終えてから、ヒープに残っているこのファイル由来のエントリへ事後に付ける。
        hit = {
            "doc_id": self.rel,  # world root 相対パス
            "path": str(self.p),  # 内部用（物理パス）。API 露出は lens 層で除去。
            "ext": self.out_ext,
            "line": hit_line,
            "span": [s, e],
            "text": text,
            "match": self.ctx.q,
        }
        if self.encoding_caution:  # 一部が化けているファイルの目印
            hit["encoding_caution"] = self.encoding_caution
        if self.source:
            hit["source"] = self.source
        if clipped:
            hit["section_truncated"] = True
        if char is not None:
            hit["char"] = char  # 一致行の中の文字位置（0 始まり）。read_doc の start_char へそのまま渡せる
        self.ctx.sel.offer(hit)


def _numbered_lines(reader: _CappedStreamReader, enc: str, deadline: float | None):
    """読み取りの論理行を `(0 始まりの行の添字, 行)` で返す。`_DEADLINE_CHECK_LINES` 行ごとに期限を確認する。"""
    for line_i, t in enumerate(_logical_lines(reader, _GREP_FILE_CAP_BYTES, encoding=enc)):
        if (deadline is not None and line_i > 0 and line_i % _DEADLINE_CHECK_LINES == 0
                and time.monotonic() > deadline):
            raise GrepDeadlineExceeded("grep 走査がデッドラインを超えました")
        yield line_i, t


def _scan_md_lines(lines, reader: _CappedStreamReader, hits: _FileHits, ctx: _TermScan, match_headings: bool = True) -> None:
    """MD の行を見出しの節ごとに見て、当たりのある節を 1 件にして供する。保持するのは直近の見出しからの節（上限まで）と一致行の前後だけ。
    `match_headings` が偽なら見出しの行の一致は当たりにしない（OCR の平文の見出しは場所とハッシュ）。
    守ること: `_emit_md_section` は呼ばれた時点の節の状態を読む。選抜が満杯で抜けたら最終節を flush しない。"""
    section_start = 1
    section_has_hit = False
    section_hit_line = 0
    section_hit_char: int | None = None
    section_buf: list[str] = []
    section_buf_bytes = 0
    section_capped = False
    section_recent: deque = deque(maxlen=_HIT_CONTEXT_LINES + 1)  # 節内の直近の行（上限超えの節で一致行の前を復元する）
    hit_outside_buf = False  # 一致行が節の保持範囲（上限）より後ろにある
    hit_ctx: list[tuple[int, str]] = []  # 保持範囲の外の一致行の前後
    hit_after_left = 0

    def _emit_md_section(end_line: int) -> None:
        nonlocal section_has_hit
        if not section_has_hit:
            return
        if hit_outside_buf:
            # 保持範囲より後ろの一致行: 見出し行＋一致行の前後を、省略の印でつないで返す
            kept: list[tuple[int, str]] = []
            if section_buf and section_buf[0].lstrip().startswith("#"):
                kept.append((section_start, section_buf[0]))
            kept.extend(x for x in hit_ctx if not kept or x[0] > kept[0][0])
            text = _assemble_lines(kept, end_line)
            clipped_text = clip_hit_text(text, ctx.q, section_hit_line, _GREP_HIT_TEXT_MAX_BYTES)
            hits.add(section_hit_line, section_start, end_line, clipped_text, clipped=True, char=section_hit_char)
            section_has_hit = False
            return
        text = "\n".join(section_buf)
        if not section_capped:
            text = text.strip()
        clipped_text = clip_hit_text(text, ctx.q, section_hit_line, _GREP_HIT_TEXT_MAX_BYTES,
                                     span_start=section_start)
        hits.add(section_hit_line, section_start, end_line, clipped_text,
                 clipped=section_capped or clipped_text != text, char=section_hit_char)
        section_has_hit = False

    line_i = 0
    for i, t in lines:
        line_no = i + 1
        is_heading = t.lstrip().startswith("#")
        if is_heading:
            _emit_md_section(line_no - 1)
            section_start = line_no
            section_buf = []
            section_buf_bytes = 0
            section_capped = False
            section_recent.clear()
            hit_outside_buf = False
            hit_ctx = []
            hit_after_left = 0
        if not section_capped:
            sep = 1 if section_buf else 0
            section_buf.append(t)
            section_buf_bytes += sep + len(t.encode("utf-8"))
            if section_buf_bytes >= _GREP_HIT_TEXT_MAX_BYTES:
                section_capped = True
        section_recent.append((line_no, t))
        if hit_outside_buf and hit_after_left > 0:
            hit_ctx.append((line_no, t))
            hit_after_left -= 1
        if ctx.ql in t.lower() and not section_has_hit and (match_headings or not is_heading):
            section_has_hit = True
            section_hit_line = line_no
            section_hit_char = None if reader.last_line_windowed else _match_char(t, ctx.ql)
            if line_no - section_start >= len(section_buf):
                hit_outside_buf = True
                hit_ctx = list(section_recent)
                hit_after_left = _HIT_CONTEXT_LINES
        line_i = line_no
        # ヒープが満杯でこのファイルのヒットが採用され得ないなら、ファイル内で break する（最終節／未確定 pending 行の flush は行わない）。
        if ctx.sel.closed():
            return
    _emit_md_section(line_i)


def _scan_source_lines(lines, reader: _CappedStreamReader, hits: _FileHits, ctx: _TermScan) -> None:
    """ソースの行を見て、一致行ごとに前後 2 行の窓を供する。保持するのは直近 5 行だけ。
    守ること: 途中の窓の終わりは `h + 2`、末尾の flush の窓は `min(行数, h + 2)`。選抜が満杯で抜けたら flush しない。"""
    recent: deque = deque(maxlen=5)  # 直近 5 行（前後 2 行窓の復元に必要な最小限）
    pending: list[int] = []  # まだ確定していないヒット行（1-based）
    pending_char: dict[int, int] = {}  # ヒット行 → 行の中の文字位置
    line_i = 0
    for i, t in lines:
        line_no = i + 1
        recent.append((line_no, t))
        if ctx.ql in t.lower():
            pending.append(line_no)
            if not reader.last_line_windowed:
                pending_char[line_no] = _match_char(t, ctx.ql)
        while pending and pending[0] <= line_no - 2:
            h = pending.pop(0)
            s, e = max(1, h - 2), h + 2
            text = "\n".join(txt for (ln, txt) in recent if s <= ln <= e)
            clipped_text = clip_hit_text(text, ctx.q, h, _GREP_HIT_TEXT_MAX_BYTES, span_start=s)
            hits.add(h, s, e, clipped_text, clipped=clipped_text != text, char=pending_char.pop(h, None))
        line_i = line_no
        if ctx.sel.closed():
            return
    for h in pending:
        s, e = max(1, h - 2), min(line_i, h + 2)
        text = "\n".join(txt for (ln, txt) in recent if s <= ln <= e)
        clipped_text = clip_hit_text(text, ctx.q, h, _GREP_HIT_TEXT_MAX_BYTES, span_start=s)
        hits.add(h, s, e, clipped_text, clipped=clipped_text != text, char=pending_char.pop(h, None))


def _mark_truncated(reader: _CappedStreamReader, p: Path, rel: str, ctx: _TermScan) -> None:
    """走査を終えたファイルに探せていない範囲があれば、選抜に残るこのファイルのヒットと `truncated_docs` に印を付ける。"""
    # ファイル全体（cap まで）の走査を終えた時点で「探せていない範囲があるか」が確定する。
    # この 1 ファイル由来でヒープに残っているエントリ（`path` が一致するもの）にだけ `file_truncated` を付ける。打切りが無いヒットはキーを作らない。
    effective_truncated = reader.truncated or reader.line_overflowed
    if effective_truncated:
        p_str = str(p)
        for h in ctx.sel.heap + ctx.sel.ocr:
            if h["path"] == p_str:
                h["file_truncated"] = True
        if ctx.truncated_docs is not None and rel not in ctx.truncated_docs:
            ctx.truncated_docs.append(rel)


def _scan_entry(p: Path, rel: str, is_derived: bool, ctx: _TermScan) -> bool:
    """1 ファイルの判定（範囲・層・秘匿・サイズ）と走査。以後を開く必要がなければ True。
    ① 開く前の判定 ② 層 ③ 開く → 期限 → 符号化の判定 → 行の走査 ④ 打切りの印（走査を終えたときだけ）。
    守ること: 期限の確認は `open` の後・`finally` の内側。"""
    verdict = _entry_verdict(p, rel, is_derived, ctx)
    if verdict is None:
        return False
    is_code, encoding_caution = verdict
    # 層判定は `classify_document` の確定結果を使う。派生 MD（Office/画像）は常に docs 層。
    if not layer_mod.in_layer_code(is_code, ctx.layer):
        return False
    # ストリーミング走査: `_CappedStreamReader` が bounded chunk で読み、改行区切りの行を順に処理する。保持するのは現在の窓（MD は直近の見出し行とその行番号、ソースは前後 2 行の小窓）だけ。
    # 持続的な OSError はこの 1 件だけ skip して他の文書の検索を続ける（ここまでのヒットは残す）。
    try:
        f = p.open("rb")
    except OSError:
        ctx.count_unreadable()
        return False
    try:
        # ファイル読込直後（全文走査に入る前）の期限確認。
        ctx.check_deadline()
        # 派生ツリーは Sherpa 自身が UTF-8 で書いたものなので判定を省く。原本ツリーだけ実バイト列から符号化を判定する。
        try:
            enc = "utf-8" if is_derived else text_encoding.detect_fd(f.fileno())
        except OSError:
            ctx.count_unreadable()
            return False  # この 1 件だけ飛ばす
        reader = _CappedStreamReader(
            f, long_line_matcher=lambda b: ctx.ql in text_encoding.decode(b, enc).lower(),
            seam_bytes=4 * len(ctx.ql) + 8, encoding=enc)
        is_md = is_derived or p.suffix.lower() in _MD_EXT
        is_ocr = is_derived == grep_ocr.OCR_ROOT
        hits = _FileHits(p, rel, encoding_caution, ctx, "ocr" if is_ocr else None)
        try:
            lines = _numbered_lines(reader, enc, ctx.deadline)
            if is_md:
                _scan_md_lines(lines, reader, hits, ctx, match_headings=not is_ocr)
            else:
                _scan_source_lines(lines, reader, hits, ctx)
        except OSError:
            ctx.count_unreadable()
    finally:
        f.close()
    _mark_truncated(reader, p, rel, ctx)
    # ファイル境界の打切り点。以後のファイル・root を開かない。
    return ctx.sel.closed()


def _scan_tree(roots_spec: list, der_rag, scope_paths, rules, ctx: _TermScan) -> None:
    """純 Python 走査: `roots_spec` のフォルダ木を全量歩き、検索対象のファイルを Path の順に開く。選抜が満杯になったら以後を開かない。"""
    for root, is_derived in roots_spec:
        ctx.check_deadline()
        if not root.is_dir():
            continue
        rootr = root.resolve()
        walked = []
        for i, p in enumerate(_walk_pruned(root, ctx.stats)):
            if (ctx.deadline is not None and i > 0 and i % _DEADLINE_CHECK_ENTRIES == 0
                    and time.monotonic() > ctx.deadline):
                raise GrepDeadlineExceeded("grep 走査がデッドラインを超えました")
            walked.append(p)
        for p in sorted(walked):
            # 各エントリの処理（ファイル読込・全文走査を含む）ごとに期限を確認する。
            ctx.check_deadline()
            rel = _resolve_entry(p, rootr, is_derived, der_rag, scope_paths, rules)
            if rel is None:
                continue
            if _scan_entry(p, rel, is_derived, ctx):
                return  # ファイル境界の打切り点


def _scan_candidates(entries, ctx: _TermScan) -> None:
    """rg で絞った走査: 候補は発見順にそのまま開く（遅延列挙・満杯で打ち切り）。"""
    for p, rel, is_derived in entries:
        ctx.check_deadline()
        if ctx.sel.closed():
            break
        if _scan_entry(p, rel, is_derived, ctx):
            break


def _search_term(q: str, *, roots_spec: list, der_rag, entries, classify_cache, max_hits: int,
                 scope_paths, deadline: float | None, layer, truncated_docs, offset: int, stats,
                 partial_on_deadline: bool = False, rules=None, ocr_spec: list = (), ocr_entries=None):
    """1 つの検索語 `q` のヒットを選抜して返す（`grep_search` の本体）。
    `entries` が None なら `roots_spec` のフォルダ木を全量歩く（純 Python 走査）。反復可能なら候補ファイル `(パス, rel, is_derived)` だけを開く（rg で絞った走査）。
    どちらも、開いたファイルは同じ判定・同じ整形を通す。
    ① 本文の当たりを選ぶ ② 最初のページだけ、OCR の平文（`ocr_spec`・`ocr_entries`）の当たりを別の枠で選ぶ（本文の満杯では止めない・期限切れは OCR の分だけ止める）
    ③ 本文の当たりの後ろに OCR の当たりを並べる（枠を超えた数は `stats["ocr_more_hits"]`）。
    """
    from . import corpus_docs  # 遅延 import（循環回避）

    sel = _Selection(max_hits, offset, grep_ocr.quota(max_hits) if ocr_spec and offset <= 0 else 0)
    ctx = _TermScan(q, deadline=deadline, layer=layer, classify_cache=classify_cache, truncated_docs=truncated_docs,
                    stats=stats, sel=sel, corpus_docs=corpus_docs)
    try:
        if entries is None:
            _scan_tree(roots_spec, der_rag, scope_paths, rules, ctx)
        elif sel.heap_cap > 0:
            _scan_candidates(entries, ctx)
        ctx.check_deadline()
    except GrepDeadlineExceeded:
        if not (partial_on_deadline and stats is not None):
            raise
        stats["deadline_exceeded"] = True  # 期限までに選抜できたヒットだけを返す
    if sel.ocr_cap > 0 and not (stats or {}).get("deadline_exceeded"):
        _scan_ocr(sel, ctx, ocr_spec, ocr_entries, der_rag, scope_paths, rules, stats)
    if stats is not None and sel.ocr_more:
        stats["ocr_more_hits"] = stats.get("ocr_more_hits", 0) + sel.ocr_more
    # ページング: 後ろ `max_hits` 件を返す（offset=0 なら結果は不変）。
    return sel.heap[sel.offset:sel.offset + max_hits] + sel.ocr


def _scan_ocr(sel: _Selection, ctx: _TermScan, ocr_spec, ocr_entries, der_rag, scope_paths, rules, stats) -> None:
    """OCR の平文の当たりを別の枠で選ぶ。期限を超えたら、それまでの当たりで止め `stats["ocr_partial"]` を立てる（本文の結果は巻き込まない）。"""
    sel.ocr_phase = True
    try:
        if ocr_entries is None:
            _scan_tree(list(ocr_spec), der_rag, scope_paths, rules, ctx)
        else:
            _scan_candidates(ocr_entries, ctx)
    except GrepDeadlineExceeded:
        if stats is not None:
            stats["ocr_partial"] = True


def _term_entries(cand, spec: list, der_rag, scope_paths, want, deadline, rules):
    """候補 `cand` のうち根 `spec` の下で検索対象になるファイル `(パス, rel, is_derived)`。`cand` が None なら None（全量を歩く）。"""
    if cand is None:
        mine = None
    else:
        mine = ((p, rel, d) for p, rel, d, _h in _candidate_entries(cand, spec, der_rag, scope_paths, want, deadline, rules))
    if rules.priority_paths:
        mine = _prioritized_entries(mine, spec, der_rag, scope_paths, rules, deadline)
    return mine


def _grep_terms(terms: list, world: str, roots, max_hits: int, scope_paths, deadline, layer, truncated_docs,
                offset: int, stats, engine: str, partial_on_deadline: bool = False, ocr: bool = False) -> dict:
    """`terms`（前後の空白を除いた空でない語）ごとのヒットを `{語: ヒット列}` で返す。`grep_search` の入口。
    ① 範囲の根（roots_spec）を決める ② 候補のファイルを rg の 1 回の走査で集める（rg が無い・失敗したら `rg_search.RgUnavailable`）
    ③ 語ごとに `_search_term` でヒットを選抜する ④ OCR の当たりに画像の場所などの印を付ける。
    """
    from . import path_rules, rg_search, scope, search_cache  # 遅延 import（循環回避）

    def _check_deadline() -> float | None:
        """期限を確認し、超過なら送出する。期限ありのときは残り秒数を返す（rg の走査の制限時間に使う）。"""
        if deadline is None:
            return None
        now = time.monotonic()
        if now > deadline:
            raise GrepDeadlineExceeded("grep 走査がデッドラインを超えました")
        return deadline - now

    if not valid_world(world):
        return {t: [] for t in terms}
    roots_spec, _wd, der_rag = _prepare_roots(world, roots, ocr=ocr)
    body_spec = [(r, d) for r, d in roots_spec if d != grep_ocr.OCR_ROOT]
    ocr_spec = [(r, d) for r, d in roots_spec if d == grep_ocr.OCR_ROOT]
    use_cache = roots is None
    # 管理者の優先・除外（`path_rules`）。根を明示した呼び出しは資料フォルダの外のため対象外。「範囲の外でも読む」は範囲に足す
    rules = path_rules.rules_for(world) if roots is None else path_rules.EMPTY
    if roots is not None and scope_paths is None:  # 根の明示（個人ワークスペース等）は共有資料の範囲の対象外＝根の全体
        scope_paths = scope.ALL
    scope_paths = rules.extend_scope(scope_paths)
    if scope.is_none(scope_paths):  # 未選択は共有資料を一切読まない
        return {t: [] for t in terms}
    classify_cache = search_cache.ClassifyCache(world) if use_cache else None
    partial = partial_on_deadline and stats is not None
    out: dict = {}
    try:
        cand = None
        if engine != "python" and roots_spec and all(rg_search.usable_query(t) for t in terms):
            if rg_search.find_rg() is None:
                raise rg_search.RgUnavailable("rg が見つかりません（grep には rg が要ります）")
            budget = rg_search.Budget(_check_deadline())
            cand = _discover_candidates(terms, roots_spec, world, cacheable=use_cache, offset=max(0, offset),
                                        budget=budget, deadline=deadline, stats=stats, scope_paths=scope_paths)
        for i, t in enumerate(terms):
            want = None if len(terms) == 1 else i
            out[t] = _search_term(t, roots_spec=body_spec, der_rag=der_rag,
                                  entries=_term_entries(cand, body_spec, der_rag, scope_paths, want, deadline, rules),
                                  classify_cache=classify_cache, max_hits=max_hits, scope_paths=scope_paths,
                                  deadline=deadline, layer=layer, truncated_docs=truncated_docs,
                                  offset=offset, stats=stats, partial_on_deadline=partial, rules=rules, ocr_spec=ocr_spec,
                                  ocr_entries=_term_entries(cand, ocr_spec, der_rag, scope_paths, want, deadline, rules))
            grep_ocr.annotate(out[t], world)
        return out
    except GrepDeadlineExceeded:
        if not partial:
            raise
        stats["deadline_exceeded"] = True
        return {t: out.get(t, []) for t in terms}
    finally:
        if classify_cache is not None:
            classify_cache.flush()


def grep_search(query: str, world: str = "v1", roots=None, max_hits: int = 50,
                scope_paths=None, deadline: float | None = None, layer=None,
                truncated_docs: list | None = None, offset: int = 0, stats: dict | None = None, *,
                engine: str = "auto", partial_on_deadline: bool = False, ocr: bool = False):
    """`query` を含む行を world のフォルダ木から探し、根拠つきヒットを返す（read-only）。
    各ヒット: `{doc_id(=rel_path), path(内部用・API 非露出), ext, line, span:[start,end], text, match}`。
    MD は該当見出し節を `text`/`span`、ソースは該当行＋前後数行。同一 (doc, 節) は 1 件に集約する。
    `scope_paths`: `scope.ALL`（全体）か、フォルダ prefix の list（その範囲の文書だけ読む）。空・省略は未選択で何も読まない（根を明示した呼び出しは省略で根の全体）。

    走査の仕組み: 候補のファイルは ripgrep（`rg_search`）が絞り、選ばれたファイルだけを開いて下の整形（節・前後行・秘匿・上限）を通す。
    rg が見つからない・失敗したときは `rg_search.RgUnavailable`（rg は必須の道具）。`engine="python"` は純 Python 走査を強制する。
    `roots` 明示指定でない呼び出しは、候補の一覧とファイル分類の結果を派生側のディスクキャッシュ（`search_cache`）に置き、`offset` 付きの呼び出しは候補の一覧を再利用する。

    ヒットの選抜: 発見順の先頭 `max_hits` 件。`offset` 対応のため選抜数は `heap_cap`（=`max_hits+offset`）。
    選抜が満杯になった時点で以後のヒットは採用され得ないため、ファイル内とファイル境界の 2 点で走査を早期終了する（早期終了した最終節／未確定の pending 行は flush しないが、選抜結果は変わらない）。

    打切りの申告（読み込みが `_GREP_FILE_CAP_BYTES` に達し、cap より後ろは検索できていない可能性）:
    - ヒット元が打ち切られていたら、そのヒットにだけ `file_truncated: True` を付ける（通常のヒットにはキーを作らない）。
    - `truncated_docs`（省略可）にリストを渡すと、打ち切られた文書の `doc_id` を重複なく追記する（ヒット 0 件の文書も載る）。早期終了したファイル以降の打切りは報告されない。rg の走査では、開いたファイル（候補）だけが対象になる。

    `stats`（省略可）に dict を渡すと、開けない・読み取り中にエラーになって飛ばしたファイルの件数を `stats["unreadable_files"]` へ加える（名前は残さない）。
    節・窓の本文を `_GREP_HIT_TEXT_MAX_BYTES` で切ったヒットには `section_truncated: True` を付ける（通常のヒットにはキーを作らない）。

    軽量テキスト枠（`ingest.text_kind`＝未登録拡張子のテキスト）は、台帳/ES と同じ基準（`text_kind.MAX_BYTES`＝8MiB）でサイズ超過を丸ごと対象外にし、`truncated_docs` へ載せる。

    `layer`（`"docs"|"code"|"both"`・既定 `None`＝`"both"`）: 探す対象。`classify_document` の確定結果（`layer_mod.in_layer_code`）に一致しない文書は読まない。

    `deadline`（`time.monotonic()` 系の絶対期限・既定 None＝無期限）: 関数の開始直後・ルートごとの走査開始時・ツリー列挙中（ソートの前・`_DEADLINE_CHECK_ENTRIES` 件ごと）・
    各エントリの処理直前・ファイル読込直後・行走査ループ内（`_DEADLINE_CHECK_LINES` 行ごと）・各 `return` の直前で確認し、超過で `GrepDeadlineExceeded` を送出する（部分結果は返さない）。rg の走査中の超過も同じ例外にする。

    `partial_on_deadline`（既定 False）: 真で `stats` も渡されたときは、期限切れで例外を送出せず、期限までに選抜できたヒットを返して `stats["deadline_exceeded"] = True` を立てる（呼び出し元が打ち切りを申告する）。既定は従来どおり `GrepDeadlineExceeded`。

    `offset`（既定 0）: 上位 `offset + max_hits` 件を選抜し、`[offset:offset+max_hits]` を返す。

    `ocr`（既定 False）: 真なら OCR の平文の木も歩く。OCR の当たりは `source: "ocr"` と `ocr`（画像 ID・場所・原画像の開き方）を持ち、
    最初のページ（`offset` 0）だけ、本文の当たりの後ろに本文とは別の枠（`grep_ocr.quota`）まで並ぶ。枠を超えた数は `stats["ocr_more_hits"]`。
    設計: docs/design/rag.md「読み取り部品の道具」
    """
    if deadline is not None and time.monotonic() > deadline:
        if not (partial_on_deadline and stats is not None):
            raise GrepDeadlineExceeded("grep 走査がデッドラインを超えました")
        stats["deadline_exceeded"] = True
        return []
    q = (query or "").strip()
    if not q:
        return []
    return _grep_terms([q], world, roots, max_hits, scope_paths, deadline, layer, truncated_docs, offset, stats,
                       engine, partial_on_deadline, ocr)[q]
