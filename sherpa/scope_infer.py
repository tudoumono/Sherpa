"""安全なファイル走査（`safe_files`）。
設計: docs/design/scope.md「鏡モデルの核」
"""
from __future__ import annotations

import contextlib
import contextvars
import os
import stat as stat_mod
import time
from dataclasses import dataclass, field
from pathlib import Path

from .ingest import text_kind


class ScopeWalkDeadlineExceeded(Exception):
    """`safe_files(deadline=...)` が走査中に期限を超えたことを示す。"""


USER_OP_WALK_SECONDS = 10.0  # 利用者の操作の中で、台帳が使えず資料フォルダを歩くときに許す秒数


def user_op_deadline() -> float:
    """利用者の操作の中の走査に付ける期限（`time.monotonic()` 系の絶対時刻）。"""
    return time.monotonic() + USER_OP_WALK_SECONDS


_DEADLINE_CHECK_ENTRIES = 256  # ディレクトリ内エントリ処理中に期限を再確認する間隔


def rel_scope_meta(rel: str) -> dict:
    """rel_path（POSIX・world root 相対）→ 検索スコープのメタ（top_scope=世代／phase=第2階層／category=第3階層）。
    root 直下ファイルは全て None。
    """
    dirs = rel.split("/")[:-1]
    return {"top_scope": dirs[0] if len(dirs) > 0 else None,
            "phase": dirs[1] if len(dirs) > 1 else None,
            "category": dirs[2] if len(dirs) > 2 else None}


def ancestor_scopes(rel: str) -> list:
    """rel_path → 祖先フォルダ prefix 群（例 `第2期/02_設計/x.md`→`["第2期","第2期/02_設計"]`）。root 直下は `[]`。"""
    parts = rel.split("/")[:-1]
    return ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]


def _lstat_kind(p: Path) -> str | None:
    """`os.lstat()` で種別（"symlink"/"dir"/"file"/None）を返す。`OSError` は呼び出し元へ伝播させる。"""
    st = os.lstat(p)
    if stat_mod.S_ISLNK(st.st_mode):
        return "symlink"
    if stat_mod.S_ISDIR(st.st_mode):
        return "dir"
    if stat_mod.S_ISREG(st.st_mode):
        return "file"
    return None


def _still_plain_files(root: Path, listed, skip=None, *, strict: bool = False) -> list:
    """使い回す列挙の各ファイルが、今も root の中の通常ファイルで、途中の階層も symlink でないものだけを返す。
    strict なら読めない（lstat できない）ものは OSError を送出する。"""
    out: list = []

    def _skip(key: str) -> None:
        if skip is not None:
            skip(key)
    dir_ok: dict = {"": True}

    def _dir_plain(rel_dir: str) -> bool:
        if rel_dir not in dir_ok:
            parent = rel_dir.rpartition("/")[0]
            try:
                dir_ok[rel_dir] = _dir_plain(parent) and _lstat_kind(root / rel_dir) == "dir"
            except OSError:
                if strict:
                    raise
                dir_ok[rel_dir] = False
        return dir_ok[rel_dir]

    for path, rel in listed:
        try:
            kind = _lstat_kind(root / rel)
        except OSError:
            if strict:
                raise
            _skip("unreadable_file")
            continue
        if kind != "file" or not _dir_plain(rel.rpartition("/")[0]):
            _skip("symlink" if kind == "symlink" else "unreadable_file")
            continue
        out.append((path, rel))
    return out


VCS_DIR_NAMES = frozenset({".svn", ".git", ".hg", ".bzr", "CVS"})  # 版管理の記録のフォルダ（取り込みの対象外）


def is_vcs_dir_name(name: str) -> bool:
    """フォルダ名が版管理の記録（`.svn`/`.git`/`.hg`/`.bzr`/`CVS`）そのものか（大文字小文字を区別し、名前の完全一致だけ）。
    設計: docs/03-鏡モデル.md「取り込みの対象外」。原本の木を歩く入口は、このフォルダに入らない。
    """
    return name in VCS_DIR_NAMES


WALK_SKIPPED_KEYS = ("symlink", "unreadable_dir", "unreadable_file", "outside_root")


def _note_unreadable(out: list | None, root, at, err) -> None:
    """読み切れなかったフォルダ `at` の rel を `out` に足す（同じフォルダは 1 回・途中で消えたものは足さない）。"""
    if out is None or at is None or isinstance(err, (FileNotFoundError, NotADirectoryError)):
        return
    rel = Path(at).relative_to(root).as_posix()
    if rel not in out:
        out.append(rel)


