"""公開先の台帳と展開先だけを使い、切り替え後に古い差分を書かない。"""
from contextlib import nullcontext

import pytest

from sherpa import file_state, store, worlds
from sherpa.publication import binding, state, storage

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("switched", [False, True])
def test_file_state_changes_only_current_slot(tmp_path, monkeypatch, switched):
    world = "sample"
    root = tmp_path / "root"
    root.mkdir()
    (root / "added.md").write_text("hello")
    (root / "pack.zip").write_text("sample")
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    data = dict(live=dict(slot="B", status="ready", id="first"), busy=False, revision=1)
    with binding.select(world, data["live"]):
        folder = worlds.archives_dir(world) / "pack.zip"
        folder.mkdir(parents=True)
        (folder / "inner.md").write_text("inside")

    writes = []
    monkeypatch.setattr(state, "locked", lambda w, initialize: nullcontext((None, data)))
    monkeypatch.setattr(storage, "check_schema", lambda w: None)
    monkeypatch.setattr(store, "world_lock", lambda w, timeout_ms: nullcontext())
    monkeypatch.setattr(store, "get_world", lambda w: dict(
        root_path=str(root), last_sig="saved", last_synced_at=1, last_manifest={}) if binding.secondary(w) else None)
    monkeypatch.setattr(worlds, "world_dir", lambda w: root)
    monkeypatch.setattr(store, "get_latest_run_summary", lambda w: None)
    monkeypatch.setattr(store, "ledger_stamp", lambda w: (1, 1))
    monkeypatch.setattr(store, "list_document_names", lambda w: ["pack.zip/inner.md"])
    monkeypatch.setattr(store, "apply_file_state_delta", lambda w, **kw: writes.append(
        (binding.secondary(w), [row["name"] for row in kw["add_rows"]], kw["remove_names"])) or True)
    plan = file_state._begin(world)
    assert binding.current(world) is None
    if switched:
        data.update(live=dict(slot="A", status="ready", id="second"), revision=2)
    job = file_state._Job(world)
    monkeypatch.setitem(file_state._JOBS, world, job)
    file_state._run(job, plan)
    assert binding.current(world) is None
    assert job.state == ("conflict" if switched else "ready")
    assert writes == ([] if switched else [(True, ["added.md"], [])])
