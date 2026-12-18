"""回答の種類（`lens`）の値の一覧と種類ごとの表を、今の値・型・並び順のまま固定する。

期待値は文字どおり書き写した値。定義から計算した値とは比べない。
"""
from __future__ import annotations

import typing

import pytest

pytestmark = pytest.mark.unit

from sherpa import answer_shape, chat_finalize, chat_router, improvement_log, investigation_state, layer
from sherpa.providers import base as providers_base
from sherpa.routers.chat import ChatReq
from sherpa.store import shares


def _exact(actual, expected):
    assert type(actual) is type(expected)
    assert actual == expected
    if isinstance(expected, dict):
        assert list(actual) == list(expected)


# ===== 値の一覧 =====

def test_decision_for_accepted_values():
    for lens in ("investigate", "impact", "troubleshoot", "qa", "author"):
        assert chat_router.decision_for(lens, "x", reason="明示指定")["lens"] == lens
    for lens in ("chat", "clarify", "auto", "", None, "Impact"):
        assert chat_router.decision_for(lens, "x", reason="明示指定")["lens"] == "qa"


def test_chat_req_lens_literal_and_schema():
    ann = ChatReq.model_fields["lens"].annotation
    args = typing.get_args(ann)
    assert args[1] is type(None)
    assert typing.get_origin(args[0]) is typing.Literal
    assert typing.get_args(args[0]) == ("investigate", "impact", "troubleshoot", "qa", "author")
    assert ChatReq.model_json_schema()["properties"]["lens"] == {
        "anyOf": [{"enum": ["investigate", "impact", "troubleshoot", "qa", "author"], "type": "string"},
                  {"type": "null"}],
        "default": None, "title": "Lens"}


def test_how_modes():
    _exact(answer_shape.HOW_MODES, ("investigate", "author"))
    assert answer_shape.how_of({"how": {"mode": "qa"}}) is None
    assert answer_shape.how_of({"how": {"mode": "author", "doc_focus": True}}) == {"mode": "author", "doc_focus": True}


def test_share_safe_lens():
    _exact(shares._SHARE_SAFE_LENS, ("investigate", "qa", "impact", "troubleshoot", "chat", "clarify", "author"))


def test_knowledge_lenses_and_honest_failure():
    _exact(improvement_log._KNOWLEDGE_LENSES, ("investigate", "qa", "impact", "troubleshoot"))
    kw = {"stop_reason": None, "evidence_selected": 0, "investigation_status": None}
    for lens in ("investigate", "qa", "impact", "troubleshoot"):
        assert improvement_log.is_honest_failure(lens=lens, **kw) is True
    for lens in ("author", "chat", "clarify", None):
        assert improvement_log.is_honest_failure(lens=lens, **kw) is False


def test_layer_not_applied():
    _exact(layer._LENS_NOT_APPLIED, frozenset({"impact", "troubleshoot"}))
    for lens in ("investigate", "qa", "author", "chat", "clarify", "unknown"):
        assert layer.applies_to_lens(lens) is True
    for lens in ("impact", "troubleshoot"):
        assert layer.applies_to_lens(lens) is False


# ===== 種類ごとの表 =====

def test_lens_intent():
    _exact(providers_base._LENS_INTENT, {
        "investigate": "資料とソースを調べます", "impact": "変更の影響をたどります",
        "troubleshoot": "原因の手がかりを集めます", "qa": "仕様の記述を探します", "author": "作成の根拠を集めます"})
    assert providers_base._LENS_INTENT.get("chat", "") == ""


def test_route_path():
    _exact(chat_finalize._ROUTE_PATH, {
        "investigate": ["文書を検索"], "impact": ["関係を確認"], "troubleshoot": ["関連を確認", "文書を検索"],
        "qa": ["文書を検索"], "author": ["文書を検索", "資料を作成"]})
    for v in chat_finalize._ROUTE_PATH.values():
        assert type(v) is list
    assert chat_finalize._ROUTE_PATH.get("clarify", []) == []


