"""前の埋め込みを残す仕組みの命令: 残っている分を見る・切り替えの前の容量・確かめの後に前の分を手放す。
守ること: 手放すのは、消す件数を見せて、打ち込みで確かめてから。今使っている分は消さない（`KeepInUse` なら何も消さない）。
"""
from __future__ import annotations

from collections.abc import Callable

from . import common


def module():
    """`sherpa.es.embed_keep`（無ければ `UsageError`）。"""
    try:
        from sherpa.es import embed_keep
    except ImportError as e:
        raise common.UsageError("この版には前の埋め込みを残す仕組みがありません") from e
    return embed_keep


def worlds(conn) -> list[str]:
    return [r["w"] for r in conn.execute("SELECT world_id AS w FROM worlds ORDER BY world_id").fetchall()]


def all_settings(conn) -> dict:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM system_settings").fetchall()}


def _numbers(d) -> str:
    """戻り値の数の欄だけを並べる（名前・宛先は出さない）。"""
    if isinstance(d, (int, float)) and not isinstance(d, bool):
        return str(d)
    if not isinstance(d, dict):
        return "不明"
    parts = []
    for k, v in sorted(d.items()):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        parts.append(f"{k} {common.hsize(v) if 'bytes' in k or k.endswith('_size') else v}")
    return "・".join(parts) or "数の欄なし"


def kept_count(status) -> int:
    """`kept_status` の戻り値から、残している件数。"""
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    if isinstance(status, dict):
        for k in ("kept", "count", "n"):
            if isinstance(status.get(k), int):
                return status[k]
    return 0


def status(rep: common.Report, ek, names: list[str]) -> None:
    for i, w in enumerate(names, 1):
        rep.put(f"K-{i}", common.INFO, f"資料フォルダ {common.hid(w)[:8]}", _numbers(ek.kept_status(w)))


def plan(rep: common.Report, ek, names: list[str], dim: int) -> int:
    """資料フォルダごとの増えるキャッシュを出し、その合計（バイト）を返す。"""
    total = 0
    for i, w in enumerate(names, 1):
        p = ek.plan(w, dim)
        total += int(p.get("added_bytes") or 0) if isinstance(p, dict) else 0
        rep.put(f"K-{i}", common.INFO, f"資料フォルダ {common.hid(w)[:8]}（次元 {dim}）", _numbers(p))
    return total


def plan_space(rep: common.Report, added: int, largest_index: int | None, free_cache: int | None,
               free_docker: int | None, same_disk: bool | None) -> None:
    """切り替えの前の容量: 増えるキャッシュ（キャッシュの置き場）と、索引の作り直しに要る空き（いちばん大きい索引の 2.5 倍＋10 GiB・Docker の置き場）を、今の空きと並べる。
    設計: docs/design/rag.md「埋め込みのキャッシュの残し方」"""
    from . import sizes
    rebuild = None if largest_index is None else largest_index * 2.5 + 10 * sizes.GIB
    text = (f"増えるキャッシュ {common.hsize(added)}（キャッシュの置き場の空き {common.hsize(free_cache)}）・"
            f"索引の作り直し {common.hsize(rebuild)}（Docker の置き場の空き {common.hsize(free_docker)}・"
            f"{'同じ' if same_disk else ('別の' if same_disk is False else '同じか不明の')}ディスク）")
    if rebuild is None or free_cache is None or free_docker is None or same_disk is None:
        rep.put("K-0", common.ASK, "切り替えの前の容量", text + "。読めない値があります")
        return
    ok = (free_cache >= added + rebuild) if same_disk else (free_cache >= added and free_docker >= rebuild)
    rep.put("K-0", common.OK if ok else common.NG, "切り替えの前の容量", text + ("" if ok else "。足りません"))


def meta_refusal(meta, failed: bool) -> str | None:
    """公開中の索引の印を読めないときに、何も消さない理由（読めれば None）。"""
    if failed:
        return "ES に届かないので何も消しません"
    if meta is None:
        return "公開中の索引が無いので何も消しません"
    return None


def hold_updates(conn, world: str) -> str | None:
    """このトランザクションの間、この資料フォルダの更新を始めさせない（どの更新も取る資料フォルダの錠を取る）。更新が動いている・途中で止まった更新
    （結果の分からない付け替えの控えを含む）が残っていれば、何も消さない理由を返す。"""
    from sherpa.store.db import _world_lock_key
    if not conn.execute("SELECT pg_try_advisory_xact_lock(%s) AS ok", (_world_lock_key(world),)).fetchone()["ok"]:
        return "この資料フォルダの更新が動いているので何も消しません（終わってから流し直してください）"
    if conn.execute("SELECT 1 FROM ingest_replacements WHERE world=%s LIMIT 1", (world,)).fetchone():
        return "この資料フォルダの更新が終わっていないので何も消しません（「今すぐ更新」が最後まで終わってから流し直してください）"
    return None


_FEATURE_KEYS = ("embed_provider", "embed_model", "dim", "embed_algo", "quant")


def release(rep: common.Report, ek, world: str, current: Callable, confirm: Callable[[str], str]) -> bool:
    """消す件数を見せ、打ち込みで確かめてから前の分を手放す。手放したら True。
    `current()` は、更新を止めている間の `(今の設定, 公開中の索引の印, 消さない理由)` を渡す with の対象。打ち込みを待つ間は更新を止めないので、
    待つ間に件数か公開中の索引の埋め込みが変わっていれば消さない。"""
    label = f"資料フォルダ {common.hid(world)[:8]}"

    def seen(meta) -> tuple:
        return kept_count(ek.kept_status(world)), *((meta or {}).get(k) for k in _FEATURE_KEYS)

    try:
        with current() as (_ec, meta, why):
            if why:
                rep.put("K-1", common.NG, label, why)
                return False
            shown = seen(meta)
        if shown[0] == 0:
            rep.put("K-1", common.OK, label, "残している前の埋め込みはありません")
            return False
        word = f"release {shown[0]}"
        answer = confirm(f"{label} の前の埋め込み {shown[0]} 件を消します。続けるなら「{word}」と打ってください: ")
        if answer.strip() != word:
            rep.put("K-1", common.INFO, label, "打ち込みが合わないので、何も消していません")
            return False
        with current() as (ec, meta, why):
            if why or seen(meta) != shown:
                rep.put("K-1", common.NG, label, why or "待つ間に更新で中身が変わったので何も消していません。もう一度流して件数を確かめてください")
                return False
            done = ek.release(world, ec, meta)
    except OSError:
        rep.put("K-1", common.NG, label, "埋め込みのキャッシュを読み書きできないので止めました（消していません）")
        return False
    except getattr(ek, "KeepInUse", ()) as e:
        rep.put("K-1", common.NG, label, f"今使っている分なので消しません（{type(e).__name__}）")
        return False
    rep.put("K-1", common.OK, label, f"手放しました（{_numbers(done)}）")
    return True
