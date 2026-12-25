"""OCR の入切の解決（`sherpa/ingest/ocr_switch.py`）: 既定は切・環境変数の明示が優先・切のあいだワーカーは仕事を取らない。"""
from __future__ import annotations

import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import pytest  # noqa: E402

from sherpa import store  # noqa: E402
from sherpa.ingest import ocr_switch; from sherpa.ingest.derived import publish, ocr_routes, sigs, conv_cache, human_refresh  # noqa: E402
from sherpa.store import ocr_jobs, ocr_refresh_runs  # noqa: E402
from tests._replace_row import offline_row


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("SHERPA_OCR_ENABLED", raising=False)


def _settings(monkeypatch, value):
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: dict(value))


def test_default_is_off(monkeypatch):
    _settings(monkeypatch, {})
    assert ocr_switch.enabled() is False
    assert ocr_routes.ocr_enabled() is False


def test_setting_turns_it_on_and_only_true_counts(monkeypatch):
    _settings(monkeypatch, {"ocr_enabled": True})
    assert ocr_switch.enabled() is True
    for broken in ("on", 1, "true"):
        _settings(monkeypatch, {"ocr_enabled": broken})
        assert ocr_switch.enabled() is False


@pytest.mark.parametrize("raw", ["0", "off", "garbage"])
def test_env_zero_pins_off_over_a_setting_that_is_on(monkeypatch, raw):
    _settings(monkeypatch, {"ocr_enabled": True})
    monkeypatch.setenv("SHERPA_OCR_ENABLED", raw)
    assert ocr_switch.enabled() is False and ocr_switch.env_override() is False


@pytest.mark.parametrize("raw", [None, "", "  ", "1", "true", "ON"])
@pytest.mark.parametrize("setting", [{}, {"ocr_enabled": False}, {"ocr_enabled": True}])
def test_unset_and_one_follow_the_setting(monkeypatch, raw, setting):
    """`.env.example` から複写された `SHERPA_OCR_ENABLED=1` が、既存の環境で画面の設定を覆わない。"""
    if raw is not None:
        monkeypatch.setenv("SHERPA_OCR_ENABLED", raw)
    _settings(monkeypatch, setting)
    assert ocr_switch.env_override() is None
    assert ocr_switch.enabled() is (setting.get("ocr_enabled") is True)


def test_six_way_table_of_key_output_reservation_and_worker(tmp_path, monkeypatch):
    """環境変数（未設定・0・1）× 全体設定（切・入）。鍵と出力は環境変数だけで決まり、予約とワーカーは入のときだけ動く。"""
    from sherpa.ingest.runs import ocr_catchup
    from sherpa.ingest import human_md
    monkeypatch.setattr(ocr_jobs, "lease_next", lambda *a, **kw: {"id": 1})
    monkeypatch.setattr(ocr_refresh_runs, "lease_refresh_run", lambda *a, **kw: {"id": 2})
    monkeypatch.setattr(ocr_refresh_runs, "enqueue_refresh_run", lambda *a, **kw: None)
    on, off = f"{human_md.PDF_HUMAN_MD_VERSION};ocr=on", f"{human_md.PDF_HUMAN_MD_VERSION};ocr=off"
    rows = {}
    for env in (None, "0", "1"):
        for setting in (False, True):
            monkeypatch.delenv("SHERPA_OCR_ENABLED", raising=False)
            if env is not None:
                monkeypatch.setenv("SHERPA_OCR_ENABLED", env)
            _settings(monkeypatch, {"ocr_enabled": setting})
            rows[(env, setting)] = (sigs._current_pdf_human_md_sig(), ocr_switch.convert_mode_on(),
                                    ocr_catchup._enqueue_ocr_refresh("w", "sig") is True,
                                    ocr_switch.lease_next("w") is not None)
    assert rows == {
        (None, False): (on, True, False, False), (None, True): (on, True, True, True),
        ("0", False): (off, False, False, False), ("0", True): (off, False, False, False),
        ("1", False): (on, True, False, False), ("1", True): (on, True, True, True)}


