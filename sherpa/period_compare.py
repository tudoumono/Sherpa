"""期のある資料フォルダで、比べる相手の原本を決める。既定は 1 つ前の時点で有効だった版、期の名前 2 つならそれぞれの時点で有効な版。
その期に置いていないファイルも、その期のパスで引ける（前の期から引き継いだ版を使う）。
資料フォルダは歩かない（台帳の名前と変更一覧だけを読む）。
設計: docs/proposals/2026-12-17-差分保存の重ね合わせ方式.md「7.5 比べ（R3）」
"""
from __future__ import annotations

import hashlib
import logging
import threading
from dataclasses import dataclass, field, replace

from . import doc_ledger, documents, store, worlds
from .ingest import folder_corrections, resolve_settings
from .ingest.graph import PeriodSelect, overlay
from .ingest.period_text import read_text_via

_log = logging.getLogger("sherpa")

CHANGED, SAME_CONTENT, SAME_FILE = "changed", "same_content", "same_file"
ADDED, UNDECLARED_ABSENT = "added", "undeclared_absent"   # 相手の時点に無い／相手の時点にだけある（削除は確かめていない）
DELETED = overlay.DELETED                                  # 基準の時点までの変更一覧に削除の行がある

NOT_IN_PERIOD = "not_in_period"              # 期の中のファイルでない（変更一覧そのものを含む）
NOT_FOUND = "not_found"                      # 台帳に無い
NO_EARLIER = "no_earlier_period"             # 最も古い期で、前の時点が無い
PARENT_UNDETERMINED = "parent_undetermined"  # 親の期が決まらない
UNKNOWN_PERIOD = "unknown_period"            # 渡した期の名前が、そのファイルの置き場の期に無い


@dataclass(frozen=True)
class Side:
    """比べる片側。rel は時点で有効な原本（無ければ None）、period は時点の期、basis・chain は `overlay.Effective` と同じ。
    変更一覧の削除の行で消えた側は rel が None で basis が `DELETED`。"""

    period: str
    rel: str | None = None
    basis: str | None = None
    chain: str | None = None


@dataclass(frozen=True)
class Counterpart:
    """比べる組。before＝相手（前の時点）、after＝基準。reason があれば組は決まっていない（推測しない）。
    state は CHANGED／SAME_CONTENT／SAME_FILE／ADDED／DELETED／UNDECLARED_ABSENT。内容を確かめていない組は None。"""

    rel: str
    before: Side | None = None
    after: Side | None = None
    state: str | None = None
    reason: str | None = None

    def rels(self) -> list:
        return [s.rel for s in (self.before, self.after) if s is not None and s.rel]


@dataclass
class Loaded:
    """回答の段の対応表の材料。maps は (置き場, 時点の期) → `EffectiveMap` の使い回し。"""

    ps: PeriodSelect
    rels: tuple
    maps: dict = field(default_factory=dict)
    deleted: dict = field(default_factory=dict)   # (置き場, 期) → {削除と書いた論理パス: 書いた変更一覧のパスの並び}


_CACHE: dict = {}
_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()


