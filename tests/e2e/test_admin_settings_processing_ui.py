from __future__ import annotations

import pytest
from mock_api import SYSTEM_SETTINGS_VIEW
from _admin_settings import _LEGACY_BASE, _LO_AVAIL, _admin, _last_put, _save_ok, _view, expect


# ===== 取り込みタブの詳細（旧形式変換・視覚読み取り） =====
_LO_MISSING = {"available": False, "version": None}
_OC_VERSIONS = {"word": "16.0", "excel": "16.0", "powerpoint": "16.0"}


def _legacy_view(legacy):
    return {**SYSTEM_SETTINGS_VIEW, "legacy_backend": legacy}


def test_legacy_backend_radio_and_missing_notice(page, web_base_url):
    """既定は soffice 未検出・Office 連携ワーカー未設定。選べない選択肢には案内が出る。"""
    _admin(page, web_base_url, tab="ingest", adv=True)

    expect(page.locator("#legacy-block")).to_be_visible()
    expect(page.locator("#legacy-radios input[type=radio]")).to_have_count(3)
    expect(page.locator("#legacy-radios input[data-legacy='none']")).to_be_checked()
    expect(page.locator("#legacy-radios input[data-legacy='libreoffice']")).to_be_disabled()
    expect(page.locator("#legacy-radios input[data-legacy='office_com']")).to_be_disabled()
    expect(page.locator("#legacy-radios")).to_contain_text("使わない（既定）")
    expect(page.locator("#legacy-radios")).to_contain_text("Office 連携")
    expect(page.locator("#legacy-status")).to_contain_text("既定に従っています")
    expect(page.locator("#legacy-lo-missing")).to_be_visible()
    expect(page.locator("#legacy-lo-missing")).to_contain_text("LibreOffice が見つかりません")
    expect(page.locator("#legacy-radios input[data-legacy='libreoffice'] ~ span")).to_contain_text(
        "LibreOffice が入っていません")
    expect(page.locator("#required-tools-body tr[data-tool='libreoffice']")).to_contain_text("入っていません")
    expect(page.locator("#required-tools-body tr[data-tool='libreoffice']")).to_contain_text("apt-get install")
    expect(page.locator("#required-tools-body tr[data-tool='chromium']")).to_contain_text("入っています")
    expect(page.locator("#legacy-oc-missing")).to_be_visible()
    expect(page.locator("#legacy-oc-missing")).to_contain_text("SHERPA_OFFICE_COM_URL")


_OPTS3 = ["none", "libreoffice", "office_com"]


@pytest.mark.parametrize("legacy,radio,missing,text,selectable", [
    ({**_LEGACY_BASE, "options": _OPTS3, "libreoffice": _LO_MISSING,
      "office_com": {"configured_url": True, "available": True, "versions": _OC_VERSIONS}},
     "office_com", "#legacy-oc-missing", "Word 16.0", True),
    ({**_LEGACY_BASE, "options": _OPTS3, "libreoffice": _LO_MISSING,
      "office_com": {"configured_url": False, "mode": "direct", "powershell": True,
                     "available": True, "versions": _OC_VERSIONS}},
     "office_com", "#legacy-oc-missing", "このパソコンの Office を直接使用", True),
    ({**_LEGACY_BASE, "options": _OPTS3, "libreoffice": _LO_MISSING,
      "office_com": {"configured_url": False, "mode": "direct", "powershell": True,
                     "available": False, "versions": None}},
     "office_com", None, None, False),
    ({**_LEGACY_BASE, "options": ["none", "libreoffice"], "libreoffice": _LO_AVAIL},
     "libreoffice", "#legacy-lo-missing", None, True),
], ids=["office-com-reachable", "office-com-direct", "office-com-direct-without-office", "libreoffice"])
def test_legacy_backend_selectable_only_when_detected(page, web_base_url, legacy, radio, missing, text,
                                                      selectable):
    records = _admin(page, web_base_url, tab="ingest", adv=True, system_settings=_legacy_view(legacy))

    box = page.locator(f"#legacy-radios input[data-legacy='{radio}']")
    if not selectable:
        expect(box).to_be_disabled()
        return
    expect(page.locator(missing)).to_be_hidden()
    if text:
        expect(page.locator("#legacy-radios")).to_contain_text(text)
    expect(box).to_be_enabled()
    box.check()
    _save_ok(page)
    assert _last_put(records)["legacy_backend"] == radio
    expect(box).to_be_checked()
    expect(page.locator("#legacy-status")).to_contain_text("固定中")


