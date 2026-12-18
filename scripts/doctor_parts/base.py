"""環境の診断の共通部品（結果の型・詳細の伏せ字と切り詰め・実行中のログの伏せ字・結果の表示）。"""
from __future__ import annotations

import contextlib
import functools
import logging
import os
import re
import threading
from dataclasses import dataclass


_ES_TIMEOUT = 5.0
_CODEX_TIMEOUT = 10.0
_PG_READONLY_TIMEOUT = 5.0
# health._ping_postgres と同じ方式・値: connect_timeout は接続確立のみをカバーするため、
# 発行した SELECT 自体（フェイルオーバ中の PG 等でクエリが詰まるケース）にも上限を課す。
_PG_READONLY_OPTIONS = f"-c statement_timeout={int(_PG_READONLY_TIMEOUT * 1000)}"


# ---------------------------------------------------------------------------
# 共通境界: 秘密マスク・制御文字/ANSI除去・長さ制限
# ---------------------------------------------------------------------------

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_MAX_DETAIL_CHARS = 500


def _sanitize_text(text: object) -> str:
    """`CheckResult.detail` に使う全文字列（外部コマンド出力・例外文字列を含む）へ適用する共通境界。

    (1) ANSI エスケープ除去。
    (2) 制御文字を空白へ置換。
    (3) 秘密マスク（`graph_extract._mask_secrets`／`_redact_reflected_urls`・**パターンベース**の
        一般的な検出のみ）。
    (4) 長さ制限（想定外に長い出力でレポートが読めなくなることを防ぐ）。

    **実キーが関わる失敗理由（クラウド LLM 最小プローブ・Codex(Azure/custom) 実プローブ）は
    この関数を経由しない**。上流が実キーをどんな区切り文字でエコーしても検出しきれるとは限らない
    ため、この種の呼び出し元は自由文をこの関数へ渡すこと自体をせず、**fail-closed**（例外の型・
    HTTP ステータス等の構造化属性だけを見る・文字列化した理由文は一切生成しない）で失敗理由を
    組み立てる（`_classify_llm_probe_failure` 参照）。この関数はそれ以外の自由文（Postgres/
    Neo4j/ES 等、実キーを含まない失敗理由）向けの一般的な保険としてのみ使う。
    """
    from sherpa.ingest.graph_extract import _mask_secrets, _redact_reflected_urls
    s = str(text)
    s = _ANSI_ESCAPE_RE.sub("", s)
    s = "".join(ch if (ch == " " or ch.isprintable()) else " " for ch in s)
    s = re.sub(r"\s+", " ", s).strip()
    s = _mask_secrets(s, None)
    s = _redact_reflected_urls(s, None)
    if len(s) > _MAX_DETAIL_CHARS:
        s = s[:_MAX_DETAIL_CHARS].rstrip() + "…（省略）"
    return s


@dataclass(frozen=True)
class CheckResult:
    id: str
    label: str
    status: str          # "ok" / "ng" / "skip"
    detail: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "detail", _sanitize_text(self.detail))


def _guarded_check(cid: str, label: str):
    """`CheckResult` を1件返すチェック関数を、未捕捉の例外から守るデコレータ。

    doctor の全検査関数は「例外を投げず `CheckResult` を返す」契約（モジュール冒頭 docstring
    参照）だが、判定の途中で呼ぶ本番コード（`model_catalog.resolve_model()` 等）は壊れた
    `system_settings`（型不正な JSONB 値等）に対して `TypeError` 等を投げうる。この種の想定外の
    例外を関数の**外側**（呼び出し元・最終的には `run_all()`）まで伝播させると、1項目の設定不備で
    doctor 全体が未捕捉の traceback で中断する（診断ツールとしての価値を損なう）。ここでラップした
    関数本体で起きた例外は、そのチェック単独の `ng`（固定文言・自由文は出さない）へ変換する。
    """
    def _decorator(fn):
        @functools.wraps(fn)
        def _wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception:
                return CheckResult(cid, label, "ng",
                                    "この検査自体が予期しないエラーで失敗しました（設定を確認してください）")
        return _wrapper
    return _decorator


_LOG_REDACTION_REPLACEMENT = "（doctor 実行中のため詳細は省略。レポート本文の該当項目を確認してください）"

# 再入・並行呼び出し安全のための状態（`_log_redaction_active()` 参照）。`_log_redaction_lock` 保持中
# にしか読み書きしない＝実際のログ出力（ラッパー関数の呼び出し）とは競合しない。ラッパー関数自身は
# この original をクロージャに固定して持つため、ここが None に戻ってもラッパーの動作には影響しない。
_log_redaction_lock = threading.Lock()
_log_redaction_depth = 0
_log_redaction_captured_original = None


# doctor 実行中に本文を差し替える対象のロガー名前空間（ルート名・子は "<root>." prefix で一致）。
# `sherpa.*` に加え、HTTP 下請けライブラリ（`httpx`／`httpcore`）を含める: これらは DEBUG へ
# 引き上げられるとリクエスト/レスポンス（実キーを含みうる Authorization 等）をそのままログへ出す。
# `sherpa.*` だけを対象にした差し替えだとこの経路は素通りする。
_LOG_REDACTION_TARGET_ROOTS = ("sherpa", "httpx", "httpcore")


def _is_log_redaction_target(name: str) -> bool:
    return any(name == root or name.startswith(root + ".") for root in _LOG_REDACTION_TARGET_ROOTS)


