"""移行の道具の経路の判定が、旧の 3 つの版と今の版の実際の関数の答え（golden.json）と全部の組み合わせで一致すること。
答えの表は tests/fixtures/upgrade_routes/make_golden.py で作る。
"""
from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest

from scripts.upgrade_parts import facts, routes

GOLDEN = Path(__file__).resolve().parents[1] / "fixtures" / "upgrade_routes" / "golden.json"
_CODE = {"external": "e", "ollama": "o", "none": "n"}
_NAMES = ("cli", "auth_json", "key", "research", "default", "sandbox")


def _rows():
    g = json.loads(GOLDEN.read_text(encoding="utf-8"))
    ax = g["axes"]
    users = list(itertools.product(ax["user_agent"], ax["user_provider"]))
    for lineage, rows in g["rows"].items():
        for r in rows:
            key, u, j = r.split(":")
            vals = [{"True": True, "False": False}.get(v, v) for v in key.split(",")]
            yield lineage, routes.System(**dict(zip(_NAMES, vals))), list(zip(users, u.split())), list(zip(ax["user_provider"], j))


def test_every_combination_matches_the_real_functions():
    mismatches = []
    n = 0
    for lineage, s, users, jobs in _rows():
        for (agent, provider), want in users:
            a = routes.answer(lineage, s, agent, provider)
            got = _CODE[a.chat] + _CODE[a.personal] + ("1" if a.personal_content else "0")
            n += 1
            if got != want:
                mismatches.append((lineage, s, agent, provider, want, got))
        for provider, want in jobs:
            n += 1
            if _CODE[routes.job(lineage, s, provider)] != want:
                mismatches.append((lineage, s, "job", provider, want))
    assert n > 20000
    assert mismatches == []


def test_golden_covers_three_old_lineages_and_new():
    g = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert set(g["rows"]) == {"v0198", "v0198b", "oct", "new"}


def _sys(**kw):
    base = {"cli": True, "auth_json": True, "key": "none", "research": "", "default": "", "sandbox": True}
    return routes.System(**{**base, **kw})


def test_simple_user_on_local_ai_turns_external_when_auth_exists():
    old, new = _sys(), _sys()
    assert "simple" in routes.user_routes("oct", old, new, "simple", "")


def test_simple_user_already_external_is_not_a_change():
    old, new = _sys(key="real", research="openai"), _sys(key="real")
    assert "simple" not in routes.user_routes("oct", old, new, "simple", "openai")


def test_unknown_cli_or_auth_counts_as_change():
    old = _sys(cli=None)
    assert "unselected" in routes.user_routes("v0198", old, _sys(), "", "")
    assert "unselected" in routes.user_routes("v0198", _sys(auth_json=None, cli=True), _sys(), "", "")


def test_unknown_family_tries_every_lineage():
    # 10 月の系統では Codex で個人ファイルを送っていたが、系統が決められなければ送っていなかった系統も試す
    s = _sys()
    assert "personal_only" not in routes.user_routes("oct", s, s, "codex", "openai")
    assert "personal_only" in routes.user_routes(None, s, s, "codex", "openai")


def test_v0198_personal_only_turns_external_even_when_simple_ai_was_external():
    old, new = _sys(key="real", research="openai"), _sys(key="real")
    assert "personal_only" in routes.user_routes("v0198", old, new, "codex", "openai")


def test_jobs_admin_ollama_turns_external_even_with_explicit_external_default():
    old, new = _sys(default="openai"), _sys(default="openai")
    assert routes.jobs_route("oct", old, new, "ollama")
    assert not routes.jobs_route("oct", old, new, "openai")


def test_invalid_stored_values_fold_to_bad():
    assert routes.norm(3) == "bad"
    assert routes.norm("Gemini") == "bad"
    assert routes.norm(" Ollama ") == "ollama"


@pytest.mark.parametrize("text,want", [("def personal_only_provider_for(", "oct"), ("def other(", "v0198")])
def test_family_from_old_tree(tmp_path, text, want):
    p = tmp_path / "sherpa" / "providers"
    p.mkdir(parents=True)
    (p / "__init__.py").write_text(text, encoding="utf-8")
    assert facts.family(tmp_path) == want
    assert facts.family(tmp_path / "none") is None


def test_simple_user_whose_destination_does_not_change_only_needs_converting():
    # 旧も新（自動へ戻した後）も Ollama
    s = _sys(auth_json=False)
    assert "simple" not in routes.user_routes("oct", s, s, "simple", "")


def test_simple_user_whose_destination_changes_away_from_external_still_counts():
    # 旧は簡易の AI が外部、自動へ戻すと Ollama（送り先が違うので、戻すだけでは済ませない）
    old, new = _sys(auth_json=False, key="real", research="openai", default="ollama"), _sys(auth_json=False, key="real", default="ollama")
    assert "simple" in routes.user_routes("oct", old, new, "simple", "openai")
