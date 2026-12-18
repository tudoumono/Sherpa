"""展開の回の終わりの片付け: 原本から消えた文書の OCR の記録と、使われていない推論の結果の取り置きを消す。
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import ocr_text
from ..store import ocr_documents, ocr_jobs


_log = logging.getLogger("sherpa")


def after_expansion(world: str, ir_root: Path, *, is_current: Callable[[], bool], tick: Callable[[], None],
                    started_at: datetime, run_id: int | None = None) -> None:
    """展開の終わりの片付け: ① 原本から消えた文書の記録を消す ② 展開を始める前に使われ、どの仕事の行も先読みの行も使っていない推論の結果の取り置きを消す
    （`run_id` はこの展開の回。ほかに展開の終わっていない回があれば消さない）。
    証跡の層の置き場（`ir_root`）が無い・世代が今のものでないときは、どちらも飛ばす（次の展開で行う）。1 文書の失敗は次の展開で再試行する。
    """
    if not _nothing_in(ir_root, (), is_current):
        _log.info("ocr_tidy: 派生の置き場が無いか世代が今のものでないため、展開の終わりの片付けを飛ばしました")
        return
    for source_rel_path in ocr_documents.list_tracked_documents(world):
        tick()
        if not _gone(world, source_rel_path, ir_root, is_current):
            continue
        try:
            _forget(world, source_rel_path, ir_root, is_current)
        except Exception:
            _log.warning("ocr_tidy: 原本から消えた文書の片付けに失敗しました（次の展開で再試行）", exc_info=True)
    ocr_jobs.prune_result_cache(world, used_before=started_at, expanding_run_id=run_id)


def _gone(world: str, source_rel_path: str, ir_root: Path, is_current: Callable[[], bool]) -> bool:
    """原本が無く（`_source_missing`）、証跡の層の置き場に文書の証跡も振り分けの一覧も無く、見終えた時点でもその置き場が公開中のままで、世代が今のものなら True。
    守ること: ループの前と lock の中の確かめ直しは、この同じ関数で行う。
    """
    if not _source_missing(world, source_rel_path):
        return False
    return _nothing_in(ir_root, (source_rel_path + ".evidence.json", source_rel_path + ".ocr_route.json"), is_current)


def _forget(world: str, source_rel_path: str, ir_root: Path, is_current: Callable[[], bool]) -> bool:
    """原本から消えた文書の grep 用の平文・仕事の行・文書ごとの状態の行を消す。消したら True。
    公開と同じ文書ごとの lock を取り、lock の中で `_gone` をもう一度確かめる（偽なら何もしない）。
    """
    from .. import worlds
    # ① 観測の置き場を引く ② 文書の lock を取る ③ まだ無いかを確かめる ④ 平文を消す ⑤ 行を消す
    observation_root = Path(worlds.observation_dir(world))
    with ocr_documents.document_lock(world, source_rel_path):
        if not _gone(world, source_rel_path, ir_root, is_current):
            return False
        ocr_text.remove(ocr_text.tree_dir(observation_root), source_rel_path)
        ocr_jobs.forget_document(world, source_rel_path)
    return True


def _nothing_in(root: Path, names: tuple[str, ...], is_current: Callable[[], bool]) -> bool:
    """置き場 `root` を開き、その中に `names` がどれも無く、見終えた時点でも公開名がその置き場のままで、世代が今のもの（`is_current`）なら True。
    名前を 0 個渡すと、置き場がある・世代が今のものかだけを見る。
    守ること: 有無は開いた置き場を基準に見る（公開名の path をその都度たどらない）。
    """
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return False
    try:
        for name in names:
            try:
                os.stat(name, dir_fd=fd, follow_symlinks=False)
                return False
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                return False
        opened = os.fstat(fd)
        try:
            published = os.stat(root)
        except OSError:
            return False
        return (opened.st_dev, opened.st_ino) == (published.st_dev, published.st_ino) and is_current()
    finally:
        os.close(fd)


def _source_missing(world: str, source_rel_path: str) -> bool:
    """資料フォルダの原本の置き場（`worlds.world_dir`）があり、その文書のファイルだけが無いなら True。置き場が無い・読めない・そのほかのエラーは False。
    守ること: 原本は stat するだけ（書かない・消さない・動かさない）。
    """
    from .. import worlds
    root = worlds.world_dir(world) if world else None
    if root is None:
        return False
    try:
        if not os.path.isdir(root) or not os.access(root, os.R_OK | os.X_OK):
            return False
        os.stat(Path(root).joinpath(*Path(source_rel_path).parts))
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False