def test_blank_env_falls_back_to_setting(monkeypatch):
    _settings(monkeypatch, {"ocr_enabled": True})
    monkeypatch.setenv("SHERPA_OCR_ENABLED", "  ")
    assert ocr_switch.enabled() is True


def test_unreadable_setting_is_an_error_not_off(monkeypatch):
    def boom(**kw):
        raise RuntimeError("db down")
    monkeypatch.setattr(store, "get_system_settings", boom)
    with pytest.raises(RuntimeError):
        ocr_switch.enabled()
    monkeypatch.setenv("SHERPA_OCR_ENABLED", "0")
    assert ocr_switch.enabled() is False      # 切に固定されていれば設定を読まない


def test_worker_takes_no_job_while_off_and_resumes_when_on(monkeypatch):
    taken = []
    monkeypatch.setattr(ocr_jobs, "lease_next", lambda *a, **kw: taken.append("job") or {"id": 1})
    monkeypatch.setattr(ocr_refresh_runs, "lease_refresh_run", lambda *a, **kw: taken.append("run") or {"id": 2})
    _settings(monkeypatch, {})
    assert ocr_switch.lease_next("w") is None and ocr_switch.lease_refresh_run("w") is None
    assert taken == []
    _settings(monkeypatch, {"ocr_enabled": True})
    assert ocr_switch.lease_next("w") == {"id": 1} and ocr_switch.lease_refresh_run("w") == {"id": 2}
    assert taken == ["job", "run"]


def test_pdf_cache_key_follows_only_the_environment_variable(monkeypatch):
    """鍵は環境変数だけで今までどおり決まる（未設定=on・0=off）。全体設定の入切では変わらない。"""
    from sherpa.ingest import human_md
    on, off = f"{human_md.PDF_HUMAN_MD_VERSION};ocr=on", f"{human_md.PDF_HUMAN_MD_VERSION};ocr=off"
    assert on == "pdf-human-md-v4;ocr=on"
    for setting in ({}, {"ocr_enabled": True}, {"ocr_enabled": False}):
        _settings(monkeypatch, setting)
        assert sigs._current_pdf_human_md_sig() == on         # 未設定
        monkeypatch.setenv("SHERPA_OCR_ENABLED", "1")
        assert sigs._current_pdf_human_md_sig() == on
        monkeypatch.setenv("SHERPA_OCR_ENABLED", "0")
        assert sigs._current_pdf_human_md_sig() == off
        monkeypatch.delenv("SHERPA_OCR_ENABLED")


def test_conversion_output_and_sigs_do_not_change_with_the_setting(tmp_path, monkeypatch):
    """環境変数が未設定のまま全体設定を切にしても、スキャン PDF の MD・変換キャッシュの鍵・rag の印・派生物の作り直しの判定は変わらない。"""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("a", encoding="utf-8")
    md = tmp_path / "md"
    _settings(monkeypatch, {"ocr_enabled": True})
    publish.build_derived(str(src), str(md), world_sig="s1", row=offline_row("w"))
    ocr_routes.write_ocr_route_sig_marker(md)
    keys_on = (sigs._current_pdf_human_md_sig(), conv_cache._current_conv_cache_pipeline_sig(), sigs._current_rag_sig())
    _settings(monkeypatch, {})
    keys_off = (sigs._current_pdf_human_md_sig(), conv_cache._current_conv_cache_pipeline_sig(), sigs._current_rag_sig())
    assert keys_on == keys_off
    assert human_refresh.human_md_sig_drift(str(src), md) is False
    assert ocr_routes.ocr_route_refresh_needed(md) is False


