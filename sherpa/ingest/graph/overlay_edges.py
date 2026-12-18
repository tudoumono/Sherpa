"""期の重ね合わせの辺: 最新の時点で有効なファイルを論理パスで組み直し、辺に見え方（`views`）を付け、最新の時点でだけ成り立つ辺を足す。

原本の同一性はパスのまま（論理パスのノードは作らず、原本のパスへ戻す）。
設計: docs/proposals/2026-12-17-差分保存の重ね合わせ方式.md「7.3 グラフのデータの形」
"""
from __future__ import annotations

from .. import build_link, substage
from . import overlay
from .aggregate import finalize
from .analyze import collect_definitions, read_vb_projects
from .build_defs import add_build_definitions
from .flow import add_dataflow
from .periods_select import ASSUME_ORDER, ASSUME_VARIANCE
from .refs import build_type_relations, resolve_references
from .select import build_path_suffix_index
from .state import scope_meta

PERIOD, LATEST = "period", "latest"
ASSUME_LATEST = "latest_view"           # 最新の時点の対応表で読み替えて足した辺
DROPPED_REASON = "overlay_edge_dropped"  # 原本のパスへ戻した端点が今のグラフに無く、足さなかった辺の数
SKIPPED_REASON = "overlay_skipped"       # 論理パスが期の外の原本のパスと重なり、重ね合わせを組まなかった
INCOMPLETE_REASON = "overlay_incomplete"  # 2 回目の組み立てで読めない・途中で変わったファイルがあった（公開を止める）
NO_VIEWS = frozenset({"DOCUMENTS"})


def _to_logical(ps, emap, path: str) -> str:
    """原本のパス（ファイルかフォルダ）→ 論理パス。期の中のファイルは対応表、期の中のフォルダは期を除いたパス。写せなければそのまま。"""
    if path in emap.logical:
        return emap.logical[path]
    probe = path.rstrip("/") + "/_"
    if ps.period_of(probe) is None:
        return path
    key, _v = overlay.logical_of(ps, probe)
    return key[:-2]


def _logical_config(b, ps, emap) -> dict:
    """解決の設定（copy_paths・path_aliases）を論理パスへ写す。写せないものはそのまま。"""
    copy_paths = [_to_logical(ps, emap, p) for p in b.copy_paths]
    aliases = {k: _to_logical(ps, emap, v) for k, v in b.path_aliases.items()}
    return {"copy_paths": copy_paths, "path_aliases": aliases, "name_rules": list(b.name_rules)}


def logical_marks(build_marks, pairs) -> dict:
    """ビルドの定義を読む場所の印を、渡すファイル `(原本, 論理パス)` ごとに原本のパスで判定し、論理パスへ read／skip で付ける。"""
    marks = build_marks or {}
    return {logical: build_link.MARK_READ if build_link.should_read(orig, marks) else build_link.MARK_SKIP
            for orig, logical in pairs}


def _structure(b, files, cfg, marks):
    """構造の段だけ（定義の収集・参照の解決・データの流れ・ビルドの定義・集約）を通した作業領域。期の読み取りと言及は通さない。"""
    from .build import _start
    o = _start(b.world_dir, b.world_id, files, cfg)
    o.build_marks = marks
    read_vb_projects(o)
    p1 = substage.begin("graph_defs", "最新の時点のソースを解析しています", total=len(o.files))
    collect_definitions(o, p1)
    o.path_suffix_index = build_path_suffix_index(o.rel_name)
    build_type_relations(o)
    p1.end()
    p2 = substage.begin("graph_links", "最新の時点のソース同士の関係を結んでいます", total=len(o.texts))
    resolve_references(o, p2)
    add_dataflow(o)
    add_build_definitions(o)
    finalize(o)
    o.texts.clear()
    p2.end()
    return o


def _remapper(o, world: str, back: dict):
    """論理パス → 原本のパスへ戻す関数の組（canonical_id 用とパス用）。canonical_id の同一性が決まらなければ None。"""
    def path(p):
        return back.get(p, p) if isinstance(p, str) else p

    def cid(c: str) -> str | None:
        node = o.nodes.get(c)
        rel = node.get("path") if node else None
        if rel not in back:
            return c
        mark = f":{world}:{rel}"
        i = c.find(mark)
        if i >= 0 and c[i + len(mark):i + len(mark) + 1] in ("", "#"):
            return c[:i] + f":{world}:{back[rel]}" + c[i + len(mark):]
        temp = f"#{rel}:&&"   # 一時データセット `dataset:{world}:{top}#{JCL}:&&NAME`
        i = c.find(temp)
        if i >= 0:
            return c[:i] + f"#{back[rel]}:&&" + c[i + len(temp):]
        return None if rel in c else c
    return cid, path


