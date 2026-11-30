"""③ 見直しの機械の確かめ: 下調べの根拠（「パス:行」）が、このターンで読んでよい範囲に実在するかを確かめる。
書き込みはしない。パスの解決は資料の解決（`documents.resolve`・`world_graph.resolve_path`・`citations.normalize_doc_ref`）と
出典の確かめ（`citations._verify_one`＝秘匿・除外・範囲）を使う。ファイル名だけの根拠は範囲の名前の索引（`citations._name_index`）で 1 件に決まるときだけ解く。
行は道具と同じ論理行（`grep_tool._logical_lines`）で数える。個人ファイルの根拠（`personal_tools.is_personal_ref`）は、このターンで開いてよい名前だけを残す。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

from ... import documents, grep_tool, text_encoding, worlds
from ...ingest.world_graph import resolve_path, valid_rel_parts
from ...parts.read import personal
from . import citations, personal_tools
from .sandbox import _derived_read_roots, _direct_read_roots

# 根拠 1 件の確かめの結果（固定語彙）: 実在する／行は未確認（ファイルは実在するが行を確かめられない）／実在しない。
REF_OK = "ok"
REF_UNVERIFIABLE = "unverifiable"
REF_MISSING = "missing"

# 行数を数えるときに 1 ファイルで読む上限・1 ターンで読む合計の上限（超えた先の行番号は「確かめられない」）。
LINE_SCAN_MAX_BYTES = 4 * 1024 * 1024
LINE_SCAN_BUDGET_BYTES = 64 * 1024 * 1024
_BINARY_SNIFF_BYTES = 4096

_QUOTES = "`'\"“”‘’"
# `パス#L10`・`パス#L10-L20`（`パス:10`・`パス:10-20` は `citations._LINE_SUFFIX_RE`）。
_HASH_LINE_RE = re.compile(r"#L(\d+)(?:-L?(\d+))?\s*$")
# 形が崩れた文の中の「パス:行」の候補（個人ファイルの印・空白と区切りの記号を含まない並び＋行の指定）。
_TEXT_REF_RE = re.compile("(?:" + re.escape(personal.ID_PREFIX) + ")"
                          + r"?[^\s:：、。，．；「」『』（）()\[\]【】<>\"'`]+(?::\d+(?:-\d+)?|#L\d+(?:-L?\d+)?)")
# 位置（シート・セル・ページ）を書き足せる原本の拡張子（`表.xlsx Sheet1!B3`・`仕様.pdf p.3` のパスの終わり）と、拡張子の直後の名前の続き。
_POSITION_DOC_EXT_RE = re.compile(
    r"\.(?:" + "|".join(sorted((e[1:] for e in citations._POSITION_SKIP_EXT), key=len, reverse=True)) + r")",
    re.IGNORECASE)
_NAME_CONTINUES_RE = re.compile(r"[A-Za-z0-9_.]")
TEXT_REF_REPLACEMENT = "［実在しない根拠］"
LINE_UNCHECKED_MARK = "［行は未確認］"


def split_ref(ref: str) -> tuple[str, list[int]]:
    """根拠の文字列 → (パス, 行番号の一覧)。行の指定が無ければ行番号は空。"""
    s = ref.strip().strip(_QUOTES).strip()
    s = citations._TRAILING_PAREN_RE.sub("", s).strip().strip(_QUOTES).strip()
    m = _HASH_LINE_RE.search(s)
    if m is None:
        m = citations._LINE_SUFFIX_RE.search(s)
    if m is None:
        return s, []
    return s[:m.start()].strip().strip(_QUOTES).strip(), [int(n) for n in re.findall(r"\d+", m.group(0))]


class EvidenceChecker:
    """1 ターン分の根拠の確かめ。読み取りの根・拒否の一覧・範囲はターンの準備の値を使い、行数はファイルごとに使い回す。
    破ると事故: 読み取りの根の外・`..`・経路上の symlink・拒否の一覧・秘匿・除外・範囲の外・同じ名前が 2 件以上のファイル名は「実在しない」にする。"""

    def __init__(self, world: str, scope_paths, read_roots, deny_paths, layer=None, personal_files=None):
        self.world = world
        self.scope_paths = scope_paths
        self.layer = layer
        self.personal_files = frozenset(personal_files or ())
        self._names: dict[str, list[str]] | None = None
        self.roots = [Path(r) for r in (read_roots or _direct_read_roots(world))]
        self.derived = {Path(r) for r in _derived_read_roots(world)}
        # 絶対パスを比べる根の字面（解決済みの根と、プロンプトが示す解決前の資料フォルダ・派生の置き場）→ 解決済みの根。
        self.aliases = [(PurePosixPath(r), r) for r in self.roots]
        for fn in (worlds.world_dir, worlds.derived_md_dir, worlds.derived_rag_dir, worlds.archives_dir):
            try:
                raw = fn(world)
                if not raw:
                    continue
                res = Path(raw).resolve()
            except OSError:
                continue
            alias = PurePosixPath(os.path.abspath(raw))
            if res in self.roots and (alias, res) not in self.aliases:
                self.aliases.append((alias, res))
        self.deny = {str(Path(p)) for p in deny_paths or ()}
        self._lines: dict[str, tuple[int | None, bool]] = {}
        self._docs: dict[str, bool] = {}
        self._budget = LINE_SCAN_BUDGET_BYTES

    def _denied(self, path: Path) -> bool:
        return any(str(p) in self.deny for p in (path, *path.parents))

    def _doc_ok(self, doc: str | None) -> bool:
        if not doc:
            return False
        if doc not in self._docs:
            self._docs[doc] = citations._verify_one(doc, self.world, self.scope_paths) == doc
        return self._docs[doc]

    def _in_root(self, root: Path, rel: str) -> tuple[Path | None, str | None]:
        """読み取りの根 `root` の中の `rel` → (読むファイル, doc_id)。派生の置き場は派生の接尾辞を落とした原本の doc_id にする。"""
        found = resolve_path(root, rel)
        if found is None:
            return None, None
        if root in self.derived:
            return found, citations.normalize_doc_ref(str(found), self.world)
        return found, rel

    def target(self, path_s: str) -> Path | None:
        """根拠のパス → 読むファイル。読んでよい範囲に実在しなければ None。"""
        s = path_s.replace("\\", "/")
        if not s or "\x00" in s:
            return None
        found, doc = None, None
        if s.startswith("/"):
            p = PurePosixPath(s)
            if ".." in p.parts:
                return None
            for alias, root in self.aliases:
                try:
                    rel = str(p.relative_to(alias))
                except ValueError:
                    continue
                found, doc = self._in_root(root, rel)
                if found is not None:
                    break
        else:
            while s.startswith("./"):
                s = s[2:]
            if valid_rel_parts(s) is None:
                return None
            found = documents.resolve(s, self.world)
            doc = s if found is not None else None
            if found is None:
                for root in self.roots:
                    if root in self.derived:
                        found, doc = self._in_root(root, s)
                        if found is not None:
                            break
            if found is None and "/" not in s:
                found, doc = self._by_name(s)
        if found is None or self._denied(found) or not self._doc_ok(doc):
            return None
        return found

    def _by_name(self, name: str) -> tuple[Path | None, str | None]:
        """ファイル名だけの根拠 → 範囲の中で同じ名前が 1 件に決まるときだけ、その資料（索引はターンに 1 回だけ作る）。"""
        if self._names is None:
            self._names = citations._name_index(self.world, self.scope_paths, self.layer)
        hits = self._names.get(name, [])
        if len(hits) != 1:
            return None, None
        found = documents.resolve(hits[0], self.world)
        return (found, hits[0]) if found is not None else (None, None)

    def _line_total(self, path: Path) -> tuple[int | None, bool]:
        """ファイルの論理行数（道具と同じ `str.splitlines()` の数え方）と、最後まで数えたか。テキストでなければ (None, True)。
        上限で止めた・長すぎる行を切ったら (数えた行数, False)。"""
        key = str(path)
        if key in self._lines:
            return self._lines[key]
        if self._budget <= 0:
            return 0, False
        try:
            with open(path, "rb") as f:
                if b"\x00" in os.pread(f.fileno(), _BINARY_SNIFF_BYTES, 0):
                    self._lines[key] = (None, True)
                    return self._lines[key]
                if any(path.is_relative_to(r) for r in self.derived):
                    enc = "utf-8"
                else:
                    # 符号化の判定で読む量も 1 ターンの上限に数える（足りなければ読まずに未確認）
                    detect = min(os.fstat(f.fileno()).st_size, text_encoding.DETECT_CAP_BYTES)
                    if detect > self._budget:
                        return 0, False
                    self._budget -= detect
                    enc = text_encoding.detect_fd(f.fileno())
                cap = min(LINE_SCAN_MAX_BYTES, self._budget)
                reader = grep_tool._CappedStreamReader(f, encoding=enc)
                count = sum(1 for _ in grep_tool._logical_lines(reader, cap, encoding=enc))
        except OSError:
            self._lines[key] = (0, False)
            return self._lines[key]
        self._budget -= min(reader.total_read, cap)
        self._lines[key] = (count, not reader.truncated and not reader.line_overflowed)
        return self._lines[key]

    def _personal(self, ref: str) -> str:
        """個人ファイルの根拠: このターンで開いてよい名前なら行は未確認、それ以外は実在しない。"""
        path_s, _nums = split_ref(ref.strip().strip(_QUOTES).strip()[len(personal.ID_PREFIX):])
        return REF_UNVERIFIABLE if path_s in self.personal_files else REF_MISSING

    def _position_doc(self, ref: str) -> Path | None:
        """位置を書き足せる原本（Office・PDF など）の拡張子で終わる先頭の部分をパスとして解く。
        破ると事故: 拡張子の直後が名前の続き、または拡張子より後ろに `/`・`\\` があるものは位置つきの原本の根拠と認めない。"""
        s = ref.strip().strip(_QUOTES).strip()
        for m in _POSITION_DOC_EXT_RE.finditer(s):
            rest = s[m.end():]
            if _NAME_CONTINUES_RE.match(rest) or "/" in rest or "\\" in rest:
                continue
            found = self.target(s[:m.end()].strip(_QUOTES))
            if found is not None:
                return found
        return None

    def check(self, ref: str) -> str:
        """根拠 1 件を確かめる。テキストでない原本はパスの実在だけを見る。"""
        if personal_tools.is_personal_ref(ref):
            return self._personal(ref)
        path_s, nums = split_ref(ref)
        found = self.target(path_s)
        if found is None:
            return REF_OK if self._position_doc(ref) is not None else REF_MISSING
        if found.suffix.lower() in citations._POSITION_SKIP_EXT:
            return REF_OK
        if not nums:
            total, _complete = self._line_total(found)
            return REF_OK if total is None else REF_UNVERIFIABLE
        if min(nums) < 1:
            return REF_MISSING
        total, complete = self._line_total(found)
        if total is None or max(nums) <= total:
            return REF_OK
        return REF_MISSING if complete else REF_UNVERIFIABLE

    def scrub_text(self, text: str) -> tuple[str, int]:
        """形が崩れた文の中の「パス:行」のうち実在しないものを置き換える。戻り値は (置き換えた文, 置き換えた数)。"""
        removed = 0

        def _sub(m: re.Match) -> str:
            nonlocal removed
            path_s, _nums = split_ref(m.group(0))
            if (not personal_tools.is_personal_ref(path_s) and "/" not in path_s
                    and not citations._EXT_END_RE.search(path_s)):
                return m.group(0)
            if self.check(m.group(0)) != REF_MISSING:
                return m.group(0)
            removed += 1
            return TEXT_REF_REPLACEMENT

        return _TEXT_REF_RE.sub(_sub, text), removed


def checker_for(ctx, st) -> EvidenceChecker:
    """このターンの読み取りの根（直読みの根。直読みを使わないターンは資料フォルダの根と派生の置き場）・拒否の一覧・範囲・
    開いてよい個人ファイルで作る。拒否は直読みの秘匿・範囲・除外の一覧だけ（資料の範囲・秘匿・除外は `_verify_one` でも確かめる）。"""
    return EvidenceChecker(ctx.world, st.sp, st._direct_roots or None, st._sensitive_deny or [], layer=st._layer,
                           personal_files=st._personal.files)

