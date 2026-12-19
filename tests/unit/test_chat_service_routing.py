"""出典、範囲とレンズの選択、縮退時の処理と回答の仕上げ。"""
from __future__ import annotations

import logging

import pytest

from sherpa import chat_finalize as CF
from sherpa import chat_service as CS
from sherpa import scope_sel


def test_sources_exclude_control_file_and_carry_no_importance(monkeypatch):
    # `_重要度.txt`（設定ファイル自体）は出典に出さない・重要度の欄は付けない
    monkeypatch.setattr(CS.worlds, "world_dir", lambda w: None)
    out = CS._sources(["a.md", "_重要度.txt", "4期/_重要度.txt"], "v1")
    assert [s["doc_id"] for s in out] == ["a.md"] and set(out[0]) == {"doc_id", "download_url"}


# ---- 固定文言の縮退（Neo4j 安全弁） ----

def test_impact_overload_result_shape_is_fixed_and_preserves_scope_meta():
    r = CS._impact_overload_result("消費税率を変えたら", "w1", None)  # 範囲の記録が無い（未選択）
    env, decision = r["env"], r["decision"]
    assert env["lens"] == "impact" and env["headline"] == CS.GRAPH_OVERLOAD_USER_MESSAGE
    assert env["summary"] == {"total": 0} and env["data"] == {} and env["sources"] == []
    assert env["scope"] == {"world": "w1", "scope_paths": [], "source": "none", "layer": "both", "layer_applied": False}
    assert decision["lens"] == "impact" and decision["input"] == "消費税率を変えたら"
    sm = {"world": "w1", "scope_paths": ["4期/設計"], "source": "explicit"}
    assert CS._impact_overload_result("m", "w1", sm)["env"]["scope"] == {**sm, "layer_applied": False}


# ---- _resolve_scope / _resolve_lens ----

_TOOLS_ALL = {"grep": True, "fulltext": True, "graph": True}
_DEFAULT_SCOPE = {"world": "w1", "scope_paths": [], "source": "all", "layer": "both", "lens_source": "auto",
                  "lens_block": None, "web_search": False, "depth_profile": "standard", "tools": _TOOLS_ALL}


def test_resolve_scope_defaults_and_valid_layer_passthrough():
    assert CS._resolve_scope("質問", "w1", scope_sel.ALL) == _DEFAULT_SCOPE
    assert CS._resolve_scope("質問", "w1", [])["source"] == "none"  # 空は未選択（全体にしない）
    assert CS._resolve_scope("質問", "w1", ["4期/設計"], "code") == {
        **_DEFAULT_SCOPE, "scope_paths": ["4期/設計"], "source": "explicit", "layer": "code"}


@pytest.mark.parametrize("kwargs,key,expected", [
    ({"lens_source": "explicit"}, "lens_source", "explicit"),
    ({"lens_source": "slash"}, "lens_source", "slash"),
    ({"lens_source": "slash", "lens_block": "qa"}, "lens_block", "qa"),    # スラッシュでもブロックの継続設定を保持
    ({"web_search": True}, "web_search", True),
    ({"depth_profile": "standard"}, "depth_profile", "standard"),
    ({"depth_profile": "deep"}, "depth_profile", "deep"),
    ({"depth_profile": "max"}, "depth_profile", "max"),
    ({"tools": {"grep": False, "fulltext": True, "graph": True}}, "tools",
     {"grep": False, "fulltext": True, "graph": True}),
])
def test_resolve_scope_passthrough(kwargs, key, expected):
    assert CS._resolve_scope("質問", "w1", [], **kwargs)[key] == expected


@pytest.mark.parametrize("kwargs", [
    {"layer": "bogus"}, {"depth_profile": "bogus"}, {"tools": {"grep": False, "fulltext": False, "graph": False}},
], ids=["layer", "depth_profile", "tools_all_off"])
def test_resolve_scope_invalid_value_raises(kwargs):
    """省略（None）だけが既定・内部の不正値は ValueError（fail-loud）。"""
    args = ("質問", "w1", [], kwargs.pop("layer")) if "layer" in kwargs else ("質問", "w1", [])
    with pytest.raises(ValueError):
        CS._resolve_scope(*args, **kwargs)


