"""期の重ね合わせ: ある時点で有効なファイルの対応表（論理パス → 原本）と、グラフのノードの「最新の時点で使う版か」の印。

原本の同一性はパスのまま。論理パスは期ごとの対応と有効なファイルを決めるためだけに使う。
設計: docs/proposals/2026-12-17-差分保存の重ね合わせ方式.md「7. 共通の取り決め」
"""
from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from dataclasses import dataclass, field

PLACED, INHERITED = "placed", "inherited"      # 時点の期に置いた／前の期から引き継いだ（改名は確かめていない）
DELETED = "deleted"                            # 引き継ぐはずの版に、時点までの変更一覧の削除の行がある
SAME, LIST, ORDER = "same", "list", "order"    # 時点の期そのもの／変更一覧で確かめた親の連鎖／名前の順で決めた親を含む連鎖


@dataclass(frozen=True)
class Effective:
    """時点で有効な原本 1 つ。period は原本の期、basis は PLACED/INHERITED、chain は SAME/LIST/ORDER、variance は表記の揺れをそろえたか。"""

    rel: str
    period: str
    basis: str
    chain: str
    variance: bool = False


@dataclass(frozen=True)
class EffectiveMap:
    """時点の対応表。期の外のファイルは入れない（どの時点でもそのまま使う）。

    at＝置き場 → 時点の期、files＝論理パス → 有効な原本、superseded＝時点までに後の期の版がある原本、
    future＝時点より後の期の原本、undecided＝親の期が決まらず選べなかった論理パス、unordered＝最後の期が決まらない置き場、
    removed＝引き継ぐはずが変更一覧の削除の行で時点に無い原本。
    """

    at: dict
    files: dict
    superseded: frozenset
    future: frozenset
    undecided: tuple = ()
    unordered: tuple = ()
    logical: dict = field(default_factory=dict)   # 期の中の原本 → 論理パス
    removed: frozenset = frozenset()

    def effective_rels(self) -> frozenset:
        return frozenset(e.rel for e in self.files.values())


def outer_places(found) -> dict:
    """期として使う置き場（入れ子でない外側の置き場）→ Slot。登録フォルダ直下は含めない。"""
    return {s.path: s for info in found.by_pj.values() for s in info.slots if s.path}


def _ancestors(parents: dict, period: str) -> set:
    out, todo = set(), [period]
    while todo:
        for p in parents.get(todo.pop(), ()):
            if p not in out:
                out.add(p)
                todo.append(p)
    return out


def last_period(found, slot) -> str | None:
    """置き場の最後の期。名前の順で並べばその最後。並ばなければ、変更一覧の親子をたどって、ほかの期の先祖でない期が 1 つに決まるときだけ。"""
    if slot.parents and len(slot.children) == 1:
        return slot.children[0]
    if slot.order:
        return slot.order[-1]
    info = found.by_pj.get(slot.pj)
    if info is None or not info.parents:
        return None
    parents: dict = defaultdict(set)
    for r in slot.parents or info.parents:
        if r.parent:
            parents[r.period].add(r.parent)
    older = set().union(*(_ancestors(parents, c) for c in slot.children))
    leaves = [c for c in slot.children if c not in older]
    return leaves[0] if len(leaves) == 1 else None


def _variant_canon(ps, place: str) -> dict:
    """置き場の隣どうしの期で見つかった表記の揺れの組を、つながった組ごとに名前の最小へそろえる写し（フォルダ名 → そろえた名前）。"""
    cache = ps.__dict__.setdefault("_overlay_canon", {})
    if place not in cache:
        info = ps.found.by_pj.get(ps.found.slots[place].pj)
        cmp = info.comparisons.get(place) if info else None
        link: dict = defaultdict(set)
        for x, y in (cmp.variants if cmp else {}):
            link[x].add(y)
            link[y].add(x)
        canon: dict = {}
        for name in sorted(link):
            if name in canon:
                continue
            group, todo = {name}, [name]
            while todo:
                for n in link[todo.pop()]:
                    if n not in group:
                        group.add(n)
                        todo.append(n)
            head = min(group)
            canon.update({n: head for n in group})
        cache[place] = canon
    return cache[place]


