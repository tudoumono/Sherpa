"""次へ進んでよいか: 更新の前に ES のコンテナの起動時刻と起動し直した回数を控え、更新の後に比べ、索引の状態を見る。
守ること: 読むだけ（`--start` の控えのファイルだけを書く）。止まった印が残っているかには頼らない。
"""
from __future__ import annotations

import re
from collections.abc import Callable

from . import common

_GEN = re.compile(r"-g\d+$")
MANUAL = ("公開から 10 分たっても ES の起動時刻と回数が変わらないことを、もう一度 ready で見る",
          "もう一度「今すぐ更新」をして、索引の作り直しが起きない",
          "言葉の一致の検索と意味の検索で、上げる前に決めた語と質問の資料が出る",
          "管理者が 1 問聞き、回答と出典が返る")


def mapping_version() -> str:
    from sherpa.es import freshness
    return freshness.ES_MAPPING_VERSION


def start_state(container: dict | None) -> dict:
    """`--start` で控える値。コンテナが見えなければ `UsageError`。"""
    if not container:
        raise common.UsageError("ES のコンテナが見えません")
    return {"started_at": container["started_at"], "restarts": container["restarts"]}


INDICES = "/_cat/indices/sherpa-kb-*?format=json&h=index,docs.count,pri.store.size&bytes=b&expand_wildcards=all"


def alias_of(world: str) -> str:
    from sherpa.es import base
    return base._index(world)


def check(rep: common.Report, saved: dict | None, container: dict | None, es_get: Callable, version: str,
          world: str | None = None) -> None:
    """控えと今を比べ、資料フォルダごとの索引の状態を見る。`world` を付けると、その 1 つだけを判定する（ほかは情報）。"""
    if saved is None:
        rep.put("R-1", common.NG, "更新の前の控え", "ready --start を流していません")
    elif container is None:
        rep.put("R-1", common.NG, "ES のコンテナ", "見えない")
    else:
        moved = container["started_at"] != saved["started_at"]
        more = container["restarts"] != saved["restarts"]
        rep.put("R-1", common.NG if moved or more else common.OK, "ES のコンテナ",
                f"起動時刻 {'変わった' if moved else '同じ'}・起動し直した回数 {saved['restarts']} → {container['restarts']}")
    aliases = es_get("/_alias/sherpa-kb-*")
    indices = es_get(INDICES)
    if not isinstance(aliases, dict) or not isinstance(indices, list):
        rep.put("R-2", common.NG, "ES", "つながらないか、索引の一覧を読めない")
        return
    groups: dict[str, list[dict]] = {}
    for r in indices:
        name = r.get("index") if isinstance(r, dict) else None
        if name:
            groups.setdefault(_GEN.sub("", name), []).append(r)
    target = alias_of(world) if world else None
    if not groups or (target and target not in groups):
        rep.put("R-2", common.NG, "ES の索引", "その資料フォルダの索引がありません" if target else "1 本もありません")
    for i, (alias, rows) in enumerate(sorted(groups.items()), 1):
        judged = target is None or alias == target
        label = f"資料フォルダ {world}" if target and alias == target else f"資料フォルダの索引 {common.hid(alias)[:8]}"
        _check_world(rep, f"R-{i + 1}", label, alias, sorted(rows, key=lambda r: r["index"]), aliases, es_get, version, judged)
    for m in MANUAL:
        rep.put("R-手", common.INFO, "人が見ること", m)


def _check_world(rep, code, label, alias, rows, aliases, es_get, version, judged) -> None:
    names = [r["index"] for r in rows]
    targets = sorted(k for k, v in aliases.items() if isinstance(v, dict) and alias in (v.get("aliases") or {}))
    newest = max(names, key=lambda n: int(n.rsplit("-g", 1)[1]) if _GEN.search(n) else -1)
    problems = []
    if len(names) != 1:
        problems.append(f"索引が {len(names)} 本")
    if targets != [newest]:
        problems.append("別名が新しい索引を指していない")
    mapping = es_get(f"/{newest}/_mapping")
    meta = ((next(iter(mapping.values()), {}) or {}).get("mappings") or {}).get("_meta") or {} if isinstance(mapping, dict) and mapping else None
    count = es_get(f"/{newest}/_count")
    if meta is None or not isinstance(count, dict):
        problems.append("索引の印か件数を読めない")
    else:
        if meta.get("doc_count") != count.get("count"):
            problems.append("刻んだ件数と実際の件数が違う")
        if meta.get("mapping_version") != version:
            problems.append("索引の形の版が古い")
    row = next(r for r in rows if r["index"] == newest)
    size = f"（件数 {row.get('docs.count', '不明')}・大きさ {common.hsize(int(row['pri.store.size'])) if str(row.get('pri.store.size', '')).isdigit() else '不明'}）"
    judge = (common.NG if problems else common.OK) if judged else common.INFO
    rep.put(code, judge, label, ("・".join(problems) or "1 本・別名・件数・形の版が合う") + size)