def test_scan_pdf_without_ocr_does_not_enqueue_or_confirm(monkeypatch):
    """切のあいだは再実行の予約をせず、ルート版の印も確定しない（入れ直したとき止めていた分から再開できる）。"""
    from sherpa.ingest.runs import ocr_catchup
    monkeypatch.setenv("SHERPA_OCR_ENABLED", "0")
    assert ocr_catchup._enqueue_ocr_refresh("w", "sig") is False


def test_run_once_stays_idle_and_never_loads_the_engine_while_off(monkeypatch):
    from types import SimpleNamespace
    from sherpa.ingest import ocr_worker
    leased = []
    monkeypatch.setattr(ocr_jobs, "lease_next", lambda *a, **kw: leased.append(1) or None)
    _settings(monkeypatch, {})
    engine = SimpleNamespace(engine_profile_hash="sha256:x")      # predict を持たない＝呼ばれたら落ちる
    result = ocr_worker.run_once(
        "w", engine=engine, job_is_current=lambda *_: True, load_ir=lambda _j: None,
        resolve_source=lambda _j: None, resolve_asset_root=lambda _j: None)
    assert result.status == "idle" and leased == []


def test_switching_back_on_rebuilds_routes_for_everything_made_while_off(tmp_path, monkeypatch):
    """切のあいだに作り直した分（全体の再構築・1 件の再変換）は、入れ直すとルート版の印が無く、止めていた間の分から再開する。"""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("a", encoding="utf-8")
    md = tmp_path / "md"
    _settings(monkeypatch, {"ocr_enabled": True})
    publish.build_derived(str(src), str(md), world_sig="s1", row=offline_row("w"))
    ocr_routes.write_ocr_route_sig_marker(md)
    assert ocr_routes.ocr_route_refresh_needed(md) is False

    _settings(monkeypatch, {})
    assert ocr_routes.ocr_route_refresh_needed(md) is False         # 切のあいだは作り直しを求めない
    assert ocr_switch.routes_wanted(md) is False                   # 1 件の差し替えが対象づくりを飛ばす → 印を消す
    _settings(monkeypatch, {"ocr_enabled": True})
    assert ocr_routes.ocr_route_refresh_needed(md) is True

    ocr_routes.write_ocr_route_sig_marker(md)
    (src / "b.txt").write_text("b", encoding="utf-8")
    _settings(monkeypatch, {})
    publish.build_derived(str(src), str(md), world_sig="s2", row=offline_row("w"))     # 切のまま全体を作り直す
    _settings(monkeypatch, {"ocr_enabled": True})
    assert ocr_routes.ocr_route_refresh_needed(md) is True


def _publish_observation(monkeypatch, tmp_path, world, sig):
    """`.world_sig`=sig の派生物を置き、grep 用の平文の木を作る（文書を 1 件公開した後の形）。"""
    from sherpa.ingest import ocr_text
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setenv("SHERPA_OBSERVATION_DIR", str(tmp_path / "observations"))
    from sherpa import worlds
    md = worlds.derived_md_dir(world)
    md.mkdir(parents=True, exist_ok=True)
    (md / ".world_sig").write_text(sig + "\n", encoding="utf-8")
    ocr_text.tree_dir(worlds.observation_dir(world)).mkdir(parents=True)
    return md


def _set_sig(world, sig):
    from sherpa import worlds
    (worlds.derived_md_dir(world) / ".world_sig").write_text(sig + "\n", encoding="utf-8")


def test_off_keeps_published_observation_across_a_source_update(tmp_path, monkeypatch):
    """OCR が切のあいだに資料を更新（.world_sig が進む）しても、公開済みの観測は検索に残り、rag の印は食い違わない。"""
    from sherpa import worlds
    from sherpa.ingest.runs import ocr_catchup
    _settings(monkeypatch, {})
    md = _publish_observation(monkeypatch, tmp_path, "w", "sig-1")
    sigs.write_rag_sig_marker(md)
    assert sigs.rag_sig_drift(md) is False

    _set_sig("w", "sig-2")
    assert ocr_catchup._enqueue_ocr_refresh("w", "sig-2") is False
    assert worlds.observation_tree_dir("w") is not None
    assert sigs.rag_sig_drift(md) is False


