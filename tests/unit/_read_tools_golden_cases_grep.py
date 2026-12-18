"""読み取りの道具の出力の固定のケース（本文の検索 `grep_tool.grep_search` を直に呼ぶ）。

同じ資料を ripgrep で候補を絞る走査（`grp_*`）と、木を全量歩く走査（`grw_*`・`engine: "python"`）の両方で流す。
ripgrep を起動できないときは縮退せずに止まる（`grm_rg_missing`・`rg: "missing"`）。
記録は戻り値の全体・`truncated_docs`・`stats`・時計を呼んだ回数・開いた順（`trace`）。名前・本文はすべて架空のもの。
"""
from __future__ import annotations

from _read_tools_golden import CLOCK_START

TERM = "FIND-ME"
# 期限は時計より後で、rg の走査の制限時間（タイマー）に渡せる大きさ
DEADLINE = CLOCK_START + 600.0

_DESIGN = ("FIND-ME は見出しより前の行。\n前置きの続き。\n# 第1節\n本文に FIND-ME がある。\n続きの行。\n"
           "FIND-ME 二つ目（同じ節）。\n# 第2節\n当たりの無い節。\n## 第3節\nここにも find-me（小文字）。\n"
           "# 最後の節\n最後の行に FIND-ME")
_CALC = "".join(f"line{i} {'FIND-ME ' if i in (2, 3, 12, 19) else ''}x\n" for i in range(1, 20)) + "end FIND-ME"
_LONG_LOG = "".join(f"記録 {i} {'FIND-ME' if i in (5, 256, 257, 300) else ''}\n" for i in range(1, 301))
_SJIS = "検索の語 FIND-ME を含む全角の行。\n二行目。\n".encode("cp932")
_PARTIAL = "FIND-ME 正しい行\n".encode("utf-8") + b"\xff\xfe\x81 broken\n" * 3 + "続き\n".encode("utf-8")
_PARTIAL_OK = "FIND-ME 正しい行\n".encode("utf-8") + b"\xff\xfe\x81 broken\n" * 3 + "続きの行\n".encode("utf-8") * 30

TREE = {
    "sysA/docs/設計.md": _DESIGN,
    "sysA/src/calc.py": _CALC,
    "sysA/logs/run.log": _LONG_LOG,
    "sysA/data/sjis.txt": _SJIS,
    "sysA/data/化け.txt": _PARTIAL,
    "sysA/data/一部化け.txt": _PARTIAL_OK,
    "sysA/data/無関係.txt": "当たらない行\n",
    "sysB/仕様.docx": b"PK\x03\x04fake-office",
    "sysB/旧.xlsx": b"PK\x03\x04fake-office",
    "sysB/credentials.docx": b"PK\x03\x04fake-office",
    "sysB/メモ.md": "# メモ\nsysB の FIND-ME\n",
    "sysA/logs/big.log": "".join(f"大きい記録 {i} {'FIND-ME' if i in (10, 280, 600) else ''}\n" for i in range(1, 1001)),
}
RAG = {"sysB/仕様.docx.rag.md": "<!-- chunk:c1 -->\n# 仕様\n検索用の本文 FIND-ME\n"}
MD = {"sysB/仕様.docx.md": "# 仕様\n旧い MD の FIND-ME（選ばれない側）\n",
      "sysB/旧.xlsx.md": "# 旧\n旧い MD だけの文書 FIND-ME\n",
      "sysB/credentials.docx.md": "# 秘匿\n秘匿名の派生 FIND-ME\n"}
ARCHIVES = {"sysA/pack.zip/中身.txt": "展開した中の FIND-ME\n"}
# 1 ファイルの読み取りの上限を小さくして、big.log だけを途中で打ち切る
WORLD_FILES = {"files": TREE, "rag": RAG, "md": MD, "archives": ARCHIVES,
               "consts": {"sherpa.grep_tool._GREP_FILE_CAP_BYTES": 8192}}
_FILLER = "埋め草の本文の行です。"  # 33 バイト
# 節の引用の上限（160 バイト）を超える節: 上限より後ろの当たり・上限の内の当たり・見出しの無い前置き
_SECTIONS = ("# 長い節\n" + f"{_FILLER}\n" * 5 + "本文の後ろに FIND-ME\n後ろの行1\n後ろの行2\n後ろの行3\n"
             "# 短い節\n短い本文 FIND-ME\n# 次の長い節\nFIND-ME 先頭近く\n" + f"{_FILLER}\n" * 6
             + "# 後ろの近い節\n" + f"{_FILLER}\n" * 4 + "FIND-ME 見出しの直前\n"
             + "# 前後の短い節\n" + f"{_FILLER}\n" * 4 + "短1\n短2\nFIND-ME 後ろ\n短3\n短4\n短5\n"
             + "# 境目\n" + "abcdefg\n" * 19 + "FIND-ME 境目の次\n後1\n後2\n# 終わり\n終わりの行\n")
_PREFACE = f"{_FILLER}\n" * 5 + "前置きの FIND-ME\n前置きの続き\n"
_WIDE_SRC = "".join(f"{_FILLER * 3}{' FIND-ME' if i in (4, 9) else ''}\n" for i in range(1, 12))
_LONG_LINE = "a" * 200 + " FIND-ME " + "b" * 50


def _g(query: str = TERM, **kw) -> dict:
    return {"grep": {"query": query, "deadline": DEADLINE, **kw}}