@pytest.mark.parametrize("lens_in,message,expected", [
    (None, "消費税率を変えたい", (None, "auto", None, "消費税率を変えたい")),
    ("auto", "消費税率を変えたい", (None, "auto", None, "消費税率を変えたい")),
    ("impact", "消費税率を変えたい", ("impact", "explicit", "impact", "消費税率を変えたい")),
    # スラッシュ接頭辞は ChatReq.lens より優先し本文から除く・ブロックの継続設定は lens_block に残す
    ("qa", "/影響 消費税率を変えたい", ("investigate", "slash", "qa", "消費税率を変えたい")),
    (None, "/原因 x", ("investigate", "slash", None, "x")),
    (None, "/内容 x", ("investigate", "slash", None, "x")),
    (None, "/作成 x", ("author", "slash", None, "x")),
    (None, "これは /影響 ではない", (None, "auto", None, "これは /影響 ではない")),
])
def test_resolve_lens(lens_in, message, expected):
    assert CS._resolve_lens(lens_in, message) == expected


# ---- 巡の縮退・履歴の混入・_known_terms ----

def _fake_provider_gen(events):
    def _gen():
        for ev in events:
            if isinstance(ev, BaseException):
                raise ev
            yield ev
    return _gen()


def test_degrade_overload_passthrough_converts_overload_and_does_not_swallow_others(caplog):
    from sherpa.ingest.world_neo4j import GraphQueryOverloadError
    events = [{"type": "node", "id": "n1"}, {"type": "_result", "env": {"headline": "ok"}, "decision": {}}]
    assert list(CS._degrade_overload(_fake_provider_gen(events), "m", "w1", None)) == events

    events = [{"type": "node", "id": "tool-graph"}, GraphQueryOverloadError("timeout", world="w1")]
    with caplog.at_level(logging.WARNING, logger="sherpa"):
        out = list(CS._degrade_overload(_fake_provider_gen(events), "消費税率", "w1", None))
    assert len(out) == 2 and out[0] == {"type": "node", "id": "tool-graph"}
    assert out[1]["type"] == "_result" and out[1]["env"]["headline"] == CS.GRAPH_OVERLOAD_USER_MESSAGE
    assert out[1]["decision"]["lens"] == "impact"
    assert any("安全弁で縮退" in r.getMessage() and "w1" in r.getMessage() for r in caplog.records)

    with pytest.raises(RuntimeError):
        list(CS._degrade_overload(_fake_provider_gen([RuntimeError("boom")]), "m", "w1", None))


def test_history_does_not_leak_into_message_for_confirm_id_or_routing():
    from sherpa import chat_router
    history = [{"role": "user", "content": "選択: 影響を調べる\n確認ID: ask-0011\n元の依頼: 消費税率を変えたい"},
               {"role": "assistant", "content": "影響分析の結果です。"}]
    assert "確認ID" in history[0]["content"]
    current_message = "追加で教えて"
    assert chat_router._resume_lens(current_message) == (None, None)


class _CSFakeRecord:
    def __init__(self, d):
        self._d = d

    def data(self):
        return dict(self._d)


class _CSFakeResult:
    def __init__(self, rows):
        self._rows = rows

    def __iter__(self):
        return iter(_CSFakeRecord(r) for r in self._rows)

    def consume(self):
        pass


class _CSFakeSession:
    def __init__(self, rows=None, raise_exc=None):
        self._rows = rows or []
        self._raise_exc = raise_exc

    def run(self, query, **params):
        if self._raise_exc is not None:
            raise self._raise_exc
        return _CSFakeResult(self._rows)


