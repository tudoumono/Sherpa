"""走査した文書から台帳の行を作る。"""
from __future__ import annotations

from ... import corpus_docs, scope_infer, worlds
from .. import doc_names, importance, substage
from ...store.replace_rows import ReplaceRow


def _ledger_rows(world: str, *, sig: str | None = None) -> list:
    """走査文書を台帳行にする（doc_id＝rel_path。原本 DL はパス基準で解決するので original_path は持たない）。

    `state="unreadable"` の文書は台帳の `status` にもそのまま反映する。
    `importance`/`importance_reason`/`importance_source` は、`GET /documents` の台帳高速経路が実走査せず返せるよう、
    ここで `importance.resolve_for_world` を1回だけ実行して materialize する（値が無ければ3キーとも付けない）。
    `root` と `files`（`scope_infer.safe_files(root)` の list）はここで1回だけ確定し、重要度解決と文書列挙に同じ `root`/`files`/`sig` を渡す
    （木を何度も歩かないため。`sig` は呼び出し元 `_run_locked` が確定済みの署名を渡せる）。
    """
    root = worlds.world_dir(world)
    if not root:
        return []
    files = list(scope_infer.safe_files(root, also=worlds.archives_dir(world)))
    res_map = importance.resolve_for_world(world, root=root, files=files, sig=sig)
    # 守ること: 台帳に残す `md_path` は公開した後の場所（公開前のステージングを読んでいても）
    return [_ledger_row({**d, "md_path": worlds.published_derived_path(world, d.get("md_path"))}, res_map.get(d["name"]))
            for d in corpus_docs.world_documents(world, root=root, files=files)]


def _ledger_rows_step(world: str, sig: str | None) -> list:
    """`_ledger_rows` を小さな段（台帳の行を作る）として進み具合に出す。"""
    with substage.step("ledger_rows", "台帳の行を作っています"):
        return _ledger_rows(world, sig=sig)


def _ledger_row(d: dict, res) -> dict:
    """`corpus_docs` の文書 1 件と重要度の解決結果から、台帳の 1 行を作る。"""
    status = "unreadable" if d.get("state") == "unreadable" else "indexed"
    row = {"name": d["name"], "layer": "version", "scope_path": d.get("top_scope"),
           "doctype": d.get("doctype"), "branch": d.get("branch"),
           "original_path": None, "md_path": d.get("md_path"), "status": status}
    if res is not None:
        row["importance"] = res.value
        row["importance_source"] = f"{res.config_path}:{res.rule_line}行目"
        if res.reason:
            row["importance_reason"] = res.reason
    return row


def _fix_ledger_row(world: str, wd, rp, rel: str, sig: str, graph: list, *, row: ReplaceRow) -> None:
    """目録と名前の台帳のその文書の行だけを、全体の取り込みと同じ作り方で直す（変わらなければ書かない）。`graph` は作り直したグラフの `[ノード, 線]`。"""
    docs = list(corpus_docs.iter_world_documents(world, root=wd, files=[(rp, rel)], subset=True))
    res = importance.resolve_for_world(world, root=wd, sig=sig).get(rel) if docs else None
    doc_names.swap(world, rel, _ledger_row(docs[0], res) if docs else None, graph, row=row)
