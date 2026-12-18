"""tests/unit 共通 fixture（外部サービス不要・DB 到達の遮断・2026-07-08 RV Low 対応）。

`make test-unit` の契約は「外部サービス不要」だが、Postgres へ実際に到達できる開発環境で pytest を
走らせると、`sherpa.store.get_system_settings()`（S1・system_settings 全体設定）が実 DB へ問い合わせに
行き、そのテーブルの実データ（管理者が実際に保存した値・他テストの残骸）がテスト結果に混入しうる。
既定でこの呼び出しを hermetic 化し、unit テストを DB 状態から完全に独立させる。
"""
from __future__ import annotations

import pytest

from _ai_env_isolation import AI_ENV_VARS, CODEX_HOME_SENTINEL


@pytest.fixture(autouse=True)
def _isolate_ai_env(monkeypatch):
    """AI 系 env（`OPENAI_BASE_URL`・`SHERPA_AGENT`・`CODEX_HOME` 等）を各テスト開始前に隔離する
    （一覧・`CODEX_HOME` の扱いは `tests/_ai_env_isolation.py` 参照）。特定の値を検証するテストは
    本体で `monkeypatch.setenv(...)` すれば上書きできる（autouse は本体実行より先に適用されるため）。
    """
    for name in AI_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CODEX_HOME", CODEX_HOME_SENTINEL)


@pytest.fixture(autouse=True)
def _hermetic_system_settings(monkeypatch):
    """既定で `sherpa.store.get_system_settings` を固定 dict に据える（未設定＝env/既定へ・DB 非到達）。

    system_settings の優先順（system_settings > env > 既定）そのものを検証するテスト
    （`tests/unit/test_arms.py` 等）は、各テスト本体で `monkeypatch.setattr(store, "get_system_settings",
    ...)` を明示的に呼べばこの既定を上書きできる（pytest の fixture 解決順で conftest.py の autouse は
    テスト本体の実行より先に適用されるため、本体内の明示的 monkeypatch が最後に効く＝確実に上書きされる）。

    W2'（2026-07-08）: office_com の direct モードは実 `powershell.exe`（/mnt/c/... の WSL interop）を検出すると
    one-shot を起動しうる。開発機（実 Windows ホスト付き WSL）で unit を走らせても実プロセスを起こさないよう、
    既定で `SHERPA_POWERSHELL_BIN` を存在しないパスに固定して direct 検出を無効化する（＝office_com は
    URL 未設定なら unavailable）。direct を検証するテストは本体で偽 powershell を `monkeypatch.setenv` し上書きする。

    `personal_api_keys_allowed`（A6）は既定 `false`（production の既定と一致させる）。個人キーの
    解決を検証するテストは、本体で `monkeypatch.setattr(store, "get_system_settings", lambda: {
    "personal_api_keys_allowed": True, ...})` のように明示 opt-in する（`cloud_provider` も既定
    "openai" のまま）。

    WEB-1: `providers.get_provider()`/`provider_info()` の1ターン唯一の読取点は共有キャッシュを
    介さない `store._read_system_settings_fresh()` を直接呼ぶため、`get_system_settings` だけを
    固定してもこの読取点は塞がれず、未追随のテスト（`get_provider`/`provider_info` を呼ぶが
    system_settings を明示 mock しないテスト）が実 DB へ静かに到達してしまう。同じ流儀で
    `_read_system_settings_fresh` も固定する——fresh read の実体（DB 断・並行ターン競合）を
    検証するテストは、本体で `store_settings._ensure`/`_connect` 等を直接差し替えて実関数を
    通す（`tests/unit/test_store_settings_get_system_settings_timeout.py` 参照）。
    """
    from sherpa import store
    # `**kw` で受ける（`connect_timeout`/`statement_timeout_ms` を渡す呼び出し元・
    # `sherpa/simple_chat.py` 等・があるため）——0引数のままだと TypeError になる。
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: {})
    monkeypatch.setattr(store, "_read_system_settings_fresh", lambda **kw: {})
    monkeypatch.setenv("SHERPA_POWERSHELL_BIN", "/nonexistent/sherpa-no-powershell")


@pytest.fixture(autouse=True)
def _ocr_on_for_worker_suite(request, monkeypatch):
    """OCR の既定は切。ワーカーの試験（`test_ocr_worker.py`）は OCR を入れた状態の挙動を見る。"""
    if request.module.__name__.rsplit(".", 1)[-1] == "test_ocr_worker":
        monkeypatch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": True})