def test_known_terms_degrades_softly_and_keeps_shape(caplog):
    from neo4j.exceptions import Neo4jError

    from sherpa import lens_service as LS
    exc = Neo4jError._hydrate_neo4j(
        code="Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration", message="timed out")
    with caplog.at_level(logging.WARNING, logger="sherpa"):
        assert CS._known_terms(_CSFakeSession(raise_exc=exc), "w1") == []
    assert any("タイムアウト" in r.getMessage() for r in caplog.records)
    caplog.clear()
    rows = [{"name": f"NODE{i}"} for i in range(LS._NEO4J_MAX_ROWS + 5)]
    with caplog.at_level(logging.WARNING, logger="sherpa"):
        assert len(CS._known_terms(_CSFakeSession(rows=rows), "w1")) == LS._NEO4J_MAX_ROWS
    assert any("緊急天井" in r.getMessage() for r in caplog.records)
    assert CS._known_terms(_CSFakeSession(rows=[{"name": "TAXCALC"}, {"name": None}, {"name": "TAX-RATE"}]),
                           "w1") == ["TAXCALC", "TAX-RATE"]


# ---- _build_router ----

_CONFIRM_FIRST = "税率の一覧を Excel にまとめて。確認してから進めて。"


def test_build_router_explicit_lens_bypasses_heuristic():
    d = CS._build_router([], {}, can_ask=True, explicit_lens="impact")("消費税の仕様は？")
    assert d["lens"] == "impact" and d["reason"] == "明示指定"


@pytest.mark.parametrize("can_ask,expected", [(True, "clarify"), (False, "impact")])
def test_build_router_confirm_first_overrides_explicit_lens_only_when_can_ask(can_ask, expected):
    """「確認してから進めて」は明示指定より優先する（確認カードを出せないときは明示指定がそのまま適用）。"""
    assert CS._build_router([], {}, can_ask=can_ask, explicit_lens="impact")(_CONFIRM_FIRST)["lens"] == expected


def test_build_router_confirm_first_embeds_scope_meta_tools():
    """確認カードに `scope_meta["tools"]` を載せる（無いと再送時に全 ON へ復元される）。"""
    sm = {"world": "w1", "scope_paths": [], "source": "all", "layer": "both",
          "tools": {"grep": False, "fulltext": False, "graph": True}}
    d = CS._build_router([], {}, can_ask=True, scope_meta=sm)(_CONFIRM_FIRST)
    assert d["lens"] == "clarify" and d["question"]["tools"] == sm["tools"]
    d = CS._build_router([], {}, can_ask=True, scope_meta=None)(_CONFIRM_FIRST)
    assert d["question"]["tools"] is None


# ---- _no_genuine_results / _retry_hints / _finalize ----

def _env(sources, scope, data=None):
    """`data` 省略時は通常の検索結果 envelope を模す非空 dict。明示エラーは `data={}` を渡す。"""
    return {"sources": sources, "scope": scope, "data": data if data is not None else {"type": "qa"}}


def _scope(scope_paths=(), layer="both", applied=True, **extra):
    return {"scope_paths": list(scope_paths), "source": "explicit" if scope_paths else "all",
            "layer": layer, "layer_applied": applied, **extra}


def test_no_genuine_results():
    assert CF._no_genuine_results(_env([], {})) is True
    assert CF._no_genuine_results(_env(["doc1"], {})) is False
    assert CF._no_genuine_results(_env([], {"scope_paths": ["4期/"]}, data={})) is False   # 明示エラーは data={}


_SCOPE_HINT = {"kind": "scope", "label": "範囲を全体に広げる", "action": {"scope_all": True}}


@pytest.mark.parametrize("scope,expected", [
    (_scope(["4期/設計"]), [_SCOPE_HINT]),
    (_scope(layer="docs"), [{"kind": "layer", "label": "コードも含めて探す（今は資料のみ）", "action": {"layer": "both"}}]),
    (_scope(layer="code"), "資料も含めて探す（今はコードのみ）"),
    (_scope(["4期/"], layer="docs", applied=False), [_SCOPE_HINT]),     # layer 非適用の層は案内しない
    (_scope(), []),                                                      # 最も緩い
    (_scope(depth_profile="standard"), []),                              # 調べる深さの案内は無い
    # 検索経路トグル
    (_scope(tools={"grep": False, "fulltext": False, "graph": True}),
     [{"kind": "tools", "label": "OFF にした検索を戻す", "action": {"tools": _TOOLS_ALL}}]),
    (_scope(tools=_TOOLS_ALL), []),
], ids=["scope", "layer_docs", "layer_code", "layer_not_applied", "loosest", "no_depth_hint", "tools_off",
        "tools_all_on"])
