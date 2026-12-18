"""調べ方のルータ（chat_service._build_router）結合テスト。

手がかり語の確定・曖昧時の確認カード／qa・「確認してから進めて」を検証（ネットワーク/DB 不要）。
"""
from __future__ import annotations

import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
import pytest  # noqa: E402

from sherpa import chat_service as C  # noqa: E402
from sherpa import llm, metering, store  # noqa: E402
from sherpa.store import usage_events  # noqa: E402

_real_metering_record = metering.record

_CONFLICT = "税率を変えたら夜間バッチが落ちる？"     # 影響(変え)＋障害(落ち)＝heuristic 曖昧


def test_confident_cue_decides():
    d = C._build_router([], {}, can_ask=True)("夜間バッチが ABEND。原因は？")   # 強 cue 単独→確定
    assert d["lens"] == "troubleshoot"


def test_ambiguous_clarify_when_can_ask():
    d = C._build_router([], {"agent": "codex"}, can_ask=True)(_CONFLICT)
    assert d["lens"] == "clarify" and d["question"]["type"] == "question"


def test_ambiguous_qa_fallback_when_cannot_ask():
    d = C._build_router([], {}, can_ask=False)(_CONFLICT)   # 非対話＝clarify 不可
    assert d["lens"] == "qa" and d["confident"] is True


# ---- High-2（2026-07-07-フィードバック一括.md F2-2）: 「確認してから進めて」の決定的ガード ----
# ルーター層で provider/dispatch 到達前に確認カード（question）を出す。プロンプト遵守任せ（agents 側 F2）では
# 「必ず」を保証できないため。回答の再送（確認ID 付き）では発動しない＝再質問ループ防止。
_CONFIRM = "税率の一覧を Excel にまとめて。確認してから進めて。"


def test_confirm_first_emits_question_before_provider():
    # (a) トリガー句＋確認ID なし → provider に到達せず clarify question が出る。
    d = C._build_router([], {}, can_ask=True)(_CONFIRM)
    assert d["lens"] == "clarify" and d["question"]["type"] == "question"
    assert d["question"]["allow_free_text"] is True
    assert not d["question"]["interaction_id"].startswith("ask-")   # lens 選択 clarify とは別採番（VOCAB-1: lens-→ask-）


def test_confirm_first_not_triggered_when_confirm_id_present():
    # (b) トリガー句が残っていても確認ID 付き（回答の再送）なら発動しない＝ループしない。
    msg = ("選択: 対象範囲（どの資料/システムか）\n確認ID: confirm-abcd\n"
           "元の依頼: 税率の一覧を Excel にまとめて。確認してから進めて。")
    d = C._build_router([], {}, can_ask=True)(msg)
    assert d["lens"] != "clarify"


def test_confirm_first_ignored_when_cannot_ask():
    # 非対話（can_ask=False）は質問できないので通常ルーティングへ委ねる（clarify にしない）。
    d = C._build_router([], {}, can_ask=False)(_CONFIRM)
    assert d["lens"] != "clarify"


def test_confirm_first_no_trigger_unaffected():
    # (c) トリガー句が無ければ従来どおり（clarify にはしない）。
    d = C._build_router([], {}, can_ask=True)("税率の一覧を Excel にまとめて。")
    assert d["lens"] != "clarify"


def test_confirm_first_question_carries_resolved_lens_layer_scope_rv1_3():
    """RV1 #3/RV2 #1: 確認カードの payload に、確認が出た時点で解決済みだった調べ方・探す対象・
    範囲・lens_source・lens_block を保持する（スラッシュ接頭辞由来の explicit_lens も含む・
    回答再送の1回限りの戻し先）。"""
    scope_meta = {"world": "w1", "scope_paths": ["4期/設計"], "source": "explicit",
                 "layer": "docs", "lens_source": "slash", "lens_block": "qa"}
    d = C._build_router([], {}, can_ask=True, explicit_lens="impact",
                        scope_meta=scope_meta)(_CONFIRM)
    assert d["lens"] == "clarify"
    q = d["question"]
    assert q["lens"] == "impact"
    assert q["layer"] == "docs"
    assert q["scope_paths"] == ["4期/設計"]
    assert q["lens_source"] == "slash"
    assert q["lens_block"] == "qa"


def test_confirm_first_question_lens_none_when_auto():
    d = C._build_router([], {}, can_ask=True)(_CONFIRM)
    assert d["question"]["lens"] is None
    assert d["question"]["scope_paths"] == []
    assert d["question"]["lens_source"] is None
    assert d["question"]["lens_block"] is None