def test_legacy_backend_default_marker_follows_env_default(page, web_base_url):
    """「（既定）」マーカーは view.legacy_backend.default に追従し、明示 none（configured）は
    未設定と区別されて「固定中」と表示される。"""
    view = _legacy_view({"configured": "none", "effective": "none", "default": "libreoffice",
                         "options": ["none", "libreoffice"], "libreoffice": _LO_AVAIL})
    _admin(page, web_base_url, tab="ingest", adv=True, system_settings=view)

    expect(page.locator("#legacy-radios")).to_contain_text("LibreOffice で変換（既定）")
    expect(page.locator("#legacy-radios")).not_to_contain_text("使わない（既定）")
    expect(page.locator("#legacy-radios input[data-legacy='none']")).to_be_checked()
    expect(page.locator("#legacy-status")).to_contain_text("固定中")


def test_vlm_renders_and_saves(page, web_base_url):
    records = _admin(page, web_base_url, tab="ingest", adv=True)

    expect(page.locator("#vlm-block")).to_be_visible()
    expect(page.locator("#vlm-provider")).to_have_value("ollama")
    expect(page.locator("#vlm-model")).to_have_value("qwen2.5vl")
    expect(page.locator("#vlm-cloud-allowed")).not_to_be_checked()
    expect(page.locator("#vlm-block")).to_contain_text("画像が外部の AI")
    expect(page.locator("#vlm-status")).to_contain_text("既定")

    page.locator("#vlm-provider").select_option("openai")
    expect(page.locator("#vlm-key-missing")).to_be_visible()
    expect(page.locator("#vlm-key-missing")).to_contain_text("「プロバイダ＋接続先」タブ")
    page.locator("#vlm-cloud-allowed").check()
    page.locator("#vlm-model").fill("gpt-4o")
    _save_ok(page)
    assert _last_put(records)["vlm"] == {"provider": "openai", "model": "gpt-4o", "cloud_allowed": True}
    expect(page.locator("#vlm-status")).to_contain_text("固定中")


# ===== 調査・回答タブ =====

def test_research_tab_groups_settings_and_saves_search_base(page, web_base_url):
    records = _admin(page, web_base_url, url="/admin-settings.html#research")
    expect(page.locator('#tabpanel-provider [id^="depth-base-"]')).to_have_count(0)
    expect(page.locator('#max-review-rounds, #codex-worker-model')).to_have_count(0)
    expect(page.locator('#search-investigation-card #depth-base-grep-max-hits')).to_be_visible()
    expect(page.locator('#search-investigation-card #depth-base-read-window')).to_be_visible()
    expect(page.locator('#codex-investigation-card #depth-base-codex-reasoning')).to_be_visible()
    expect(page.locator('#depth-base-max-turns')).to_have_count(0)
    expect(page.locator('#depth-base-qa-max-hits, #depth-base-impact-depth, #depth-base-troubleshoot-depth')).to_have_count(0)
    expect(page.locator('#agentic-max-tools-per-turn')).to_have_count(0)
    expect(page.locator('#research-api-heading')).to_have_count(0)
    expect(page.locator('#tabpanel-research')).not_to_contain_text('共通')
    expect(page.locator('#codex-codex-heading, #research-codex-heading')).to_contain_text('Codex の動かし方')
    expect(page.locator('#research-codex-heading + #codex-mode-card')).to_have_count(1)
    expect(page.locator('#research-codex-heading ~ #agentic-budget-card')).to_have_count(1)
    expect(page.locator('#search-investigation-card')).to_contain_text('資料検索・関係探索の基準値')
    expect(page.locator('#simple-answer-card, #ext-research-default-provider')).to_have_count(0)   # 簡易回答のカードは無い
    expect(page.locator('#embed-parallel')).to_have_count(1)
    expect(page.locator('#tabpanel-research #embed-parallel')).to_have_count(0)
    expect(page.locator('#tabpanel-ingest #embed-dim')).to_have_count(1)
    page.locator('#depth-base-grep-max-hits').fill('6')
    expect(page.locator('#tab-dot-research')).to_be_visible()
    expect(page.locator('#tab-dot-provider')).to_be_hidden()
    _save_ok(page)
    assert _last_put(records) == {'depth_base_grep_max_hits': 6}
    page.reload()
    expect(page.locator('#depth-base-grep-max-hits')).to_have_value('6')


