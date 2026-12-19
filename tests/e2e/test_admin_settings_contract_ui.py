from __future__ import annotations

import pytest
import mock_api
from _admin_settings import _admin, _last_put, _view, expect


# ===== モックの契約（実サーバと同じ検証を返すことの固定） =====

def test_mock_openai_endpoint_pending_inherits_saved_base_url_only_when_present():
    """kind だけの body は、保存済み base_url があれば引き継いでクロス検証を通り、無ければ拒否される。"""
    configured = {"kind": "azure", "base_url": "https://res.openai.azure.com",
                  "auth_header": "bearer", "api_version": None}
    pending = mock_api._mock_openai_endpoint_pending(configured, {"openai_endpoint_kind": "azure"})
    assert pending["openai_base_url"] == "https://res.openai.azure.com"
    kind = mock_api._mock_infer_openai_endpoint_kind(
        pending["openai_endpoint_kind"], pending["openai_base_url"] or "")
    assert mock_api._mock_validate_openai_endpoint_cross(kind, pending["openai_base_url"] or "") is None

    configured = {"kind": None, "base_url": None, "auth_header": None, "api_version": None}
    pending = mock_api._mock_openai_endpoint_pending(configured, {"openai_endpoint_kind": "azure"})
    kind = mock_api._mock_infer_openai_endpoint_kind(
        pending["openai_endpoint_kind"], pending["openai_base_url"] or "")
    assert mock_api._mock_validate_openai_endpoint_cross(kind, pending["openai_base_url"] or "") is not None


def test_mock_validate_depth_base_matches_real_api_ranges_and_error_shape():
    """負値・0・上限+1は拒否、境界値と null は受理。整数項目のエラーは実 API の pydantic detail と同形
    （リスト・loc/type/ctx）、語彙違反は文字列。codex 推論は strip().lower() で正規化して受理する。"""
    v = mock_api._mock_validate_depth_base
    for body in ({"depth_base_grep_max_hits": -1}, {"depth_base_grep_max_hits": 0},
                 {"depth_base_grep_max_hits": 1001}, {"depth_base_read_window": 9},
                 {"depth_base_read_window": 401}):
        assert v(body) is not None, body
    for body in ({"depth_base_grep_max_hits": 1}, {"depth_base_grep_max_hits": 1000},
                 {"depth_base_read_window": 10}, {"depth_base_read_window": 400},
                 {"depth_base_grep_max_hits": None}):
        assert v(body) is None, body

    err = v({"depth_base_grep_max_hits": 0})
    assert isinstance(err, list) and len(err) == 1
    assert err[0]["type"] == "greater_than_equal"
    assert err[0]["loc"] == ["body", "depth_base_grep_max_hits"]
    assert err[0]["ctx"] == {"ge": 1}
    err_hi = v({"depth_base_grep_max_hits": 5000})
    assert err_hi[0]["type"] == "less_than_equal" and err_hi[0]["ctx"] == {"le": 1000}
    assert v({"depth_base_grep_max_hits": "twelve"})[0]["type"] == "int_type"
    assert isinstance(v({"depth_base_codex_reasoning": "very-high"}), str)

    for ok in ("xhigh", "High", " HIGH ", None):
        assert v({"depth_base_codex_reasoning": ok}) is None, ok
    assert v({"depth_base_codex_reasoning": 123}) is not None


def test_mock_validate_chat_max_turns_rejects_out_of_range_and_accepts_boundary_and_null():
    v = mock_api._mock_validate_chat_max_turns
    for body in ({"chat_max_turns_per_user": -1}, {"chat_max_turns_per_user": 0},
                 {"chat_max_turns_per_user": 17}, {"chat_max_turns_global": 65}):
        assert v(body) is not None, body
    for body in ({"chat_max_turns_per_user": 1}, {"chat_max_turns_per_user": 16},
                 {"chat_max_turns_global": 1}, {"chat_max_turns_global": 64},
                 {"chat_max_turns_per_user": None}):
        assert v(body) is None, body


def test_mock_admin_put_normalizes_codex_reasoning_and_returns_422_for_out_of_range(page, web_base_url):
    """UI の select は語彙しか選べず検証も止めるため、fetch で直接 PUT して mock の防御を固定する:
    " HIGH " は正規化後 "high" で保存され、範囲外の depth_base_* は 422 で state を変えない。"""
    records = _admin(page, web_base_url, tab="research")

    status = page.evaluate("""
        async () => {
          const res = await fetch('/admin/settings', {
            method: 'PUT', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ depth_base_codex_reasoning: ' HIGH ' }),
          });
          return res.status;
        }
    """)
    assert status == 200
    assert _last_put(records).get("depth_base_codex_reasoning") == " HIGH "   # 送信値は生のまま記録
    status = page.evaluate("""
        async () => {
          const res = await fetch('/admin/settings', {
            method: 'PUT', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ depth_base_grep_max_hits: 0 }),
          });
          return res.status;
        }
    """)
    assert status == 422
    page.reload()
    expect(page.locator("#depth-base-codex-reasoning")).to_have_value("high")
    expect(page.locator("#depth-base-grep-max-hits")).to_have_value("")


@pytest.mark.parametrize("embed_effective,cloud,expected", [
    ("auto", {"provider_raw": None, "openai_key_set": True}, "回答に使うクラウド（OpenAI）で埋め込みます。"),
    ("auto", {"provider_raw": None, "openai_key_set": False}, "クラウドが未設定なので Ollama で埋め込みます"),
    ("auto", {"provider_raw": "openai", "openai_key_set": False}, "埋め込みができません"),
    ("auto", {"provider_raw": "gemini", "openai_key_set": True}, "埋め込みができません"),
    ("ollama", {"provider_raw": None, "openai_key_set": False}, "ローカル（Ollama）で埋め込みます。使うモデル: bge-m3"),
])
def test_embed_provider_hint_says_where_embeddings_actually_go(page, web_base_url, embed_effective, cloud, expected):
    """埋め込みの接続先の説明は、保存済みの設定で実際に埋め込む先を言う（既定でクラウド未設定なら Ollama）。"""
    view = _view()
    view["embed_provider"]["effective"] = embed_effective
    view["cloud"].update(cloud)
    _admin(page, web_base_url, tab="provider", system_settings=view)
    expect(page.locator("#embed-provider-hint")).to_contain_text(expected)