def test_confirm_first_slash_resend_restores_lens_source_and_block_rv2_1():
    """RV2 #1: /影響 ...確認してから進めて → 確認カードの payload（lens_source=slash・
    lens_block=継続設定）→ フロントが復元した「先頭にスラッシュを戻した再送」を通すと、
    _resolve_lens/_resolve_scope が同じ lens_source="slash"・lens_block を再現する
    （新しい復元経路を使わず、既存のスラッシュ解決をそのまま再利用する）。"""
    from sherpa import chat_service as CS

    # 1ターン目: ブロックは「qa」を継続選択中に /影響 ... を送る。
    explicit_lens, lens_source, lens_block, message = CS._resolve_lens(
        "qa", "/影響 税率表を確認してから進めて。")
    assert (explicit_lens, lens_source, lens_block) == ("investigate", "slash", "qa")
    scope_meta = CS._resolve_scope(message, "w1", [], lens_source=lens_source, lens_block=lens_block)
    d = C._build_router([], {}, can_ask=True, explicit_lens=explicit_lens,
                        scope_meta=scope_meta)(message)
    assert d["lens"] == "clarify"
    q = d["question"]
    assert q["lens"] == "investigate" and q["lens_source"] == "slash" and q["lens_block"] == "qa"

    # web/chat.js の data-ask-submit ハンドラと同じ組み立て: lens_source=="slash" なら
    # 再送本文の先頭へ元の接頭辞を復元し、override の lens には lens_block を渡す。
    resend_message_raw = (f"/影響 確認事項: {d['question']['prompt']}\n"
                          f"確認ID: {q['interaction_id']}\n選択: 対象範囲（どの資料/システムか）\n"
                          f"元の依頼: {q['original_message']}")
    explicit2, lens_source2, lens_block2, stripped2 = CS._resolve_lens(q["lens_block"], resend_message_raw)
    assert explicit2 == "investigate" and lens_source2 == "slash" and lens_block2 == "qa"
    scope_meta2 = CS._resolve_scope(stripped2, "w1", [], lens_source=lens_source2, lens_block=lens_block2)
    assert scope_meta2["lens_source"] == "slash"
    assert scope_meta2["lens_block"] == "qa"   # ブロックの継続設定は変わらない（1回限りの明示のまま）


# ---- 分類の AI を未接続にした状態で、残す振る舞いを値で固定する ----

_CLARIFY_OPTIONS = [
    {"id": "impact", "label": "影響を調べる", "description": "変更したときの波及範囲（どこに影響するか）"},
    {"id": "troubleshoot", "label": "原因を調べる", "description": "不具合・エラー・異常の原因候補"},
    {"id": "qa", "label": "内容・仕様を調べる", "description": "仕様や定義など資料の記述を探す"},
    {"id": "author", "label": "資料を作成する",
     "description": "調べた内容をもとにファイル（Excel/Word/PowerPoint等）を作る"},
]


def test_pinned_ambiguous_can_ask_is_plain_clarify_card():
    d = C._build_router([], {"agent": "codex"}, can_ask=True)(_CONFLICT)
    q = dict(d.pop("question"))
    assert q.pop("interaction_id").startswith("ask-")
    assert d == {"lens": "clarify", "input": _CONFLICT, "reason": "意図が曖昧（確認）",
                 "confident": False, "fallback": "qa"}
    assert q == {"type": "question", "mode": "single",
                 "prompt": "どのやりたいことをしますか？（影響範囲／原因／仕様・内容／作成）",
                 "options": _CLARIFY_OPTIONS, "allow_free_text": False, "original_message": _CONFLICT}


def test_pinned_ambiguous_cannot_ask_is_qa():
    d = C._build_router([], {"agent": "codex"}, can_ask=False)(_CONFLICT)
    assert d == {"lens": "qa", "input": _CONFLICT, "reason": "曖昧なため既定（検索）", "confident": True}


def test_pinned_confident_cue():
    d = C._build_router([], {"agent": "codex"}, can_ask=True)("夜間バッチが ABEND。原因は？")
    assert d == {"lens": "troubleshoot", "input": "夜間バッチが ABEND。原因は？", "reason": "症状・障害の語",
                 "confident": True}


def test_pinned_explicit_lens():
    d = C._build_router([], {"agent": "codex"}, can_ask=True, explicit_lens="impact")("消費税の仕様は？")
    assert d == {"lens": "impact", "input": "消費税の仕様は？", "reason": "明示指定", "confident": True}


def test_pinned_clarify_answer_resolves_lens():
    msg = f"選択: 影響を調べる\n確認ID: ask-1234abcd\n元の依頼: {_CONFLICT}"
    d = C._build_router([], {"agent": "codex"}, can_ask=True)(msg)
    assert d == {"lens": "impact", "input": "税率", "reason": "確認の選択", "confident": True}


def test_pinned_same_turn_reuses_decision():
    r = C._build_router([], {"agent": "codex"}, can_ask=True)
    first = r(_CONFLICT)
    assert r(_CONFLICT) is first


# ---- 曖昧な質問は外の AI へ送らない ----

@pytest.mark.parametrize("settings,system_settings", [
    ({"agent": "codex", "openai_api_key": "sk-test-0123456789abcdef"}, {"personal_api_keys_allowed": True}),
    ({"agent": "codex"}, {}),   # 鍵なし＝Ollama の既定の接続先へ送れる構成
], ids=["openai", "ollama"])
def test_ambiguous_turn_sends_nothing_and_records_no_intent_usage(monkeypatch, settings, system_settings):
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: dict(system_settings))
    monkeypatch.setattr(metering, "record", _real_metering_record)
    sent, recorded = [], []
    monkeypatch.setattr(llm, "post_json", lambda url, *a, **k: sent.append(url) or {
        "choices": [{"message": {"content": '{"lens":"impact","confident":true}'}}],
        "message": {"content": '{"lens":"impact","confident":true}'},
        "usage": {"prompt_tokens": 1, "completion_tokens": 1}, "prompt_eval_count": 1, "eval_count": 1})
    monkeypatch.setattr(usage_events, "add_usage_event", lambda **kw: recorded.append(kw))
    d = C._build_router([], settings, can_ask=True)(_CONFLICT)
    assert d["lens"] == "clarify"
    assert d["question"]["prompt"] == "どのやりたいことをしますか？（影響範囲／原因／仕様・内容／作成）"
    assert sent == []
    assert [r for r in recorded if r.get("kind") == "intent"] == []
