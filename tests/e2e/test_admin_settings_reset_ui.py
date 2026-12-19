from __future__ import annotations

import pytest
from _admin_settings import (
    ARM_PDF, OLLAMA_CHAT_SEL, OPENAI_CHAT_SEL, _LEGACY_BASE, _LO_AVAIL, _admin, _dialogs, _last_put,
    _ollama_chat_view, _save_ok, _view, expect, open_tab,
)


# ===== タブ単位の「既定に戻す」 =====

def _pin_ingest(v):
    v["arms"].update(configured=["ooxml"], enabled=["ooxml"])
    v["legacy_backend"] = {**_LEGACY_BASE, "configured": "libreoffice", "effective": "libreoffice",
                           "options": ["none", "libreoffice"], "libreoffice": _LO_AVAIL}
    v["vlm"]["configured"] = {"provider": "openai", "cloud_allowed": True}
    v["vlm"]["effective"] = {**v["vlm"]["effective"], "provider": "openai", "cloud_allowed": True}
    v["rag_llm_render"] = {"configured": "off", "effective": False, "default": True, "options": ["on", "off"]}
    v["ocr"] = {"configured": True, "effective": True, "default": False, "env_override": None}


def _pin_extkeys(v):
    v["ext_keys"].update(user_api_keys_allowed=True, self_issued_active_count=0)
    v["ext_keys"]["daily_quota_default"] = {"configured": 50, "effective": 50, "default": 100}


def _pin_research(v):
    v["depth_profile"]["grep_max_hits"] = {"configured": 20, "effective": 20, "default": 30}
    v["embed_parallel"] = {"configured": 8, "effective": 8, "default": 4}


def _pin_cloud_provider(v):
    v["cloud"]["provider_raw"] = "openai"
    v["openai_endpoint"]["configured"]["kind"] = "openai"


@pytest.mark.parametrize("tab,patch,expected,field_after", [
    ("ingest", _pin_ingest,
     {"arms_enabled": None, "legacy_backend": None, "vlm": None, "rag_llm_render": None, "ocr_enabled": None},
     ("#rag-llm-render", True)),
    ("extkeys", _pin_extkeys,
     {"user_api_keys_allowed": False, "user_api_keys_daily_quota_default": None},
     ("#ext-keys-user-quota-default", "")),
    ("research", _pin_research,
     {"depth_base_grep_max_hits": None},
     ("#depth-base-grep-max-hits", "")),
    ("provider", _pin_cloud_provider, {"cloud_provider": None, "openai_endpoint_kind": None}, ("#embed-provider", "")),
], ids=["ingest", "extkeys", "research", "provider"])
def test_tab_reset_only_fills_fields_and_save_sends_null(page, web_base_url, tab, patch, expected, field_after):
    """「このタブを既定に戻す」は欄を既定の値にして丸印と案内を出すだけで、PUT は送らない。
    「保存」で初めて、固定中だった項目が null（真偽は明示 false）で送られ、案内は消える。"""
    view = _view()
    patch(view)
    records = _admin(page, web_base_url, tab=tab, system_settings=view)
    expect(page.locator(f"#tab-dot-{tab}")).to_be_hidden()

    page.locator(f'[data-reset-tab="{tab}"]').click()

    expect(page.locator(f"#tab-reset-res-{tab}")).to_have_text("既定の値を入れました。下の「保存」で確定します")
    expect(page.locator(f"#tab-dot-{tab}")).to_be_visible()
    expect(page.locator("#unsaved-note")).to_be_visible()
    assert records["admin_settings_put"] == []
    sel, want = field_after
    if isinstance(want, bool):
        expect(page.locator(sel)).to_be_checked(checked=want)
    else:
        expect(page.locator(sel)).to_have_value(want)

    _save_ok(page)
    put = _last_put(records)
    for key, value in expected.items():
        assert key in put and put[key] == value and type(put[key]) is type(value)
    expect(page.locator(f"#tab-reset-res-{tab}")).to_have_text("")
    expect(page.locator(f"#tab-dot-{tab}")).to_be_hidden()


