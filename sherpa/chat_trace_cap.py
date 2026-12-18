"""調査の記録（思考の軌跡・`messages.trace`）を件数とバイトの上限に収める。決定的で、親子のつながりを切らない。
設計: docs/design/chat.md「1ターンの流れ」
"""
from __future__ import annotations

import hashlib
import json
import logging

from . import exec_event

_log = logging.getLogger("sherpa")

# trace 保存の上限。1 ターンのノード数は ask_user 再開や troubleshoot の複数ツール呼びで増え得るため、無制限に肥大化しないよう保険の上限を設ける。
_MAX_TRACE_NODES = 120
# detail は grep/ES 抜粋やツール引数の要約。UI ではチップ化して短く見せるため 200 文字で足りる。
_MAX_TRACE_DETAIL_CHARS = 200

# v2（`_cap_trace_v2`）の二段上限。ソフト上限は親を必ず残す規則のため、親の数が多いと実効上限にならない。ハード上限はその場合の絶対的な安全弁（病的ケースは honest failure マーカーで切り詰める）。
_MAX_TRACE_NODES_HARD = 400
# trace 列をシリアライズしたバイト数の安全弁。ノード数が少なくても個々のノードの metrics/evidence_ids が肥大化するケースを守る。
_MAX_TRACE_BYTES = 1_000_000
# 集約ノード 1 件に載せる evidence_ids の上限。超過分は件数だけ `metrics.omitted_evidence_count` に残す。
_MAX_TRACE_AGGREGATE_EVIDENCE_IDS = 20



def _trace_bytes(values) -> int:
    """trace 候補列（dict の値の並び）を、実保存と同じシリアライズで測ったバイト数。
    実保存（`store/conversations.py` の `Json(trace)`）は `json.dumps` の既定（`ensure_ascii=True`）のため、日本語は UTF-8 直書きよりバイト数が増える。SSE 側（`store.chat_events.append`・`ensure_ascii=False`）とは意図的に異なる（ここが守るのは DB 保存サイズ）。
    `default=str` は実保存と一致させない（クラッシュさせない保険）。
    """
    return len(json.dumps(list(values), ensure_ascii=True, default=str).encode("utf-8"))


def _within_hard_limits(nodes: dict) -> bool:
    return len(nodes) <= _MAX_TRACE_NODES_HARD and _trace_bytes(nodes.values()) <= _MAX_TRACE_BYTES


def _order_by_age(nodes: dict, age: dict) -> list:
    """age（元の挿入順インデックス。集約ノードは代表した中で最も古いものの値）昇順で並べる。"""
    return sorted(nodes.values(), key=lambda n: age.get(n["id"], -1))


def _capped_evidence_ids(members: list) -> tuple:
    """集約対象ノード群の evidence_ids を和集合化し `_MAX_TRACE_AGGREGATE_EVIDENCE_IDS` 件で切る。戻り値は (切り詰め後のリスト or None, 切り捨てた件数)。"""
    all_ids = sorted({eid for n in members for eid in (n.get("evidence_ids") or [])})
    capped = all_ids[:_MAX_TRACE_AGGREGATE_EVIDENCE_IDS]
    return (capped or None), (len(all_ids) - len(capped))


def _aggregate_node(id: str, kind: str, label: str, detail: str, *, parent_id, agent_run_id,
                    members: list, event_type: str | None = None) -> dict:
    """複数ノードを 1 件へ畳んだ集約イベントを組み立てる（`exec_event._build_reserved_event` 経由・id は `_group_id`/`_subtree_id` の予約名前空間のみ）。件数は必ず `metrics.omitted_count` に載せる。"""
    evidence_ids, omitted_evidence = _capped_evidence_ids(members)
    metrics = {"omitted_count": len(members)}
    if omitted_evidence:
        metrics["omitted_evidence_count"] = omitted_evidence
    return exec_event._build_reserved_event(id, kind, label, detail, "done", event_type=event_type,
                                            parent_id=parent_id, agent_run_id=agent_run_id,
                                            metrics=metrics, evidence_ids=evidence_ids)


def _group_id(parent_id, kind, agent_run_id) -> str:
    """(parent_id, kind, agent_run_id) を null を区別した正規 JSON 配列にして sha1 の全 40 桁で表す（切り詰めない）。
    `exec_event.RESERVED_ID_PREFIXES` の `"trace-omitted:"` を名乗り、通常イベント（`build_event`）はこの id 空間を使えない。
    """
    canon = json.dumps([parent_id, kind, agent_run_id], ensure_ascii=False)
    return f"trace-omitted:{hashlib.sha1(canon.encode('utf-8')).hexdigest()}"


