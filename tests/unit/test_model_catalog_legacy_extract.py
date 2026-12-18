"""前の版の DB から引き継いだ使えるモデルの一覧（`model_catalog.carry_legacy_extract`）。"""
from __future__ import annotations

import pytest

from sherpa import model_catalog as mc

pytestmark = pytest.mark.unit

OLD_SEED = {  # 前の版が初回の起動で DB に種まきした形（render は空・extract に既定）
    "openai": {"chat": {"allowed": ["gpt-5.5"], "default": "gpt-5.5"},
               "intent": {"allowed": ["gpt-5.4-mini"], "default": "gpt-5.4-mini"},
               "subsearch": {"allowed": ["gpt-5.4-mini"], "default": "gpt-5.4-mini"},
               "extract": {"allowed": ["gpt-5.5", "gpt-5.4-mini"], "default": "gpt-5.5"},
               "render": {"allowed": [], "default": ""}},
    "ollama": {"extract": {"allowed": ["qwen2.5"], "default": "qwen2.5"}, "render": {"allowed": [], "default": ""}},
}


def _seed(**cells):
    import copy
    seed = copy.deepcopy(OLD_SEED)
    for usage, cell in cells.items():
        seed["openai"][usage] = cell
    return seed


def test_extract_only_is_carried_to_render_with_azure_deployment_name():
    """1・4: extract だけ管理者が変えた前の環境は、そのデプロイ名が render の実効値と画面の値になる。"""
    sys = {"model_catalog": _seed(extract={"allowed": ["my-azure-deploy"], "default": "my-azure-deploy"})}
    assert mc.resolve_model("openai", "render", None, sys) == "my-azure-deploy"
    view = mc.carry_legacy_extract(sys["model_catalog"])
    assert view["openai"]["render"] == {"allowed": ["my-azure-deploy"], "default": "my-azure-deploy"}
    assert not any(u in view["openai"] for u in mc.RETIRED_USAGES)


def test_explicit_render_wins_over_extract():
    """2: render に明示の設定があれば、それを使う。"""
    sys = {"model_catalog": _seed(extract={"allowed": ["old-deploy"], "default": "old-deploy"},
                                  render={"allowed": ["render-deploy"], "default": "render-deploy"})}
    assert mc.resolve_model("openai", "render", None, sys) == "render-deploy"
    assert mc.carry_legacy_extract(sys["model_catalog"])["openai"]["render"]["default"] == "render-deploy"


def test_neither_set_keeps_builtin_default():
    """3: extract も render も既定のままなら、render は組み込みの既定（前の版の実効値と同じ）。"""
    sys = {"model_catalog": _seed()}
    assert mc.resolve_model("openai", "render", None, sys) == "gpt-5.5"
    assert mc.resolve_model("ollama", "render", None, sys) == "qwen2.5"


def test_new_install_unchanged():
    """7: 新しく入れた環境（保存値なし）の既定は変えない。"""
    assert mc.get_catalog({}) == mc.get_catalog({"model_catalog": None})
    assert mc.resolve_model("openai", "render", None, {}) == "gpt-5.5"
    assert mc.carry_legacy_extract(None) is None


def test_saving_the_view_drops_extract_and_keeps_render():
    """5・6: 画面の値を送り返して保存すると、extract は消えて render に写った値が残る。その後 render を既定へ戻しても extract は効かない。"""
    sys = {"model_catalog": _seed(extract={"allowed": ["my-azure-deploy"], "default": "my-azure-deploy"})}
    view = mc.carry_legacy_extract(sys["model_catalog"])
    view["openai"]["chat"] = {"allowed": ["chat-deploy"], "default": "chat-deploy"}
    saved = mc.validate_catalog(view)
    assert saved["openai"]["render"]["default"] == "my-azure-deploy" and "extract" not in saved["openai"]
    saved["openai"]["render"] = {"allowed": [], "default": ""}
    reset = mc.validate_catalog(saved)
    assert mc.resolve_model("openai", "render", None, {"model_catalog": reset}) == "gpt-5.5"