def test_embed_parallel_saves_rejects_out_of_range_and_clears(page, web_base_url):
    records = _admin(page, web_base_url, url="/admin-settings.html#ingest")
    page.locator('#embed-parallel').fill('8')
    expect(page.locator('#tab-dot-ingest')).to_be_visible()
    _save_ok(page)
    assert _last_put(records) == {'embed_parallel': 8}
    page.reload()
    expect(page.locator('#embed-parallel')).to_have_value('8')
    expect(page.locator('#embed-parallel-hint')).to_contain_text('固定中')

    page.locator('#embed-parallel').fill('17')
    page.locator('#save').click()
    expect(page.locator('#msg')).to_contain_text('1〜16')
    assert len(records['admin_settings_put']) == 1
    page.locator('#embed-parallel').fill('2')
    _save_ok(page)
    page.locator('#embed-parallel').fill('')
    page.locator('#save').click()
    expect(page.locator('#embed-parallel-hint')).to_contain_text('未設定')
    assert _last_put(records) == {'embed_parallel': None}


def test_agentic_budget_card_unset_then_kb_to_bytes_save(page, web_base_url):
    """入力は KB 単位で、1024 倍した bytes で PUT する（触っていない項目は送らない）。"""
    records = _admin(page, web_base_url, tab="research")
    expect(page.locator("#agentic-budget-per-result")).to_have_value("")
    expect(page.locator("#agentic-budget-per-result-hint")).to_contain_text("未設定です")

    page.locator("#agentic-budget-per-result").fill("500")
    _save_ok(page)
    body = _last_put(records)
    assert body.get("agentic_budget_per_result") == 500 * 1024
    assert set(body) == {"agentic_budget_per_result"}


def test_agentic_budget_card_configured_shown_in_kb_and_cleared_with_null(page, web_base_url):
    view = _view()
    view["agentic_budget"]["per_result"] = {"configured": 256000, "effective": 256000, "default": 262144}
    records = _admin(page, web_base_url, tab="research", system_settings=view)
    expect(page.locator("#agentic-budget-per-result")).to_have_value("250")
    expect(page.locator("#agentic-budget-per-result-hint")).to_contain_text("で固定中です")

    page.locator("#agentic-budget-per-result").fill("")
    _save_ok(page)
    assert _last_put(records).get("agentic_budget_per_result") is None


def test_depth_profile_card_unset_then_saves_changed_fields_only(page, web_base_url):
    """未設定は全欄が空・Codex 推論レベルは空選択肢（環境設定の既定に従う）。変えた項目だけ送る。"""
    records = _admin(page, web_base_url, tab="research")
    expect(page.locator("#depth-base-grep-max-hits")).to_have_value("")
    expect(page.locator("#depth-base-grep-max-hits-hint")).to_contain_text("未設定です")
    expect(page.locator("#depth-base-codex-reasoning")).to_have_value("")
    expect(page.locator("#depth-base-codex-reasoning-hint")).to_contain_text("未設定です")

    page.locator("#depth-base-grep-max-hits").fill("30")
    page.locator("#depth-base-codex-reasoning").select_option("xhigh")
    _save_ok(page)
    body = _last_put(records)
    assert body.get("depth_base_grep_max_hits") == 30
    assert body.get("depth_base_codex_reasoning") == "xhigh"
    assert "depth_base_read_window" not in body