@pytest.fixture(autouse=True)
def _hermetic_metering_record(monkeypatch):
    """TOGGLE-RM（2026-09-03）: `sherpa.metering.record()` は常時 DB に書く（旧 `usage_metering`
    トグルの ON/OFF ゲートを撤去済み）。従来、unit テストが実 DB へ書き込まない防御は
    `_hermetic_system_settings`（`store.get_system_settings` を `{}` に固定→`metering.enabled()`
    が False を返す）が担っていたが、その関数自体を撤去したため防御が消える——本 fixture で
    `metering.record` 自体を既定 no-op に差し替え、代わりに防御する。

    `metering.record` 自身の挙動（クランプ・suppress()・store.add_usage_event への委譲）を検証する
    テスト（`tests/unit/test_metering.py`/`test_metering_sites.py` 等）は、本体で
    `monkeypatch.setattr(sherpa.store.usage_events, "add_usage_event", ...)` を明示的に上書きすれば
    `metering.record` の実体（本 fixture が差し替えていない）がそのまま動く（`_hermetic_model_window_
    queries` と同じ「autouse は本体実行より先＝本体内の明示的 monkeypatch が最後に効く」流儀）。
    """
    from sherpa import metering
    monkeypatch.setattr(metering, "record", lambda *a, **kw: None)


@pytest.fixture(autouse=True)
def _hermetic_conversation_alive(monkeypatch):
    """`CodexProvider._run_authoring` が会話単位ロック取得後に行う会話生存確認
    （`store.owns_conversation`・削除との競合防止・`docs/proposals/2026-09-21-調査台帳を文脈の外に
    置く.md` §4-3）を既定で True に固定する（DB 非到達）。

    多数の unit テストが `CodexProvider().run(ctx)` を実 DB 行の無い合成 conversation_id
    （`_ctx(conversation_id=...)` 等）で直接呼ぶ——`owns_conversation` は元々 unit テストの対象外
    だった新しい DB 呼び出しのため、固定しないと「conversation_id あり」の全テストが実 DB へ
    到達し（かつ行が無いので False→ Codex を起動しない）unit テストの契約「外部サービス不要」を
    破る（`_hermetic_system_settings` と同じ理由）。

    会話削除との競合そのもの（False になった時に実行しないこと）を検証するテストは、本体で
    `monkeypatch.setattr(store, "owns_conversation", lambda *a, **kw: False)` を明示的に上書きする
    （autouse は本体実行より先に適用されるため、本体内の明示的 monkeypatch が最後に効く）。
    """
    from sherpa import store
    monkeypatch.setattr(store, "owns_conversation", lambda *a, **kw: True)


@pytest.fixture(autouse=True)
def _reset_tools_availability_cache():
    """SC-6e: `agentic_search.tool_availability()` の process-local TTL キャッシュを各テスト開始前に
    リセットする——多数のテストが `es.base.available`/`agentic_search._graph_available` を
    monkeypatch して異なる可用性を検証するため、前のテストが書いたキャッシュ値を次のテストへ
    持ち越さない（`sherpa/health.py::snapshot` の `_cache` と同じ流儀・`tests/unit/test_health.py`
    参照）。キャッシュの TTL/force 挙動そのものを検証するテストは本体で直接
    `agentic_search._tools_availability_cache` を読み書きしてよい（本 fixture は開始前の1回だけ）。
    """
    from sherpa import agentic_search
    agentic_search._tools_availability_cache = {"at": 0.0, "data": None}


@pytest.fixture(autouse=True)
def _ocr_memgate_off_by_default(monkeypatch):
    """OCR ワーカーの空きメモリの確かめ（`SHERPA_OCR_MIN_FREE_MB`）は、試験機の空きに左右されないよう既定で切る。確かめる試験は本体で値を足す。"""
    monkeypatch.setenv("SHERPA_OCR_MIN_FREE_MB", "0")


@pytest.fixture(autouse=True)
def _mcp_scope_all_by_default(monkeypatch):
    """道具のサーバーの文脈の範囲は、環境変数が無いと未選択（共有資料を見ない）。道具の動きを見る試験は全体（`SHERPA_MCP_SCOPE_ALL=1`）で動かす。
    範囲の指定や未選択を見る試験は、本体で `SHERPA_MCP_SCOPE_ALL` を外す（autouse は本体より先に適用される）。"""
    monkeypatch.setenv("SHERPA_MCP_SCOPE_ALL", "1")


@pytest.fixture(scope="session")
def _mcp_keys_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("mcp-keys")


@pytest.fixture
def real_mcp_window():
    """本物の窓口・鍵の台帳を確かめる試験の印（`pytestmark = pytest.mark.usefixtures("real_mcp_window")`）。共通の偽物を当てない。"""


@pytest.fixture(autouse=True)
def _fake_mcp_window(request, monkeypatch, _mcp_keys_dir):
    """道具のサーバーの窓口の境界（応答の確かめ・閉じる口・鍵の発行と無効化）を既定で偽物にする（`tests/_mcp_window_fake.py`）。
    本物の窓口・鍵の台帳を確かめる試験は `real_mcp_window` を使って外す。"""
    if "real_mcp_window" in request.fixturenames:
        return
    import _mcp_window_fake
    _mcp_window_fake.install(monkeypatch.setattr, _mcp_keys_dir)


@pytest.fixture
def all_reader_kinds(monkeypatch):
    """文書台帳に Excel・Word・PowerPoint・PDF がある資料フォルダにする（原本の読取の道具が全部出る）。"""
    from sherpa import store
    monkeypatch.setattr(store, "list_document_names", lambda world: ["k/a.xlsx", "k/a.docx", "k/a.pptx", "k/a.pdf"])