def _subtree_id(root_id: str) -> str:
    """`exec_event.RESERVED_ID_PREFIXES` の `"trace-subtree:"` を名乗る（`_group_id` と同型・全 40 桁）。"""
    return f"trace-subtree:{hashlib.sha1(root_id.encode('utf-8')).hexdigest()}"


def _normalize_effective_parents(items: dict) -> tuple:
    """各ノードの実効 parent_id を返す（現集合内に無い参照は親なしへ正規化）。戻り値は (id→実効 parent_id の dict, 正規化した件数)。出力ノードの `parent_id` の書き換えは呼び出し元 `_cap_trace_v2` が行う。"""
    effective_parent: dict = {}
    dangling = 0
    for nid, node in items.items():
        pid = node.get("parent_id")
        if pid is not None and pid not in items:
            dangling += 1
            pid = None
        effective_parent[nid] = pid
    return effective_parent, dangling


def _split_leaves_for_soft_budget(leaf_ids: list, items: dict, effective_parent: dict, budget: int) -> tuple:
    """末端（leaf）のうち、個別維持する末尾側と、集約する先頭（古い）側を決める。
    集約ノードの数も budget に数え、`(個別維持数 + 集約グループ数) <= budget` を満たすまで古い方から集約対象へ回す。全件を集約しても収まらなければ全件を集約対象として返す（ハード上限段階が引き継ぐ）。
    """
    n = len(leaf_ids)
    if n <= budget:
        return leaf_ids, []

    def key(nid):
        node = items[nid]
        return (effective_parent.get(nid), node.get("kind") or "think", node.get("agent_run_id"))

    seen_groups: set = set()
    k = 0
    while k < n and (n - k) > budget:  # 集約コスト 0 と仮定した素朴な見積りまで進める
        seen_groups.add(key(leaf_ids[k]))
        k += 1
    while k < n and (n - k) + len(seen_groups) > budget:  # 集約ノード自体の分をさらに削る
        seen_groups.add(key(leaf_ids[k]))
        k += 1
    return leaf_ids[k:], leaf_ids[:k]


def _soft_cap_v2(items: dict, effective_parent: dict, age: dict) -> dict:
    """①ソフト上限（`_MAX_TRACE_NODES`）: 親（他ノードの parent_id）は必ず残し、末端だけを (parent_id, kind, agent_run_id) 単位で件数つき集約ノードへ畳む。集約ノードも予算に数える。
    `age`/`effective_parent` は集約ノードの分をその場で拡張する（後段が引き継げるように）。
    """
    protected = {effective_parent[nid] for nid in items if effective_parent.get(nid) is not None}
    leaf_ids = [k for k in items if k not in protected]  # 挿入順（末尾＝最新）

    budget = max(0, _MAX_TRACE_NODES - len(protected))
    kept_leaf_ids, dropped_leaf_ids = _split_leaves_for_soft_budget(leaf_ids, items, effective_parent, budget)
    kept_leaf_set = set(kept_leaf_ids)

    groups: dict[tuple, list] = {}
    for nid in dropped_leaf_ids:
        node = items[nid]
        key = (effective_parent.get(nid), node.get("kind") or "think", node.get("agent_run_id"))
        groups.setdefault(key, []).append(node)

    result: dict[str, dict] = {}
    for nid in items:  # 元の挿入順を保持
        if nid in protected or nid in kept_leaf_set:
            result[nid] = items[nid]

    for key in sorted(groups, key=lambda g: (g[0] or "", g[1] or "", g[2] or "")):
        parent_id, kind, agent_run_id = key
        members = groups[key]
        gid = _group_id(parent_id, kind, agent_run_id)
        result[gid] = _aggregate_node(gid, kind, "（省略）",
                                      f"…{kind} 系のイベントを {len(members)} 件省略",
                                      parent_id=parent_id, agent_run_id=agent_run_id, members=members)
        effective_parent[gid] = parent_id
        age[gid] = min(age[m["id"]] for m in members)
    return result


