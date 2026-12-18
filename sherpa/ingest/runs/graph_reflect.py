"""グラフの組み立ての入口と、rag の書き換えの後にグラフを追いつかせる処理。"""
from __future__ import annotations

import logging

from .. import doc_names, graph_doc_mentions, graph_ledger_rebuild, world_graph_service
from ...store.replace_rows import ReplaceRow
from . import ledger_rows

_log = logging.getLogger("sherpa.ingest.convert")


def build_world_graph(world: str):
    """資料フォルダの `(nodes, edges, flags)` を構築する（有効グラフの単一入口へ委譲）。"""
    return world_graph_service.build_effective_world(world)


def _reflect_graph_after_rag_rewrite(world: str, *, row: ReplaceRow, graph_out: list | None = None) -> tuple[int, int]:
    """`.rag.md` の軽量書換え後、Neo4j のグラフ（言及エッジ）を追いつかせる。

    言及エッジは `{rel}.rag.md` があればそれを本文として読む。`llm_render_pass`／`regenerate_rag_rule_only`／
    `_refresh_derived_representations` は rag.md を書き換えるが世代（world 署名）を変えないため、`_run_locked` の
    `build_world_graph`→`load_world` を経由しない。ES 反映とは独立に常に呼ぶ。
    呼び出し元が `store.world_lock(world)` を保持している前提（ロックは再入不可）。失敗は例外のまま伝播させる。
    返値は反映したノード数・関係数。
    """
    return graph_ledger_rebuild.reflect_graph(world, lambda: ledger_rows._ledger_rows(world), row=row, build_graph=doc_names.capture(lambda: build_world_graph(world), graph_out))   # 印が変わっていれば台帳も作り直す。`graph_out` があれば組んだ (ノード, 線) を残す


def reflect_doc_mentions(world: str, docs: list, *, row: ReplaceRow) -> tuple[int, int]:
    """作り直した文書 `docs`（`[(rel, 原本の Path)]`）の言及の線と Document ノードだけを、公開中のグラフの世代の中で差し替える。
    控えが使えなければ `graph_doc_mentions.IndexUnusable`（グラフは前のまま）。返値は反映した後のノード数・関係数。
    設計: docs/design/rag.md「グラフの言及の文書単位の差し替え」
    """
    return graph_doc_mentions.reflect(world, docs, row=row)


def reflect_rewritten(world: str, rels, *, row: ReplaceRow) -> str:
    """`.rag.md` を書き換えた文書 `rels` に、グラフを追いつかせる。控えが使え、どの文書の原本も引ければ文書単位で差し替え、
    そうでなければ（`rels` が無いときを含む）全体を組み直す（`_reflect_graph_after_rag_rewrite`）。使った道（`per_doc`／`full`）を返す。
    文書単位の差し替えが失敗したら（控えが使えない・Neo4j の書き込みの失敗のどれでも）全体の組み直しへ戻る（全体は前の差し替えの途中の結果を残さない）。
    呼び出し元が `store.world_lock(world)` を保持している前提。
    """
    from ... import documents
    if rels and graph_doc_mentions.usable(world) is None:
        docs = [(rel, documents.resolve(rel, world)) for rel in rels]
        if all(rp is not None for _rel, rp in docs):
            try:
                reflect_doc_mentions(world, docs, row=row)
                return "per_doc"
            except Exception:
                _log.warning("グラフの文書単位の差し替えに失敗したため、全体で組み直します: world=%s", world, exc_info=True)
    _reflect_graph_after_rag_rewrite(world, row=row)
    return "full"