def logical_of(ps, rel: str) -> tuple[str, bool]:
    """期を除いた相対パスと、表記の揺れをそろえたか。そろえるのは期のフォルダより下のフォルダ名だけで、
    揺れの組はその置き場の隣どうしの期で見つかったものだけ（`src`↔`ソース` など）。"""
    pl = ps.found.placement
    period, i = pl.period_of(rel)
    if period is None:
        return rel, False
    parts = rel.split("/")
    canon = _variant_canon(ps, "/".join(parts[:i]))
    tail = parts[i + 1:-1]
    dirs = [canon.get(p, p) for p in tail]
    return "/".join(parts[:i] + dirs + parts[-1:]), dirs != tail


_DELETE_WORDS = frozenset({"削除", "廃止"})
_CELL_SPLIT = re.compile(r"[,\t|]")


def deleted_rows(ps, read_text, usable=None) -> dict:
    """変更一覧の削除の行（1 列目が「削除」か「廃止」・2 列目が一覧のフォルダからのパス）。(置き場, 期) → {論理パス: [一覧のパス]}。
    usable(一覧のパス) が偽の一覧は読まない。
    守ること: 一覧の置かれたフォルダの外を指す行・絶対パスの行・パスの欄が空の行・読めない一覧は使わない。"""
    out: dict = defaultdict(dict)
    for cl in ps.found.change_lists:
        place = ps.place_of(cl.path)
        if place is None or (usable is not None and not usable(cl.path)):
            continue
        text = read_text(cl.path)
        if text is None:
            continue
        base = cl.path.rsplit("/", 1)[0]
        for line in text.splitlines()[cl.header_line:]:
            cells = [c.strip() for c in _CELL_SPLIT.split(line.strip().strip("|"))]
            if len(cells) < 2 or cells[0] not in _DELETE_WORDS or not cells[1] or cells[1].startswith(("/", "\\")):
                continue
            rel = posixpath.normpath(f"{base}/{cells[1]}")
            if not rel.startswith(base + "/") or ps.place_of(rel) != place or ps.period_of(rel) != cl.period:
                continue
            srcs = out[(place, cl.period)].setdefault(logical_of(ps, rel)[0], [])
            if cl.path not in srcs:
                srcs.append(cl.path)
    return dict(out)


def deleted_on_way(deleted: dict | None, place: str, key: str, periods, origin: str) -> bool:
    """時点から古い方へ並べた期 periods のうち、引き継ぎ元の期 origin の手前までの変更一覧に、論理パス key の削除の行があるか。
    守ること: origin（原本を置いた期）とそれより古い期の削除の行は当てない（置いた原本を優先する）。"""
    if not deleted:
        return False
    for p in periods:
        if p == origin:
            return False
        if key in deleted.get((place, p), ()):
            return True
    return False


def _chain_kind(steps, hit_period: str) -> str:
    by_order = False
    for period, flag in steps:
        by_order = by_order or flag
        if period == hit_period:
            return ORDER if by_order else LIST
    return ORDER


def _later(ps, top: str, comps: tuple, order: list | None, steps_t: list, t: str, p: str):
    """期 p が時点 t から見て過去（'past'）・未来（'future'）・決まらない（None）のどれか。"""
    if p == t or p in steps_t:
        return "past"
    steps_p, _end = ps.chain(top, p, comps)
    if t in [q for q, _f in steps_p]:
        return "future"
    if order and p in order and t in order:
        return "past" if order.index(p) < order.index(t) else "future"
    return None