def _remap_edge(e: dict, src: str, dst: str, path) -> dict:
    """2 回目の辺を、原本のパスへ戻した端点 `src`・`dst` と、原本のパスの根拠に置き換える。"""
    out = dict(e, src=src, dst=dst)
    if "doc" in out:
        out["doc"] = path(out["doc"])
    if out.get("binding_paths"):
        out["binding_paths"] = [path(p) for p in out["binding_paths"]]
    if out.get("sources"):
        srcs = []
        for s in out["sources"]:
            s = dict(s)
            for k in ("doc_id", "file"):
                if k in s:
                    s[k] = path(s[k])
            if isinstance(s.get("from_def"), dict):
                s["from_def"] = dict(s["from_def"], file=path(s["from_def"].get("file")))
            srcs.append(s)
        out["sources"] = srcs
    for k in ("confirm", "assumption", "views"):
        out.pop(k, None)
    return out


def _shape(node: dict, path) -> dict:
    """2 回目にだけあるノードの、置き場の判定に使う形（原本のパスと、複数のファイルにまたがるか）。"""
    return {"path": path(node.get("path")), "membership_paths": node.get("membership_paths")}


def _register(b, node: dict, new_cid: str, path, ps, emap) -> dict:
    """2 回目の組み立てにだけあるノードを原本のパスへ戻して `b.nodes` に登録する。期の中のファイルに由来すれば期と最新の印も付ける。"""
    out = {k: v for k, v in node.items() if not k.startswith("unresolved")}
    rel = path(node.get("path"))
    out.update(cid=new_cid, path=rel, **(scope_meta(rel) if rel else {}))
    if out.get("membership_paths"):
        out["membership_paths"] = sorted({path(p) for p in out["membership_paths"]})
    if out.get("sources"):
        out["sources"] = [{**x, **{k: path(x[k]) for k in ("doc_id", "file") if k in x}} for x in out["sources"]]
    if rel and not out.get("membership_paths") and ps.period_of(rel) is not None:
        out["period"], out["period_place"] = ps.period_of(rel), ps.place_of(rel)
        latest, basis = overlay.latest_mark(emap, rel)
        if latest is not None:
            out["latest"] = latest
        if basis is not None:
            out["latest_basis"] = basis
    b.nodes[new_cid] = out
    return out


def edge_views(key, sn: dict, dn: dict, binding, *, ps, emap, over) -> list | None:
    """今の辺 1 本の見え方（None は付けない）。複数のファイルにまたがるノード（`membership_paths`）には単一のパスの判定をかけず、
    重ね合わせの辺にあるかと、結び付けた JCL（`binding_paths`）で決める。"""
    single = [n for n in (sn, dn) if not n.get("membership_paths")]
    paths = [n.get("path") for n in single if n.get("path")] + list(binding or ())
    if any(emap.logical.get(p) in emap.undecided for p in paths):
        return None
    if not any(p in emap.logical for p in paths):
        return None
    if not sn.get("membership_paths") and sn.get("latest") is False:
        return [PERIOD]
    if len(single) == 2 and not overlay.places_comparable(ps, _place(ps, sn), _place(ps, dn)):
        return [PERIOD, LATEST]
    return [PERIOD, LATEST] if key in over else [PERIOD]


def _place(ps, node: dict):
    return ps.place_of(node["path"]) if node.get("path") else None


def _comparable(ps, sn: dict, dn: dict, binding) -> bool:
    """足す辺の両端の置き場の時点を並べてよいか。複数のファイルにまたがる端点の側は、結び付けた JCL（`binding`）の置き場で比べ、
    並べられる置き場が 1 つ以上あることを求める（結び付けが無ければ置き場で判定しない）。"""
    singles = [n for n in (sn, dn) if not n.get("membership_paths")]
    if len(singles) == 2:
        return overlay.places_comparable(ps, _place(ps, sn), _place(ps, dn))
    if not singles or not binding:
        return True
    place = _place(ps, singles[0])
    return any(overlay.places_comparable(ps, place, ps.place_of(p)) for p in binding)


