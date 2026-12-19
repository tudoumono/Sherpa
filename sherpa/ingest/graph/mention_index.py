"""言及の辞書の控え: 全体の組立で作った言及の辞書と期を、トップフォルダごとに分けて持つ。文書単位の言及の差し替えが、全体を組み直さずに同じ線を張るのに使う。

設計: docs/design/rag.md「グラフの言及の文書単位の差し替え」
"""
from __future__ import annotations

import contextlib
import contextvars

from .mention import mention_edges_for_doc, mention_max_per_doc, mention_min_len, office_texts
from .select import top_folder

_box: contextvars.ContextVar = contextvars.ContextVar("mention_index_box", default=None)


@contextlib.contextmanager
def mention_capture():
    """with の間に組んだグラフの言及の辞書の控え（`split_by_top` の形）を受け取る入れ物 `[控え]` を返す。組まなければ空のまま。"""
    box: list = []
    token = _box.set(box)
    try:
        yield box
    finally:
        _box.reset(token)


def offer(mdict: dict, files, period_select, effective_map=None) -> None:
    """組立の Pass3 の後に呼ぶ。`mention_capture` の中なら控えを入れ物へ置く（外なら何もしない）。"""
    box = _box.get()
    if box is not None:
        box[:] = [split_by_top(mdict, files, period_select, effective_map)]


def split_by_top(mdict: dict, files, period_select, effective_map=None) -> dict:
    """言及の辞書（`_mention_dictionary` の 1 つ目）と期を、トップフォルダごとの `{トップフォルダ: {"names": {名前: [[ラベル, rel, 鍵]]}, "periods": {rel: [期, 期の置き場, 最新か, 最新の根拠]}}}` に分ける。
    トップフォルダの無い登録フォルダ直下は None。`periods` は期を見分けたときだけ、期の中のファイルの分を持つ（最新か・根拠は `overlay.mark_latest_nodes` と同じ値・無ければ None）。
    """
    tops: dict = {}

    def _top(rel: str) -> dict:
        return tops.setdefault(top_folder(rel), {"names": {}, "periods": {}})
    for name, targets in mdict.items():
        for label, rel, key in targets:
            _top(rel)["names"].setdefault(name, []).append([label, rel, key])
    if period_select is not None:
        from .overlay import latest_mark
        for _rp, rel in files:
            period = period_select.period_of(rel)
            if period is not None:
                latest, basis = latest_mark(effective_map, rel)
                _top(rel)["periods"][rel] = [period, period_select.place_of(rel), latest, basis]
    return tops


def doc_mentions(world_dir, world_id: str, entries, load_top) -> tuple[list, list]:
    """`entries`（`[(原本の Path, rel)]`）の文書の言及を、全体の組立の Pass3 と同じ選び方と同じ関数（`mention_edges_for_doc`）で張る。
    辞書と期は控えの、その文書のトップフォルダの分（`load_top(トップフォルダ)`・無ければ None）を使う。戻りは `(Document ノード, 言及の線)`。
    """
    from .build import graph_files
    nodes: dict = {}
    edges: list = []
    flags: list = []
    tops: dict = {}
    for rel, text in office_texts(world_dir, world_id, graph_files(world_dir, world_id, entries), flags, subset=True):
        top = rel.partition("/")[0] if "/" in rel else None
        if top not in tops:
            tops[top] = load_top(top) or {"names": {}, "periods": {}}
        mention_edges_for_doc(rel, text, tops[top]["names"], mention_min_len(), mention_max_per_doc(), world_id, nodes, edges, flags)
    for node in nodes.values():
        hit = tops[node["top_scope"]]["periods"].get(node["path"])
        if hit:
            node["period"], node["period_place"] = hit[0], hit[1]
            if len(hit) > 2 and hit[2] is not None:
                node["latest"] = hit[2]
                if hit[3] is not None:
                    node["latest_basis"] = hit[3]
    return list(nodes.values()), edges