def _lock(world: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(world, threading.Lock())


def _root(world: str) -> str:
    try:
        return str(worlds.world_dir(world) or "")
    except Exception:  # noqa: BLE001
        return ""


def _build(world: str, rels: list, corrections: dict) -> Loaded | None:
    read = read_text_via(lambda rel: documents.resolve(rel, world))
    found = folder_corrections.recognize(rels, read, corrections)
    if not PeriodSelect.active(found):
        return None
    ps = PeriodSelect(found)
    return Loaded(ps, tuple(rels), deleted=deleted_rows(ps, read))


def deleted_rows(ps, read_text) -> dict:
    """変更一覧の削除の行（`overlay.deleted_rows` と同じ判定）。"""
    return overlay.deleted_rows(ps, read_text)


def usable_deleted(deleted: dict, allowed) -> dict:
    """削除の行のうち、書いた変更一覧のどれかを allowed(一覧のパス) が許すものだけ。"""
    return {k: {key: srcs for key, srcs in v.items() if any(allowed(src) for src in srcs)} for k, v in deleted.items()}


def load(world: str) -> Loaded | None:
    """資料フォルダ world の対応表の材料。期を見分けない・台帳が無い・読めないときは None。台帳の変更印と解決先ごとに使い回す。
    ① 変更印と解決先を引く ② 同じなら覚えたものを返す ③ 無ければ資料フォルダごとのロックで 1 本だけ、引き直してから作る。
    守ること: 印は台帳の名前より先に引く。印が台帳なしなら台帳の名前を引かない。失敗は None にして呼び出し側を止めない。
    """
    try:
        stamp = store.ledger_stamp(world)
        if not stamp[0]:
            _CACHE.pop(world, None)
            return None
        corrections = resolve_settings.applied_corrections(store.get_world_status_row(world))
        key = (stamp, _root(world), corrections)
        hit = _CACHE.get(world)
        if hit is not None and hit[0] == key:
            return hit[1]
        with _lock(world):
            stamp = store.ledger_stamp(world)
            if not stamp[0]:
                _CACHE.pop(world, None)
                return None
            corrections = resolve_settings.applied_corrections(store.get_world_status_row(world))
            key = (stamp, _root(world), corrections)
            hit = _CACHE.get(world)
            if hit is not None and hit[0] == key:
                return hit[1]
            rels = doc_ledger.ledger_rels(world)
            if rels is None:
                _CACHE.pop(world, None)
                return None
            loaded = _build(world, rels, corrections)
            _CACHE[world] = (key, loaded)
            return loaded
    except Exception as e:  # noqa: BLE001
        _log.warning("period_compare: 期の対応表を作れませんでした world=%s: %s: %s", world, type(e).__name__, str(e)[:200])
        return None


def _map_at(ps, rels, place: str, period: str, cache: dict | None):
    key = (place, period)
    if cache is not None and key in cache:
        return cache[key]
    emap = overlay.effective_map(ps, rels, {place: period})
    if cache is not None:
        cache[key] = emap
    return emap


def _side(emap, key: str, period: str) -> Side | None:
    """時点 period の対応表で論理パス key の有効な原本。親の期が決まらず選べなかったときは None。"""
    if key in emap.undecided:
        return None
    eff = emap.files.get(key)
    if eff is None:
        return Side(period)
    return Side(period, eff.rel, eff.basis, eff.chain)


def _deleted_side(ps, side: Side | None, key: str, place: str, comps: tuple, deleted: dict | None) -> Side | None:
    """前の期から引き継いだ側で、時点の期から引き継ぎ元の期の手前までの変更一覧に削除の行があれば、消えた側に替える（グラフの対応表と同じ判定）。
    守ること: その期に置いた原本は削除の行より優先する（原本がある＝ソースを正とする）。"""
    if not deleted or side is None or side.rel is None or side.basis != overlay.INHERITED:
        return side
    steps, _end = ps.chain(ps.chain_key(place), side.period, comps)
    if overlay.deleted_on_way(deleted, place, key, [side.period] + [q for q, _f in steps], ps.period_of(side.rel)):
        return Side(side.period, None, DELETED, side.chain)
    return side


def counterpart(ps, rels, rel: str, periods=None, *, cache: dict | None = None, digest=None,
                deleted: dict | None = None) -> Counterpart:
    """rel と比べる相手。periods=None なら rel の期の時点と、その親の期の時点、(期X, 期Y) なら期X の時点の版と期Y の時点の版。
    rel は台帳に無くてもよい（その期に置いていないファイルは、その期の時点で有効な版＝引き継いだ版を使う）。
    digest（rel → sha256 か None）を渡すと、原本の違う組を CHANGED／SAME_CONTENT に分ける。deleted は `deleted_rows` の結果。
    ① rel の置き場と期を引く ② 相手の時点を決める ③ 時点の対応表で同じ論理パスの有効な原本を引く ④ 変更一覧の削除の行を当てる ⑤ 状態を決める。
    守ること: 親の期が決まらないときは推測しない。時点より後の期の版は相手にしない（対応表が除く）。置いていないだけでは削除にしない。
    """
    found = ps.found
    lists = {cl.path for cl in found.change_lists}
    place = ps.place_of(rel)
    if place is None or rel in lists:
        return Counterpart(rel, reason=NOT_IN_PERIOD)
    own = ps.period_of(rel)
    key, _varied = overlay.logical_of(ps, rel)
    children = set(found.slots[place].children) if place in found.slots else set()
    comps = tuple(found.placement.rel_path(rel).split("/")[:-1])
    if periods is None:
        if own not in children:
            return Counterpart(rel, reason=UNKNOWN_PERIOD)
        steps, end = ps.chain(ps.chain_key(place), own, comps)
        if not steps:
            return Counterpart(rel, reason=NO_EARLIER if end == "oldest" else PARENT_UNDETERMINED)
        parent, by_order = steps[0]
        before = _side(_map_at(ps, rels, place, parent, cache), key, parent)
        if before is not None and by_order:
            before = replace(before, chain=overlay.ORDER)
        if rel in set(rels):
            after = Side(own, rel, overlay.PLACED, overlay.SAME)
        else:
            after = _side(_map_at(ps, rels, place, own, cache), key, own)
    else:
        x, y = periods
        if x not in children or y not in children:
            return Counterpart(rel, reason=UNKNOWN_PERIOD)
        before = _side(_map_at(ps, rels, place, x, cache), key, x)
        after = _side(_map_at(ps, rels, place, y, cache), key, y)
    if before is None or after is None:
        return Counterpart(rel, reason=PARENT_UNDETERMINED)
    before = _deleted_side(ps, before, key, place, comps, deleted)
    after = _deleted_side(ps, after, key, place, comps, deleted)
    if before.rel is None and after.rel is None:
        return Counterpart(rel, before, after, reason=NOT_FOUND)
    return settle(Counterpart(rel, before, after), digest)


def deletion_sources(world: str, rel: str) -> list:
    """原本 rel が最新の時点で削除の行により外れたとき、その削除の行を書いた変更一覧のパス（グラフの対応表と同じ判定・外れていなければ空）。
    読めない・期を見分けないときも空。"""
    loaded = load(world)
    ps = loaded.ps if loaded is not None else None
    place = ps.place_of(rel) if ps is not None else None
    slot = overlay.outer_places(ps.found).get(place) if place else None
    latest = overlay.last_period(ps.found, slot) if slot else None
    if latest is None:
        return []
    key = overlay.logical_of(ps, rel)[0]
    steps, _end = ps.chain(ps.chain_key(place), latest, tuple(ps.found.placement.rel_path(rel).split("/")[:-1]))
    out: list = []
    for p in [latest] + [q for q, _f in steps]:
        if p == ps.period_of(rel):
            break
        out += [src for src in loaded.deleted.get((place, p), {}).get(key, ()) if src not in out]
    return out


def latest_pair(ps, rel: str) -> tuple | None:
    """rel の置き場の最新の時点とその直前の時点 (直前, 最新)。rel の期が最新か、最新の時点・その親が決まらないか、
    rel の期が最新の時点の親の連鎖に無い（枝分かれ）ときは None。"""
    place = ps.place_of(rel)
    slot = overlay.outer_places(ps.found).get(place) if place else None
    latest = overlay.last_period(ps.found, slot) if slot else None
    own = ps.period_of(rel)
    if latest is None or own == latest:
        return None
    comps = tuple(ps.found.placement.rel_path(rel).split("/")[:-1])
    steps, _end = ps.chain(ps.chain_key(place), latest, comps)
    chain = [p for p, _f in steps]
    if not chain or own not in chain or _branched(ps, place, slot, comps):
        return None
    return chain[0], latest


def _branched(ps, place: str, slot, comps: tuple) -> bool:
    """rel の適用範囲（comps）で、置き場の期のうち 2 つ以上が同じ親の期を持つ（枝分かれしている）か。親は `PeriodSelect.chain` と同じ規則で引く。"""
    top = ps.chain_key(place)
    parents = [steps[0][0] for c in slot.children if (steps := ps.chain(top, c, comps)[0])]
    return len(parents) != len(set(parents))


def settle(cp: Counterpart, digest=None) -> Counterpart:
    """組の状態を決める。原本の違う組は digest があるときだけ内容で分け、無ければ state は None のまま。"""
    if cp.reason or cp.before is None or cp.after is None:
        return cp
    left, right = cp.before.rel, cp.after.rel
    if left is None:
        return replace(cp, state=ADDED)
    if right is None:
        return replace(cp, state=DELETED if cp.after.basis == DELETED else UNDECLARED_ABSENT)
    if left == right:
        return replace(cp, state=SAME_FILE)
    if digest is None:
        return cp
    a, b = digest(left), digest(right)
    if a is None or b is None:
        return cp
    return replace(cp, state=SAME_CONTENT if a == b else CHANGED)


def file_digest(world: str):
    """rel → 原本の sha256（読めなければ None）。原本は `doc_ledger.original_path` の安全な解決で開く。"""
    def digest(rel: str):
        p = doc_ledger.original_path(rel, world)
        if p is None:
            return None
        h = hashlib.sha256()
        try:
            with p.open("rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
        except OSError:
            return None
        return h.hexdigest()
    return digest
