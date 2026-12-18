"""OCR の推論の結果の取り置きを、環境の入れ替えをまたいで使い回すための書き出しと読み込み
（`make ocr-cache-export [WORLD=<資料フォルダ>] [OUT=<ファイル>]`・`make ocr-cache-import FROM=<ファイル> [MAP=旧=新] [CHECK=1]`）。
設計: docs/design/data.md「OCR（非同期・隔離ワーカー）」

書き出しは中身（JSON Lines の gzip）と目録（`<中身>.manifest.json`・件数・中身のハッシュ・版・エンジンの設定）の 2 つのファイル。

守ること:
- 読み込みは目録の件数と中身のハッシュ・各行の形が合わなければ 1 行も入れない。
- 入れるのは今のエンジンの設定のハッシュと同じ行だけ。既にある行は上書きしない。
- 資料フォルダの名前と DB の接続の値は端末に出さない。
"""
from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import json
import os
import sys
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import psycopg  # noqa: E402

from sherpa import app_version, json_io  # noqa: E402
from sherpa.canonical_json import canonical_json  # noqa: E402
from sherpa.grep_tool import valid_world  # noqa: E402
from sherpa.ingest import ocr_engine  # noqa: E402
from sherpa.store import ocr_cache_carry  # noqa: E402

KIND = "sherpa-ocr-result-cache"
FORMAT = 1


class BrokenFile(Exception):
    """書き出しのファイルが目録と合わない・読めない。"""


def manifest_path(data: Path) -> Path:
    return data.with_name(data.name + ".manifest.json")


def _default_out() -> Path:
    base = Path(os.environ.get("SHERPA_BACKUP_DIR") or "data/backups")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return (base if base.is_absolute() else _ROOT / base) / f"ocr-cache-{stamp}.jsonl.gz"


def _current_profile() -> dict:
    return {"hash": ocr_engine.profile_hash(), "settings": asdict(ocr_engine.PADDLE_CPU_PROFILE)}