def test_retry_hints(scope, expected):
    hints = CF._retry_hints(_env([], scope))
    if isinstance(expected, str):
        assert hints[0]["label"] == expected
    else:
        assert hints == expected


def test_retry_hints_order():
    scope = _scope(["4期/"], layer="docs", depth_profile="deep", tools={"grep": False, "fulltext": True, "graph": True})
    assert [h["kind"] for h in CF._retry_hints(_env([], scope))] == ["scope", "layer", "tools"]


def test_finalize_attaches_and_omits_retry_hints():
    out = CF._finalize(_env([], _scope(["4期/"])), {"lens": "qa", "reason": "既定（検索）"})
    assert out["retry_hints"] == [_SCOPE_HINT]
    assert "retry_hints" not in CF._finalize(_env(["doc1"], _scope()), {"lens": "qa", "reason": "既定（検索）"})


def test_finalize_no_retry_hints_for_explicit_error_envelope():
    env = _env([], _scope(["4期/"], layer="docs"), data={})
    env["headline"] = "下調べAIでの調査がうまくいきませんでした。設定を確認するか、下調べ機能をOFFにしてください。"
    out = CF._finalize(env, {"lens": "qa", "reason": "下調べ設定の不正"})
    assert "retry_hints" not in out and out["headline"] != CF._NO_RESULTS_EVEN_AT_LOOSEST_HEADLINE


def test_finalize_keeps_body_with_notice_when_loosest_and_no_hints_qa():
    env = _env([], _scope())
    env["headline"] = "該当する記述は見つかりませんでした（確証なし）。検索語を変えて試してください。"
    out = CF._finalize(env, {"lens": "qa", "reason": "既定（検索）"})
    assert "retry_hints" not in out and out["body"].startswith("該当する記述は見つかりませんでした")
    assert [n["kind"] for n in out["notices"]] == ["no_sources"]
    # 本文が空のときだけ固定文が本文になる。
    empty = _env([], _scope())
    empty["headline"] = ""
    assert CF._finalize(empty, {"lens": "qa", "reason": "既定（検索）"})["body"] == CF._NO_RESULTS_EVEN_AT_LOOSEST_HEADLINE


def test_finalize_keeps_codex_body_with_notice_when_no_sources():
    env = _env([], _scope(), data={"citations": []})
    env["headline"] = "本文です。"
    env["codex_result"] = True
    out = CF._finalize(env, {"lens": "qa", "reason": "既定（検索）"})
    assert out["headline"] == f"{CF._CODEX_NO_SOURCES_NOTICE}\n\n本文です。"


@pytest.mark.parametrize("task_id,replaced", [("main", False), ("sub:worker", True)])
def test_finalize_budget_headline_kept_only_for_main_task_id(task_id, replaced):
    """予算到達の固定 headline は task_id=="main" のときだけ守る（ハイブリッド sub: は従来どおり置換）。"""
    env = _env([], _scope(), data={"evidence_packet": {"task_id": task_id, "stop_reason": "turns_exhausted"}})
    env["headline"] = "調査が上限に達したため、ここまでに確認できた内容のみをお伝えします。"
    out = CF._finalize(env, {"lens": "qa", "reason": "既定（検索）"})
    assert "retry_hints" not in out
    assert out["body"] == env["body"] and bool(out["notices"]) is replaced   # 本文は置換せず、予算到達以外は注記を足す


def test_finalize_keeps_partial_headline_when_codex_stopped_early_even_with_zero_sources():
    env = _env([], _scope(), data={"citations": []})
    env["headline"] = "続いて関連ファイルを確認します。"
    env["codex_stopped_early"] = True
    out = CF._finalize(env, {"lens": "qa", "reason": "既定（検索）"})
    assert out["headline"] == "続いて関連ファイルを確認します。"
    assert any(h["kind"] == "resume" for h in out["retry_hints"])


