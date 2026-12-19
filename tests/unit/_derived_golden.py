"""部品 `sherpa.ingest.derived` の派生物（md・rag・ir の 3 層）と各関数の戻り値を、凍結した入力から作って正規化する補助。

試験（test_derived_golden.py）と差分の道具（scripts/golden/derived_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- 外部境界だけを固定する: 有効アームは `ooxml,pdf_text`・OCR は切（全体設定は空）・旧形式の変換は無し・先読みは直列（`SHERPA_MD_WORKERS=1`）。
  部品 `derived` の内部の関数は差し替えない。
- 各ケースは「戻り値（集計）」と「派生ディレクトリの全ファイルの相対パス→sha256」を持つ。変換結果キャッシュ（`_conv_cache`）は
  中身を比べず、パスの一覧だけを持つ。
- 伏せるのは `VOLATILE_KEYS`（実行環境で変わる値）と一時ディレクトリの絶対パスだけ。版の印・署名・本文・件数は伏せない。
  `redact="volatile"`（差分の道具）は所要時間だけを伏せる（同じコードでも走るたびに変わるため）。`redact=False` は何も伏せない。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "derived"
INPUT_DIR = GOLDEN_DIR / "input"
CONV_CACHE = "_conv_cache"
TEXT_LIMIT = 200_000

# 実行環境で変わる値の名前。理由を 1 行ずつ書く。
VOLATILE_KEYS = {
    "wall_ms": "変換全体の所要時間（壁時計）",
    "actual_cumulative_ms": "実変換の所要時間の合計（壁時計）",
    "cache_restore_ms": "キャッシュ復元の所要時間（壁時計）",
    "child_cumulative_ms": "先読みの子プロセスの所要時間の合計（壁時計）",
}

ENV = {
    "SHERPA_MCP_ARMS": "ooxml,pdf_text",
    "SHERPA_MD_WORKERS": "1",
    "SHERPA_MCP_LEGACY_BACKEND": "none",
    "SHERPA_LEGACY_EXTS": "",
}
UNSET_ENV = ("SHERPA_OCR_ENABLED", "SHERPA_USE_FIXTURES")

CASES = (
    "a_first_build", "b_second_build", "c_alias_copy_build",
    "d_office_cap", "d_xlsx_cell_cap", "d_uncompressed_cap", "e_password_protected",
    "f_replace_one", "g_refresh_human_md", "g_refresh_document_ir", "g_refresh_evidence_ir", "g_refresh_rag",
    "h_small_functions", "p_parallel_prefetch",
)


@contextlib.contextmanager
def environment(workers: str = "1"):
    """外部境界（アーム・OCR・全体設定・旧形式変換）を固定する。"""
    with contextlib.ExitStack() as st:
        st.enter_context(mock.patch.dict(os.environ, {**ENV, "SHERPA_MD_WORKERS": workers}))
        for k in UNSET_ENV:
            os.environ.pop(k, None)
        st.enter_context(mock.patch("sherpa.store.get_system_settings", lambda *a, **k: {}))
        yield


def _row():
    from tests._replace_row import offline_row
    return offline_row("golden")


def _copy(src: Path, dst: Path) -> None:
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst)


def _snap_tree(derived: Path, with_text: bool) -> dict:
    """派生ディレクトリ（md・rag・ir と印）の相対パス→sha256。変換結果キャッシュはパスだけ。"""
    root = derived.parent
    files, cache, texts = {}, [], {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if rel.startswith(CONV_CACHE + "/"):
            cache.append(rel)
            continue
        data = p.read_bytes()
        files[rel] = hashlib.sha256(data).hexdigest()
        if with_text and len(data) <= TEXT_LIMIT:
            try:
                texts[rel] = data.decode("utf-8")
            except UnicodeDecodeError:
                pass
    out = {"files": files, "conv_cache_paths": cache}
    if with_text:
        out["texts"] = texts
    return out


def _clean(obj, redact: bool | str, base: Path):
    if isinstance(obj, dict):
        return {k: ("<VOLATILE>" if redact and k in VOLATILE_KEYS and v is not None else _clean(v, redact, base))
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v, redact, base) for v in obj]
    if isinstance(obj, set):
        return sorted(_clean(v, redact, base) for v in obj)
    if isinstance(obj, Path):
        obj = str(obj)
    if isinstance(obj, str) and redact is True:
        return obj.replace(str(base), "<TMP>")
    return obj


def _case(rep, derived: Path, redact: bool | str, base: Path, with_text: bool, **extra) -> dict:
    out = {"report": _clean(rep, redact, base), **_snap_tree(derived, with_text)}
    out.update({k: _clean(v, redact, base) for k, v in extra.items()})
    return out


def _tamper_human_md(derived: Path) -> None:
    """人間向け MD の版の印を古いものに書き換え、`refresh_human_md` が作り直す対象にする。"""
    for p in sorted((derived.parent / "ir").rglob("*.derived.json")):
        m = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(m.get("asset_versions"), dict) and "human_md" in m["asset_versions"]:
            m["asset_versions"]["human_md"] = "stale"
            p.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")


def _small_functions(wd: Path, derived: Path) -> dict:
    from sherpa.ingest.derived import arms_state, ocr_routes, sigs, human_refresh, publish, convert, base as derived_base, pdf_md
    out = {"to_markdown": {}, "pdf_text_quality": {}}
    for p in sorted(wd.rglob("*")):
        if p.is_file() and p.suffix.lower() in derived_base.OFFICE_EXT | derived_base.RASTER_EVIDENCE_EXT:
            rel = p.relative_to(wd).as_posix()
            md = convert.to_markdown(p)
            out["to_markdown"][rel] = None if md is None else {"len": len(md), "sha256": hashlib.sha256(md.encode()).hexdigest()}
            if p.suffix.lower() == ".pdf":
                out["pdf_text_quality"][rel] = pdf_md.pdf_text_quality(p)
    out["convertible_exts"] = sorted(arms_state.convertible_exts())
    out["pdf_available"] = arms_state.pdf_available()
    out["ocr_enabled"] = ocr_routes.ocr_enabled()
    out["arms_sig_drift"] = arms_state.arms_sig_drift(derived)
    out["document_ir_sig_drift"] = sigs.document_ir_sig_drift(derived)
    out["evidence_ir_sig_drift"] = sigs.evidence_ir_sig_drift(derived)
    out["rag_sig_drift"] = sigs.rag_sig_drift(derived)
    out["human_md_sig_drift"] = human_refresh.human_md_sig_drift(wd, derived)
    out["published_world_sig"] = publish.published_world_sig(derived)
    out["is_conversion_target"] = {
        p.relative_to(wd).as_posix(): publish.is_conversion_target(p) for p in sorted(wd.rglob("*")) if p.is_file()}
    out["arms_sig_drift_empty_dir"] = arms_state.arms_sig_drift(derived.parent / "nonexistent")
    return out


def run_all(base: Path, redact: bool | str = True, with_text: bool = False, only: set[str] | None = None) -> dict:
    """ケースを `base` の下で作る（`only` を渡すとそのケースと、前提になる前のケースだけ）。a→b→c→f→g→h は同じ派生物の上で続ける。"""
    from sherpa.ingest.derived import guards, human_refresh, publish, refresh
    chain = ("a_first_build", "b_second_build", "c_alias_copy_build", "f_replace_one", "g_refresh_human_md",
             "g_refresh_document_ir", "g_refresh_evidence_ir", "g_refresh_rag", "h_small_functions")

    def want(n: str) -> bool:
        return only is None or n in only

    last = max((chain.index(n) for n in chain if want(n)), default=-1)
    base = Path(base)
    out: dict = {}
    row = _row()
    world_in = INPUT_DIR / "world"

    def case(rep, derived: Path) -> dict:
        return _case(rep, derived, redact, base, with_text)

    with environment():
        wd, derived = base / "main" / "world", base / "main" / "derived" / "md"
        if last >= 0:
            _copy(world_in, wd)
            out["a_first_build"] = case(publish.build_derived(wd, derived, row=row), derived)
        if last >= 1:
            out["b_second_build"] = case(publish.build_derived(wd, derived, row=row), derived)
        if last >= 2:
            shutil.copy2(wd / "設計" / "受注手順書.docx", wd / "設計" / "受注手順書_別名.docx")
            shutil.copy2(wd / "設計" / "受注一覧.xlsx", wd / "画面" / "受注一覧_複写.xlsx")
            out["c_alias_copy_build"] = case(publish.build_derived(wd, derived, row=row), derived)

        # d: 入口の上限超え（取り込み先ごと新しく作る）
        for name, attr, value in (("d_office_cap", "_OFFICE_FILE_CAP_BYTES", 20_000),
                                  ("d_xlsx_cell_cap", "_XLSX_CELL_CAP", 10),
                                  ("d_uncompressed_cap", "_OFFICE_UNCOMPRESSED_CAP_BYTES", 10)):
            if want(name):
                dwd, dder = base / name / "world", base / name / "derived" / "md"
                _copy(world_in, dwd)
                with mock.patch.object(guards, attr, value):
                    out[name] = case(publish.build_derived(dwd, dder, row=row), dder)

        # e: パスワード付き
        if want("e_password_protected"):
            ewd, eder = base / "e" / "world", base / "e" / "derived" / "md"
            _copy(INPUT_DIR / "encrypted", ewd)
            out["e_password_protected"] = case(publish.build_derived(ewd, eder, row=row), eder)

        # f: 1 ファイルの差し替え（main の続き）
        if last >= 3:
            rp = wd / "設計" / "受注手順書.docx"
            shutil.copy2(INPUT_DIR / "replace" / "設計" / "受注手順書.docx", rp)
            rel = "設計/受注手順書.docx"
            d_rep = publish.derive_one(wd, derived, rp, rel, row=row)
            publish.publish_one(derived, rel, row=row)
            out["f_replace_one"] = case(d_rep, derived)

        # g: 軽い作り直し（f の続き）
        if last >= 4:
            _tamper_human_md(derived)
            out["g_refresh_human_md"] = case(human_refresh.refresh_human_md(wd, derived, row=row), derived)
        if last >= 5:
            out["g_refresh_document_ir"] = case(refresh.refresh_document_ir(wd, derived, row=row), derived)
        if last >= 6:
            out["g_refresh_evidence_ir"] = case(refresh.refresh_evidence_ir(wd, derived, row=row), derived)
        if last >= 7:
            out["g_refresh_rag"] = case(refresh.refresh_rag(wd, derived, row=row), derived)
        if last >= 8:
            out["h_small_functions"] = {"report": _clean(_small_functions(wd, derived), redact, base)}

    # p: 先読みの並列（子プロセス）
    if want("p_parallel_prefetch"):
        pwd, pder = base / "p" / "world", base / "p" / "derived" / "md"
        _copy(world_in, pwd)
        with environment(workers="2"):
            out["p_parallel_prefetch"] = case(publish.build_derived(pwd, pder, row=row), pder)
    return {k: v for k, v in out.items() if want(k)}


def canonical(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=1) + "\n"


def digest(obj) -> str:
    return hashlib.sha256(canonical({k: v for k, v in obj.items() if k != "texts"}).encode("utf-8")).hexdigest()


def golden_path(name: str) -> Path:
    return GOLDEN_DIR / f"{name}.json"


def read_golden(name: str):
    return json.loads(golden_path(name).read_text(encoding="utf-8"))


def write_golden(name: str, snap) -> None:
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    golden_path(name).write_text(canonical(snap), encoding="utf-8")


def diff_rows(old, new, limit: int = 20) -> list[str]:
    """2 つのケースの結果を、違うファイル・違う戻り値の項目の行にする（先頭 `limit` 件）。"""
    rows: list[str] = []
    of, nf = old.get("files", {}), new.get("files", {})
    for rel in sorted(set(of) | set(nf)):
        if rel not in of:
            rows.append(f"+ file {rel}")
        elif rel not in nf:
            rows.append(f"- file {rel}")
        elif of[rel] != nf[rel]:
            rows.append(f"~ file {rel}")
    if old.get("conv_cache_paths") != new.get("conv_cache_paths"):
        rows.append("~ conv_cache_paths")

    def walk(a, b, path):
        if isinstance(a, dict) and isinstance(b, dict):
            for k in sorted(set(a) | set(b)):
                if k not in a:
                    rows.append(f"+ {path}/{k}")
                elif k not in b:
                    rows.append(f"- {path}/{k}")
                else:
                    walk(a[k], b[k], f"{path}/{k}")
        elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
            for i, (x, y) in enumerate(zip(a, b)):
                walk(x, y, f"{path}[{i}]")
        elif a != b:
            rows.append(f"~ {path}: {str(a)[:80]!r} -> {str(b)[:80]!r}")

    walk(old.get("report"), new.get("report"), "report")
    return rows[:limit]