def export(world: str | None, data: Path, out) -> int:
    """取り置きを中身と目録のファイルへ書き出す。"""
    target = manifest_path(data)
    if data.exists() or target.exists():
        print("書き出し先のファイルが既にあります（別の名前を OUT に指定してください）", file=sys.stderr)
        return 2
    digest, rows, skipped = hashlib.sha256(), 0, 0
    profiles: Counter[str] = Counter()
    worlds: Counter[str] = Counter()
    previous = os.umask(0o077)
    try:
        with json_io.atomic_gzip_text_writer(data) as text, contextlib.closing(ocr_cache_carry.iter_rows(world)) as source:
            for row in source:
                if not ocr_cache_carry.payload_matches_hash(row):
                    skipped += 1
                    continue
                line = canonical_json({**row, "created_at": row["created_at"].isoformat()}) + "\n"
                digest.update(line.encode("utf-8"))
                text.write(line)
                rows += 1
                profiles[row["engine_profile_hash"]] += 1
                worlds[row["world"]] += 1
        manifest = {
            "kind": KIND, "format": FORMAT, "data_file": data.name, "rows": rows,
            "content_sha256": "sha256:" + digest.hexdigest(), "app_version": app_version.current(),
            "exported_at": datetime.now(timezone.utc).isoformat(), "engine_profile": _current_profile(),
            "engine_profiles": dict(sorted(profiles.items())), "worlds": dict(sorted(worlds.items())),
        }
        json_io.write_text_atomic_durable(target, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    finally:
        os.umask(previous)
    current = profiles[_current_profile()["hash"]]
    print(f"書き出しました: {rows} 件（今のエンジンの設定の行 {current} 件・ほかの設定の行 {rows - current} 件）", file=out)
    if skipped:
        print(f"  中身とハッシュが合わない {skipped} 件は書き出していません", file=out)
    print(f"  中身: {data}", file=out)
    print(f"  目録: {target}", file=out)
    return 0


def parse_map(values: list[str]) -> dict[str, str]:
    """`旧=新` の並び（カンマ区切りも可）を資料フォルダの名前の付け替えの表にする。読めなければ ValueError。"""
    mapping: dict[str, str] = {}
    for item in (part.strip() for value in values for part in value.split(",")):
        if not item:
            continue
        old, sep, new = (side.strip() for side in item.partition("="))
        if not sep or not valid_world(old) or not valid_world(new) or old in mapping or new in mapping.values():
            raise ValueError(item)
        mapping[old] = new
    return mapping


def mixed_worlds(mapping: dict[str, str], worlds) -> bool:
    """付け替えの後に、ファイルの中の別の資料フォルダが同じ名前に重なるなら True。"""
    targets = [mapping.get(world, world) for world in set(worlds)]
    return len(targets) != len(set(targets))


def read_manifest(data: Path) -> dict:
    try:
        manifest = json.loads(manifest_path(data).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BrokenFile("目録を読めません") from exc
    if (not isinstance(manifest, dict) or manifest.get("kind") != KIND or manifest.get("format") != FORMAT
            or not isinstance(manifest.get("rows"), int) or not isinstance(manifest.get("content_sha256"), str)):
        raise BrokenFile("目録の形が違います")
    return manifest


def _rows(data: Path, manifest: dict, mapping: dict[str, str], profile: str, tally: Counter, worlds: set[str]):
    """中身の行を確かめながら、今の設定の行だけを入れる形で返す。最後に件数と中身のハッシュが目録と合わなければ BrokenFile。"""
    digest, count = hashlib.sha256(), 0
    try:
        with gzip.open(data, "rb") as stream:
            for raw in stream:
                digest.update(raw)
                count += 1
                try:
                    row = ocr_cache_carry.check_row(json.loads(raw.decode("utf-8")))
                except (ValueError, TypeError) as exc:
                    raise BrokenFile(f"{count} 行目の形が違います") from exc
                worlds.add(row["world"])
                world = mapping.get(row["world"], row["world"])
                if not valid_world(world):
                    raise BrokenFile(f"{count} 行目の資料フォルダの名前が使えません")
                if row["engine_profile_hash"] != profile:
                    tally["other_profile"] += 1
                    continue
                try:
                    ocr_engine.OCRPrediction.from_payload(row["result_payload"])
                except (ValueError, TypeError, AttributeError) as exc:
                    raise BrokenFile(f"{count} 行目の結果を今の形で読めません") from exc
                tally["current_profile"] += 1
                tally["mapped"] += row["world"] in mapping
                yield {**row, "world": world}
    except (OSError, *json_io.GZIP_READ_ERRORS) as exc:
        raise BrokenFile("中身を読めません") from exc
    if count != manifest["rows"] or "sha256:" + digest.hexdigest() != manifest["content_sha256"]:
        raise BrokenFile("件数か中身のハッシュが目録と合いません")


def import_file(data: Path, mapping: dict[str, str], *, check_only: bool, out) -> int:
    """書き出しのファイルを確かめてから、今のエンジンの設定の行だけを入れる。"""
    # ① 目録を読む ② 中身を全部確かめる（DB には書かない） ③ 1 つのトランザクションで入れる（読み直しで合わなければ入れない）
    profile = ocr_engine.profile_hash()
    tally: Counter[str] = Counter()
    worlds: set[str] = set()
    try:
        manifest = read_manifest(data)
        for _row in _rows(data, manifest, mapping, profile, tally, worlds):
            pass
    except BrokenFile as exc:
        print(f"ファイルが壊れているか目録と合わないため、何も入れずに止めました: {exc}", file=sys.stderr)
        return 1
    if set(mapping) - worlds:
        print("付け替えの元の資料フォルダがファイルに無いため、何も入れずに止めました", file=sys.stderr)
        return 2
    if mixed_worlds(mapping, worlds):
        print("付け替えの後に、別の資料フォルダの結果が同じ名前に重なるため、何も入れずに止めました", file=sys.stderr)
        return 2
    exported = manifest.get("engine_profile") or {}
    if exported.get("hash") != profile:
        settings = exported.get("settings") if isinstance(exported.get("settings"), dict) else {}
        now = asdict(ocr_engine.PADDLE_CPU_PROFILE)
        names = sorted(key for key in set(settings) | set(now) if settings.get(key) != now.get(key))
        print(f"書き出した環境と今とでエンジンの設定が違います（違う項目: {', '.join(names) or '不明'}）", file=out)
    print(f"ファイルの確かめ: {manifest['rows']} 件・件数と中身のハッシュは目録と一致", file=out)
    print(f"  今のエンジンの設定の行: {tally['current_profile']} 件", file=out)
    print(f"  ほかの設定の行（入れません）: {tally['other_profile']} 件", file=out)
    if mapping:
        print(f"  資料フォルダの名前を付け替える行（今の設定の行のうち）: {tally['mapped']} 件", file=out)
    if check_only:
        return 0
    try:
        added, existing = ocr_cache_carry.insert_rows(_rows(data, manifest, mapping, profile, Counter(), set()))
    except BrokenFile as exc:
        print(f"読み直しでファイルが目録と合わなかったため、何も入れずに止めました: {exc}", file=sys.stderr)
        return 1
    print(f"読み込みました: {added} 件（既にあった {existing} 件は上書きしていません）", file=out)
    return 0


def main(argv: list[str] | None = None, *, stdout=None) -> int:
    out = stdout if stdout is not None else sys.stdout
    parser = argparse.ArgumentParser(description="OCR の推論の結果の取り置きの書き出し・読み込み")
    commands = parser.add_subparsers(dest="command", required=True)
    put = commands.add_parser("export", help="取り置きをファイルへ書き出す")
    put.add_argument("--world", default="", help="資料フォルダ名。省略で全部")
    put.add_argument("--out", default="", help="中身のファイル。省略で data/backups/ocr-cache-<日時>.jsonl.gz")
    take = commands.add_parser("import", help="書き出したファイルを読み込む")
    take.add_argument("source", help="中身のファイル（目録は <中身>.manifest.json）")
    take.add_argument("--map", action="append", default=[], help="資料フォルダの名前の付け替え（旧=新。カンマ区切り・複数可）")
    take.add_argument("--check", action="store_true", help="確かめるだけで入れない")
    args = parser.parse_args(argv)
    try:
        if args.command == "export":
            return export(args.world.strip() or None, Path(args.out) if args.out.strip() else _default_out(), out)
        try:
            mapping = parse_map(args.map)
        except ValueError:
            print("--map は 旧=新 の形で、使える資料フォルダの名前を、元も先も重ならないように書いてください", file=sys.stderr)
            return 2
        return import_file(Path(args.source), mapping, check_only=args.check, out=out)
    except ocr_cache_carry.CacheTableMissing:
        print("この DB には OCR の取り置きの表（または書き出しに要る列）がありません。何も変えずに止めました", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"DB を読めないか書けませんでした（{type(exc).__name__}。接続の設定は表示しません）", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