def test_depth_profile_card_configured_values_and_clearing_send_null(page, web_base_url):
    """保存済みの値は生値で表示される。空欄へ戻す・Codex 推論を空選択肢へ選び直すと、その項目だけ null。"""
    view = _view()
    view["depth_profile"]["grep_max_hits"] = {"configured": 20, "effective": 20, "default": 30}
    view["depth_profile"]["read_window"] = {"configured": 80, "effective": 80, "default": 40}
    view["depth_profile"]["codex_reasoning"] = {
        "configured": "high", "effective": "high", "default": "low",
        "options": ["minimal", "low", "medium", "high", "xhigh"]}
    records = _admin(page, web_base_url, tab="research", system_settings=view)
    expect(page.locator("#depth-base-grep-max-hits")).to_have_value("20")
    expect(page.locator("#depth-base-grep-max-hits-hint")).to_contain_text("この値で固定中")
    expect(page.locator("#depth-base-codex-reasoning")).to_have_value("high")
    expect(page.locator("#depth-base-codex-reasoning-hint")).to_contain_text("この値で固定中")
    expect(page.locator("#depth-base-read-window")).to_have_value("80")

    page.locator("#depth-base-read-window").fill("")
    page.locator("#depth-base-codex-reasoning").select_option("")
    _save_ok(page)
    body = _last_put(records)
    assert body.get("depth_base_read_window") is None
    assert body.get("depth_base_codex_reasoning") is None
    assert "depth_base_grep_max_hits" not in body


@pytest.mark.parametrize("tab,selector,value,message", [
    ("research", "#depth-base-grep-max-hits", "1001", "資料検索のヒット件数上限は1〜1000の整数で指定してください"),
    ("research", "#depth-base-read-window", "9", "1回に読み取る前後の行数は10〜400の整数で指定してください"),
    ("research", "#agentic-budget-per-result", "8193",
     "ツール結果1件あたりの上限は1〜8192（KB）の整数で指定してください"),
    ("research", "#agentic-budget-per-result", "0",
     "ツール結果1件あたりの上限は1〜8192（KB）の整数で指定してください"),
    ("chat", "#chat-max-turns-global", "65", "同時に実行できる質問の数（全員の合計）は1〜64の整数で指定してください"),
], ids=["depth-hits", "depth-read-window-low", "budget-over", "budget-zero", "chat-turns-global"])
def test_out_of_range_numeric_input_rejected_client_side(page, web_base_url, tab, selector, value, message):
    """範囲外の値は日本語エラーを出して PUT 自体を送らない（422 の配列表示が読めなくなるのを防ぐ）。"""
    records = _admin(page, web_base_url, tab=tab)

    page.locator(selector).fill(value)
    page.locator("#save").click()

    expect(page.locator("#msg")).to_contain_text(message)
    assert records["admin_settings_put"] == []


def test_chat_max_turns_card_unset_then_saves_changed_field_only(page, web_base_url):
    records = _admin(page, web_base_url, tab="chat")
    expect(page.locator("#chat-max-turns-per-user")).to_have_value("")
    expect(page.locator("#chat-max-turns-per-user-hint")).to_contain_text("未設定です")
    expect(page.locator("#chat-max-turns-global")).to_have_value("")
    expect(page.locator("#chat-max-turns-global-hint")).to_contain_text("未設定です")

    page.locator("#chat-max-turns-per-user").fill("5")
    _save_ok(page)
    body = _last_put(records)
    assert body.get("chat_max_turns_per_user") == 5
    assert "chat_max_turns_global" not in body


def test_chat_max_turns_card_configured_clear_and_tab_reset(page, web_base_url):
    """同時実行の上限と個人ファイルの上限はチャットと個人ファイルのタブにあり、リセットはこのタブだけの欄を戻す。"""
    view = _view()
    view["chat_max_turns"]["per_user"] = {"configured": 5, "effective": 5, "default": 2}
    view["chat_max_turns"]["global"] = {"configured": 30, "effective": 30, "default": 8}
    records = _admin(page, web_base_url, tab="chat", system_settings=view)
    expect(page.locator("#chat-max-turns-per-user")).to_have_value("5")
    expect(page.locator("#chat-max-turns-per-user-hint")).to_contain_text("この値で固定中")
    expect(page.locator("#chat-max-turns-global")).to_have_value("30")

    page.locator("#chat-max-turns-global").fill("")
    _save_ok(page)
    assert _last_put(records).get("chat_max_turns_global") is None

    page.locator('[data-reset-tab="chat"]').click()
    expect(page.locator("#tab-reset-res-chat")).to_contain_text("既定の値を入れました")
    expect(page.locator("#chat-max-turns-per-user")).to_have_value("")
    assert len(records["admin_settings_put"]) == 1
    _save_ok(page)
    body = _last_put(records)
    assert body.get("chat_max_turns_per_user") is None
    assert "chat_max_turns_global" not in body
