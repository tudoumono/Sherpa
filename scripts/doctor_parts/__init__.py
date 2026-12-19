"""環境の診断（`make doctor`）の検査本体の部品。実行の入口は `scripts/checks/doctor_checks.py`（`runner.main` を呼ぶだけ）。
使う側は下位モジュールを import して属性で読む（`from scripts.doctor_parts import runner`）。

導入先で1コマンドの統合セットアップ検査を行う。**本番コードをそのまま呼ぶ**方針（HTTP／DB 接続／
プロバイダ判定を再実装しない）:

  - `sherpa.health`: `COMPONENTS`／`_check_one`（Postgres・Neo4j 疎通・例外の安全な分類）・
    `_ai_check_codex`（Codex CLI ログイン確認）をそのまま使う。OpenAI の最小プローブは
    `health` の AI の軽い確認を経由せず、`_run_raw_llm_probe()` が `graph_extract.complete_json()` を直接呼ぶ（失敗理由を
    自由文へ変換する `_probe`／`_safe_detail` を経由すると fail-closed な構造化分類ができない
    ため・`_classify_llm_probe_failure()` 参照）。Ollama も `health` の AI の軽い確認を使わず
    `sherpa.llm.urlopen_no_redirect`／`ollama_url` を直接呼ぶ＝下記参照。中央既定 URL の疎通
    だけでなく、個人の接続先上書き・用途別モデルの実在確認まで必要なため。対象は
    chat／Codex(Ollama backing)／検索ヘルパー／embed（埋め込み・`sherpa.embeddings.cfg()` が
    Ollama に解決した場合のみ）の4用途——埋め込みモデルが未取得のまま気付かれずにいると、
    ベクトル検索が BM25（キーワード一致）のみへ黙って縮退するため、他の3用途と同列に確認する）
  - `check_production_openai_probe.probe()`：system_settings 側の接続先（`openai_endpoint_kind`／
    `openai_base_url`）妥当性判定（`scripts/check-production.sh` と共有）。env 候補
    （初回シード前）の妥当性判定・以後のチェックが使う実効値の算出は `sherpa.llm.
    openai_endpoint_seed_candidate()` を `_openai_endpoint_status()` が直接呼ぶ（本番の起動時
    シード関数と同じ resolver）。
  - `sherpa.llm`: `ollama_url()`／`urlopen_no_redirect()`／`_redact_url_for_error()`（Ollama への
    SSRF 許可判定込みの URL 組み立て・redirect 非追跡・匿名化表示の唯一の真実源）・
    `openai_endpoint_kind()`（Codex の接続先種別判定に使う）
  - `sherpa.keys`: `selected_cloud_provider()`／`resolve_api_key()`／`resolve_ollama_url()`／
    `personal_keys_allowed()`（A7 排他選択・A6 個人キー許可・接続先解決の唯一の真実源）
  - `sherpa.agent_constructs`: `effective_agent()`（現在有効な頭脳）・`codex_model_provider()`・
    `is_real_api_key()`
  - `sherpa.providers._codex_openai_compat_block_reason()`: Codex(Azure/custom) 構成の可否判定
    （`POST /admin/settings/openai-endpoint-test` の Codex 分岐と同じ判定部品）
  - `sherpa.model_catalog.resolve_model()`: プロバイダ／用途ごとの実効モデル名
  - `sherpa.store.db._connect()`: Postgres 接続（DSN／`row_factory` の唯一の真実源。ただし
    `sherpa.store.get_system_settings()` 等の高水準 API は未初期化時に `_ensure()`→`init_schema()`
    （DDL）を実行する契約のため使わない＝下記「読み取り専用」参照。`sherpa.llm` の SSRF 許可判定
    （`_allowlisted_hosts()`）も省略時は同じ高水準 API を読むため、`system_settings` を明示的に
    渡すこと）
  - `sherpa.es.base`: `_url()`（ES 接続先の唯一の真実源。バージョン／kuromoji プラグイン確認は
    ES REST を直接読むだけの新規コード＝`health`/`sherpa.es` に既存の同等ロジックが無いため）

**読み取り専用契約**: DB・ES・Neo4j への書き込み・DDL 実行は一切行わない。system_settings／
user_settings の読み取りは `_connect()` を直接使った `SELECT` のみで行い、スキーマ初期化
（`_ensure()`）を経由する高水準 API は使わない（DDL 権限を持たない読み取り専用ロールでも安全に
実行できる）。読み取り自体が失敗した場合（DDL 権限が無い・テーブル未作成等）は `skip` にせず
`ng` にする（読めないことと「使っていないので問題ない」を混同しない）。
例外は Codex のサンドボックスの検査（`check_codex_sandbox`）だけ: 実際のターンと同じ関数を呼ぶので、
除外の規則とプロキシの例外を `store.get_system_settings()`（スキーマ初期化を伴う）から読む。

**秘密の表示境界**: すべての `CheckResult.detail` は構築時に自動で `_sanitize_text()`（ANSI/制御
文字の除去→秘密マスクの順・`CheckResult.__post_init__` 参照）を通る。加えて、`run_all()` の実行中は
`_LOG_REDACTION_TARGET_ROOTS`（`sherpa`／`httpx`／`httpcore`）配下の全ロガーが出す
レコードの本文（と `exc_info`/`exc_text`/`stack_info`）を固定文言へ差し替える
（`_log_redaction_active()` 参照・`logging.Logger.callHandlers` を差し替える実装＝
ハンドラが1つも設定されていない裸のスクリプト実行（`logging.lastResort` が実際の出力先になる）でも、
逆に呼び出し元プロセスが既に root ハンドラを設定済みの環境でも、どちらでも確実に効く。参照カウント＋
ロックで再入・並行呼び出しにも安全）。呼び出し先モジュール自体は変更しない（`CheckResult` を経由
しない側路だけを doctor 実行中に限定して塞ぐ）。

各検査関数は例外を投げず `CheckResult`（`status` は `"ok"`／`"ng"`／`"skip"` の3値のみ）を返す。
`"skip"` は「失敗ではない」項目にのみ使う:
  - 前提の疎通確認（DB 等）が失敗していて後続を検証できない（前提自体は別項目で NG 済み）
  - 課金プロバイダの実接続プローブ（既定 OFF・`PROBE_CLOUD=1` で有効化）
  - A7 排他選択で選ばれていないクラウドプロバイダ、または現在の構成でそもそも消費されない
    クラウドプロバイダ（`ollama_only`／`codex_ollama` のみの構成で `cloud_provider` が既定値の
    まま放置されている場合等）
  - Ollama／Codex が現在の構成（システム既定＋**有効な**（`users.status='active'`）利用者の
    保存設定のいずれか）で使われていない
"""
import sys
from pathlib import Path

# 守ること: 読み込んだときに、リポジトリのルートと scripts を import の探し先に載せる。
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_ROOT = _SCRIPTS_DIR.parent
for _p in (str(_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

__all__ = ["runner"]
