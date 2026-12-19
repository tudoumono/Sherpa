"""外部のサービスに触れない関数の出力の固定の土台（関数を割る前後で、戻り値・例外・鍵の並びが変わらないことの網）。

試験（test_function_golden.py）と期待値の作り直し・比べ（scripts/golden/function_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- 関数ごとのケースは `_function_golden_cases_<名前>.py` の `CASES`（ケース名 → 一時フォルダを受け取って生の値を返す関数）と
  `targets()`（固定する本体のモジュール）に置く。関数を足すときは `FUNCTIONS` に 1 行足す。
- 生の値は鍵の並びを保った JSON にして比べる。集合は並べ替えたリストにする。例外は型と文を持つ。
  一時フォルダのパスは `<tmp>` に置き換える。
- 本体のモジュールはケースの中で import する（道具の子プロセスが別の木を先に読むため）。
"""
from __future__ import annotations

import difflib
import importlib
import json
import logging
import shutil
import tempfile
from pathlib import Path

GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "functions"

# 固定する関数の名前 → ケースのモジュール。
FUNCTIONS = {
    "select_tests": "_function_golden_cases_select_tests",
    "metrics_from_answer": "_function_golden_cases_metrics_from_answer",
    "folder_tree_build": "_function_golden_cases_folder_tree_build",
    "build_manifest": "_function_golden_cases_build_manifest",
    "summarize_session_file": "_function_golden_cases_summarize_session_file",
    "scan_report": "_function_golden_cases_scan_report",
    "world_impact": "_function_golden_cases_world_impact",
    "graph_impact": "_function_golden_cases_graph_impact",
    "build_pptx_ir": "_function_golden_cases_build_pptx_ir",
    "build_xlsx_ir": "_function_golden_cases_build_xlsx_ir",
    "build_docx_ir": "_function_golden_cases_build_docx_ir",
    "codex_turn": "_function_golden_cases_codex_turn",
    "ocr_worker": "_function_golden_cases_ocr_worker",
}


class LogCapture(logging.Handler):
    """ロガー `name` の記録を（ロガー名・レベル・文）で溜める。`with` の間だけそのロガーのレベルを INFO にする。"""

    def __init__(self, name: str = "sherpa"):
        super().__init__(level=logging.INFO)
        self.records: list = []
        self._logger = logging.getLogger(name)

    def emit(self, record):
        self.records.append([record.name, record.levelname, record.getMessage()])

    def __enter__(self):
        self._saved = self._logger.level
        self._logger.setLevel(logging.INFO)
        self._logger.addHandler(self)
        return self.records

    def __exit__(self, *exc):
        self._logger.removeHandler(self)
        self._logger.setLevel(self._saved)
        return False


def cases_module(func: str):
    return importlib.import_module(FUNCTIONS[func])


def case_names(func: str) -> list[str]:
    return list(cases_module(func).CASES)


def plain(v):
    """生の値を JSON にできる形へ（dict の鍵の並びは保つ・集合は並べ替える）。"""
    if isinstance(v, dict):
        return {str(k): plain(x) for k, x in v.items()}
    if isinstance(v, (set, frozenset)):
        return sorted((plain(x) for x in v), key=lambda x: json.dumps(x, ensure_ascii=False))
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, Path):
        return v.as_posix()
    return v


def raw_case(func: str, case: str, tmp: Path):
    """ケースを 1 つ流して生の値を返す（例外はそのまま出す）。"""
    return cases_module(func).CASES[case](tmp)


def run_case(func: str, case: str):
    """ケースを 1 つ流し、比べる形（JSON にした値・例外は型と文）を返す。"""
    tmp_raw = Path(tempfile.mkdtemp(prefix="function-golden-"))
    tmp = tmp_raw.resolve()
    try:
        try:
            value = plain(raw_case(func, case, tmp))
        except Exception as e:
            value = {"raises": type(e).__name__, "message": str(e)}
        text = json.dumps(value, ensure_ascii=False)
        for p in (tmp, tmp_raw):
            text = text.replace(json.dumps(str(p))[1:-1], "<tmp>")
        return json.loads(text)
    finally:
        shutil.rmtree(tmp_raw, ignore_errors=True)


def payload(func: str, cases: list[str] | None = None) -> dict:
    return {case: run_case(func, case) for case in (cases or case_names(func))}


def canonical(value) -> str:
    """鍵の並びも比べる文字列。"""
    return json.dumps(value, ensure_ascii=False)


def golden_path(func: str) -> Path:
    return GOLDEN_DIR / f"{func}.json"


def read_golden(func: str) -> dict:
    return json.loads(golden_path(func).read_text(encoding="utf-8"))


def pretty(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1) + "\n"


def write_golden(func: str, data: dict) -> None:
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    golden_path(func).write_text(pretty(data), encoding="utf-8")


def diff_lines(expected, got, label: str) -> list[str]:
    return [line.rstrip("\n") for line in difflib.unified_diff(
        pretty(expected).splitlines(True), pretty(got).splitlines(True), f"expected/{label}", f"got/{label}", n=2)]


def import_check(repo: Path, funcs: list[str]) -> None:
    """固定する本体が `repo` から読まれていることを確かめる（比べる側の木の取り違えを防ぐ）。"""
    for func in funcs:
        for mod in cases_module(func).targets():
            if not Path(mod.__file__).resolve().is_relative_to(repo.resolve()):
                raise SystemExit(f"{mod.__name__} が {repo} から読まれていません: {mod.__file__}")
