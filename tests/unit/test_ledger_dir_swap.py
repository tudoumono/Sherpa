"""調査の台帳の置き場までの道（作業フォルダの `.tmp` を含む）を確かめた直後にすり替えられても、台帳を書く関数がリンクの向こうへ書かないこと。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
os.environ["SHERPA_MCP_WORLD"] = "v1"
os.environ.pop("SHERPA_MCP_SCOPE", None)


# ===== 確かめた直後の入れ替え（書く関数） =====

def _ledger_under(base: Path):
    tmp = base / "run" / ".tmp"
    (tmp / "investigation" / "items").mkdir(parents=True)
    other = base / "other-user-ws"
    other.mkdir()
    return tmp, tmp / "investigation", other


def _swap_right_after_the_check(monkeypatch, tmp: Path, other: Path, skip: int = 0) -> list:
    """`realpath` で確かめた直後に、モデルのシェルが `.tmp` を他人の場所へのリンクへ入れ替える（時間に頼らず差し込む）。
    `skip` は入れ替えずに見送る確かめの回数（道具の入口の確かめを通した後、書く関数の確かめの直後に入れ替える）。"""
    real = os.path.realpath
    done: list = []
    seen = [0]

    def _hooked(p, *a, **k):
        out = real(p, *a, **k)
        if str(p).startswith(str(tmp)):
            seen[0] += 1
        if not done and str(p).startswith(str(tmp)) and seen[0] > skip:
            done.append(1)
            tmp.rename(tmp.with_name(".tmp-kept"))
            tmp.symlink_to(other)
        return out

    monkeypatch.setattr(os.path, "realpath", _hooked)
    return done


def _writes():
    from sherpa import investigation_ledger as IL
    item = {"id": "x1", "kind": "row", "subject": "対象", "required_checks": ["source"], "evidence": [],
            "status": "pending", "reason": "", "owner": "parent"}
    review = {"purpose": "目的", "perspectives": ["観点"], "summary": "要約", "added_items": [], "removed_items": [],
              "verdict": "mostly_answered", "extra_perspectives": [], "ts": 1.0, "terminal_count": 1}
    return {
        "item": lambda d: IL.write_item_atomic(d, item),
        "manifest": lambda d: IL.write_manifest_atomic(d, {"question_kind": "list", "created_at": "t", "items": ["x1"]}),
        "coverage": lambda d: IL.append_coverage_atomic(d, "x1", "ripgrep_search", "hit"),
        "review": lambda d: IL.append_review_atomic(d, review),
    }


@pytest.mark.parametrize("kind", ["item", "manifest", "coverage", "review"])
def test_a_swap_right_after_the_check_writes_nothing_into_the_link_target(monkeypatch, tmp_path, kind):
    tmp, ledger, other = _ledger_under(Path(os.path.realpath(tmp_path)))
    done = _swap_right_after_the_check(monkeypatch, tmp, other)
    with pytest.raises(OSError):
        _writes()[kind](ledger)
    assert done and list(other.rglob("*")) == []


@pytest.mark.parametrize("kind", ["item", "manifest", "coverage", "review"])
def test_writes_still_work_when_a_parent_of_the_ledger_is_a_link(tmp_path, kind):
    real = tmp_path / "real-users"
    real.mkdir()
    (tmp_path / "users-link").symlink_to(real)
    _, ledger, _ = _ledger_under(tmp_path / "users-link")
    _writes()[kind](Path(os.path.realpath(ledger)))
    names = {"item": "items/x1.json", "manifest": "manifest.json", "coverage": "coverage.jsonl", "review": "reviews.jsonl"}
    assert (real / "run" / ".tmp" / "investigation" / names[kind]).is_file()
