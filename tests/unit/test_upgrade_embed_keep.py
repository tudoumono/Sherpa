"""移行の道具の `embed-keep --release`: 消す件数を見せ、打ち込みが合ったときだけ手放す。今使っている分は消さない。
`sherpa.es.embed_keep` は別に作っている。ここでは同じ呼び方（kept_status・release・plan・KeepInUse）の偽物を使う。
"""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

from scripts.upgrade_parts import common, embed_keep_cmd


class KeepInUse(Exception):
    pass


def _fake(kept=5, in_use=False):
    calls = []

    def release(world, ec, meta):
        calls.append((world, ec, meta))
        if in_use:
            raise KeepInUse()
        return {"released": kept, "bytes": 2048}
    return SimpleNamespace(kept_status=lambda w: {"kept": kept, "bytes": 4096}, release=release,
                           plan=lambda w, dim: {"cache_bytes": dim * 10, "free_bytes": 1}, KeepInUse=KeepInUse), calls


def _now(ec, meta, why=None):
    return lambda: contextlib.nullcontext((ec, meta, why))


def test_unfinished_update_is_refused():
    ek, calls = _fake()
    rep = common.Report()
    assert not embed_keep_cmd.release(rep, ek, "w", _now(None, None, "更新が終わっていない"), lambda p: "release 5")
    assert calls == [] and rep.failed()


def test_change_while_waiting_for_the_answer_is_refused():
    """件数が同じでも、待つ間に公開中の索引のモデルが替わっていれば消さない。"""
    ek, calls = _fake()
    metas = iter([{"embed_model": "m-a"}, {"embed_model": "m-b"}])
    rep = common.Report()
    assert not embed_keep_cmd.release(rep, ek, "w", lambda: contextlib.nullcontext(({}, next(metas), None)), lambda p: "release 5")
    assert calls == [] and rep.failed()


def test_release_after_typed_confirmation():
    ek, calls = _fake()
    prompts = []
    rep = common.Report()
    assert embed_keep_cmd.release(rep, ek, "w", _now({"dim": 512}, {"dim": 512}), lambda p: prompts.append(p) or "release 5")
    assert "5 件" in prompts[0]
    assert calls == [("w", {"dim": 512}, {"dim": 512})]


def test_wrong_confirmation_deletes_nothing():
    ek, calls = _fake()
    assert not embed_keep_cmd.release(common.Report(), ek, "w", _now({}, {}), lambda p: "yes")
    assert calls == []


def test_in_use_is_refused():
    ek, _ = _fake(in_use=True)
    rep = common.Report()
    assert not embed_keep_cmd.release(rep, ek, "w", _now({}, {}), lambda p: "release 5")
    assert rep.failed()


def test_nothing_kept_asks_nothing():
    ek, calls = _fake(kept=0)
    assert not embed_keep_cmd.release(common.Report(), ek, "w", _now({}, {}), lambda p: (_ for _ in ()).throw(AssertionError))
    assert calls == []


def test_unreachable_es_and_missing_index_are_told_apart():
    assert embed_keep_cmd.meta_refusal(None, True) == "ES に届かないので何も消しません"
    assert embed_keep_cmd.meta_refusal(None, False) == "公開中の索引が無いので何も消しません"
    assert embed_keep_cmd.meta_refusal({"dim": 512}, False) is None


def test_release_command_stops_before_deleting(monkeypatch, tmp_path):
    import os

    from scripts.upgrade_parts import cli
    from sherpa.es import reading
    monkeypatch.setattr(os, "environ", os.environ.copy())
    env = tmp_path / "e.env"
    env.write_text("COMPOSE_PROJECT_NAME=b\n", encoding="utf-8")
    ek, calls = _fake()
    monkeypatch.setattr(embed_keep_cmd, "module", lambda: ek)
    monkeypatch.setattr(embed_keep_cmd, "worlds", lambda conn: ["w"])
    monkeypatch.setattr(embed_keep_cmd, "all_settings", lambda conn: {})
    monkeypatch.setattr(embed_keep_cmd, "hold_updates", lambda conn, world: None)
    monkeypatch.setattr("builtins.input", lambda prompt: "release 5")

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(common, "connect", lambda **k: Conn())
    argv = ["--root", str(tmp_path), "--env", str(env), "embed-keep", "--release", "--world", "w"]
    for res in ((None, True), (None, False)):
        monkeypatch.setattr(reading, "index_meta_read", lambda w, res=res: res)
        assert cli.main(argv) == common.EXIT_NG
    assert calls == []


def test_status_and_plan_show_numbers_not_names():
    ek, _ = _fake()
    rep = common.Report()
    embed_keep_cmd.status(rep, ek, ["secret-folder"])
    embed_keep_cmd.plan(rep, ek, ["secret-folder"], 1024)
    text = rep.render()
    assert "secret-folder" not in text
    assert "kept 5" in text and "cache_bytes 10.0KB" in text


GIB = 1024 ** 3


@pytest.mark.parametrize("args,want", [
    ((1 * GIB, 2 * GIB, 30 * GIB, 30 * GIB, False), common.OK),
    ((1 * GIB, 2 * GIB, 30 * GIB, 10 * GIB, False), common.NG),     # 作り直しに 15 GiB 要る
    ((1 * GIB, 2 * GIB, 0, 30 * GIB, False), common.NG),            # キャッシュが入らない
    ((1 * GIB, 2 * GIB, 15 * GIB, 15 * GIB, True), common.NG),      # 同じディスクなら合計で 16 GiB 要る
    ((1 * GIB, 2 * GIB, 16 * GIB, 16 * GIB, True), common.OK),
    ((1 * GIB, None, 30 * GIB, 30 * GIB, False), common.ASK),        # 索引の大きさを読めない
    ((1 * GIB, 2 * GIB, None, 30 * GIB, False), common.ASK),
])
def test_plan_puts_rebuild_space_next_to_free_space(args, want):
    rep = common.Report()
    embed_keep_cmd.plan_space(rep, *args)
    assert rep.lines[-1][1] == want
    assert "索引の作り直し" in rep.lines[-1][3]


def test_plan_returns_added_cache_total():
    ek, _ = _fake()
    ek.plan = lambda w, dim: {"rows": 3, "added_bytes": 100}
    assert embed_keep_cmd.plan(common.Report(), ek, ["a", "b"], 512) == 200
