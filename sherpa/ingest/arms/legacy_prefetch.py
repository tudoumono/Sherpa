"""旧形式（.doc/.xls/.ppt）の先変換。MD 化の本体ループが旧形式へ着く前に、別スレッドから soffice をまとめて・並列に起動して OOXML への変換を済ませ、旧形式キャッシュ（`legacy_convert.cache.ensure_ooxml` と同じ置き場・同じ鍵）へ入れておく。

本体ループは今まで通り `ensure_ooxml` を呼び、キャッシュに当たって先へ進む。先変換が失敗・出力欠落したものはキャッシュへ入れず放置する（本体ループが 1 件ずつ変換し、原因の資料の失敗の理由・ログもそこで出る）。バッチ全体の失敗・時間切れ・異常終了・メモリの上限超えは、バッチの件数と理由を警告 1 行で残す。
時間切れでバッチを止めたとき、実際に変換を始めたと分かる資料（.xls は資料ごとの開始の印、--convert-to の経路はバッチが 1 件のとき）が 1 件分の上限（`SHERPA_LEGACY_TIMEOUT`）以上使っていたら、その資料は時間切れの確定として `timed_out` に残す＝本体ループは同じ資料を変換し直さず、時間切れの失敗として記録する。確定できないもの（開始が分からない・上限に満たない・まだ着手していない）は今まで通り本体ループが変換する。
バッチを始める前に空きメモリを確かめ、下限を下回る間は短く待つ。最大まで待っても空かなければ並列を 1 つ減らして進める（本体ループの 1 件変換は待たない）。
対象は libreoffice バックエンドだけ。1 バッチ＝同じ拡張子の最大 `SHERPA_LEGACY_BATCH` 件（原本の合計はメモリの割り振りの `libreoffice_batch_mb` まで。1 件で超えるものは単独）を 1 回の soffice 起動で変換し、
`SHERPA_LEGACY_WORKERS` 本（割り振りの `libreoffice_workers` が上限）のスレッドがそれぞれ専用プロファイルでバッチを処理する（0 で先変換を行わない）。変換の結果は 1 件ずつ読んでキャッシュへ書く。
設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import logging
import shutil
import tempfile
import threading
import time
from pathlib import Path

from sherpa.env_int import env_int

from .. import mem_guard
from .legacy_convert import libreoffice, soffice, cache, convert, base, settings

_log = logging.getLogger("sherpa.convert.libreoffice")

_DEFAULT_BATCH = 16
_MAX_BATCH = 256
_MAX_WORKERS = 8
_BATCH_TIMEOUT_CAP_SEC = 600.0   # バッチ全体のタイムアウト上限（件数 × 1 件分と比べて小さい方）
_FAILURE_LABELS = {"timeout": "時間切れ", "memory": "メモリの上限を超えた", "error": "異常終了"}


def batch_size() -> int:
    """1 回の soffice 起動で変換する件数。env `SHERPA_LEGACY_BATCH`（1〜256）。未設定・不正値は 16。"""
    return env_int("SHERPA_LEGACY_BATCH", _DEFAULT_BATCH, 1, _MAX_BATCH)


def worker_count() -> int:
    """先変換の並列数。env `SHERPA_LEGACY_WORKERS`（0〜8・0 で先変換しない）。未設定・不正値は MD 化の先読みと同じ本数。
    メモリの割り振りに soffice の本数があれば、それを超えない。"""
    from .. import md_prefetch
    wanted = env_int("SHERPA_LEGACY_WORKERS", md_prefetch.worker_count(), 0, _MAX_WORKERS)
    allowed = mem_guard.soffice_workers_budget()
    return wanted if allowed is None else min(wanted, allowed)


class _Entry:
    __slots__ = ("rel", "src", "ext", "key", "size", "cache_path", "key_path", "state")

    def __init__(self, rel: str, src: Path, ext: str, key: str, size: int, cache_path: Path, key_path: Path):
        self.rel, self.src, self.ext, self.key, self.size = rel, src, ext, key, size
        self.cache_path, self.key_path = cache_path, key_path
        self.state = "queued"        # queued → running → done ／ queued → claimed（本体ループが先に取った）


class LegacyPrefetcher:
    """`items`（`(原本, rel)` を本体ループの順に）の先変換を始める。`settle(rel)` は本体ループがその rel を処理する直前に呼ぶ。

    ① 変換済み（キャッシュが原本と一致）のものは対象から外す ② 先頭から同じ拡張子のバッチを切り出し、スレッドが専用プロファイルで変換する
    ③ 成功分は `ensure_ooxml` と同じ鍵でキャッシュへ書く。同じ rel を 2 度変換しない（`settle` は変換中なら完了まで待ち、未着手なら本体ループへ譲る）。
    """

    def __init__(self, items: list[tuple[Path, str]], cache_root, *, workers: int, batch: int, batch_bytes: int | None = None):
        self._cond = threading.Condition()
        self._tracker = libreoffice.SofficeTracker()
        self._batch = max(1, batch)
        self._batch_bytes = mem_guard.soffice_batch_bytes() if batch_bytes is None else batch_bytes
        self._bin = soffice._soffice_bin()
        self._entries: dict[str, _Entry] = {}
        self._pending: dict[str, _Entry] = {}
        self._closed = False
        self._timed_out: set[str] = set()
        self.planned = 0
        self.stored = 0
        self._workers = workers
        for src, rel in items:
            entry = self._plan(Path(src), rel, Path(cache_root))
            if entry is not None:
                self._entries[rel] = self._pending[rel] = entry
        self.planned = len(self._entries)
        self._threads: list[threading.Thread] = []
        self._allowed = self._alive = workers          # 進んでよい並列数・動いているスレッド数
        if self._bin and self._pending:
            if workers > 1 and not mem_guard.wait_for_free_memory("旧形式の先変換"):
                workers -= 1
                _log.warning("メモリの空きが戻らないため、旧形式の先変換の並列を %d に減らして進めます", workers)
            self._workers = self._allowed = workers
            firsts = [b for b in (self._take_batch() for _ in range(workers)) if b]
            self._alive = len(firsts)
            for first in firsts:        # 先頭のバッチは開始前に確保する（本体ループが先頭を自分で変換してしまわないように）
                t = threading.Thread(target=self._run, args=(first,), name="legacy-prefetch", daemon=True)
                self._threads.append(t)
                t.start()

    @staticmethod
    def _plan(src: Path, rel: str, cache_root: Path) -> _Entry | None:
        ext = src.suffix.lower()
        target_ext = convert.LEGACY_EXT_MAP.get(ext)
        if target_ext is None:
            return None
        try:
            key = cache._source_key(src)
            size = src.stat().st_size
        except OSError:
            return None
        cache_path = cache_root / (rel + target_ext)
        key_path = Path(str(cache_path) + ".key")
        if cache.cache_valid(cache_path, key_path, key):
            return None
        return _Entry(rel, src, ext, key, size, cache_path, key_path)

    def __enter__(self) -> "LegacyPrefetcher":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def settle(self, rel: str) -> None:
        """`rel` が変換中なら終わるまで待つ。未着手なら先変換の対象から外す（本体ループが自分で変換する）。"""
        with self._cond:
            entry = self._entries.get(rel)
            if entry is None:
                return
            if entry.state == "queued":
                self._pending.pop(rel, None)
                entry.state = "claimed"
                return
            while entry.state == "running" and not self._closed:
                self._cond.wait(timeout=1.0)

    def timed_out(self, rel: str) -> bool:
        """`settle(rel)` の後に呼ぶ。先変換が 1 件分の上限まで使って時間切れにした原本か（本体ループは変換し直さない）。"""
        with self._cond:
            return rel in self._timed_out

    def close(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._pending.clear()
            self._cond.notify_all()
        self._tracker.kill_all()
        for t in self._threads:
            t.join(timeout=30)
        _log.info("旧形式の先変換を使いました: %d/%d件（バッチ %d・並列 %d）",
                  self.stored, self.planned, self._batch, self._workers)

    def _may_continue(self) -> bool:
        """次のバッチへ進んでよいか。空きメモリを待ち、空かなければ並列を 1 つ減らす（減らした分のスレッドは、この判定で終わる）。"""
        with self._cond:
            if self._closed:
                return True
            if self._alive > self._allowed:
                self._alive -= 1
                return False
            single = self._allowed <= 1
        if single or mem_guard.wait_for_free_memory("旧形式の先変換"):
            return True
        with self._cond:
            if self._allowed > 1:
                self._allowed -= 1
                _log.warning("メモリの空きが戻らないため、旧形式の先変換の並列を %d に減らして進めます", self._allowed)
            if self._alive > self._allowed:
                self._alive -= 1
                return False
        return True

    def _take_batch(self) -> list[_Entry]:
        with self._cond:
            if self._closed or not self._pending:
                return []
            first = next(iter(self._pending.values()))
            taken: list[_Entry] = []
            total = 0
            for e in self._pending.values():
                if e.ext != first.ext or (taken and total + e.size > self._batch_bytes):
                    continue
                taken.append(e)
                total += e.size
                if len(taken) >= self._batch:
                    break
            for e in taken:
                del self._pending[e.rel]
                e.state = "running"
            return taken

    def _finish(self, entries: list[_Entry]) -> None:
        with self._cond:
            for e in entries:
                e.state = "done"
            self._cond.notify_all()

    def _run(self, batch: list[_Entry]) -> None:
        while batch:
            try:
                self._process(batch)
            except Exception as e:
                _log.warning("旧形式の先変換のバッチが失敗しました（%s %d件・理由: %s）。本体が 1 件ずつ変換し、原因の資料をログに残します",
                             batch[0].ext, len(batch), e.__class__.__name__, exc_info=True)
            finally:
                self._finish(batch)
            if not self._may_continue():
                return
            batch = self._take_batch()

    def _process(self, batch: list[_Entry]) -> None:
        """バッチを変換し、出力ができたものから 1 件ずつキャッシュへ書いて完了にする。揃わなかったものは放置する。"""
        def store(i: int, data: bytes) -> None:
            entry = batch[i]
            if cache.store_cache(entry.cache_path, entry.key_path, data, entry.key):
                with self._cond:
                    self.stored += 1
            self._finish([entry])

        self._convert(batch, store)
        self._finish(batch)

    def _mark_timed_out(self, batch: list[_Entry], indexes: list[int], outdir: str, ext: str, target_ext: str) -> None:
        """時間切れで止めたバッチのうち、実際に変換を始めたと分かる 1 件が 1 件分の上限以上使っていたら `timed_out` に入れる。

        .xls は資料ごとの開始の印があり、最後に始めた資料が未完了で、印の時刻から上限以上たっているときだけ。
        --convert-to の経路は資料ごとの開始が分からないので、まとめた件数が 1 件のときだけ確定する。確定できないものは本体ループが変換する。
        """
        if ext == ".xls":
            started = [i for i in indexes if _start_marker(outdir, i).is_file()]
            if not started:
                return
            last = max(started)
            try:
                begun = _start_marker(outdir, last).stat().st_mtime
            except OSError:
                return
            if _output_marker(outdir, last, ext, target_ext).is_file() or time.time() - begun < base._timeout_sec():
                return
            culprit = last
        elif len(indexes) == 1:
            culprit = indexes[0]
        else:
            return
        with self._cond:
            self._timed_out.add(batch[culprit].rel)

    def _convert(self, batch: list[_Entry], store) -> None:
        """バッチを 1 回の soffice 起動で変換し、出力ができたものを 1 件ずつ `store(バッチ内の番号, OOXML のバイト列)` へ渡す。
        原本は触らず、一時 dir に置いたコピーだけを渡す（LibreOffice はシンボリックリンクを辿って原本の横にロックファイルを作る）。"""
        ext = batch[0].ext
        target_ext = convert.LEGACY_EXT_MAP[ext]
        work = tempfile.mkdtemp(prefix="sherpa-lo-batch-")
        profile = tempfile.mkdtemp(prefix="sherpa-lo-profile-")
        outdir = tempfile.mkdtemp(prefix="sherpa-lo-out-")
        try:
            links: dict[int, Path] = {}
            for i, entry in enumerate(batch):
                link = Path(work) / f"{i}{ext}"
                try:
                    shutil.copyfile(entry.src, link)
                except OSError:
                    continue
                links[i] = link
            if not links:
                return
            timeout = min(base._timeout_sec() * len(links), max(base._timeout_sec(), _BATCH_TIMEOUT_CAP_SEC))
            label = f"{ext} {len(links)}件のバッチ"
            if ext == ".xls":
                libreoffice._convert_xls_keep_values_batch(self._bin, work, profile, outdir, label, timeout, self._tracker)
                done = {i for i in links if _output_marker(outdir, i, ext, target_ext).is_file()}
            else:
                cmd = [self._bin, "--headless", "--convert-to", target_ext.lstrip("."), "--outdir", outdir,
                       f"-env:UserInstallation={Path(profile).as_uri()}", *map(str, links.values())]
                done = set(links) if libreoffice._run_soffice(cmd, label, timeout=timeout, quiet=True,
                                                    tracker=self._tracker) else set()
            failure = base.take_soffice_failure()
            if failure == "timeout":
                self._mark_timed_out(batch, sorted(links), outdir, ext, target_ext)
            if failure is not None:
                _log.warning("旧形式の先変換のバッチが失敗しました（%s（理由: %s））。本体が 1 件ずつ変換し、原因の資料をログに残します",
                             label, _FAILURE_LABELS.get(failure, failure))
            for i in sorted(done):
                path = Path(outdir) / f"{i}{target_ext}"
                try:
                    data = path.read_bytes() if path.is_file() else None
                except OSError:
                    continue
                if data is not None:
                    store(i, data)
        finally:
            for d in (work, profile, outdir):
                shutil.rmtree(d, ignore_errors=True)


def _output_marker(outdir: str, i: int, ext: str, target_ext: str) -> Path:
    """バッチ内 `i` 番の変換が済んだ印のファイル（.xls はマクロが成功ごとに残す `.ok`、それ以外は出力そのもの）。"""
    return Path(outdir) / (f"{i}.ok" if ext == ".xls" else f"{i}{target_ext}")


def _start_marker(outdir: str, i: int) -> Path:
    """.xls のバッチで `i` 番の変換を始めた印のファイル（マクロが読み込みの直前に残す。更新時刻が開始時刻）。"""
    return Path(outdir) / f"{i}.start"


def start(items: list[tuple[Path, str]], cache_root) -> LegacyPrefetcher | None:
    """libreoffice バックエンドで、先変換する旧形式が 1 件以上あり、並列数が 1 以上のときだけ始める（それ以外は None）。"""
    if not items or worker_count() < 1:
        return None
    if settings.legacy_backend_name() != "libreoffice" or not soffice.soffice_available():
        return None
    pf = LegacyPrefetcher(items, cache_root, workers=worker_count(), batch=batch_size())
    return pf if pf.planned else None
