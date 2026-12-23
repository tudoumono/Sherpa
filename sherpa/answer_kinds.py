"""回答の種類（`lens`）の定義。種類 1 つを 1 件として持ち、ほかのモジュールの値の一覧と種類ごとの表はここから作る。
sherpa の他モジュールを import しない葉モジュール。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# 作成の依頼以外のターンでファイルを作らせない一文（個人ファイルだけのターンの指示文も使う）。
NO_FILES_RULE = "この依頼ではファイルを作らない（作業用のファイルは `.tmp/` の下に作る・終われば消える）。"
NO_FILES_SENTENCE = NO_FILES_RULE + (
    "ファイルでほしいと頼まれたら、内容は本文に書き、『資料を作成』を選んで依頼し直すよう案内する。"
)
# 作成の前に利用者へ確認する一文（確認の道具の無いターンでは外す）。
ASK_BEFORE_AUTHOR = "結果を左右する仕様が不明なら、ask_user が使える場合は着手前に確認する。"
# 作成の依頼で、調べた内容を根拠に成果物のファイルを作らせる段落。
_AUTHOR_REQUEST = (
    " 調査が必要なら、通常の調査と同じ根拠を確認してから成果物にまとめる。提供された内容の整形・変換だけなら追加調査は不要。"
    + ASK_BEFORE_AUTHOR +
    "完成品はこのディレクトリ（authoring 直下）に新規保存し、作業用のコードやログは .tmp/ に置く。"
)
_AUTHOR_FILE_INDEX = "形式は .agents/skill-index.md で選び、.agents/skills/ 配下の必要な SKILL.md だけを組み合わせる。"
_AUTHOR_CHECKS = (
    "PowerPoint指定・編集用は pptx（python-pptx）、閲覧用のスライドは marp の原稿を作る（変換は後で Slouch が自動実行）。"
    "保存後に開き直し、依頼形式・件数・数値・分類と、根拠の位置・相違・未確認事項が調査結果と一致するか点検する。"
    "開き直して確認したうえで、作成したファイル名、内容の要約、残る問題を日本語で報告し、変換・登録前に成功を断定しない。\n\n"
)
AUTHOR_TASK = _AUTHOR_REQUEST + _AUTHOR_FILE_INDEX + _AUTHOR_CHECKS


@dataclass(frozen=True)
class KindPrompt:
    """Codex への指示文のうち、種類ごとに決まった文。
    指示文は「調べ方の文 + `task` + 履歴 + （`doc_focus` が真で資料中心の指定があれば）資料中心の一文 + `heading` + 依頼の文」。
    """
    task: str
    heading: str
    doc_focus: bool

    def with_presented_index(self) -> str:
        """手順の選択肢を最初に提示するときは、索引を開き直させない。"""
        return _AUTHOR_REQUEST + _AUTHOR_CHECKS if self.task == AUTHOR_TASK else self.task


_QUESTION_PROMPT = KindPrompt(task=" " + NO_FILES_SENTENCE + "\n\n", heading="【質問】", doc_focus=True)
_AUTHOR_PROMPT = KindPrompt(task=AUTHOR_TASK, heading="【依頼】", doc_focus=False)


@dataclass(frozen=True)
class AnswerKind:
    """回答の種類 1 つ。`None` の欄は、その表に載せない。"""
    name: str
    intent: str | None = None
    route_path: tuple[str, ...] | None = None
    required_evidence: tuple[str, ...] | None = None
    button: bool = False
    requestable: bool = False
    shareable: bool = False
    honest_failure: bool = False
    layer_applies: bool = True
    clarify_label: str | None = None
    clarify_description: str | None = None
    clarify_words: tuple[str, ...] = ()
    # 画面での見せ方。
    label: str | None = None                 # 短い名（ボタン・要約・利用統計・評価の画面）
    answer_label: str | None = None          # 長い名（回答のチップ・書き出し）
    doc_focus_option: bool = False           # 「資料を中心に見る」が効く
    stats_color: str | None = None           # 利用統計の棒の色（CSS の値。None は棒に出さない）
    # 回答の流れでの性質（既定は作成以外の性質＝定義に無い名前もこの値になる）。
    keeps_files: bool = False                # 作ったファイルを成果物として残す（偽なら作っても捨てる）
    cites_sources: bool = True               # 本文に出た資料名を拾い、「参照した資料」の欄を付ける
    checks_conclusion: bool = True           # 計画書の結論を照らし、根拠不足の注記を付ける
    nudges_unused_tools: bool = True         # 道具を使わずに答えたら促し、その有無を記録する
    fixed_reasoning: str | None = None       # 決まった推論の強さ（None は管理者の基準と調べる深さに従う）
    impact_list: Literal["never", "traced", "always"] = "traced"  # 影響一覧を付けない／たどったときだけ／必ず
    prompt: KindPrompt = _QUESTION_PROMPT


# 並びは、並びを明示しない一覧・表の並びになる（変えると要求の型・確認カードの選択肢の順が変わる）。
KINDS: tuple[AnswerKind, ...] = (
    AnswerKind("investigate", intent="資料とソースを調べます", route_path=("文書を検索",),
               button=True, requestable=True, shareable=True, honest_failure=True,
               label="調べる", answer_label="調べる", doc_focus_option=True, stats_color="var(--accent)"),
    AnswerKind("impact", intent="変更の影響をたどります", route_path=("関係を確認",), required_evidence=("source",),
               requestable=True, shareable=True, honest_failure=True, layer_applies=False,
               clarify_label="影響を調べる", clarify_description="変更したときの波及範囲（どこに影響するか）",
               clarify_words=("影響",), impact_list="always",
               label="影響分析", answer_label="影響範囲分析", stats_color="var(--accent)"),
    AnswerKind("troubleshoot", intent="原因の手がかりを集めます", route_path=("関連を確認", "文書を検索"),
               required_evidence=("source",),
               requestable=True, shareable=True, honest_failure=True, layer_applies=False,
               clarify_label="原因を調べる", clarify_description="不具合・エラー・異常の原因候補",
               clarify_words=("原因",),
               label="トラブルシュート", answer_label="トラブルシュート", stats_color="var(--warn)"),
    AnswerKind("qa", intent="仕様の記述を探します", route_path=("文書を検索",), required_evidence=("source",),
               requestable=True, shareable=True, honest_failure=True,
               clarify_label="内容・仕様を調べる", clarify_description="仕様や定義など資料の記述を探す",
               clarify_words=("仕様", "内容"),
               label="仕様問い合わせ", answer_label="仕様問い合わせ", stats_color="var(--ok)"),
    AnswerKind("author", intent="作成の根拠を集めます", route_path=("文書を検索", "資料を作成"),
               required_evidence=("source",),
               button=True, requestable=True, shareable=True,
               clarify_label="資料を作成する",
               clarify_description="調べた内容をもとにファイル（Excel/Word/PowerPoint等）を作る",
               clarify_words=("作成",),
               keeps_files=True, cites_sources=False, checks_conclusion=False, nudges_unused_tools=False,
               fixed_reasoning="medium", impact_list="never", prompt=_AUTHOR_PROMPT,
               label="作る", answer_label="資料を作成", stats_color="var(--ok)"),
    AnswerKind("chat", shareable=True, label="素の会話", answer_label="通常チャット", stats_color="var(--ink-3)"),
    AnswerKind("clarify", shareable=True),
)


def names(flag: str, order: tuple[str, ...] = ()) -> tuple[str, ...]:
    """欄 `flag` が真の種類の名前。`order` に挙げた名前を先にその順で、残りを定義の順で並べる。"""
    picked = [k.name for k in KINDS if getattr(k, flag)]
    head = [n for n in order if n in picked]
    return tuple(head + [n for n in picked if n not in head])


def table(field: str, order: tuple[str, ...] = ()) -> dict:
    """欄 `field` が `None` でない種類の {名前: 値}。鍵の並びは `names` と同じ。"""
    vals = {k.name: getattr(k, field) for k in KINDS if getattr(k, field) is not None}
    head = [n for n in order if n in vals]
    return {n: vals[n] for n in head + [n for n in vals if n not in head]}


_BY_NAME = {k.name: k for k in KINDS}
_OTHER = AnswerKind("")


def kind(name) -> AnswerKind:
    """名前 `name` の種類の定義。定義に無い名前（None・文字列でない値を含む）は、回答の流れでの性質が既定の値の件を返す。"""
    return _BY_NAME.get(name, _OTHER) if isinstance(name, str) else _OTHER


# 要求で受ける値（API の要求の型の Literal に使う＝並びは OpenAPI に出る）。
REQUEST_LENSES = names("requestable")
# 利用統計に棒を出す種類の並び。
STATS_ORDER = tuple(table("stats_color", ("investigate", "author", "impact", "qa")))