_PAGING = [_g(max_hits=m, offset=o) for m, o in ((0, 0), (1, 0), (2, 0), (2, 1), (1, 3), (3, 2), (2, 5), (4, 4), (10, 0))]
# 当たりのある節を読み終え、次の節（当たりあり）の途中で 2 回目の読み取り（64 KiB の先）が失敗する MD
_MD_BIG = ("# 第1節\nFIND-ME 一つ目の節\n本文\n# 第2節\nFIND-ME 二つ目の節（読み取りの途中で失敗する）\n"
           + f"{'埋め草の本文の行です。'}\n" * 3000)
# 1 つ目の節に行の途中で区切られる長い行（行の上限 64 バイトで見ていない範囲が残る）を置いた形
_MD_BIG_OVERFLOW = _MD_BIG.replace("本文\n", "c" * 80 + "\r" + "d" * 80 + "\n", 1)
_BIG = "".join(f"行 {i} FIND-ME\n" if i in (3, 4) else f"行 {i} 埋め草の本文です。\n" for i in range(1, 9000))

SCENARIOS = {
    "tree": {**WORLD_FILES, "calls": [_g(), _g(layer="docs"), _g(layer="code"), _g(scope_paths=["sysA/src"]),
                                      _g(scope_paths=["sysB"]), _g("見つからない語"), _g("find-me", max_hits=3), _g(deadline=None)]},
    "paging": {"files": {"sysA/docs/設計.md": _DESIGN, "sysA/src/calc.py": _CALC}, "calls": _PAGING},
    "oversize": {"files": {"big/大きい.log": "FIND-ME\n" + "y" * 5000 + "\n", "big/大きい.rb": "FIND-ME\n" + "z" * 5000 + "\n",
                           "big/小さい.md": "# 小\nFIND-ME\n", "big/ちょうど.log": "FIND-ME\n" + "v" * 4087 + "\n", "big/大きい.md": "# 大\nFIND-ME\n" + "w" * 5000 + "\n"},
                 "consts": {"sherpa.ingest.text_kind.MAX_BYTES": 4096},
                 "calls": [_g(), _g(layer="docs"), _g(layer="code")]},
    "unreadable": {"files": {"u/閉じた.txt": "FIND-ME\n", "u/中身不明.dat2": "FIND-ME\n", "u/読める.txt": "FIND-ME\n"},
                   "chmod": {"u/閉じた.txt": 0, "u/中身不明.dat2": 0}, "calls": [_g()]},
    "priority": {**WORLD_FILES, "rules": [{"path": "sysB", "kind": "priority"}],
                 "calls": [_g(), _g(max_hits=2), _g(max_hits=1, offset=1)]},
    "sections": {"files": {"s/節.md": _SECTIONS, "s/前置き.md": _PREFACE, "s/幅.py": _WIDE_SRC},
                 "consts": {"sherpa.grep_tool._GREP_HIT_TEXT_MAX_BYTES": 160}, "calls": [_g(), _g(max_hits=2, offset=1)]},
    "lines": {"files": {"l/長い行.txt": f"短い行\n{_LONG_LINE}\nFIND-ME 短い\n",
                        "l/長い行.md": f"# 見出し\n{_LONG_LINE}\n# 次\nFIND-ME\n",
                        "l/区切り.txt": "c" * 100 + "\r" + "d" * 100 + " FIND-ME\n"},
              "consts": {"sherpa.grep_tool._GREP_LINE_MAX_BYTES": 64}, "calls": [_g()]},
    "io_read": {"files": {"r/大きい.txt": _BIG, "r/後.txt": "FIND-ME 後のファイル\n"},
                "io_fault": {"name": "大きい.txt", "kind": "read", "at": 3}, "calls": [_g()]},
    "io_read_md": {"files": {"m/節.md": _MD_BIG, "m/後.md": "# 後\nFIND-ME 後のファイル\n"},
                   "io_fault": {"name": "節.md", "kind": "read", "at": 2}, "calls": [_g()]},
    "io_read_rag": {"files": {"m/資料.docx": b"PK\x03\x04fake-office", "m/後.md": "# 後\nFIND-ME 後のファイル\n"},
                    "rag": {"m/資料.docx.rag.md": _MD_BIG_OVERFLOW}, "consts": {"sherpa.grep_tool._GREP_LINE_MAX_BYTES": 64},
                    "io_fault": {"name": "資料.docx.rag.md", "kind": "read", "at": 2}, "calls": [_g()]},
    "io_fstat": {"files": {"f/対象.txt": "FIND-ME 一つ目\n", "f/次.txt": "FIND-ME 次のファイル\n"},
                 "io_fault": {"name": "対象.txt", "kind": "fstat", "at": 2}, "calls": [_g()]},
}


def _sweep(partial: bool, n: int) -> list:
    kw = {"partial_on_deadline": True} if partial else {}
    return [{**_g(**kw), "clock": k, "digest": True} for k in range(n)]


_SWEEP_N = {"grp": 43, "grw": 64}


def _engine(calls: list, engine: str | None) -> list:
    """呼び出しの列の grep に走査の仕方 `engine` を足す（None はそのまま）。"""
    return calls if engine is None else [{**c, "grep": {**c["grep"], "engine": engine}} for c in calls]


def _cases() -> dict:
    out: dict = {}
    for mode, engine in (("grp", None), ("grw", "python")):
        for name, spec in SCENARIOS.items():
            out[f"{mode}_{name}"] = {**spec, "calls": _engine(spec["calls"], engine), "trace": True}
        for kind, partial in (("partial", True), ("raise", False)):
            out[f"{mode}_deadline_{kind}"] = {**WORLD_FILES, "trace": True,
                                              "calls": _engine(_sweep(partial, _SWEEP_N[mode]), engine)}
    out["grm_rg_missing"] = {**WORLD_FILES, "rg": "missing", "trace": True, "calls": [_g(), _g(scope_paths=["sysB"])]}
    return out


CASES = _cases()