def test_required_evidence_kinds():
    _exact(investigation_state.LENS_REQUIRED_EVIDENCE_KINDS, {
        "qa": ("source",), "impact": ("source",), "troubleshoot": ("source",), "author": ("source",)})
    for lens in ("investigate", "chat", "clarify", "unknown"):
        assert investigation_state.required_evidence_kinds(lens) == ("source",)
    assert "investigate" not in investigation_state.LENS_REQUIRED_EVIDENCE_KINDS


def test_clarify_options():
    _exact(chat_router._CLARIFY_OPTIONS, [
        {"id": "impact", "label": "影響を調べる", "description": "変更したときの波及範囲（どこに影響するか）"},
        {"id": "troubleshoot", "label": "原因を調べる", "description": "不具合・エラー・異常の原因候補"},
        {"id": "qa", "label": "内容・仕様を調べる", "description": "仕様や定義など資料の記述を探す"},
        {"id": "author", "label": "資料を作成する", "description": "調べた内容をもとにファイル（Excel/Word/PowerPoint等）を作る"},
    ])
    for opt in chat_router._CLARIFY_OPTIONS:
        assert list(opt) == ["id", "label", "description"]
    q = chat_router.clarify_question("x")
    assert q["options"] == chat_router._CLARIFY_OPTIONS and q["options"] is not chat_router._CLARIFY_OPTIONS


def test_label_lens():
    _exact(chat_router._LABEL_LENS, (
        ("影響", "impact"), ("原因", "troubleshoot"), ("仕様", "qa"), ("内容", "qa"), ("作成", "author")))
    for kw in chat_router._LABEL_LENS:
        assert type(kw) is tuple


@pytest.mark.parametrize("label,lens", [
    ("影響を調べる", "impact"), ("原因を調べる", "troubleshoot"), ("内容・仕様を調べる", "qa"),
    ("資料を作成する", "author"), ("仕様だけ", "qa"), ("影響の原因", "impact"), ("わからない", "qa"),
])
def test_resume_lens_from_label(label, lens):
    got, orig = chat_router._resume_lens(f"確認ID: ask-abcd\n選択: {label}\n元の依頼: 元の文")
    assert (got, orig) == (lens, "元の文")


# ===== 回答の流れでの性質 =====

_NO_FILES = ("この依頼ではファイルを作らない（作業用のファイルは `.tmp/` の下に作る・終われば消える）。"
             "ファイルでほしいと頼まれたら、内容は本文に書き、『資料を作成』を選んで依頼し直すよう案内する。")
_AUTHOR_TASK = (
    " 調べた内容を根拠に、**成果物ファイルをこのディレクトリ（authoring 直下）に作成してください**。"
    "**仕様（列構成・粒度・対象範囲など）が曖昧で結果が大きく変わる場合は、着手前に ask_user で確認する**。"
    "Excel/Word/PowerPoint 等を作る場合は `.agents/skills` 配下のスキル（xlsx/docx/pptx の SKILL.md）を確認して活用する。"
    "**スライド・プレゼン資料は見た目重視の marp スキル（HTML/PDF/PPTX）を既定で使う**。"
    "marp スキルでは Marp 形式の `.md` を書くだけでよく、レンダ（HTML/PDF/PPTX への変換）は"
    "この作業の完了後に Sherpa 側が自動で行う（自分でレンダコマンドを実行する必要は無い）。"
    "「あとで PowerPoint で編集したい」と明示された場合だけ、marp を使わず pptx スキル（python-pptx）で作る。"
    "最後に**作成したファイル名**と**内容の要約**を日本語で報告してください。\n\n")
