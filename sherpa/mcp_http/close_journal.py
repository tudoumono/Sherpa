"""DB 不通時の終了要求。窓口の再起動をまたいで鍵のハッシュだけを保つ。"""
from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import uuid
from pathlib import Path

from .. import log_setup


class CloseJournal:
    def __init__(self):
        self.path = log_setup.run_dir() / "mcp-pending-closes.json"

    def load(self):
        try:
            with self.path.open("rb") as stream:
                state = json.load(stream)
        except FileNotFoundError:
            return set(), None, 0
        hashes, overflow, cutoff = state["hashes"], state["overflow"], state["cutoff"]
        if (not isinstance(hashes, list) or any(not re.fullmatch("[0-9a-f]{64}", h) for h in hashes)
                or (overflow is not None and not re.fullmatch("[0-9a-f]{32}", overflow))
                or type(cutoff) is not int or cutoff < 0):
            raise ValueError("道具の終了記録が不正です")
        return set(hashes), overflow, cutoff

    def update(self, *, add=None, limit=0, completed=(), overflow=None, cutoff=0):
        """DB で失効を確定した分だけ消す。同時に届いた別の終了要求は残す。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            hashes, mark, last = self.load()
            if add is not None:
                if add in hashes:
                    return hashes, mark, last
                if len(hashes) < limit:
                    hashes.add(add)
                else:
                    mark = uuid.uuid4().hex
            hashes.difference_update(completed)
            if mark == overflow:
                mark = None
            last = max(last, cutoff)
            if not hashes and mark is None and not last:
                self.path.unlink(missing_ok=True)
                os.fsync(directory)
                return hashes, mark, last
            with tempfile.NamedTemporaryFile(dir=self.path.parent, mode="w", delete=False) as out:
                try:
                    json.dump({"hashes": sorted(hashes), "overflow": mark, "cutoff": last}, out)
                    out.flush()
                    os.fsync(out.fileno())
                    os.replace(out.name, self.path)
                finally:
                    Path(out.name).unlink(missing_ok=True)
            os.fsync(directory)
            return hashes, mark, last
        finally:
            os.close(directory)
