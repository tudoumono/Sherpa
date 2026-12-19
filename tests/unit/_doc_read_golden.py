"""文書の読み取り（部品 `sherpa.original_read`）の戻り値を固定する補助（原本の読み取りを部品へ分ける前後で出力が変わらないことの網）。

試験（test_doc_read_golden.py）と期待値の作り直し・比べ（scripts/golden/doc_read_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- 実物のケース: `_evidence_golden.sources()` の原本と `fixtures/` のテキストの原本（`text_sources()`）ごとに、読み取りの関数を引数違いで決まった順に呼ぶ。
- 合成のケース: 開発用データで通らない経路を、原本をコードで作って通す（`_doc_read_golden_synth`・名前・文言は架空）。
- 持つ値: 戻り値の列（`json.dumps(ensure_ascii=False)`・鍵は並べ替えない）の SHA-256・件数、伏せ字の関数（`clean`）が受け取った文字列の列の
  SHA-256・件数、時間の予算の tick の記録（どの予算の・何回目の・間隔いくつの tick か）の SHA-256・件数。
- 決まった条件: 環境変数は `ENV` に固定する。ケースの始めと終わりにキャッシュを空にする。時間の予算は記録する偽物に差し替える
  （期限切れのケースだけ本物）。差し替える名前は `sherpa.original_read.*` のどこにあっても差し替える。
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import _evidence_golden as eg

ROOT = eg.ROOT
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "doc_read"
FIXTURE_GOLDEN = GOLDEN_DIR / "fixtures.json"
SYNTHETIC_GOLDEN = GOLDEN_DIR / "synthetic.json"
ENV: dict[str, str | None] = {
    "SHERPA_USE_FIXTURES": "1",
    "SHERPA_MCP_IMAGE_INPUT": None,
    "SHERPA_DOC_READ_MAX_BYTES": None,
    "SHERPA_DOC_READ_MAX_UNZIP_BYTES": None,
    "SHERPA_DOC_READ_MAX_SECONDS": "3600",
}
TEXT_SUFFIXES = (".cbl", ".jcl", ".cpy", ".sql", ".java", ".md", ".csv", ".c", ".cs", ".py")
_CLEAN_RE = re.compile(r"SECRET\w*|\d{6,}")
_SHEETS_MAX = 6


def read_golden(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_golden(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def text_sources() -> list[str]:
    """テキスト・コードの原本（拡張子ごとに名前の順で最初の 1 つ）の ROOT 相対パス。"""
    out = []
    for suffix in TEXT_SUFFIXES:
        found = sorted(p.relative_to(ROOT).as_posix() for p in eg.FIXTURES.rglob(f"*{suffix}") if p.is_file())
        out.extend(found[:1])
    return sorted(out)


@functools.lru_cache(maxsize=1)
def _fixture_names() -> tuple[str, ...]:
    return tuple(eg.sources() + text_sources())


def fixture_cases() -> list[str]:
    return list(_fixture_names())


# ---- 記録する偽物（伏せ字の関数・時間の予算）----

class CleanLog:
    """伏せ字の関数の偽物。受け取った文字列を順に記録し、`SECRET…` と 6 桁以上の数字を伏せる（長さが変わる）。"""

    def __init__(self):
        self.seen: list[str] = []

    def __call__(self, s: str) -> str:
        self.seen.append(s)
        return _CLEAN_RE.sub("[伏せ字]", s)


class Ticks:
    """時間の予算の偽物を作り、tick を記録する。間隔（`every`）ごとの確かめの点だけで時間切れを判定し、
    確かめの点の通し回数が `fail_at` に達したら以後ずっと「時間切れ」を返す（`None` なら返さない）。"""

    def __init__(self):
        self.log: list[str] = []
        self.fail_at: int | None = None
        self.checks = 0
        self.made = 0

    def budget_class(self) -> type:
        ticks = self

        class RecordingBudget:
            def __init__(self):
                ticks.made += 1
                self._id = ticks.made
                self._n = 0
                ticks.log.append(f"new#{self._id}")

            def tick(self, every: int = 256) -> bool:
                self._n += 1
                if self._n % every:
                    ticks.log.append(f"#{self._id}/{every}:skip")
                    return False
                ticks.checks += 1
                over = ticks.fail_at is not None and ticks.checks >= ticks.fail_at
                ticks.log.append(f"#{self._id}/{every}:{'over' if over else 'ok'}")
                return over

        return RecordingBudget

    def runs(self) -> list[list]:
        """記録を、同じ記録が続く所を 1 つにまとめた `[記録, 回数]` の列にする。"""
        out: list[list] = []
        for entry in self.log:
            if out and out[-1][0] == entry:
                out[-1][1] += 1
            else:
                out.append([entry, 1])
        return out


def _reader_modules() -> list:
    from sherpa.original_read import base, guard, head, page_spec, pdf_text, slides, word, xlsx, xlsx_extras  # noqa: F401
    return [module for name, module in sorted(sys.modules.items())
            if module is not None and name.startswith("sherpa.original_read")]


class _Readers:
    """読み取りの部品の名前を、それを持つ下位モジュールの今の値で読む（名前の置き場所は 1 つだけ）。"""

    def __getattr__(self, name: str):
        for module in _reader_modules():
            if name in vars(module):
                return vars(module)[name]
        raise AttributeError(name)


@contextlib.contextmanager
def patched(name: str, value):
    """読み取りの部品の名前 `name` を、それを持つモジュール全部で `value` に差し替える（抜けたら戻す）。"""
    saved = [(module, getattr(module, name)) for module in _reader_modules() if hasattr(module, name)]
    if not saved:
        raise LookupError(f"読み取りの部品に {name} がありません")
    for module, _old in saved:
        setattr(module, name, value)
    try:
        yield
    finally:
        for module, old in saved:
            setattr(module, name, old)


@contextlib.contextmanager
def _environment(overrides: dict[str, str | None] | None = None):
    wanted = {**ENV, **(overrides or {})}
    saved = {name: os.environ.get(name) for name in wanted}
    for name, value in wanted.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class Run:
    """1 ケースの実行。呼んだ読み取りの関数の戻り値をラベルつきで順に積む。"""

    def __init__(self, tmp: Path):
        from sherpa.original_read import base
        self.dr = _Readers()
        self.tmp = tmp
        self.results: list[list] = []
        self.clean = CleanLog()
        self.ticks = Ticks()
        self.real_budget_class = base._TimeBudget
        self._files: list = []

    @property
    def last(self) -> Any:
        return self.results[-1][1]

    def add(self, label: str, value) -> None:
        if any(existing == label for existing, _value in self.results):
            raise ValueError(f"ラベルが重なっています: {label}")
        self.results.append([label, value])

    def call(self, label: str, fn: Callable, *args, **kwargs) -> Any:
        try:
            value = fn(*args, **kwargs)
        except Exception as e:
            value = {"raised": type(e).__name__}
        self.add(label, value)
        return value

    def open(self, path: Path):
        f = open(path, "rb")
        self._files.append(f)
        return f

    def path(self, name: str) -> Path:
        return self.tmp / name

    def clear_cache(self) -> None:
        self.dr._cache.clear()

    def patched(self, name: str, value):
        return patched(name, value)

    @contextlib.contextmanager
    def real_budget(self):
        with patched("_TimeBudget", self.real_budget_class):
            yield

    @contextlib.contextmanager
    def expired_deadline(self):
        """本物の時間の予算で、呼び出し元の期限が過ぎている状態にする。"""
        with self.real_budget(), self.dr.call_deadline(time.monotonic() - 1):
            yield

    @contextlib.contextmanager
    def fail_at(self, check: int):
        """時間の予算の確かめの点の通し `check` 回目から「時間切れ」にする（通し回数は 0 から数え直す）。"""
        self.ticks.checks, self.ticks.fail_at = 0, check
        try:
            yield
        finally:
            self.ticks.fail_at = None

    def env(self, **overrides: str | None):
        return _environment(overrides)

    def close(self) -> None:
        for f in self._files:
            with contextlib.suppress(Exception):
                f.close()


# ---- 実物のケース ----

def _both(run: Run, label: str, fn: Callable, path: Path, *args, **kwargs) -> Any:
    """伏せ字なしと伏せ字あり（`+clean`）の 2 回呼ぶ。伏せ字なしの戻り値を返す。"""
    value = run.call(label, fn, run.open(path), *args, **kwargs)
    run.call(f"{label}+clean", fn, run.open(path), *args, clean=run.clean, **kwargs)
    return value


def _fixture_xlsx(run: Run, path: Path) -> None:
    dr = run.dr
    sheets = run.call("sheets", dr.xlsx_sheets, run.open(path)).get("sheets", [])
    names = [sheet["name"] for sheet in sheets[:_SHEETS_MAX]]
    for name in names:
        _both(run, f"range[{name}]", dr.xlsx_range, path, name)
    for sheet in sheets[:_SHEETS_MAX]:
        rows, cols = sheet.get("max_row", 1), sheet.get("max_col", 1)
        run.call(f"next[{sheet['name']}]", dr.xlsx_next_ranges, 1, 1, min(cols, 3), min(rows, 5), cols, rows)
    if not names:
        return
    first = names[0]
    _both(run, "small", dr.xlsx_range, path, first, max_rows=3, max_cols=2)
    _both(run, "budget", dr.xlsx_range, path, first, budget_chars=300)
    _both(run, "window", dr.xlsx_range, path, first, "B2:D6")
    run.call("reverse", dr.xlsx_range, run.open(path), first, "D6:B2")
    run.call("bad", dr.xlsx_range, run.open(path), first, "A0:B2")
    run.clear_cache()
    run.call("range-miss", dr.xlsx_range, run.open(path), first, max_rows=8, clean=run.clean)
    run.call("range-hit", dr.xlsx_range, run.open(path), first, max_rows=8, clean=run.clean)
    run.call("sheets-after-range", dr.xlsx_sheets, run.open(path))
    with run.expired_deadline():
        run.call("deadline-sheets", dr.xlsx_sheets, run.open(path))
        run.call("deadline-range", dr.xlsx_range, run.open(path), first, "A1:C3")


def _fixture_docx(run: Run, path: Path) -> None:
    dr = run.dr
    _both(run, "default", dr.docx_paragraphs, path)
    _both(run, "start", dr.docx_paragraphs, path, start=2, count=3)
    _both(run, "tables", dr.docx_paragraphs, path, table_start=1, table_row_start=1)
    run.call("count1", dr.docx_paragraphs, run.open(path), count=1)
    run.call("again", dr.docx_paragraphs, run.open(path))
    with run.expired_deadline():
        run.call("deadline", dr.docx_paragraphs, run.open(path), clean=run.clean)


def _fixture_pages(run: Run, path: Path, reader: Callable) -> None:
    _both(run, "default", reader, path)
    _both(run, "page2", reader, path, "2")
    _both(run, "mixed", reader, path, "1,3,99,x")
    run.call("all", reader, run.open(path), "1-20")
    run.call("again", reader, run.open(path))
    with run.expired_deadline():
        run.call("deadline", reader, run.open(path), clean=run.clean)


def _fixture_pdf(run: Run, path: Path) -> None:
    dr = run.dr
    _fixture_pages(run, path, dr.pdf_pages)
    _both(run, "offset", dr.pdf_pages, path, "1", text_offset=50)
    run.call("offset-multi", dr.pdf_pages, run.open(path), "1-2", text_offset=5)


def _fixture_text(run: Run, path: Path) -> None:
    dr = run.dr
    _both(run, "head", dr.file_head, path)
    _both(run, "head100", dr.file_head, path, max_bytes=100)


def _fixture_case(run: Run, rel: str) -> None:
    path = ROOT / rel
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        _fixture_xlsx(run, path)
    elif suffix == ".docx":
        _fixture_docx(run, path)
    elif suffix == ".pptx":
        _fixture_pages(run, path, run.dr.pptx_slides)
    elif suffix == ".pdf":
        _fixture_pdf(run, path)
    else:
        _fixture_text(run, path)
        return
    run.call("head-bytes", run.dr.file_head, run.open(path), max_bytes=200)


# ---- ケースの実行・期待値 ----

def synthetic_cases() -> list[str]:
    import _doc_read_golden_synth as synth
    return list(synth.SYNTHETIC)


def case_payload(name: str) -> dict:
    """ケースを決まった条件で流し、戻り値の列・伏せ字の記録・tick の記録を返す。"""
    with _environment(), tempfile.TemporaryDirectory(prefix="doc-read-golden-") as tmp:
        run = Run(Path(tmp))
        run.clear_cache()
        try:
            with patched("_TimeBudget", run.ticks.budget_class()):
                if name in _fixture_names():
                    _fixture_case(run, name)
                else:
                    import _doc_read_golden_synth as synth
                    synth.SYNTHETIC[name](run)
        finally:
            run.clear_cache()
            run.close()
    return {"results": run.results, "clean_log": run.clean.seen, "budget_log": run.ticks.runs()}


def case_text(name: str) -> str:
    return json.dumps(case_payload(name), ensure_ascii=False)


def _sha(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode("utf-8")).hexdigest()


def snapshot(text: str) -> dict:
    payload = json.loads(text)
    results = payload["results"]
    return {
        "sha256": _sha(results),
        "chars": len(json.dumps(results, ensure_ascii=False)),
        "calls": len(results),
        "errors": sum(1 for _label, value in results if isinstance(value, dict) and "error" in value),
        "clean_calls": len(payload["clean_log"]),
        "clean_sha256": _sha(payload["clean_log"]),
        "ticks": sum(count for _entry, count in payload["budget_log"]),
        "budget_sha256": _sha(payload["budget_log"]),
        "variants": {label: _sha(value)[:12] for label, value in results},
    }


def diff_rows(old: dict, new: dict) -> list[str]:
    rows = [f"{name}: {old.get(name)} -> {new.get(name)}" for name in sorted(set(old) | set(new))
            if name != "variants" and old.get(name) != new.get(name)]
    a, b = old.get("variants", {}), new.get("variants", {})
    rows.extend(f"variants[{label}]: {a.get(label)} -> {b.get(label)}" for label in sorted(set(a) | set(b))
                if a.get(label) != b.get(label))
    return rows


def pretty_lines(text: str) -> list[str]:
    """全文を、差分を読める字下げの JSON の行にする。"""
    return json.dumps(json.loads(text), ensure_ascii=False, indent=1).splitlines(True)
