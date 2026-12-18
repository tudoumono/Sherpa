"""読み取りの道具が共有する定数・伏せ字・結果の大きさ・範囲の絞り込み・期限。"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

from .... import grep_tool, path_rules, redact_keys
from ....env_int import env_int
from .... import scope as scope_mod
from ..hit_text import _clip_es_hit_text, _clip_utf8_bytes  # noqa: F401
from ....ingest import text_kind
from ....ingest.analyzers import registry as _analyzer_registry


# `simple_chat.py`／`ext/*.py` 等と同じ共有ロガー
_log = logging.getLogger("sherpa")

# grep／es_search 1 回あたりのヒット数の既定（管理画面の基準値が未設定のときに使う）
MAX_HITS = 45

# ヒット数の絶対上限。調べる深さ（`depth_profile.scaled_ratio`）が倍率適用後に 1 度だけ適用する絶対上限として grep／ES が共有する
MAX_HITS_ABS_MAX = 1000

# read_around の精読窓（行数）の既定（管理画面の基準値が未設定のときに使う）。窓のハード上限（`max(200, READ_WINDOW)`）はこの値が 200 を超えたときだけ追随する
READ_WINDOW = 60

_OFFICE_MD = {".docx", ".xlsx", ".pptx", ".pdf", ".doc", ".xls", ".ppt",
              # ラスタ画像（OCR アーム）も本文は派生 MD 側（`image.png.md`）にある。`derived.base.IMAGE_EXT` が真実源で、grep と read_around が一致する
              ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"}  # 本文は派生 MD 側にある

# 旧形式（.doc/.xls/.ppt）は前段変換した OOXML が MD 化され、解決規約は新形式と同じ「原本 rel + .md」。`_OFFICE_MD` に加えるだけで grep_search と read_around が一致する。
# `_READABLE_EXT` は read_around が読める本文種別の代表集合（`_FILE_HEAD_KINDS` の材料）。`_safe_doc_path` は拡張子の事前フィルタには使わず `classify_document`／`_classify_verdict_reachable` の確定判定に委ねる
_READABLE_EXT = ({".md", ".markdown", ".txt"} | _analyzer_registry.registered_extensions() | _OFFICE_MD
                | text_kind.CODE_EXT | text_kind.DOCUMENT_EXT)

# tool result（外部 LLM へ渡る）から明らかな秘密を伏せる（多層防御）
_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}"
    r"|-----BEGIN[^-]+PRIVATE KEY(?: BLOCK)?-----[\s\S]*?-----END[^-]+PRIVATE KEY(?: BLOCK)?-----)")

_KV_SECRET_RE = re.compile(r"(?i)\b(pass(?:word|wd)?|secret|api[_-]?key|token|authorization)\b(\s*[=:]\s*)(\S+)")

def _redact_plain(text: str) -> str:
    t = _SECRET_RE.sub("[REDACTED]", text or "")
    return _KV_SECRET_RE.sub(r"\1\2[REDACTED]", t)

def _redact(text: str) -> str:
    """秘密値の伏せ字。BEGIN だけ・END だけ・本文の base64 連続行だけの断片（窓や切り詰めで片側が無い鍵）も伏せる。"""
    return redact_keys.mask_orphan_key_body(redact_keys.KeyBlockRedactor(_redact_plain)(text or ""))

def _redact_keep_lines(text: str) -> str:
    """`_redact` と同じ伏せ字を、行の数を変えずに行う（行の位置つきの切り詰めの前に使う）。"""
    return "\n".join(redact_keys.redact_window_lines((text or "").split("\n"), _redact_plain))

def _walk_redact(obj, redactor):
    if isinstance(obj, str):
        return redactor(obj)
    if isinstance(obj, list):
        return [_walk_redact(v, redactor) for v in obj]
    if isinstance(obj, dict):
        return {k: _walk_redact(v, redactor) for k, v in obj.items()}
    return obj

def _redact_deep(obj):
    """`_redact` を dict／list を再帰的に辿って全ての文字列値へ適用する（原本読取ツール専用）。
    `redact_keys.KeyBlockRedactor` に委譲し、出現順を 1 本の状態付きスキャンとして扱う（PEM 秘密鍵の BEGIN／END が別要素にまたがっても取りこぼさない）。`original_read` が切り詰め前に適用済みの後の多層防御。数値・真偽値・None は素通し。
    """
    return _walk_redact(obj, redact_keys.KeyBlockRedactor(_redact))

# `read_around` の出力は行数でしか絞られないため、(a) 返却テキストの UTF-8 バイト上限で切り詰め、(b) 生バイトを `_READ_AROUND_FILE_CAP_BYTES` までに制限して読む。
# 既定は精度優先で、管理画面（`agentic_budget.per_result`）が唯一の真実源のため env フォールバックは持たない（settings 未設定時のコード既定として `effective_tool_result_max_bytes()` が使う）
TOOL_RESULT_MAX_BYTES = 262144

# 範囲が未選択（空）のときの道具の拒否（共有資料を見ない）。画面・外部 API は未選択なら回答を始めないため、通常は MCP の組み立て漏れの保険
SCOPE_NOT_SELECTED_ERROR = "scope_not_selected"
SCOPE_NOT_SELECTED_MESSAGE = "検索する範囲が選ばれていないため、共有資料は見られません"

# read_around／read_doc／doc_outline／verify_citation がディスクから読む生バイト数の上限。`grep_tool._GREP_FILE_CAP_BYTES` と揃える（揃えないと grep が cap より後ろでヒットを見つけても read 側が読めない）
_READ_AROUND_FILE_CAP_BYTES = env_int(
    "SHERPA_READ_AROUND_FILE_CAP_BYTES", 64 * 1024 * 1024, 65536, 64 * 1024 * 1024)

# read 側の単一巨大行への安全弁（`grep_tool._GREP_LINE_MAX_BYTES` と同じ役割）
_READ_LINE_MAX_BYTES = 2 * 1024 * 1024

# ripgrep_search／es_search: ヒット単位のバイト上限の下限（日本語で約 170 文字＝見出し＋冒頭数行）。件数ではなく本文量をヒット単位で頭打ちにする
_HIT_TEXT_MIN_BYTES = 512


def _narrow_scope_by_prefix(scope_paths, path_prefix) -> tuple[list, str | None]:
    """`_narrow_scope_by_prefix_raw` の結果を `path_rules.Fixed` にする（下の検索が管理者の優先を範囲へ足し直して、`path_prefix` の絞り込みを広げないため）。"""
    sp, err = _narrow_scope_by_prefix_raw(scope_paths, path_prefix)
    return (sp if scope_mod.is_all(sp) else path_rules.Fixed(sp)), err


def _narrow_scope_by_prefix_raw(scope_paths, path_prefix) -> tuple[list, str | None]:
    """es_search の `path_prefix` で、ターンの範囲をその内側へ狭めた範囲を返す（範囲を広げない）。

    範囲の内側の指定はその prefix だけ、範囲より広い指定は範囲のうち配下のものだけにする。
    範囲の外・`..`・絶対パスはエラー文を返す。
    """
    sp = scope_mod.normalize_scope_paths(scope_paths)
    raw = str(path_prefix or "").strip()
    if not raw:
        return sp, None
    prefix = raw.strip("/")
    if raw.startswith("/") or "\\" in raw or ".." in Path(prefix).parts or not prefix:
        return sp, "path_prefix は資料フォルダからの相対のフォルダで指定してください"
    if scope_mod.is_all(sp):
        return [prefix], None
    if not sp:
        return sp, "範囲が選ばれていません"
    if any(prefix == s or prefix.startswith(s + "/") for s in sp):
        return [prefix], None
    inner = [s for s in sp if s.startswith(prefix + "/")]
    if inner:
        return inner, None
    return sp, "path_prefix が検索範囲の外です"


# 直列化不能時のフォールバック値。どの上限設定よりも大きくし、「測定不能＝上限超過扱い」にする
_UNMEASURABLE_SIZE = 1 << 40

def _result_byte_size(result) -> int:
    """JSON 化した際の概算 UTF-8 バイト数（1 run 累計上限の判定に使う）。`run_tool` の戻り値の 1 つ目（tool result dict）と 4 つ目（`cards` サイドカー）に使う。
    測定不能（bytes・非 JSON 型・不正 Unicode 等）は特大（`_UNMEASURABLE_SIZE`）として扱う（fail-closed。0 扱いだと個別上限・累計上限をすり抜ける）。
    """
    try:
        return len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    except Exception:
        return _UNMEASURABLE_SIZE

# バイト予算で切ったことを申告する印 `"byte_clipped": true` の JSON 上の増分。切り詰め側は先にこの分を差し引く
_BYTE_CLIP_MARK_BYTES = len(', "byte_clipped": true')

# グラフのスキーマ世代不一致（`GraphSchemaEraError`）のツール結果コード。API 経路（`run_tool` の `graph_neighbors`）と MCP 経路が共有する閉じたコード
GRAPH_REINGEST_ERROR_CODE = "graph_reingest_required"

# read_doc／read_around 自身の引数検証エラー（整数変換失敗・行範囲が総行数超過等）の固定コード。`_open_doc_stream` の「読めない」とは別枠で、coverage（項目ごとの未確認）には記録しない
_READ_INVALID_ARGS_ERROR_CODE = "read_invalid_args"


# ---- ツール実行（読み取り専用・資料フォルダ＋範囲に限定）----

# 本文・原本を読む道具。期限が既に過ぎていれば読まずに期限切れとして扱う。
_READ_DEADLINE_TOOLS = frozenset({
    "file_head", "read_around", "read_doc", "doc_outline", "compare_documents",
    "xlsx_sheets", "xlsx_range", "docx_paragraphs", "pptx_slides", "pdf_pages", "pdf_page_image", "pdf_page_ocr",
    "pdf_bookmarks", "pdf_thumbnails"})
_READ_DEADLINE_CHECK_LINES = 256  # 行の読取ループ中に `deadline` を再確認する間隔

# 道具の期限で打ち切ったときの案内（状態だけを言う。別の道具・引数・次の手は書かない）
DEADLINE_PARTIAL_NOTICE = ("時間内に全部を調べ終えていません。見つかった分だけを返しています。"
                           "この結果を「該当なし」「見つからない」の根拠にしないでください。")
DEADLINE_STOPPED_NOTICE = ("時間内に調べ終えられず、この呼び出しでは結果を返していません。"
                           "この結果を「該当なし」「見つからない」の根拠にしないでください。")


def _raise_if_past(deadline: float | None) -> None:
    """`deadline` を過ぎていれば `grep_tool.GrepDeadlineExceeded` を送出する（呼び出し元が期限切れの結果に翻訳する）。"""
    if deadline is not None and time.monotonic() > deadline:
        raise grep_tool.GrepDeadlineExceeded("読み取りがデッドラインを超えました")