def effective_map(ps, rels, at: dict | None = None, deleted: dict | None = None) -> EffectiveMap:
    """rels（原本の相対パス）から時点の対応表を作る。at＝置き場 → 時点の期（無い置き場は最後の期）。deleted は `deleted_rows` の結果。
    ① 期の中の原本を論理パスごとに期で分ける ② 置き場ごとの時点を決める ③ 時点の期 → 親の期の連鎖の順で最初の版を選び、
    ほかの版を過去（置き換わった）・未来・決まらないに分ける ④ 選んだ版を引き継ぐ途中の変更一覧に削除の行があれば、有効にしない。
    守ること: 変更一覧そのものは入れない。時点より後の期の版は選ばない。親の期が決まらなければ選ばない。
    同じ論理パスに同じ期の原本が 2 つ以上あれば選ばない（上書きしない）。置いていないだけでは削除にしない。
    """
    found = ps.found
    pl = found.placement
    slots = outer_places(found)
    lists = {cl.path for cl in found.change_lists}
    versions: dict = defaultdict(lambda: defaultdict(list))
    logical: dict = {}
    varied: set = set()
    for rel in rels:
        if rel in lists:
            continue
        name, _i = pl.period_of(rel)
        place = ps.place_of(rel) if name is not None else None
        if place not in slots:
            continue
        key, v = logical_of(ps, rel)
        versions[key][name].append(rel)
        logical[rel] = key
        if v:
            varied.add(rel)
    times: dict = {}
    unordered: list = []
    for place, slot in slots.items():
        t = (at or {}).get(place) or last_period(found, slot)
        if t is None:
            unordered.append(place)
        else:
            times[place] = t
    files, undecided = {}, []
    superseded, future, removed = set(), set(), set()
    for key, multi in versions.items():
        any_rel = next(iter(multi.values()))[0]
        place = ps.place_of(any_rel)
        t = times.get(place)
        if t is None or any(len(v) > 1 for v in multi.values()):
            undecided.append(key)
            continue
        by = {p: v[0] for p, v in multi.items()}
        top = ps.chain_key(place)
        comps = tuple(pl.rel_path(any_rel).split("/")[:-1])
        steps, _end = ps.chain(top, t, comps)
        chain = [p for p, _f in steps]
        hit = next((p for p in [t] + chain if p in by), None)
        rel = by.get(hit)
        rank = {p: _later(ps, top, comps, slots[place].order, chain, t, p) for p in by if p != hit}
        if hit is None and rank and all(v == "future" for v in rank.values()):
            future.update(by.values())
            continue
        if hit is None:
            undecided.append(key)
            continue
        if hit != t and deleted_on_way(deleted, place, key, [t] + chain, hit):
            removed.add(rel)
        else:
            files[key] = Effective(rel, hit, PLACED if hit == t else INHERITED,
                                   SAME if hit == t else _chain_kind(steps, hit), rel in varied)
        for p, kind in rank.items():
            if kind == "past":
                superseded.add(by[p])
            elif kind == "future":
                future.add(by[p])
    return EffectiveMap(times, files, frozenset(superseded), frozenset(future), tuple(sorted(undecided)),
                        tuple(sorted(unordered)), logical, frozenset(removed))


def places_comparable(ps, place_a: str | None, place_b: str | None) -> bool:
    """2 つの置き場の時点を並べてよいか（同じ置き場、どちらかが期の外、または同じ名前の期を持つ）。"""
    if place_a is None or place_b is None or place_a == place_b:
        return True
    slots = outer_places(ps.found)
    a, b = slots.get(place_a), slots.get(place_b)
    if a is None or b is None:
        return False
    return bool(set(a.children) & set(b.children))


def latest_mark(emap: EffectiveMap | None, rel: str) -> tuple:
    """原本 rel の `(最新の時点で使う版か, 根拠)`。使う版なら `(True, PLACED|INHERITED)`、置き換わった版なら `(False, None)`、
    変更一覧の削除の行で外れた版なら `(False, DELETED)`、期の外・版を選べなかった・対応表が無いときは `(None, None)`。"""
    if emap is None or rel not in emap.logical:
        return None, None
    if rel in emap.removed:
        return False, DELETED
    hit = emap.files.get(emap.logical[rel])
    if hit is not None and hit.rel == rel:
        return True, hit.basis
    return (False, None) if rel in emap.superseded else (None, None)


def mark_latest_nodes(b, emap: EffectiveMap) -> None:
    """期の中のファイルのノードに `latest`（最新の時点で使う版か）と `latest_basis`（PLACED/INHERITED）を付ける。
    期の外のノード・版を選べなかったノード・複数のファイルにまたがるノードには付けない（読む側は印の無いノードを今までどおり扱う）。"""
    for node in b.nodes.values():
        path = node.get("path")
        if node.get("membership_paths"):
            continue   # 複数のファイルにまたがるノード（データセット・定義の無い表など）は版を持たない
        latest, basis = latest_mark(emap, path) if path else (None, None)
        if latest is not None:
            node["latest"] = latest
        if basis is not None:
            node["latest_basis"] = basis


def apply(b, deleted: dict | None = None) -> None:
    """期を見分けた資料フォルダだけ、最新の時点の対応表を作ってノードに印を付け、`b.effective_map` に残す。deleted は `deleted_rows` の結果。"""
    ps = b.period_select
    if ps is None:
        return
    emap = effective_map(ps, [rel for _rp, rel in b.files], deleted=deleted)
    b.effective_map = emap
    mark_latest_nodes(b, emap)