def test_models_tab_reset_fills_cells_and_save_nulls_catalog(page, web_base_url):
    view = _ollama_chat_view()
    view["model_catalog"]["configured"] = {"openai": {"chat": {
        "allowed": ["gpt-5.5", "gpt-5.4-mini"], "default": "gpt-5.4-mini"}}}
    view["model_catalog"]["effective"]["openai"]["chat"]["default"] = "gpt-5.4-mini"
    records = _admin(page, web_base_url, tab="models", system_settings=view)
    expect(page.locator(OPENAI_CHAT_SEL)).to_have_value("gpt-5.4-mini")

    page.locator('[data-reset-tab="models"]').click()

    expect(page.locator("#tab-reset-res-models")).to_contain_text("既定の値を入れました")
    expect(page.locator(OPENAI_CHAT_SEL)).to_have_value("gpt-5.5")
    expect(page.locator(OLLAMA_CHAT_SEL)).to_have_value("qwen2.5")
    assert records["admin_settings_put"] == []
    _save_ok(page)
    assert _last_put(records)["model_catalog"] is None


def test_reset_then_changed_item_is_not_nulled(page, web_base_url):
    """既定に戻した後で別の値へ選び直した項目は、null ではなく選んだ値で保存する。欄が既定のままの項目だけ null。"""
    view = _view()
    _pin_ingest(view)
    view["arms"]["configured"] = ["ooxml", "pdf_text", "vision"]
    view["arms"]["enabled"] = ["ooxml", "pdf_text", "vision"]
    view["legacy_backend"]["options"] = ["none", "libreoffice", "office_com"]
    records = _admin(page, web_base_url, tab="ingest", adv=True, system_settings=view)

    page.locator('[data-reset-tab="ingest"]').click()
    expect(page.locator("#legacy-radios input[data-legacy='none']")).to_be_checked()
    page.locator("#arms-list input[data-arm='pdf_text']").uncheck()   # 既定（ooxml+pdf_text）から変える
    page.locator("#legacy-radios input[data-legacy='libreoffice']").check()   # 固定中の値へ選び直す
    expect(page.locator("#tab-dot-ingest")).to_be_visible()

    _save_ok(page)
    put = _last_put(records)
    assert put["arms_enabled"] == ["ooxml"]
    assert "legacy_backend" not in put   # 元の固定値と同じ＝送らない（null にもしない）
    assert put["vlm"] is None and put["rag_llm_render"] is None


def test_provider_tab_reset_does_not_touch_chat_tab_fields(page, web_base_url):
    """接続先タブの「既定に戻す」は、同時実行の上限・個人ファイル・質問例（チャットと個人ファイルのタブ）に及ばない。"""
    view = _view()
    view["chat_max_turns"]["per_user"] = {"configured": 5, "effective": 5, "default": 2}
    view["workspace"]["ttl_days"] = {"configured": 30, "effective": 30, "default": 90}
    view["chat_examples"] = {"configured": {"enabled": True, "items": ["例1"]}, "effective": ["例1"],
                             "default": ["既定1"]}
    records = _admin(page, web_base_url, system_settings=view)

    page.locator('[data-reset-tab="provider"]').click()
    expect(page.locator("#tab-reset-res-provider")).to_contain_text("既定の値を入れました")
    open_tab(page, "chat")
    expect(page.locator("#chat-max-turns-per-user")).to_have_value("5")
    expect(page.locator("#workspace-ttl-days")).to_have_value("30")
    expect(page.locator("#chat-examples-items")).to_have_value("例1")
    expect(page.locator("#tab-dot-chat")).to_be_hidden()
    expect(page.locator("#tab-reset-res-chat")).to_have_text("")

    _save_ok(page)
    put = _last_put(records)
    assert not any(k.startswith(("chat_max_turns", "workspace_")) or k == "chat_examples" for k in put)
    assert records["admin_settings_put"][0] == put


