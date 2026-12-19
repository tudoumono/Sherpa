#!/usr/bin/env python3
"""測定用の資料フォルダ（`ingest-load-*`）の公開中の ES の索引を、部分の入れ替え（`sherpa/es/doc_replace.py` の `_clone`）と同じ API
（書き込み禁止 → `_clone` → yellow まで待つ → 書き込み禁止を外す）で複製し、かかった時間・ディスクの増え方・ハードリンクが使われたかを測って、
複製を消す。公開中の索引の文書には書き込まない（書き込み禁止を付けて外すだけ）。合否は付けない。
ES のデータの置き場は、ES が docker のコンテナなら `docker exec` で、このマシンで動いていればそのまま見る（見られなければ「見られない」と出す）。
設計: docs/design/operations.md「取り込みの負荷の測定」
実行: `python scripts/bench/es_clone_probe.py --world ingest-load-<id>`（`make ingest-load ARGS="--keep"` で残した資料フォルダ）・
`make ingest-load ARGS="--es-clone"`（測定の終わりに同じ測り方を流す）
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ingest_load_probe as probe   # noqa: E402

ALLOWED = "sherpa-kb-ingest-load-"   # 守ること: 測定用の資料フォルダの索引しか複製しない
WAIT = "120s"


def published_index(world: str) -> str | None:
    """資料フォルダの別名が指す物理索引（1 つに決まらなければ None）。"""
    alias = probe.es_alias(probe.index_prefix(world))
    if not alias:
        return None
    names = sorted(probe.es_req("GET", f"/_alias/{alias}"))
    return names[0] if len(names) == 1 else None


def segment_files(container: str | None, data: str, index_uuid: str) -> dict[str, tuple[int, int, int]] | None:
    """索引の置き場のファイルごとの (inode・リンク数・バイト)。見られなければ None。"""
    out = probe.in_es_host(container, ["find", f"{data}/indices/{index_uuid}", "-type", "f", "-path", "*/index/*",
                                       "-exec", "stat", "-c", "%i %h %s %n", "{}", "+"])
    if out is None:
        return None
    files = {}
    for line in out.splitlines():
        ino, links, size, name = line.split(" ", 3)
        files[name.split(f"/indices/{index_uuid}/", 1)[-1]] = (int(ino), int(links), int(size))
    return files


def compare_links(src: dict[str, tuple[int, int, int]], dst: dict[str, tuple[int, int, int]]) -> dict:
    """複製の前後のファイルの inode を比べ、複製のファイルのうち元と同じ inode（ハードリンク）のものの数とバイト。"""
    src_inodes = {v[0] for v in src.values()}
    shared = [v for v in dst.values() if v[0] in src_inodes]
    return {"src_files": len(src), "dst_files": len(dst), "shared_files": len(shared),
            "shared_bytes": sum(v[2] for v in shared), "dst_bytes": sum(v[2] for v in dst.values()),
            "max_links": max((v[1] for v in dst.values()), default=0), "hardlinked": bool(shared)}


def _indices(names: list[str]) -> dict[str, dict]:
    rows = probe.es_req("GET", f"/_cat/indices/{','.join(names)}?format=json&bytes=b&h=index,uuid,store.size,docs.count"
                               "&expand_wildcards=all&ignore_unavailable=true")
    return {r["index"]: {"uuid": r["uuid"], "bytes": int(r.get("store.size") or 0), "docs": int(r.get("docs.count") or 0)}
            for r in rows}


def _disk(container: str | None, data: str | None) -> dict:
    du = probe.du_kb_many(container, [data]) if data else None
    return {"fs_avail_bytes": probe.es_fs_available(), "data_du_bytes": du[data] * 1024 if du and data in du else None}


def _set_block(idx: str, on: bool) -> bool:
    try:
        r = probe.es_req("PUT", f"/{idx}/_block/write") if on else probe.es_req("PUT", f"/{idx}/_settings",
                                                                                {"index.blocks.write": None})
    except Exception:
        return False
    return not (isinstance(r, dict) and r.get("acknowledged") is False)


def measure(src: str) -> dict:
    """`src` を複製して測り、複製を消す。結果の辞書を返す（`problems` が空でなければ何かが期待どおりでない）。"""
    if not src.startswith(ALLOWED):
        raise ValueError(f"測定用の資料フォルダの索引（{ALLOWED}*）だけを複製します: {src}")
    container, data = probe.es_container(), probe.es_data_path()
    where = f"docker のコンテナ {container} の中" if container else ("このマシン" if data and Path(data).exists() else None)
    if where is None:
        container = data = None
    dst = f"{src}-cloneprobe-{uuid.uuid4().hex[:8]}"
    out: dict = {"src": src, "dst": dst, "where": where or "見られない（ES のデータの置き場に届かない）", "problems": []}
    # ① 前の大きさ・空き・ファイル ② 書き込み禁止 → 複製 → yellow まで待つ（書き込み禁止は必ず外す） ③ 後の大きさ・空き・ファイル ④ 複製を消す
    before = _indices([src])
    out["before"] = {"indices": before, **_disk(container, data)}
    src_files = segment_files(container, data, before[src]["uuid"]) if data and src in before else None
    asked = False
    try:
        try:
            if not _set_block(src, True):
                out["problems"].append("書き込み禁止を付けられませんでした")
                return out
            asked = True   # 守ること: 受け付けを頼んだ後は、失敗・割り込みでも複製を消しに行く
            _clone(src, dst, out)
        finally:
            if not _set_block(src, False):
                out["problems"].append(f"公開中の索引 {src} の書き込み禁止を外せませんでした（手で外してください）")
        try:
            _after(src, dst, out, container, data, src_files)
        except Exception as e:
            out["problems"].append(f"複製の後の測りに失敗しました: {type(e).__name__}: {str(e)[:200]}")
    finally:
        if asked:
            out["deleted"] = _delete(dst, out["problems"])
    return out


def _clone(src: str, dst: str, out: dict) -> None:
    t0 = time.monotonic()
    try:
        r = probe.es_req("POST", f"/{src}/_clone/{dst}", {"settings": {"index.blocks.write": None}}, timeout=600)
        out["ack_sec"] = round(time.monotonic() - t0, 3)
        h = probe.es_req("GET", f"/_cluster/health/{dst}?wait_for_status=yellow&timeout={WAIT}", timeout=600)
        out["ready_sec"] = round(time.monotonic() - t0, 3)
        if (isinstance(r, dict) and r.get("acknowledged") is False) or h.get("timed_out"):
            out["problems"].append(f"複製が使えるようになりませんでした（{h.get('status')}）")
    except Exception as e:
        out["problems"].append(f"複製に失敗しました: {type(e).__name__}: {str(e)[:200]}")


def _after(src: str, dst: str, out: dict, container: str | None, data: str | None, src_files) -> None:
    """複製の後の大きさ・空き・ファイル。複製が無ければ測らずに問題に書く。"""
    after = _indices([src, dst])
    out["after"] = {"indices": after, **_disk(container, data)}
    if dst not in after:
        out["problems"].append(f"複製 {dst} ができていないので、複製の後の測りをとばしました")
        return
    out["recovery"] = probe.es_req("GET", f"/_cat/recovery/{dst}?format=json&h=type,stage,time,files,bytes")
    out["links"] = "見られない"
    if data and src in after and src_files is not None:
        dst_files = segment_files(container, data, after[dst]["uuid"])
        if dst_files is not None:
            out["links"] = compare_links(src_files, dst_files)
        dst_path = f"{data}/indices/{after[dst]['uuid']}"
        du = probe.du_kb_many(container, [f"{data}/indices/{after[src]['uuid']}", dst_path])
        out["du_extra_bytes"] = du[dst_path] * 1024 if du and dst_path in du else None
    b, a = out["before"], out["after"]
    out["delta"] = {"fs_avail_bytes": _diff(b["fs_avail_bytes"], a["fs_avail_bytes"]),
                    "data_du_bytes": _diff(a["data_du_bytes"], b["data_du_bytes"]),
                    "store_size_dst_bytes": after[dst]["bytes"]}


def _diff(a, b):
    return None if a is None or b is None else a - b


def _delete(dst: str, problems: list) -> bool:
    """複製を消し、残っていないことを確かめる。もう無い（404）なら消えたものとする。"""
    try:
        try:
            probe.es_req("DELETE", f"/{dst}?ignore_unavailable=true")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
        left = _indices([dst])
    except Exception as e:
        problems.append(f"複製を消せませんでした: {type(e).__name__}: {str(e)[:160]}")
        return False
    if left:
        problems.append(f"複製 {dst} が残っています")
    return not left


def render(res: dict) -> str:
    """結果を Markdown の箇条書きにする。"""
    mb = probe._mb
    links = res.get("links")
    if isinstance(links, dict):
        link = (f"{'使われた' if links['hardlinked'] else '使われていない'}（複製のファイル {links['dst_files']} 件のうち元と同じ inode "
                f"{links['shared_files']} 件・{mb(links['shared_bytes'])}／{mb(links['dst_bytes'])} MB・リンク数の最大 {links['max_links']}）")
    else:
        link = str(links or "見られない")
    d = res.get("delta") or {}
    lines = [f"- 複製した索引: {res['src']}（{mb((res.get('before') or {}).get('indices', {}).get(res['src'], {}).get('bytes'))} MB）",
             f"- 見た場所: {res['where']}",
             f"- 時間: 受け付けまで {probe._sec(res.get('ack_sec'))} 秒・使えるまで {probe._sec(res.get('ready_sec'))} 秒",
             f"- 複製の store.size: {mb(d.get('store_size_dst_bytes'))} MB",
             f"- ディスクの増え方（MB）: データの置き場の du {mb(d.get('data_du_bytes'))}・空きの減り {mb(d.get('fs_avail_bytes'))}・"
             f"複製の置き場の du（元と同じ inode を除く）{mb(res.get('du_extra_bytes'))}",
             f"- ハードリンク: {link}",
             f"- 複製を消した: {res.get('deleted')}"]
    lines += [f"- 問題: {p}" for p in res["problems"]]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="測定用の資料フォルダの公開中の ES の索引を複製して時間・ディスク・ハードリンクを測る")
    ap.add_argument("--world", required=True, help="資料フォルダ（ingest-load-<id>）")
    ap.add_argument("--json", help="結果の JSON を書く置き場")
    args = ap.parse_args(argv)
    src = published_index(args.world)
    if not src:
        print(f"[NG ] 資料フォルダ {args.world} の公開中の索引が 1 つに決まりません")
        return 1
    res = measure(src)
    print(render(res), end="")
    if args.json:
        Path(args.json).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return 1 if res["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
