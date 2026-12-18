"""検索の比べの取り込み（scripts/bench/search_eval_ingest.py）が、取り込みの測定の表示を製品の埋め込みの設定に合わせることを固定する。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("bench_search_eval_ingest", ROOT / "scripts" / "bench" / "search_eval_ingest.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


sei = _load()


def test_system_embed_summary_names_the_product_setting(monkeypatch):
    ilc = sei.ilc
    monkeypatch.setattr(ilc, "_meta", lambda args, *a, **k: {"埋め込み": "なし（SHERPA_DISABLE_EMBED=1）", "資料": "x"})
    monkeypatch.setattr(ilc, "_args", ilc._args)
    monkeypatch.setattr(ilc, "_start", ilc._start)
    sei._system_embed({"embed_provider": "ollama"})
    meta = ilc._meta(SimpleNamespace(embed="system"), {}, {}, {}, "コピー")
    assert "製品" in meta["埋め込み"] and "SHERPA_DISABLE_EMBED" not in meta["埋め込み"] and meta["資料"] == "x"
