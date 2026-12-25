"""資料フォルダ管理・範囲の応答の型。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


# ===== 資料フォルダ管理（sherpa/routers/world_admin/） =====

class PublicWorld(BaseModel):
    """公開用の資料フォルダ情報。"""
    world_id: str
    label: str | None
    root_path: str | None
    storage_mode: str | None


class WorldsListResponse(BaseModel):
    """資料フォルダ一覧（GET /worlds）。"""
    worlds: list[PublicWorld]
    registration_embedding: dict[str, str | None] | None = None


class WorldOptionsResponse(BaseModel):
    """資料フォルダの選択肢（GET /world-options）。"""
    worlds: list[str]
    labels: dict[str, str]


class FsEntry(BaseModel):
    name: str
    path: str


class FsListResponse(BaseModel):
    """フォルダ一覧（GET /fs/list）。"""
    path: str
    parent: str | None
    entries: list[FsEntry]
    incomplete: bool = False


# ---- GET /ingest/preview ----
# response_model は付与しない（`documents[].provenance` が条件付きキーのため。TypeAdapter 契約のみ）

class IngestPreviewDocument(BaseModel):
    name: str
    doctype: str | None
    branch: str | None
    analyzer: str | None
    top_scope: str | None
    phase: str | None
    category: str | None
    folder: str
    state: str
    label: str
    reason: str | None
    provenance: dict[str, Any] | None = None


class IngestPreviewEntity(BaseModel):
    name: str
    label: str
    status: str
    value: Any
    top_scope: str | None
    phase: str | None
    path: str | None
    analyzer: str | None = None


class IngestPreviewRelation(BaseModel):
    type: str
    src: str
    dst: str
    src_label: str
    dst_label: str
    status: str
    doc: str


class IngestPreviewCounts(BaseModel):
    """件数。グラフを組み立てないとき（`graph_note` あり）は取り込みの記録から出し、記録が無いもの・内訳は None（不明）。"""
    entities: int | None
    relations: int | None
    deprecated: int | None
    hidden: int | None
    documents: int


class IngestPreviewResponse(BaseModel):
    """取り込みのプレビュー（GET /ingest/preview）。response_model は付与しない（条件付きキーのため）。
    要素・関係・警告は常に空（`GET /ingest/preview/graph` が返す）。`documents_note` は一覧を出せない理由、`folders_partial` はフォルダの走査が期限で止まったこと。"""
    world: str
    label: str | None
    counts: IngestPreviewCounts
    documents: list[IngestPreviewDocument]
    issues: list[Any]
    entities: list[IngestPreviewEntity]
    relations: list[IngestPreviewRelation]
    graph_note: str | None = None
    documents_note: str | None = None
    folders_partial: bool = False
    path_rules: list[dict[str, Any]] | None = None


class IngestPreviewGraphResponse(BaseModel):
    """資料フォルダのグラフ（GET /ingest/preview/graph）。response_model は付与しない（`GET /ingest/preview` と同じ）。"""
    world: str
    counts: IngestPreviewCounts
    entities: list[IngestPreviewEntity]
    relations: list[IngestPreviewRelation]
    issues: list[Any]
    graph_note: str | None = None


class IngestBlockedDoc(BaseModel):
    """`last_run_blocked` の要素（対象ファイルが特定できる blocked flag の doc/reason）。"""
    doc: str
    reason: str


class IngestNotice(BaseModel):
    """`ingest_notices` の要素。取り込みで黙って落とした・粗くしたものの種類（`code`）と件数（`count`）。`count` は数えられない種類では 1。"""
    code: str
    count: int


class IngestActionAvailability(BaseModel):
    """取り込み画面の操作可否。`reason` は操作できないときに画面へそのまま出す平文。"""
    allowed: bool
    reason: str | None = None


class IngestCompletedCounts(BaseModel):
    """最後に最後まで終わった取り込みに対応する件数の集計。`as_of` 時点の値であり、現在値ではない。"""
    as_of: str
    scanned: int
    indexed: int
    office_failed: int


class RunProgress(BaseModel):
    """実行中 run の逐次進捗。`stage_label` は内部段キー（`stage`）に対応する利用者向けの平文。`done`/`total` はファイル単位の進捗（件数を持たない段では両方 `None`）。
    `step`〜`step_started_at` は段の中の「小さな段」（動いているときだけ）。`step_done`/`step_total` はその段の件数（数えられない段では `None`）。
    `updated_at` は小さな段が動いている間、一定の間隔で進む。"""
    stage: str
    stage_label: str
    done: int | None
    total: int | None
    updated_at: str
    rel: str | None = None   # 1 ファイルの再変換の実行中だけ、その資料の rel
    step: str | None = None
    step_label: str | None = None
    step_done: int | None = None
    step_total: int | None = None
    step_started_at: str | None = None


class IngestSummaryFields(BaseModel):
    """資料フォルダの取り込み状況（スキャン結果のキャッシュ＋グラフ/ES 件数・最終実行状態）。

    `scanned`〜`unreadable` は sync 完走時と `POST /worlds/{wid}/recount` のときだけ更新されるキャッシュで、このエンドポイント自身はフォルダを歩かない。
    `counts_as_of` はそのキャッシュの記録時刻（`None`＝件数未確認）。`sensitive_excluded`/`unreachable_as_text`/`unreachable_as_text_by_ext`/
    `unreachable_by_reason`（`"encoding_undetermined"`/`"binary"`）/`encoding_partial_count`（一部が化けている件数）も同じキャッシュ由来。
    `failed_files`/`partial_extraction_suspected`/`stage_summary` は最新 run の由来（無ければ `None`）。
    `failure_reason_catalog`/`partial_extraction_advice` は閉じた理由語彙の平文辞書。
    `walk_skipped`＝木の走査で辿らなかったものの件数（`symlink`/`unreadable_dir`/`unreadable_file`/`outside_root`・集計キャッシュ由来）。
    `ingest_notices`＝黙って落とした・粗くしたものの `{code, count}`（走査・関係グラフ・全文索引の各段から導出・名前は持たない。無ければ空）。
    `last_run_warnings`/`last_run_blocked` は flags を打ち切って導出したもの（`last_run_flags_total`=打切り前の総数・`last_run_flags_truncated`=打切りの有無）。
    `last_run_id`/`running_progress` は最新 run の id と実行中進捗（実行中でなければ `running_progress` は `None`）。
    `last_completed_at` は最新の正常終了 run の時刻、`last_completed_counts` は別途記録された集計時点の件数。
    `last_failure_retrying`＝直前の失敗の知らせを、今の取り込みの実行中も出し続けている間だけ true（今の run が正常終了すると消える）。
    `actions` は背景受付と同じ queued/extracting 条件から返す操作可否で、画面は独自判定しない。
    """
    scanned: int
    indexed: int
    by_doctype: dict[str, int]
    office_md: int
    skipped_office: int
    office_failed: int
    skipped_other: int
    skipped_ext: dict[str, int]
    analyzer_declined: int
    analyzer_declined_as_document: int
    unreadable: int
    sensitive_excluded: int
    unreachable_as_text: int
    unreachable_as_text_by_ext: dict[str, int]
    unreachable_by_reason: dict[str, int]
    encoding_partial_count: int
    walk_skipped: dict[str, int] = {}
    ingest_notices: list[IngestNotice] = []
    counts_as_of: str | None
    graph_nodes: int
    graph_edges: int
    es_chunks: int | None
    es_state: Literal["ok", "reflecting", "failed", "unavailable", "unknown"]
    es_error: str | None
    es_index_kept: bool | None
    last_run_id: int | None
    last_run_status: str | None
    last_run_warnings: list[str]
    last_run_interrupted: bool = False
    last_run_blocked: list[IngestBlockedDoc]
    last_run_flags_total: int
    last_run_flags_truncated: bool
    last_completed_at: str | None
    last_completed_counts: IngestCompletedCounts | None
    last_failure_message: str | None
    last_failure_retrying: bool = False
    ingest_active: bool
    actions: dict[str, IngestActionAvailability]
    failed_files: dict[str, Any] | None
    partial_extraction_suspected: dict[str, Any] | None
    stage_summary: dict[str, Any] | None
    running_progress: RunProgress | None
    failure_reason_catalog: dict[str, dict[str, str]]
    partial_extraction_advice: str


class OcrRemaining(BaseModel):
    """資料フォルダの OCR の残り（`GET /worlds/{wid}/status` の `ocr_remaining`）。数字と状態だけで、文言は画面が組む。
    `counted`＝false は数えられなかった（ほかの欄は既定値）。`shown`＝false は段を出さない（OCR が切で、一度も使っていない資料フォルダ）。
    `scan_pages`/`embedded_images`＝種類ごとのまだ読む残り。`done`＝読み終えた件数。`failed`＝読めなかった件数（失敗・試す回数を使い切った）。
    `counting`＝展開の回が数えている途中。`workers`＝動いている OCR のワーカーの本数。
    `seconds_per_item`＝この機械の最近の実績の 1 枚の平均秒（実績が `min_samples` 枚に届かなければ None）。
    `eta_seconds`＝残りの件数 × 1 枚の平均秒 ÷ ワーカーの本数（OCR が切・ワーカーが 0 本・平均が無いときは None）。
    """
    counted: bool
    shown: bool = False
    enabled: bool = False
    scan_pages: int = 0
    embedded_images: int = 0
    done: int = 0
    failed: int = 0
    counting: bool = False
    workers: int = 0
    samples: int = 0
    min_samples: int = 0
    seconds_per_item: float | None = None
    eta_seconds: float | None = None


class WorldStatusResponse(IngestSummaryFields):
    """資料フォルダの状況（GET /worlds/{wid}/status）。取り込み状況の全キーをフラットに展開する。`last_synced_at` は文字列。"""
    ok: bool
    source_reachable: bool
    world_id: str
    label: str | None
    root_path: str | None
    last_synced_at: str | None
    resolve_settings_pending: bool   # 資料の探し方の設定が、最後に作ったグラフにまだ反映されていない（「更新」で取り込み直す）
    ocr_remaining: OcrRemaining


class WorldDiffResponse(BaseModel):
    """差分プレビュー（POST /worlds/diff）。全キー常時存在。"""
    ok: bool
    registered: bool
    world_id: str | None
    label: str | None
    root_path: str
    added: list[str]
    removed: list[str]
    changed: list[str]
    total: int
    indexed: int


class WorldIngestAcceptedResponse(BaseModel):
    """取り込み操作の受付結果（POST /worlds・POST /worlds/{wid}/refresh・POST /worlds/{wid}/reconvert・DELETE /worlds/{wid}・POST /worlds/{wid}/rebind・POST /ingest/rerun。HTTP 202）。

    本体処理は背景で継続し、この応答は「受け付けた」ことだけを示す。`run_id` は受付時点で必ず判明している（非 null）。
    `joined=True` は多重クリック制御（操作種別＋正規化 payload の一致）により新規実行せず既存 run へ合流した場合（不一致なら 409）。
    進捗・結果は `GET /worlds/{wid}/status` で確認する（削除成功後は 404）。
    """
    ok: bool
    world_id: str
    run_id: int
    joined: bool
    note: str


class WorldRecountResponse(IngestSummaryFields):
    """件数の数え直し（POST /worlds/{wid}/recount）。資料を明示的に数えて記録を更新し、取り込み状況をフラットに展開して返す（同期）。"""
    ok: bool
    world_id: str


# ===== 範囲（sherpa/routers/impact.py::scopes） =====

class ScopeItem(BaseModel):
    path: str
    label: str
    depth: int
    count: int


class ScopesResponse(BaseModel):
    """範囲セレクタ用のフォルダ木（GET /scopes）。"""
    world: str
    label: str | None
    scopes: list[ScopeItem]


class GraphCheckStage(BaseModel):
    label: str
    status: str
    detail: str


class GraphRebuildRequest(BaseModel):
    current_id: str
    request_id: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")


class GraphRebuildResponse(BaseModel):
    request_id: str | None = None
    status: Literal["idle", "queued", "running", "completed", "failed", "incomplete"]
    message: str
    rebuilt: bool = False
    nodes: int | None = None
    edges: int | None = None
    stages: list[GraphCheckStage] = []


class SourceRecheckRequest(BaseModel):
    token: str


class SourceRecheckResponse(BaseModel):
    status: Literal["idle", "queued", "running", "completed", "failed", "incomplete"]
    token: str
    slot: str | None = None
    root_path: str | None = None
    rule_count: int | None = None
    message: str
    verified: bool = False
    files: int | None = None
    stages: list[GraphCheckStage] = []