def test_chat_examples_reset_fills_fields_and_save_nulls(page, web_base_url):
    view = _view()
    view["chat_examples"] = {"configured": {"enabled": False, "items": ["例1", "例2"]},
                             "effective": [], "default": ["既定1"]}
    records = _admin(page, web_base_url, tab="chat", system_settings=view)
    expect(page.locator("#chat-examples-items")).to_have_value("例1\n例2")

    page.locator("#chat-examples-reset").click()

    expect(page.locator("#chat-examples-reset-res")).to_contain_text("下の「保存」で確定します")
    expect(page.locator("#chat-examples-enabled")).to_be_checked()
    expect(page.locator("#chat-examples-items")).to_have_value("")
    expect(page.locator("#tab-dot-chat")).to_be_visible()
    assert records["admin_settings_put"] == []
    _save_ok(page)
    assert _last_put(records)["chat_examples"] is None
    expect(page.locator("#chat-examples-reset-res")).to_have_text("")


@pytest.mark.parametrize("accept", [True, False], ids=["accepted", "rejected"])
def test_provider_tab_reset_preserves_personal_keys(page, web_base_url, accept):
    view = _view()
    view["cloud"]["personal_api_keys_allowed"] = True
    view["cloud"]["personal_keys_in_use_count"] = 3
    records = _admin(page, web_base_url, system_settings=view)
    dialogs = _dialogs(page, accept)

    page.locator('[data-reset-tab="provider"]').click()
    expect(page.locator("#tab-reset-res-provider")).to_contain_text("既定の値を入れました")
    expect(page.locator("#personal-keys-allowed")).to_have_count(0)
    assert dialogs == [] and records["admin_settings_put"] == []

    _save_ok(page)
    assert dialogs == []
    assert "personal_api_keys_allowed" not in _last_put(records)


def test_extkeys_tab_reset_defers_self_issued_keys_confirm_to_save(page, web_base_url):
    view = _view()
    view["ext_keys"]["user_api_keys_allowed"] = True
    view["ext_keys"]["self_issued_active_count"] = 2
    records = _admin(page, web_base_url, tab="extkeys", system_settings=view)
    messages = []
    answer = {"accept": False}
    page.on("dialog", lambda d: (messages.append(d.message), d.accept() if answer["accept"] else d.dismiss()))

    page.locator('[data-reset-tab="extkeys"]').click()
    expect(page.locator("#ext-keys-user-allowed")).not_to_be_checked()
    assert messages == [] and records["admin_settings_put"] == []

    page.locator("#save").click()
    expect(page.locator("#msg")).to_contain_text("保存を取り消しました")
    assert messages and "2 件" in messages[0] and "失効" in messages[0]
    assert records["admin_settings_put"] == []

    answer["accept"] = True
    page.locator("#save").click()
    expect(page.locator("#msg")).to_contain_text("保存しました")
    assert _last_put(records)["user_api_keys_allowed"] is False