def _hard_cap_v2(nodes: dict, effective_parent: dict, age: dict) -> dict:
    """②ハード上限（件数 `_MAX_TRACE_NODES_HARD`／バイト `_MAX_TRACE_BYTES`）: ①後も超過なら、最も古いサブツリー（ルート＋子孫すべて）から順に丸ごと 1 個の集約ノードへ畳む。
    サブツリー単位でしか消さないため親子リンクの断絶（orphan）は起きない。件数超過だけのときは単独ノードを畳んでも件数が減らないため skip し、バイト超過のときは畳む。
    """
    children: dict[str, list] = {}
    roots: list = []
    for nid in nodes:
        pid = effective_parent.get(nid)
        if pid is None or pid not in nodes:
            roots.append(nid)
        else:
            children.setdefault(pid, []).append(nid)

    def subtree_ids(root: str) -> list:
        out, stack = [], [root]
        while stack:
            cur = stack.pop()
            out.append(cur)
            stack.extend(children.get(cur, []))
        return out

    result = dict(nodes)
    for root in sorted(roots, key=lambda r: age.get(r, -1)):  # 古いサブツリーから
        over_count = len(result) > _MAX_TRACE_NODES_HARD
        over_bytes = _trace_bytes(result.values()) > _MAX_TRACE_BYTES
        if not over_count and not over_bytes:
            break
        if root not in result:
            continue  # 既に他サブツリーの一部として畳まれた
        member_ids = [i for i in subtree_ids(root) if i in result]
        if len(member_ids) <= 1 and not over_bytes:
            continue  # 件数超過だけなら単独ノードは畳んでも無意味
        members = [result.pop(i) for i in member_ids]
        sid = _subtree_id(root)
        result[sid] = _aggregate_node(
            sid, "think", "（省略）", f"…古いサブツリーを1件（{len(members)}件のイベント）省略",
            parent_id=None, agent_run_id=None, members=members)
        age[sid] = min((age.get(i, 0) for i in member_ids), default=0)
    return result


def _budget_limit_marker(omitted: int, original_total: int) -> dict:
    return exec_event._build_reserved_event(
        exec_event.BUDGET_LIMIT_REACHED_ID, "think", "（上限に到達）",
        f"…イベントが多すぎるため {omitted} 件を切り詰めました（元の合計 {original_total} 件）",
        "done", event_type="budget_limit_reached", metrics={"omitted_count": omitted})


def _budget_limit_truncate(nodes: dict, age: dict, original_total: int) -> list:
    """③ ①②でも超過する病的ケース: 先頭に `budget_limit_reached` マーカー 1 件を置き、末尾（最新）優先でハード上限件数ぴったりまで切り詰める（honest failure・この経路のみ親子リンクを保証しない）。
    件数を合わせた後もバイト超過なら、保持ノードを古い方から 1 件ずつ削る（マーカーは常に保持）。`kept` が単調に減るため高々 `len(kept)` 回で停止し、marker 単独の出力が最終形になる。
    """
    ordered = _order_by_age(nodes, age)
    keep_n = max(0, _MAX_TRACE_NODES_HARD - 1)  # マーカー 1 件分を確保
    kept = ordered[-keep_n:] if keep_n else []
    omitted = len(ordered) - len(kept)
    out = [_budget_limit_marker(omitted, original_total)] + kept
    while kept and _trace_bytes(out) > _MAX_TRACE_BYTES:
        kept = kept[1:]  # 保持ノードのうち最も古い 1 件を追加で削る
        omitted += 1
        out = [_budget_limit_marker(omitted, original_total)] + kept
    return out


def _cap_trace_v2(nodes: dict) -> list | None:
    """v2 trace の上限適用（全段とも決定的）。
    ① 正規化（件数に関わらず必ず実行し、出力ノードの `parent_id` も書き換える）。
    ② ソフト上限（`_soft_cap_v2`）。
    ③ ハード上限／バイト上限（`_hard_cap_v2`）。
    ④ それでも超過なら honest failure マーカー（`_budget_limit_truncate`）。
    """
    if not nodes:
        return None
    items = {k: {**v, "detail": (v.get("detail") or "")[:_MAX_TRACE_DETAIL_CHARS]} for k, v in nodes.items()}

    # 正規化は件数に関わらず必ず実行し、各ノードの parent_id を実効値へ書き換えてから以降の処理・高速経路の両方に流す（高速経路だけ正規化が反映されない抜け道を作らない）。
    effective_parent, dangling = _normalize_effective_parents(items)
    if dangling:
        _log.warning("trace v2: parent_id が現集合内に見つからないイベントが%d件あり、親なしへ正規化しました",
                     dangling)
    items = {k: {**v, "parent_id": effective_parent[k]} for k, v in items.items()}

    if len(items) <= _MAX_TRACE_NODES and _trace_bytes(items.values()) <= _MAX_TRACE_BYTES:
        return list(items.values())

    age = {nid: i for i, nid in enumerate(items)}

    stage1 = _soft_cap_v2(items, effective_parent, age)
    if _within_hard_limits(stage1):
        return _order_by_age(stage1, age)

    stage2 = _hard_cap_v2(stage1, effective_parent, age)
    if _within_hard_limits(stage2):
        return _order_by_age(stage2, age)

    return _budget_limit_truncate(stage2, age, original_total=len(nodes))