def safe_files(root, *, strict: bool = False, deadline: float | None = None, also=None,
               skipped: dict | None = None, unreadable: list | None = None):
    """`root` 配下の実ファイルを列挙する（symlink の file/dir は辿らない・root 外へ出ない）。要素は `(resolved_path, rel_posix)`。

    - `also`: 第2の root（アーカイブ展開先）も同じ規律で列挙して連結する（1 段のみ）。存在しなければ何も足さない。
    - `strict=False`: 権限エラー・消失などの `OSError` は該当箇所だけ skip する。`strict=True`: 同じ `OSError` を re-raise する（「見えなかった」を「無かった」にしない経路向け）。
    - `deadline`: `time.monotonic()` 系の絶対期限。開始時・ディレクトリごと・エントリ列挙中・後処理完了時に確認し、
      超過で `ScopeWalkDeadlineExceeded` を送出する（部分結果は返さない）。1 回のシステムコール自体がブロックする場合は打ち切れない。
    - `skipped`: 渡すと、走査で数えられなかったものの件数を `WALK_SKIPPED_KEYS` ごとに足す（`symlink`＝辿らなかったシンボリックリンク／
      `unreadable_dir`＝列挙できなかったフォルダ／`unreadable_file`＝種別・実体を取れなかったエントリ／`outside_root`＝root の外へ出る実体）。
      列挙の結果は変えない。名前は持たない（件数のみ）。`unreadable`: 渡すと、読み切れなかったフォルダの rel（root は `.`）を足す（途中で消えたものは足さない）。
    - `walk_reuse_scope()` の中で `reuse_walk()` が済んでいれば、同じ root の走査は歩かずその列挙を返す（`deadline` を渡す呼び出しは対象外）。
    """
    # `also` が実在するときだけ連結する（無ければ単一 root の走査のまま）。
    if also is not None and Path(also).is_dir():
        yield from safe_files(root, strict=strict, deadline=deadline, skipped=skipped, unreadable=unreadable)
        yield from safe_files(also, strict=strict, deadline=deadline, skipped=skipped, unreadable=unreadable)
        return
    def _skip(key: str, n: int = 1, at=None, err=None) -> None:
        if skipped is not None:
            skipped[key] = skipped.get(key, 0) + n
        _note_unreadable(unreadable, root, at, err)

    reuse = _walk_reuse.get()
    if reuse is not None and reuse.snapshot is not None and deadline is None:
        listed = reuse.snapshot.files_for(root, strict=strict, skip=_skip)
        if listed is not None:
            for key, n in reuse.snapshot.skipped.items():
                _skip(key, n)
            (unreadable if unreadable is not None else []).extend(reuse.snapshot.unreadable)
            yield from listed
            return

    root = Path(root)
    if deadline is not None and time.monotonic() > deadline:
        raise ScopeWalkDeadlineExceeded("scope 走査がデッドラインを超えました")
    try:
        root_kind = _lstat_kind(root)
    except OSError as e:
        if strict:
            raise
        _skip("unreadable_dir", at=root, err=e)
        return
    if root_kind != "dir":  # root 自体が symlink/非ディレクトリなら走査しない
        return
    rootr = root.resolve()
    stack = [root]
    while stack:
        if deadline is not None and time.monotonic() > deadline:
            raise ScopeWalkDeadlineExceeded("scope 走査がデッドラインを超えました")
        current_dir = stack.pop()
        try:
            # ソート前の列挙段階で `_DEADLINE_CHECK_ENTRIES` 件ごとに期限を確認する。
            raw_entries: list[Path] = []
            with os.scandir(current_dir) as it:
                for i, entry in enumerate(it):
                    if (deadline is not None and i > 0
                            and i % _DEADLINE_CHECK_ENTRIES == 0
                            and time.monotonic() > deadline):
                        raise ScopeWalkDeadlineExceeded("scope 走査がデッドラインを超えました")
                    raw_entries.append(Path(entry.path))
            # 列挙完了時にも期限を確認する。
            if deadline is not None and time.monotonic() > deadline:
                raise ScopeWalkDeadlineExceeded("scope 走査がデッドラインを超えました")
            entries = sorted(raw_entries)
        except OSError as e:
            if strict:
                raise
            _skip("unreadable_dir", at=current_dir, err=e)
            continue
        for i, p in enumerate(entries):
            if (deadline is not None and i > 0
                    and i % _DEADLINE_CHECK_ENTRIES == 0
                    and time.monotonic() > deadline):
                raise ScopeWalkDeadlineExceeded("scope 走査がデッドラインを超えました")
            try:
                kind = _lstat_kind(p)
            except OSError as e:
                if strict:
                    raise
                _skip("unreadable_file", at=current_dir, err=e)
                continue
            if kind == "symlink":  # symlink は file/dir とも辿らない
                _skip("symlink")
                continue
            if kind == "dir":
                if not is_vcs_dir_name(p.name):
                    stack.append(p)
            elif kind == "file":
                if text_kind.is_noise(p.name, p.suffix.lower()):  # ロックファイル・一時ファイルは数えない（開いた・閉じたで署名を変えない）
                    continue
                try:
                    rp = p.resolve()
                except OSError as e:
                    if strict:
                        raise
                    _skip("unreadable_file", at=current_dir, err=e)
                    continue
                if rp.is_relative_to(rootr):  # root 外への脱出を拒否
                    yield rp, p.relative_to(root).as_posix()
                else:
                    _skip("outside_root")
        # 後処理完了時にも期限を確認する。
        if deadline is not None and time.monotonic() > deadline:
            raise ScopeWalkDeadlineExceeded("scope 走査がデッドラインを超えました")