def test_switching_does_not_change_the_marker_or_drift_after_a_source_update(tmp_path, monkeypatch):
    """資料を更新した後（切で 1 件更新した後など）でも、入切の切り替えだけで rag の印は変わらず、全件の作り直しにならない。"""
    md = _publish_observation(monkeypatch, tmp_path, "w", "sig-1")
    for first, second in (({}, {"ocr_enabled": True}), ({"ocr_enabled": True}, {})):
        _settings(monkeypatch, first)
        _set_sig("w", "sig-1")
        sigs.write_rag_sig_marker(md)
        _set_sig("w", "sig-2")
        assert sigs.rag_sig_drift(md) is False
        _settings(monkeypatch, second)
        assert sigs.rag_sig_drift(md) is False


def test_route_version_change_re_expands_a_finished_refresh_run(tmp_path, monkeypatch):
    """ルートの版が変わって書き直したら、終わった refresh run も先頭から展開し直す（新しく選ばれた入力を積み、読む順を上げる）。"""
    from sherpa.ingest.runs import ocr_catchup
    (tmp_path / publish._WORLD_SIG_MARKER).write_text("sig\n", encoding="utf-8")
    monkeypatch.setattr(ocr_routes, "ocr_enabled", lambda: True)
    monkeypatch.setattr(ocr_routes, "refresh_ocr_routes", lambda *a, **kw: {"ocr_routes_failed": 0})
    calls: list = []
    marked: list = []
    monkeypatch.setattr(ocr_routes, "write_ocr_route_sig_marker", lambda d: marked.append(d))
    runs = iter([{"status": "queued", "cursor_rel_path": None}, {"status": "queued", "cursor_rel_path": "a.pdf"}])
    monkeypatch.setattr(ocr_refresh_runs, "enqueue_refresh_run",
                        lambda *a, **kw: calls.append(kw.get("force", False)) or next(runs))
    ocr_catchup._refresh_ocr_routes("w", tmp_path, row=offline_row("w"))
    assert calls == [True] and len(marked) == 1
    # 展開の途中の run が残っていれば、版のマーカーを確定せず次の同期でやり直す
    ocr_catchup._refresh_ocr_routes("w", tmp_path, row=offline_row("w"))
    assert calls == [True, True] and len(marked) == 1


def test_full_rebuild_forces_the_refresh_run_only_when_the_route_version_changed(tmp_path, monkeypatch):
    """取り込み全体のやり直しでも、ルートの版が変わったときだけ終わった refresh run を展開し直す（版は作る前の公開中のルートで見る）。"""
    from sherpa import worlds
    from types import SimpleNamespace

    from sherpa.ingest.runs import ocr_catchup, full_run
    monkeypatch.setattr(worlds, "world_dir", lambda w: tmp_path)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda w: tmp_path / "md")
    monkeypatch.setattr(full_run, "_build_derived", lambda world, **kw: {"converted": 1})
    monkeypatch.setattr(ocr_routes, "write_ocr_route_sig_marker", lambda d: None)
    forces: list = []
    monkeypatch.setattr(ocr_catchup, "_enqueue_ocr_refresh", lambda world, sig, **kw: forces.append(kw.get("force")) or True)
    for drift in (True, False):
        monkeypatch.setattr(ocr_routes, "ocr_route_refresh_needed", lambda d, drift=drift: drift)
        rs = SimpleNamespace(world="w", sig="sig", reflect=False, replace_row=offline_row("w"), walk=None, archive_errors=[], stage_state={},
                             progress=lambda *a, **k: None, office_progress=None)
        assert full_run._stage_derived(rs) is None
        full_run._stage_ocr_enqueue(rs)
    assert forces == [True, False]
