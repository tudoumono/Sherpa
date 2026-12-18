"""管理者の利用統計の応答・入力の型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, StrictInt, StrictStr

from . import base


# ---- 管理者:利用統計。全キーが常時存在するため response_model を付与する ----

class UsageLens(BaseModel):
    impact: int
    qa: int
    troubleshoot: int
    chat: int
    investigate: int = 0
    author: int = 0


class UsageUserRow(BaseModel):
    uid: str
    display_name: str
    turns: int
    conversations: int
    active_days: int
    last_active: base.WireDateTime | None
    lens: UsageLens
    personal_turns: int
    worlds: list[str]
    logins: int
    downloads: int
    uploads: int
    shares: int
    knowledge_turns: int
    zero_hit_turns: int
    zero_hit_rate: float | None


class UsageTotals(BaseModel):
    turns: int
    active_users: int
    conversations: int


class UsageDailyPoint(BaseModel):
    date: str
    turns: int
    active_users: int


class UsagePeriod(BaseModel):
    start: str
    end: str
    days: int
    # 実際に使った半開区間 `[from, to)`（ISO 8601・オフセット付き）。`start`/`end` は JST 暦日で `end` は含む終了日。期間指定を持たない集計では未設定のことがある
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None


class UsageZeroHit(BaseModel):
    knowledge_turns: int
    zero_hit_turns: int
    rate: float | None


class UsageWorldRow(BaseModel):
    world: str
    turns: int


class UsageProviderRow(BaseModel):
    provider: str
    turns: int


class UsageStopKindRow(BaseModel):
    """ターンの終了理由。`completed`/`stopped_by_user`/`budget`/`no_evidence`/`transport_error`/`timeout`/`codex_silent`/`codex_partial` の8値、または過去データ・未計測経路の `unknown`。"""
    stop_kind: str
    turns: int


class UsageCompletionRow(BaseModel):
    """回答の完了状態。`complete`/`partial`/`stopped`/`failed`、または旧形式の行の `unknown`。"""
    completion: str
    turns: int


class UsageHeatmapCell(BaseModel):
    weekday: int
    hour: int
    count: int


class UsageRetentionWeek(BaseModel):
    week_start: str
    active_users: int


class UsageRetention(BaseModel):
    weekly: list[UsageRetentionWeek]
    revisit_rate: float | None


class UsageDownloadDaily(BaseModel):
    date: str
    count: int


class UsageDownloads(BaseModel):
    total: int
    daily: list[UsageDownloadDaily]


class UsageTokenByModel(BaseModel):
    provider: str
    model: str
    turns: int
    input: int
    cached_input: int
    cache_write: int | None
    cache_write_unknown: int
    output: int
    reasoning_output: int


class UsageTokenByUser(BaseModel):
    uid: str
    display_name: str
    turns: int
    input: int
    cached_input: int
    cache_write: int | None
    cache_write_unknown: int
    output: int
    reasoning_output: int


class UsageTokenDaily(BaseModel):
    date: str
    input: int
    output: int


class UsageTokenTotals(BaseModel):
    turns: int
    input: int
    cached_input: int
    cache_write: int | None
    cache_write_unknown: int
    output: int
    reasoning_output: int


class UsageTokenByKind(BaseModel):
    """用途別（kind）内訳。

    `cache_write`（キャッシュへの書き込み）は報告のあった行だけの合計で、全行が不明なら None・`cache_write_unknown` は不明だった行（ターン／呼び出し）の数（0 より大きければ「不明を含む」）。

    chat 行は `messages.answer->'usage'` 由来（トークン列は常に int）。それ以外の kind は `usage_events` 由来で、プロバイダが usage を報告しなかった行はトークン列が None（0 に丸めない）。
    `elapsed_ms_total`/`elapsed_ms_avg`/`elapsed_n` は計測ありの行の合計・平均・行数（chat 行は対象外＝total/avg=None・n=0）。
    """
    kind: str
    provider: str
    model: str
    calls: int
    input: int | None
    cached_input: int | None
    cache_write: int | None
    cache_write_unknown: int
    output: int | None
    reasoning_output: int | None
    elapsed_ms_total: int | None
    elapsed_ms_avg: float | None
    elapsed_n: int


class UsageTokenByUserKind(BaseModel):
    """ユーザー別 × 用途別（kind）内訳（`UsageTokenByKind` をユーザーごとに分けたもの）。利用者に紐付かない呼び出しは含まれない。"""
    uid: str
    display_name: str
    kind: str
    calls: int
    input: int | None
    cached_input: int | None
    cache_write: int | None
    cache_write_unknown: int
    output: int | None
    reasoning_output: int | None
    elapsed_ms_total: int | None
    elapsed_ms_avg: float | None
    elapsed_n: int


class UsageTokens(BaseModel):
    totals: UsageTokenTotals
    by_model: list[UsageTokenByModel]
    by_user: list[UsageTokenByUser]
    daily: list[UsageTokenDaily]
    by_kind: list[UsageTokenByKind]
    by_user_kind: list[UsageTokenByUserKind]


class UsageConversationTurns(BaseModel):
    """会話あたりの user ターン数分布（期間内の user ターンが1件以上ある会話が対象。対象が無ければ分布は None）。
    `session_eligible` は期間内2ターン以上の会話数、`session_recorded` はそのうち現在の Codex セッション ID を持つ会話数。
    """
    avg: float | None
    median: float | None
    max: int | None
    p90: float | None
    session_eligible: int
    session_recorded: int


class UsageResponseTimeRow(BaseModel):
    """回答時間（ミリ秒）の分布統計（1グループ分）。`provider` は経路別行でのみ設定され、全体行では `None`。対象0件なら `avg`/`median`/`max`/`p90` は `None`（`n`=0）。"""
    provider: str | None
    avg: float | None
    median: float | None
    max: int | None
    p90: float | None
    n: int


class UsageResponseTime(BaseModel):
    """回答時間の分布：全体（`overall`）と経路別（`by_provider`）。

    対象は期間内の assistant 行のうち `duration_ms` が保存されている行のみ（確認カードと、実行中・保存されずに止まったターンは含まない。停止しても回答が保存されたターンは含む）。
    """
    overall: UsageResponseTimeRow
    by_provider: list[UsageResponseTimeRow]


class UsageConversationKindRow(BaseModel):
    """会話ごとの用途別（kind）内訳（`conversations_top[].kinds` の1行）。null の意味は `UsageTokenByKind` と同じ。"""
    kind: str
    calls: int
    input: int | None
    cached_input: int | None
    cache_write: int | None
    cache_write_unknown: int
    output: int | None
    reasoning_output: int | None
    elapsed_ms_total: int | None
    elapsed_ms_avg: float | None
    elapsed_n: int


class UsageConversationRow(BaseModel):
    """会話ごとの補助 AI 使用量。トークン合計の降順で上位20件のみ。
    `user_turns` は期間内の user ターン数、`response_time_avg_ms` は `duration_ms` が保存された assistant 行のみの平均（0件なら None）。タイトル・本文は含まない。
    """
    conversation_id: int
    uid: str
    display_name: str
    world: str | None
    user_turns: int
    kinds: list[UsageConversationKindRow]
    response_time_avg_ms: float | None


class UsageLimitsByProviderRow(BaseModel):
    """経路（provider）別の「打ち切りの内訳」（計測専用）。

    `turns` は対象ターン総数（分母）。`*_turns` は回数系キーが1回以上／bool系キーが真だったターン数、`*_total` は回数系キーの合計回数。経路で記録しない項目は None。
    """
    provider: str
    turns: int
    tool_result_clipped_turns: int | None
    tool_result_clipped_total: int | None
    total_budget_hit_turns: int | None
    context_compactions_turns: int | None
    context_compactions_total: int | None
    synthesis_truncated_turns: int | None
    # 必要な根拠種別が揃わず深さを1段だけ自動で引き上げたターン数
    depth_escalated_turns: int | None
    search_truncated_turns: int | None
    search_truncated_total: int | None
    auto_continues_turns: int | None
    auto_continues_total: int | None
    # 同一条件のツール呼び出しを2回目以降省略した回数（Codex 経路のみ）
    repeated_tool_call_turns: int | None
    repeated_tool_call_total: int | None
    # 縮退（バックエンド不調）の計数（このターンで初めて検出された回数）
    backend_unavailable_fulltext_turns: int | None
    backend_unavailable_graph_turns: int | None
    graph_reingest_required_turns: int | None
    # MCP ツール呼び出し回数の上限に到達したターン数（Codex 経路のみ）
    tool_calls_exhausted_turns: int | None


class UsageLimits(BaseModel):
    """内部制限の打ち切り分布。"""
    by_provider: list[UsageLimitsByProviderRow]


class UsageRoundDepthProviderRow(BaseModel):
    """深さ×経路別の巡別記録の活動量（表示専用・課金の正本ではない）。
    `limits`: 巡内 limits 増分の合算。`verdicts`/`stops`: evaluator の判定・巡を止めた理由の分類別件数。`missing_codes`: 不足軸の閉じた分類別件数。
    """
    depth_profile: str
    provider: str
    rounds: int
    citations_delta_total: float
    citations_delta_avg: float | None
    elapsed_ms_total: int
    elapsed_ms_avg: float | None
    elapsed_n: int
    input_tokens: int
    output_tokens: int
    tokens_n: int
    claims: dict[str, int]
    reason_codes: dict[str, int]
    limits: dict[str, int]
    verdicts: dict[str, int]
    stops: dict[str, int]
    missing_codes: dict[str, int]


class UsageRoundByRoundRow(BaseModel):
    """深さ×経路×巡番号別の巡別記録の活動量（`UsageRoundDepthProviderRow` を巡番号単位で分けたもの。`round_no` が取れない行は `None`）。"""
    depth_profile: str
    provider: str
    round_no: int | None
    rounds: int
    citations_delta_total: float
    citations_delta_avg: float | None
    elapsed_ms_total: int
    elapsed_ms_avg: float | None
    elapsed_n: int
    input_tokens: int
    output_tokens: int
    tokens_n: int
    claims: dict[str, int]
    reason_codes: dict[str, int]
    limits: dict[str, int]
    verdicts: dict[str, int]
    stops: dict[str, int]
    missing_codes: dict[str, int]


class UsageRoundDistributionRow(BaseModel):
    """深さ×経路×到達巡数ごとのターン件数。`rounds_reached` はそのターンで到達した巡番号の最大値。"""
    depth_profile: str
    provider: str
    rounds_reached: int
    turns: int


class UsageReasonCodeRow(BaseModel):
    """不明（`status='unknown'`）の理由コード分布1件（主張単位・深さ×経路別）。"""
    depth_profile: str
    provider: str
    reason_code: str
    claims: int


class UsageRoundReasonCodes(BaseModel):
    """理由コード分布: `final`＝最終回答の主張、`rounds`＝巡別記録の主張内訳を巡単位で合算したもの。"""
    final: list[UsageReasonCodeRow]
    rounds: list[UsageReasonCodeRow]


class UsageRounds(BaseModel):
    """巡別記録（本文は含まない）。"""
    by_depth_provider: list[UsageRoundDepthProviderRow]
    by_round: list[UsageRoundByRoundRow]
    round_distribution: list[UsageRoundDistributionRow]
    unmatched_rounds: int
    reason_codes: UsageRoundReasonCodes


class UsageQualityRunRow(BaseModel):
    """品質採点の条件×巡数別集計（件数と費用のみ・質問/回答の本文は保存しない）。
    `condition`: 採点した条件（閉集合）。巡数だけでは区別できない条件同士を分けて集計する。
    """
    condition: str | None
    rounds: int
    runs: int
    correct: int
    wrong_assertion: int
    missing: int
    regressed: int
    unrated: int
    cost_usd_total: float | None


class UsageQualityRuns(BaseModel):
    period: UsagePeriod
    by_rounds: list[UsageQualityRunRow]


class AdminUsageQualityRunReq(BaseModel):
    """品質採点の登録入力（POST /admin/usage/quality-runs）。質問/回答の本文は受け付けない。

    件数・`rounds` は0以上。`condition` は閉集合。`executed_from`/`executed_to` は質問セットを実行した期間（ISO 8601・オフセット必須・半開区間 `[from, to)`）。
    `cost_usd` は任意（有限・非負。違反は定型メッセージの 422）。`run_id`（任意）は冪等キーで、同じ値で再送しても2行目を作らない。
    """
    rounds: StrictInt = Field(ge=0)
    condition: Literal["main", "depth2-quick", "depth2-standard", "depth2-deep", "depth2-max"]
    executed_from: StrictStr = Field(min_length=1, max_length=64)
    executed_to: StrictStr = Field(min_length=1, max_length=64)
    correct: StrictInt = Field(default=0, ge=0)
    wrong_assertion: StrictInt = Field(default=0, ge=0)
    missing: StrictInt = Field(default=0, ge=0)
    regressed: StrictInt = Field(default=0, ge=0)
    unrated: StrictInt = Field(default=0, ge=0)
    cost_usd: float | None = Field(default=None)
    run_id: StrictStr | None = Field(default=None, min_length=1, max_length=200)


class AdminUsageQualityRunAck(BaseModel):
    ok: bool = True
    # `run_id` 重複で新規行を作らなかったときは False
    inserted: bool = True


class UsageToolCallRole(BaseModel):
    calls: int
    found: int
    ms: int
    errors: int
    truncated: int


class UsageToolCallRow(UsageToolCallRole):
    """道具ごとの累計（`by_role` は parent/child/undetermined の内訳）。"""
    tool: str
    by_role: dict[str, UsageToolCallRole]


class UsageToolCalls(BaseModel):
    """道具の呼び出しの累計（記録のあるターンだけ・過去のターンは含まない）。"""
    turns: int
    missing: int
    tools: list[UsageToolCallRow]
    nudged_turns: int = 0
    nudged_then_used: int = 0
    no_tool_use_turns: int = 0
    opened_docs: int = 0
    opened_unknown_turns: int = 0


class UsageImpact(BaseModel):
    """影響一覧のあるターンだけの件数（行の名前・パスは持たない）。"""
    traced_turns: int = 0
    untraced_turns: int = 0
    candidate: int = 0
    inspected: int = 0
    used: int = 0
    unmapped: int = 0
    more: int = 0
    hidden: int = 0


class AdminUsageStatsResponse(BaseModel):
    """利用統計（GET /admin/usage/stats）。"""
    users: list[UsageUserRow]
    totals: UsageTotals
    daily: list[UsageDailyPoint]
    period: UsagePeriod
    zero_hit: UsageZeroHit
    worlds: list[UsageWorldRow]
    providers: list[UsageProviderRow]
    heatmap: list[UsageHeatmapCell]
    retention: UsageRetention
    downloads: UsageDownloads
    tokens: UsageTokens
    conversation_turns: UsageConversationTurns
    resume_rate: float | None
    stop_kinds: list[UsageStopKindRow]
    stopped_turns: int
    completions: list[UsageCompletionRow]
    response_time: UsageResponseTime
    conversations_top: list[UsageConversationRow]
    limits: UsageLimits
    tool_calls: UsageToolCalls = Field(default_factory=lambda: UsageToolCalls(turns=0, missing=0, tools=[]))
    impact: UsageImpact = Field(default_factory=UsageImpact)
    rounds: UsageRounds
    quality_runs: UsageQualityRuns