def _added_confirm(emap, sp, dp) -> tuple:
    """足す辺の `(confirm, assumption)`。端点の版を名前の順の親で選んだ、または表記の揺れをそろえたなら条件つき。"""
    out = {ASSUME_LATEST}
    for p in (sp, dp):
        eff = emap.files.get(emap.logical.get(p))
        if eff is None or eff.rel != p:
            continue
        if eff.chain == overlay.ORDER:
            out.add(ASSUME_ORDER)
        if eff.variance:
            out.add(ASSUME_VARIANCE)
    return ("conditional" if len(out) > 1 else "confirmed"), sorted(out)


def _removed_period_only(b, emap) -> None:
    """最新の時点の組み直しを省いたときも、変更一覧の削除の行で外れた版に接する辺は期の時点の見え方だけにする。"""
    gone = {cid for cid, n in b.nodes.items() if not n.get("membership_paths") and n.get("path") in emap.removed}
    for e in b.edges:
        if e["type"] not in NO_VIEWS and (e["src"] in gone or e["dst"] in gone):
            e["views"] = [PERIOD]


def apply(b) -> None:
    """期を見分けた資料フォルダだけ、今の辺に `views` を付け、最新の時点でだけ成り立つ辺を `views=["latest"]` で足す。
    ① 有効な原本を論理パスで、期の外の原本をそのまま並べる ② 構造の段をもう 1 回通す ③ 辺を原本のパスへ戻す
    ④ 今の辺と (型, src, dst) で突き合わせる ⑤ 2 回目にだけあるノードを原本のパスで登録して辺を足す。
    守ること: 置き換わった版・時点より後の版・版を選べなかった原本は入れない。今の辺は消さない。置き場を並べられない組には足さない。
    2 回目の組み立てに読めない・途中で変わったファイルがあれば、見え方を付けず辺も足さず、公開を止める申告（blocked）を 1 件残す。
    """
    emap = b.effective_map
    if emap is None:
        return
    ps = b.period_select
    lists = {cl.path for cl in ps.found.change_lists}
    back = {key: eff.rel for key, eff in emap.files.items()}
    outside = [(rp, rel) for rp, rel in b.files if rel not in emap.logical and rel not in lists]
    clash = {rel for _rp, rel in outside} & set(back)
    if clash:
        b.flags.append({"reason": SKIPPED_REASON, "why": "path_collision", "count": len(clash)})
        _removed_period_only(b, emap)
        return
    by_rel = {rel: rp for rp, rel in b.files}
    files = [(by_rel[eff.rel], key) for key, eff in sorted(emap.files.items())] + outside
    marks = logical_marks(b.build_marks, [(back.get(rel, rel), rel) for _rp, rel in files])
    o = _structure(b, files, _logical_config(b, ps, emap), marks)
    cid, path = _remapper(o, b.world_id, back)
    blocked = [f for f in o.flags if f.get("action") == "blocked"]
    if blocked:
        b.flags.append({"reason": INCOMPLETE_REASON, "action": "blocked", "doc": path(blocked[0].get("doc")), "count": len(blocked)})
        _removed_period_only(b, emap)
        return
    over, dropped = {}, 0
    for e in o.edges:
        if e["type"] in NO_VIEWS:
            continue
        src, dst = cid(e["src"]), cid(e["dst"])
        if src is None or dst is None:
            dropped += 1
            continue
        r = _remap_edge(e, src, dst, path)
        over.setdefault((r["type"], r["src"], r["dst"]), (r, e["src"], e["dst"]))
    have = set()
    for e in b.edges:
        if e["type"] in NO_VIEWS:
            continue
        key = (e["type"], e["src"], e["dst"])
        have.add(key)
        views = edge_views(key, b.nodes.get(e["src"]) or {}, b.nodes.get(e["dst"]) or {}, e.get("binding_paths"),
                           ps=ps, emap=emap, over=over)
        if views is not None:
            e["views"] = views
    for key, (r, osrc, odst) in over.items():
        if key in have:
            continue
        pairs = ((r["src"], osrc), (r["dst"], odst))
        ends = [b.nodes.get(new) or (_shape(o.nodes[orig], path) if orig in o.nodes else None) for new, orig in pairs]
        if ends[0] is None or ends[1] is None:
            dropped += 1
            continue
        if not _comparable(ps, ends[0], ends[1], r.get("binding_paths")):
            continue
        sn, dn = (b.nodes.get(new) or _register(b, o.nodes[orig], new, path, ps, emap) for new, orig in pairs)
        r["confirm"], r["assumption"] = _added_confirm(emap, sn.get("path"), dn.get("path"))
        r["views"] = [LATEST]
        b.edges.append(r)
    if dropped:
        b.flags.append({"reason": DROPPED_REASON, "count": dropped})