# (ファイルを残す, 出典を付ける, 結論を照らす, 道具ゼロを促す, 決まった推論の強さ, 影響一覧, 指示文の (文, 見出し, 資料中心))
_OTHER = (False, True, True, True, None, "traced", (" " + _NO_FILES + "\n\n", "【質問】", True))
_FLOW = {
    "investigate": _OTHER,
    "impact": (False, True, True, True, None, "always", (" " + _NO_FILES + "\n\n", "【質問】", True)),
    "troubleshoot": _OTHER,
    "qa": _OTHER,
    "author": (True, False, False, False, "medium", "never", (_AUTHOR_TASK, "【依頼】", False)),
    "chat": _OTHER,
    "clarify": _OTHER,
}


def _flow(k):
    p = k.prompt
    return (k.keeps_files, k.cites_sources, k.checks_conclusion, k.nudges_unused_tools, k.fixed_reasoning,
            k.impact_list, (p.task, p.heading, p.doc_focus))


def test_flow_fields_per_kind():
    from sherpa import answer_kinds
    assert [k.name for k in answer_kinds.KINDS] == list(_FLOW)
    for k in answer_kinds.KINDS:
        got = _flow(k)
        assert got == _FLOW[k.name], k.name
        assert [type(v) for v in got[:4]] == [bool] * 4
        assert answer_kinds.kind(k.name) is k


@pytest.mark.parametrize("name", [None, "", "zzz", "Author", "author ", 1, ["author"], {"lens": "author"}])
def test_flow_fields_for_unknown_names(name):
    from sherpa import answer_kinds
    assert _flow(answer_kinds.kind(name)) == _OTHER


def test_no_files_sentence_shared():
    from sherpa import answer_kinds
    from sherpa.providers.codex import provider
    _exact(answer_kinds.NO_FILES_SENTENCE, _NO_FILES)
    _exact(provider._NO_FILES_SENTENCE, _NO_FILES)
    _exact(answer_kinds.AUTHOR_TASK, _AUTHOR_TASK)


# ===== 画面での見せ方 =====

# (短い名, 長い名, 資料中心が効く, 利用統計の色)
_VIEW = {
    "investigate": ("調べる", "調べる", True, "var(--accent)"),
    "impact": ("影響分析", "影響範囲分析", False, "var(--accent)"),
    "troubleshoot": ("トラブルシュート", "トラブルシュート", False, "var(--warn)"),
    "qa": ("仕様問い合わせ", "仕様問い合わせ", False, "var(--ok)"),
    "author": ("作る", "資料を作成", False, "var(--ok)"),
    "chat": ("素の会話", "通常チャット", False, "var(--ink-3)"),
    "clarify": (None, None, False, None),
}


def test_view_fields_per_kind():
    from sherpa import answer_kinds
    assert [k.name for k in answer_kinds.KINDS] == list(_VIEW)
    for k in answer_kinds.KINDS:
        assert (k.label, k.answer_label, k.doc_focus_option, k.stats_color) == _VIEW[k.name], k.name
        assert type(k.doc_focus_option) is bool


def test_view_tables_and_stats_order():
    from sherpa import answer_kinds
    _exact(answer_kinds.names("button"), ("investigate", "author"))
    _exact(answer_kinds.names("doc_focus_option"), ("investigate",))
    _exact(answer_kinds.STATS_ORDER, ("investigate", "author", "impact", "qa", "troubleshoot", "chat"))
    _exact(answer_kinds.table("stats_color", answer_kinds.STATS_ORDER), {
        "investigate": "var(--accent)", "author": "var(--ok)", "impact": "var(--accent)", "qa": "var(--ok)",
        "troubleshoot": "var(--warn)", "chat": "var(--ink-3)"})
    _exact(answer_kinds.table("label"), {
        "investigate": "調べる", "impact": "影響分析", "troubleshoot": "トラブルシュート", "qa": "仕様問い合わせ",
        "author": "作る", "chat": "素の会話"})
    _exact(answer_kinds.table("answer_label"), {
        "investigate": "調べる", "impact": "影響範囲分析", "troubleshoot": "トラブルシュート", "qa": "仕様問い合わせ",
        "author": "資料を作成", "chat": "通常チャット"})