def test_unknown_usage_still_rejected():
    with pytest.raises(ValueError, match="未知の用途"):
        mc.validate_catalog({"openai": {"nonexistent": {"allowed": ["x"], "default": "x"}}})


def test_retired_providers_and_usages_from_august_september_versions_are_dropped():
    """8〜9 月の版が残しうる撤去済みの提供元（gemini・bedrock）と用途（route）があっても、保存も実効の値も通る。知らない名前は断る。"""
    seed = _seed(route={"allowed": ["gpt-5.4-mini"], "default": "gpt-5.4-mini"})
    seed["gemini"] = {"chat": {"allowed": ["gemini-2.5-pro"], "default": "gemini-2.5-pro"}}
    seed["bedrock"] = {"chat": {"allowed": ["claude-x"], "default": "claude-x"}}
    saved = mc.validate_catalog(mc.carry_legacy_extract(seed))
    effective = mc.get_catalog({"model_catalog": seed})
    assert not {"gemini", "bedrock"} & (set(saved) | set(effective))
    assert "route" not in saved["openai"] and "route" not in effective["openai"]
    with pytest.raises(ValueError, match="プロバイダ"):
        mc.validate_catalog({"acme": {"chat": {"allowed": ["x"], "default": "x"}}})


def test_old_empty_render_cell_falls_back_to_builtin_and_screen_matches():
    """前の版が置いた空の render（extract は前の版の既定のまま）は外し、画面・実効値・許可の判定が組み込みの既定でそろう。"""
    seed = {"ollama": {"extract": {"allowed": ["qwen2.5"], "default": "qwen2.5"}, "render": {"allowed": [], "default": ""}}}
    view = mc.carry_legacy_extract(seed)
    assert "render" not in view["ollama"]
    sys = {"model_catalog": seed}
    assert mc.resolve_model("ollama", "render", None, sys) == "qwen2.5"
    assert mc.is_valid_model("ollama", "render", "qwen2.5", sys)


def test_payload_of_only_retired_providers_is_rejected_not_cleared():
    """撤去した提供元だけの保存や、その中の知らない用途は断る（一覧を丸ごと消さない）。"""
    with pytest.raises(ValueError, match="今の提供元"):
        mc.validate_catalog({"gemini": {"chat": {"allowed": ["g"], "default": "g"}}})
    with pytest.raises(ValueError, match="未知の用途"):
        mc.validate_catalog({"gemini": {"nonexistent": {"default": "x"}}, "openai": {}})


@pytest.mark.parametrize("extract_default, expected", [("deploy", "deploy"), ("gpt-5.5", "gpt-5.5")])
def test_render_candidates_without_default_are_kept_and_screen_matches(extract_default, expected):
    """前の版で render に候補だけあり既定が空なら、候補を残し、前の版の実効値（extract の既定）を既定として補う。"""
    seed = {"openai": {"extract": {"allowed": [extract_default], "default": extract_default},
                       "render": {"allowed": ["other"], "default": ""}}}
    view = mc.carry_legacy_extract(seed)
    assert view["openai"]["render"] == {"allowed": [expected, "other"], "default": expected}
    sys = {"model_catalog": seed}
    assert mc.resolve_model("openai", "render", None, sys) == expected
    assert mc.is_valid_model("openai", "render", "other", sys) and mc.is_valid_model("openai", "render", expected, sys)
    saved = mc.validate_catalog(view)
    assert saved["openai"]["render"]["allowed"] == [expected, "other"]


def test_payload_with_only_retired_usages_is_rejected():
    """今の提供元でも、撤去した用途だけの保存は断る（一覧を丸ごと消さない）。None による既定へのリセットは通る。"""
    with pytest.raises(ValueError, match="今の提供元"):
        mc.validate_catalog({"openai": {"intent": {"allowed": ["x"], "default": "x"}}})
    assert mc.validate_catalog(None) is None


def test_clearing_current_render_only_is_a_reset_not_an_error():
    """撤去した項目を含まない、今の render を空にするだけの保存は、これまでどおり既定へのリセットとして通る。"""
    assert mc.validate_catalog({"openai": {"render": {"allowed": [], "default": ""}}}) is None