def _make_redacting_call_handlers(original):
    """`logging.Logger.callHandlers` の差し替え本体を、その回の `original` を**クロージャに固定**
    して作る（モジュールグローバルを実行時に読みには行かない）。

    グローバル変数を実行時参照する設計だと、深さが 0 に戻った瞬間にそのグローバルを None化する
    実装（`_log_redaction_active()` 参照）と、既に `logging.Logger.callHandlers` 経由でこの関数を
    呼び出し中の別スレッドが `original` を読みに行くタイミングとが競合し、後者が None を呼び出そう
    として `TypeError` になりうる。`original` を各インストール世代のクロージャへ固定すれば、
    グローバルの状態が変わっても実行中の呼び出しはそのクロージャが捕まえた値をそのまま使い続ける。
    """
    def _redacting_call_handlers(self: logging.Logger, record: logging.LogRecord):
        """`msg`／`args` だけでなく `exc_info`／`exc_text`／`stack_info` も消す:
        `logging.Formatter.format()` は `record.exc_info` が立っていれば `msg` の内容に関わらず
        独立してトレースバックを整形して追記する契約のため、`msg`／`args` だけの差し替えでは
        `logger.exception(...)` 等のトレースバック付き警告から秘密が漏れうる。"""
        if _is_log_redaction_target(self.name):
            record.msg = _LOG_REDACTION_REPLACEMENT
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return original(self, record)
    return _redacting_call_handlers


@contextlib.contextmanager
def _log_redaction_active():
    """`run_all()` の実行中だけ、`_LOG_REDACTION_TARGET_ROOTS` 配下の**全ロガー**が出すレコードの本文（と
    例外情報）を丸ごと固定文言へ差し替える。

    再入・並行呼び出し安全（参照カウント＋ロック＋世代ごとのクロージャ）: `run_all()` の複数
    呼び出しが重なっても（同一スレッドの再入・別スレッドの並行のどちらでも）、実際に
    `logging.Logger.callHandlers` を差し替えるのは深さが 0→1 になる最初の1回だけで、元へ戻すのは
    対応する最後の呼び出し（深さが 1→0 になる時）だけにする。差し替え本体は `_log_redaction_lock`
    保持中に作った専用のクロージャ（`_make_redacting_call_handlers`）を割り当てる＝実行中の呼び出しが
    参照するのはそのクロージャに固定された `original` であり、復元処理側のグローバル状態を
    実行時に読みに行かない。

    `sherpa.health._check_one`（Postgres/Neo4j/ES の ping）は、返り値（`CheckResult` へ渡す方）は
    `health._classify()` で安全に分類済みだが、同時に `_logger.warning("...: %s", comp_id, e)` で
    **生の例外**をログへ出す独立した経路を持つ（`sherpa.agent_constructs` 等、他の `sherpa.*` モジュール
    にも同種の warning ログがある）。

    `logging.Logger.addFilter()`（フィルタをロガーに付ける方式）はそのロガー**自身**の `.filter()`
    呼び出し時にしか効かない（`Logger.handle()` は自分の `self.filters` だけを見る・祖先ロガーへ
    伝播する際にその祖先の filters を経由しない）ため、`sherpa.*` の任意のロガーを一括では塞げない。
    `logging.Logger.callHandlers()` はログ発生ごとに必ず一度だけ呼ばれる通過点で、伝播経路に
    ハンドラがあろうと無かろうと（`logging.lastResort` 経由でも既存の root ハンドラ経由でも）
    確実に通るため、ここを一時的に差し替える。

    `_sanitize_text()`（パターンベースの秘密マスク）はここでは使わない: 対象の秘密の値そのものを
    知らないまま「Bearer/api-key/sk-/URL らしい形」だけを頼りにマスクするため、URL 構造を伴わない
    平文のパスワード等（例: 区切り文字の扱いを誤った DSN のパスワード片）は検出できず素通りしうる。
    ここで必要なのは「この経路のログ本文に診断価値は無い（同じ情報は安全に分類済みの
    `CheckResult.detail` 側に既にある）」という事実そのものなので、パターン一致に頼らず本文を
    丸ごと固定文言へ差し替える（確実性を優先する）。呼び出し先モジュール自体は変更しない
    （サーバ運用時はハンドラをファイル等へ向けて使う既存の診断ログのまま・doctor 実行中だけこの
    差し替えで限定的に塞ぐ）。
    """
    global _log_redaction_depth, _log_redaction_captured_original
    with _log_redaction_lock:
        _log_redaction_depth += 1
        if _log_redaction_depth == 1:
            original = logging.Logger.callHandlers
            _log_redaction_captured_original = original
            logging.Logger.callHandlers = _make_redacting_call_handlers(original)
    try:
        yield
    finally:
        with _log_redaction_lock:
            _log_redaction_depth -= 1
            if _log_redaction_depth == 0:
                logging.Logger.callHandlers = _log_redaction_captured_original
                _log_redaction_captured_original = None


def _truthy(v: object) -> bool:
    return str(v or "").strip().lower() in {"1", "true", "yes", "on"}


def probe_cloud_enabled() -> bool:
    """`PROBE_CLOUD=1`（既定 OFF）。課金の可能性がある実接続プローブを有効化する明示フラグ。"""
    return _truthy(os.environ.get("PROBE_CLOUD"))


_STATUS_MARK = {"ok": "OK  ", "ng": "NG  ", "skip": "SKIP"}


def format_report(results: list[CheckResult]) -> str:
    lines = [f"[{_STATUS_MARK[r.status]}] {r.label}: {r.detail}" for r in results]
    ok = sum(1 for r in results if r.status == "ok")
    ng = sum(1 for r in results if r.status == "ng")
    skip = sum(1 for r in results if r.status == "skip")
    lines.append("")
    lines.append(f"合計: OK={ok} NG={ng} SKIP={skip}")
    if ng:
        lines.append("NG の項目を確認してください（閉域LAN等で意図的に到達できない項目は SKIP と区別されます）。")
    return "\n".join(lines)