@dataclass
class WalkSnapshot:
    """1 回の取り込みの中で共有する、登録フォルダ本体の `safe_files(root)`（非 strict）の列挙結果。

    `files`＝`(resolved_path, rel_posix)` の列（`safe_files` の出力と同じ並び）。`complete`＝読めなかったもの
    （`unreadable_dir`/`unreadable_file`）が 1 件も無かった。`skipped`＝数えなかったものの件数（`WALK_SKIPPED_KEYS` ごと）。
    `unreadable`＝読み切れなかったフォルダの rel（`safe_files` の `unreadable`）。
    取り込みをまたいで持ち越さない。
    """
    root: Path
    files: list
    complete: bool
    walked: bool
    skipped: dict = field(default_factory=dict)
    root_resolved: Path | None = None   # 歩いたときの root の実体（後で root を差し替えられても、この実体でなければ使わない）
    unreadable: list = field(default_factory=list)

    @classmethod
    def from_walk(cls, root, files: list, skipped: dict, unreadable=()) -> WalkSnapshot:
        root = Path(root)
        walked = root.is_dir() and not root.is_symlink()   # `safe_files` が実際に歩く root か
        try:
            resolved = root.resolve()
        except OSError:
            resolved, walked = None, False
        return cls(root=root, files=files, walked=walked, skipped=dict(skipped), root_resolved=resolved, unreadable=list(unreadable),
                   complete=not (skipped.get("unreadable_dir") or skipped.get("unreadable_file")))

    def files_for(self, root, *, strict: bool = False, skip=None) -> list | None:
        """`root` を同じ規律で歩いた結果として使えるなら `files`（今も通常ファイルのものだけ）、使えなければ None（呼び出し側が自分で歩く）。

        strict で歩く呼び出し元は、非 strict の走査で読めないものがあった（strict なら例外になったはずの）ときは使えない。
        """
        if not self.walked or (strict and not self.complete):
            return None
        try:
            same = (self.root_resolved is not None and _lstat_kind(self.root) == "dir"
                    and self.root.resolve() == self.root_resolved and Path(root).resolve() == self.root_resolved)
        except OSError:
            return None
        return _still_plain_files(self.root, self.files, skip, strict=strict) if same else None


class _WalkReuse:
    snapshot: WalkSnapshot | None = None


_walk_reuse: contextvars.ContextVar[_WalkReuse | None] = contextvars.ContextVar("sherpa_walk_reuse", default=None)


@contextlib.contextmanager
def walk_reuse_scope():
    """取り込み 1 回の範囲。この中で `reuse_walk()` に渡した列挙を、同じ root の `safe_files` が歩き直さずに使う。範囲を出れば元に戻る。"""
    token = _walk_reuse.set(_WalkReuse())
    try:
        yield
    finally:
        _walk_reuse.reset(token)


@contextlib.contextmanager
def fresh_walk_scope():
    """この中の `safe_files` は、取り込みの冒頭の列挙を使い回さず木を歩き直す。範囲を出れば元に戻る。"""
    token = _walk_reuse.set(None)
    try:
        yield
    finally:
        _walk_reuse.reset(token)


def reuse_walk(snapshot: WalkSnapshot | None) -> None:
    """今の `walk_reuse_scope()` に、取り込みの冒頭で歩いた登録フォルダ本体の列挙を渡す。範囲の外では何もしない。
    列挙の後に原本が変わっても、その回は冒頭の列挙のまま進む（変わった分は次の取り込みの走査で拾う）。"""
    reuse = _walk_reuse.get()
    if reuse is not None:
        reuse.snapshot = snapshot