def test_finalize_does_not_replace_headline_for_impact_even_when_loosest():
    env = _env([], _scope(applied=False))
    env["headline"] = "「税率」の影響先は見つかりませんでした（表記ゆれ、または影響なし）。"
    out = CF._finalize(env, {"lens": "impact", "reason": "変更・影響の語"})
    assert "retry_hints" not in out
    assert out["headline"] == "「税率」の影響先は見つかりませんでした（表記ゆれ、または影響なし）。"


# `_finalize` が `env["stop_kind"]` を立てる配線（各値の導出は test_stop_kind.py が固定する）
_BUDGET_PACKET = {"evidence_packet": {"task_id": "main", "stop_reason": "turns_exhausted"}}


@pytest.mark.parametrize("sources,data,extra,expected", [
    (["doc1"], None, {}, "completed"),
    ([], _BUDGET_PACKET, {"headline": "調査が上限に達したため、ここまでに確認できた内容のみをお伝えします。"}, "budget"),
    ([], {"evidence_packet": {"task_id": "main", "stop_reason": "evaluation_blocked"}}, {}, "no_evidence"),
    ([], {"citations": []}, {"headline": "続いて関連ファイルを確認します。", "codex_stopped_early": True},
     "codex_partial"),
    ([], {}, {"headline": "Codex に接続できませんでした。", "codex_silent_failure": True}, "codex_silent"),
    ([], {}, {"headline": "同じ会話で別の依頼を実行中です。", "busy": True}, None),
    ([], {}, {"headline": "下調べAIでの調査がうまくいきませんでした。", "agentic_failure": "error"}, None),
])
def test_finalize_sets_stop_kind(sources, data, extra, expected):
    env = {**_env(sources, _scope(), data=data), **extra}
    out = CF._finalize(env, {"lens": "qa", "reason": "既定（検索）"})
    assert out.get("stop_kind") == expected
    if expected is None:
        assert "stop_kind" not in out


# ---- グラフ縮退の告知と計数（_finalize） ----

def test_finalize_turns_graph_degraded_into_notice_and_limit():
    env = {"headline": "該当箇所が 3件見つかりました。", "summary": {"total": 3},
           "data": {"citations": [{"doc_id": "a.md"}]}, "sources": [], "graph_degraded": "graph_reingest_required"}
    out = CF._finalize(env, {"lens": "troubleshoot", "reason": "テスト"})
    assert "graph_degraded" not in out                        # 閉じたコードは公開しない
    assert out["headline"].startswith("関係のつながりの情報が古いため")
    assert out["headline"].endswith("該当箇所が 3件見つかりました。")
    assert out["limits"]["graph_reingest_required"] is True

    env = {"headline": "本文", "summary": {"total": 0}, "data": {"citations": []}, "sources": [],
           "graph_degraded": "graph_unavailable"}
    out = CF._finalize(env, {"lens": "impact", "reason": "テスト"})
    assert "接続できなかった" in out["headline"] and out["limits"] == {"backend_unavailable_graph": True}


def test_finalize_graph_degraded_notice_survives_no_results_headline():
    """0 件案内は headline を全置換する——縮退の告知は案内の前に付く（0 件でも伝える）。"""
    env = {"headline": "該当する記述は見つかりませんでした。", "summary": {"total": 0},
           "data": {"citations": []}, "sources": [],
           "scope": {"world": "w1", "scope_paths": [], "source": "all", "layer": "both", "depth_profile": "max"},
           "graph_degraded": "graph_unavailable"}
    out = CF._finalize(env, {"lens": "qa", "reason": "テスト"})
    assert "関係のつながりをたどる検索に接続できなかったため" in out["headline"]
    assert out["headline"].endswith("該当する記述は見つかりませんでした。")
    assert {n["kind"] for n in out["notices"]} == {"graph_degraded", "no_sources"}
    assert out["limits"]["backend_unavailable_graph"] is True