def test_research_tab_reset_clears_fields_and_keeps_provider_draft(page, web_base_url):
    """調査・回答タブのリセットは調査の項目の欄を空にするだけで、プロバイダタブの未保存キー入力は残す。
    保存で、固定中だった項目だけ null を送る。"""
    view = _view()
    view["depth_profile"]["grep_max_hits"] = {"configured": 20, "effective": 20, "default": 30}
    view["agentic_budget"]["per_result"] = {"configured": 100_000, "effective": 100_000, "default": 262144}
    records = _admin(page, web_base_url, system_settings=view)
    page.locator('#cloud-key').fill('sk-test-unsaved')
    open_tab(page, 'research')
    expect(page.locator("#depth-base-grep-max-hits")).to_have_value("20")
    expect(page.locator("#agentic-budget-per-result")).to_have_value(str(round(100_000 / 1024)))
    page.locator('#depth-base-codex-reasoning').select_option('high')

    page.locator('[data-reset-tab="research"]').click()
    expect(page.locator('#tab-reset-res-research')).to_contain_text('既定の値を入れました')
    assert records['admin_settings_put'] == []
    expect(page.locator('#depth-base-grep-max-hits')).to_have_value('')
    expect(page.locator('#depth-base-codex-reasoning')).to_have_value('')
    expect(page.locator("#agentic-budget-per-result")).to_have_value("")
    expect(page.locator('#tab-dot-research')).to_be_visible()
    open_tab(page, 'provider')
    expect(page.locator('#cloud-key')).to_have_value('sk-test-unsaved')
    expect(page.locator('#tab-dot-provider')).to_be_visible()

    _save_ok(page)
    body = _last_put(records)
    assert body == {'depth_base_grep_max_hits': None, 'agentic_budget_per_result': None,
                    'openai_api_key': 'sk-test-unsaved'}


def test_tab_reset_preserves_other_tab_unsaved_draft_and_dirty_dot(page, web_base_url):
    """調査タブのリセットで、取り込みタブの未保存編集・丸印とプロバイダタブの書込専用キー入力は残る。"""
    records = _admin(page, web_base_url)
    page.locator("#cloud-key").fill("sk-unsaved-draft")
    open_tab(page, "ingest")
    page.locator(ARM_PDF).uncheck()
    expect(page.locator("#tab-dot-ingest")).to_be_visible()

    open_tab(page, "research")
    page.locator('[data-reset-tab="research"]').click()
    expect(page.locator("#tab-reset-res-research")).to_contain_text("既定の値を入れました")

    open_tab(page, "ingest")
    expect(page.locator(ARM_PDF)).not_to_be_checked()
    expect(page.locator("#tab-dot-ingest")).to_be_visible()
    open_tab(page, "provider")
    expect(page.locator("#cloud-key")).to_have_value("sk-unsaved-draft")

    _save_ok(page)
    put = _last_put(records)
    assert put["arms_enabled"] == ["ooxml"]
    assert put["openai_api_key"] == "sk-unsaved-draft"


def test_provider_reset_preserves_research_draft(page, web_base_url):
    records = _admin(page, web_base_url, url="/admin-settings.html#research")
    page.locator('#depth-base-grep-max-hits').fill('20')
    page.locator('#depth-base-read-window').fill('50')
    open_tab(page, 'provider')
    page.locator('[data-reset-tab="provider"]').click()
    expect(page.locator('#tab-reset-res-provider')).to_contain_text('既定の値を入れました')
    assert records['admin_settings_put'] == []
    open_tab(page, 'research')
    expect(page.locator('#depth-base-grep-max-hits')).to_have_value('20')
    expect(page.locator('#depth-base-read-window')).to_have_value('50')
    expect(page.locator('#tab-dot-research')).to_be_visible()
    _save_ok(page)
    assert _last_put(records) == {'depth_base_grep_max_hits': 20, 'depth_base_read_window': 50}


def test_ingest_reset_preserves_research_budget_draft(page, web_base_url):
    records = _admin(page, web_base_url, tab="research")
    page.locator('#agentic-budget-per-result').fill('512')
    expect(page.locator('#tab-dot-research')).to_be_visible()
    expect(page.locator('#tab-dot-ingest')).to_be_hidden()
    open_tab(page, 'ingest')
    page.locator('[data-reset-tab="ingest"]').click()
    expect(page.locator('#tab-reset-res-ingest')).to_contain_text('既定の値を入れました')
    assert records['admin_settings_put'] == []
    open_tab(page, 'research')
    expect(page.locator('#agentic-budget-per-result')).to_have_value('512')
    expect(page.locator('#tab-dot-research')).to_be_visible()
    _save_ok(page)
    assert _last_put(records)['agentic_budget_per_result'] == 512 * 1024
