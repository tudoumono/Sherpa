"""OCR の結果は grep 用の平文の木（`worlds.observation_tree_dir`）にだけ置く。平文がまだ無い資料フォルダでも検索は普通に動く。"""
from __future__ import annotations

import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from sherpa import worlds  # noqa: E402


def test_no_observations_is_not_an_error(tmp_path, monkeypatch):
    """観測がまだ無い world でも検索は普通に動く。"""
    monkeypatch.setattr(worlds, "observation_dir", lambda _w, **_kw: tmp_path / "empty")
    monkeypatch.setattr(worlds, "derived_dir", lambda _w: tmp_path / "derived")

    assert worlds.observation_tree_dir("test") is None
