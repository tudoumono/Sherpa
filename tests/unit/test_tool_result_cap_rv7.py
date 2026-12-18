"""道具の結果の大きさの変更の、敵対レビュー 7 巡目の指摘の再現の試験（ripgrep の結果の削る順）。"""
from __future__ import annotations

import json

from sherpa import mcp_result_clip

_BUDGET = 10_730


def _bytes(v) -> int:
    return len(json.dumps(v, ensure_ascii=False).encode("utf-8"))


def _clip(result):
    return mcp_result_clip._clip_tool_result(result, "ripgrep_search", {"query": "x"}, max_bytes=_BUDGET)


def test_truncated_docs_are_cut_first_and_the_hits_and_continuation_stay_structured():
    result = {"hits": [{"doc_id": f"src/b{i:02d}.cbl", "line": 1, "text": "x" * 20} for i in range(20)],
              "truncated": True, "next_offset": 20,
              "truncated_docs": [f"docs/{'長' * 180}{i:02d}.md" for i in range(20)]}   # 1 件 550 バイトほど
    out, clipped = _clip(result)
    assert clipped and _bytes(out) <= _BUDGET and isinstance(out.get("hits"), list)   # JSON の断片にしない
    assert len(out["hits"]) == 20 and out["next_offset"] == 20
    assert 0 < len(out["truncated_docs"]) < 20 and out["truncated_docs_total"] == 20


def test_a_partial_first_hit_that_is_ocr_gives_no_continuation_and_counts_the_ocr_cut():
    result = {"hits": [{"doc_id": f"img/o{i}.png", "line": 1, "text": "y" * 20_000, "source": "ocr"} for i in range(2)],
              "truncated": True, "truncated_docs": [f"docs/{'長' * 150}{i:02d}.md" for i in range(20)]}
    out, clipped = _clip(result)
    assert clipped and _bytes(out) <= _BUDGET and out["partial_hit"] is True
    assert "next_offset" not in out and out["ocr_hits_clipped"] == 1


def test_a_partial_first_hit_that_is_body_continues_from_the_next_body_hit_and_counts_all_ocr():
    result = {"hits": [{"doc_id": "src/b.cbl", "line": 1, "text": "x" * 20_000}]
              + [{"doc_id": f"img/o{i}.png", "line": 1, "text": "y", "source": "ocr"} for i in range(3)], "truncated": True}
    out, _ = _clip(result)
    assert out["partial_hit"] is True and out["next_offset"] == 1 and out["ocr_hits_clipped"] == 3


def test_a_single_ocr_hit_returned_partially_is_not_counted_as_clipped():
    result = {"hits": [{"doc_id": "img/o.png", "line": 1, "text": "y" * 20_000, "source": "ocr"}], "truncated": True}
    out, _ = _clip(result)
    assert out["partial_hit"] is True and len(out["hits"]) == 1 and "ocr_hits_clipped" not in out
