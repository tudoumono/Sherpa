"""展開の回を途中の cursor から再開すると、歩く順の続きの文書だけがちょうど 1 回ずつ出ること。"""
from __future__ import annotations

from sherpa.ingest import ocr_worker

# 名前の大小と歩く順（その階層のファイルが先・下のフォルダが後）が食い違う配置
_LAYOUT = ("a", "z", "b/x", "b/c/v", "b/c/w", "m/q", "sub/y", "sub/deep/w", "sub/deep/zz/k", "zz")


def _paths(root, after):
    return [rel for rel, _path in ocr_worker._route_manifest_paths(root, after=after, on_directory=lambda: None)]


def test_resume_from_every_cursor_yields_exactly_the_rest_in_walk_order(tmp_path):
    for rel in _LAYOUT:
        path = tmp_path / f"{rel}.ocr_route.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    full = _paths(tmp_path, None)
    assert sorted(full) == sorted(f"{rel}.ocr_route.json" for rel in _LAYOUT) and len(set(full)) == len(full)
    for index, cursor in enumerate(full):
        assert _paths(tmp_path, cursor) == full[index + 1:], cursor


def test_resume_does_not_walk_into_folders_finished_before_the_cursor(tmp_path):
    for rel in _LAYOUT:
        path = tmp_path / f"{rel}.ocr_route.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    walked = []
    rest = [rel for rel, _path in ocr_worker._route_manifest_paths(
        tmp_path, after="sub/deep/zz/k.ocr_route.json", on_directory=lambda: walked.append(1))]
    assert rest == []
    assert len(walked) == 4    # 根・sub・sub/deep・sub/deep/zz だけ（b・b/c・m には入らない）
