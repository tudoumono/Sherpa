"""派生物の作り直しの 1 回分の状態（設定・数え上げ・失敗の一覧）と、呼び出し側へ返す報告。"""
from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path


def _empty_report() -> dict:
    """作り直しの報告の形（数え上げはすべて 0）。早く終わるときもこの形に `error` を足して返す。"""
    # IRキーは早期 return（overlap/setup 失敗）でも同じ形で返す（レポート契約の一貫性）。
    return {"converted": 0, "content_cache_restored": 0,
            "published_notice_count": 0, "failed": 0, "unsupported": 0,
            "unhandled_failed": 0, "unhandled_failures": [], "by_ext": {},
            "legacy_converted": 0, "legacy_conversion_failures": [], "conversion_failures": [],
            "partial_extraction_suspected": [],
            "document_ir_generated": 0, "document_ir_failed": 0, "document_ir_failures": [],
            "evidence_ir_generated": 0, "evidence_ir_failed": 0, "evidence_ir_failures": [],
            "rag_generated": 0, "rag_failed": 0, "rag_failures": [], "observation_failures": [],
            "office_display_requested": 0, "office_display_applied": 0,
            "office_display_fallback_docs": 0, "office_display_profiles": []}


@dataclass
class _BuildRun:
    """1 回の作り直しの設定（回の最初に 1 回だけ決める値）と数え上げ・失敗の一覧。"""
    wd: Path
    dr: Path
    dr_rag: Path
    dr_ir: Path
    world: str | None
    only: list[tuple[Path, str]] | None
    progress: Callable[[int, int], None] | None
    conversion_started: float = 0.0
    enabled: list = field(default_factory=list)
    conv: set = field(default_factory=set)
    candidate: set = field(default_factory=set)
    legacy_cache: Path | None = None
    conv_cache_root: Path | None = None
    conv_cache_index_rebuild: bool = False
    conv_cache_pipeline_sig: str | None = None
    converted: int = 0
    published_notice_count: int = 0
    failed: int = 0
    unsupported: int = 0
    unhandled_failed: int = 0
    cache_restored: int = 0
    content_cache_restored: int = 0
    legacy_converted: int = 0   # 旧形式（.doc/.xls/.ppt）の前段変換成功数
    actual_conversion_ms: float = 0.0
    cache_restore_ms: float = 0.0
    prefetch_child_ms: float = 0.0
    prefetch_converted: int = 0
    unhandled_failures: list[dict] = field(default_factory=list)
    legacy_conversion_failures: list[dict] = field(default_factory=list)
    conversion_failures: list[dict] = field(default_factory=list)
    partial_extraction_suspected: list[dict] = field(default_factory=list)
    document_ir_generated: int = 0
    document_ir_failed: int = 0
    document_ir_failures: list[dict] = field(default_factory=list)
    evidence_ir_generated: int = 0
    evidence_ir_failed: int = 0
    evidence_ir_failures: list[dict] = field(default_factory=list)
    rag_generated: int = 0
    rag_failed: int = 0
    rag_failures: list[dict] = field(default_factory=list)
    observation_failures: list[dict] = field(default_factory=list)
    office_display_requested: int = 0
    office_display_applied: int = 0
    office_display_fallback_docs: int = 0
    office_display_profiles: dict[str, dict] = field(default_factory=dict)
    by: Counter = field(default_factory=Counter)
    source_failure_notices: set[str] = field(default_factory=set)
    conv_cache_seen_rels: set[str] = field(default_factory=set)   # 剪定用「今回の原本一覧」（成否問わず候補に入った rel）
    walk_complete: bool = False      # 剪定用: 本体とアーカイブの展開先を、読めないもの無しに歩けたか
    # いまの 1 ファイルの変換だけが持つ、サイドカーを書くときに足す来歴（ファイルの先頭で空にする＝書かれなければ捨てる）
    pending_meta: dict = field(default_factory=dict)
    targets: list[tuple[Path, str]] = field(default_factory=list)
    content_hash_memo: dict[str, tuple[tuple | None, str | None]] = field(default_factory=dict)
    # 先読みの計画が済ませた入口ガードの判定（rel → (原本の stat, 判定)）。本体ループは stat が同じときだけ使う
    precheck_memo: dict = field(default_factory=dict)
    candidate_total: int = 0
    processed_candidates: int = 0
    prefetch: object | None = None
    legacy_prefetch: object | None = None

    def report(self) -> dict:
        """呼び出し側へ返す報告（`_empty_report()` の形に、この回の数え上げを入れる）。"""
        rep = _empty_report()
        rep.update(converted=self.converted, content_cache_restored=self.content_cache_restored,
                   published_notice_count=self.published_notice_count,
                   failed=self.failed, unsupported=self.unsupported, unhandled_failed=self.unhandled_failed,
                   unhandled_failures=self.unhandled_failures, by_ext=dict(self.by),
                   legacy_converted=self.legacy_converted,
                   legacy_conversion_failures=self.legacy_conversion_failures,
                   conversion_failures=self.conversion_failures,
                   partial_extraction_suspected=self.partial_extraction_suspected,
                   document_ir_generated=self.document_ir_generated, document_ir_failed=self.document_ir_failed,
                   document_ir_failures=self.document_ir_failures,
                   evidence_ir_generated=self.evidence_ir_generated, evidence_ir_failed=self.evidence_ir_failed,
                   evidence_ir_failures=self.evidence_ir_failures,
                   rag_generated=self.rag_generated, rag_failed=self.rag_failed, rag_failures=self.rag_failures,
                   observation_failures=self.observation_failures,
                   office_display_requested=self.office_display_requested,
                   office_display_applied=self.office_display_applied,
                   office_display_fallback_docs=self.office_display_fallback_docs,
                   office_display_profiles=[self.office_display_profiles[key] for key in sorted(self.office_display_profiles)],
                   candidate_total=self.candidate_total,
                   conversion_metrics={
                       "targeted": self.candidate_total,
                       "completed": self.converted,
                       "actual": max(0, self.converted - self.cache_restored),
                       "cache_restored": self.cache_restored,
                       "by_format": dict(self.by),
                       "wall_ms": round((time.monotonic() - self.conversion_started) * 1000),
                       "actual_cumulative_ms": round(self.actual_conversion_ms),
                       "cache_restore_ms": round(self.cache_restore_ms),
                       "prefetch": {"converted": self.prefetch_converted,
                                    "child_cumulative_ms": round(self.prefetch_child_ms)},
                       "content_cache_restored": {"count": None,
                                                  "unavailable_reason": "content_hash_cache_not_implemented"},
                   })
        return rep


@dataclass
class _FileState:
    """1 ファイルの処理の間だけ使う値（段から段へ渡す値と、変換結果キャッシュへ保存するときに読む値）。"""
    rp: Path
    rel: str
    ext: str
    # この rel の `.md` が今回 human_md（`OoxmlArm`・docx/xlsx）で生成できたら `_current_human_md_sig()` を入れる。
    # マニフェストの `asset_versions.human_md` として書き、レンダラ/抽出器の版だけが変わった時にこの asset だけを選択的に再生成できるようにする。
    human_md_sig_for_rel: str | None = None
    conv_cache_key: str | None = None    # 非None＝この rel はキャッシュ対象（`ext in conv`）
    conv_cache_content_hash: str | None = None
    conv_cache_sig_for_rel: str | None = None
    conv_cache_rep_before: dict | None = None
    done_label: str = "完了"                     # 完了行に出す言葉（キャッシュ復元なら差し替え）
    rel_unhandled: bool = False                 # 想定外の例外で終わったら True
    conv_path: Path | None = None               # アームへ渡す原本（旧形式は変換後の OOXML）
    extra_notes: list = field(default_factory=list)
    legacy_conversion: dict | None = None
    pre: object | None = None                   # 先読みの結果（無ければ None＝この場で計算）
    arm_name: str | None = None
    result: object | None = None
    doc_present: bool = False


def _conv_cache_rep_snapshot(run: _BuildRun) -> dict:
    """このrel処理直前の rep カウンタ・リスト長のスナップショット（キャッシュの差分計算用）。`converted` 自体は含めない。"""
    return {
        "document_ir_generated": run.document_ir_generated,
        "document_ir_failed": run.document_ir_failed,
        "document_ir_failures_len": len(run.document_ir_failures),
        "evidence_ir_generated": run.evidence_ir_generated,
        "evidence_ir_failed": run.evidence_ir_failed,
        "evidence_ir_failures_len": len(run.evidence_ir_failures),
        "rag_generated": run.rag_generated,
        "rag_failed": run.rag_failed,
        "rag_failures_len": len(run.rag_failures),
        "partial_extraction_suspected_len": len(run.partial_extraction_suspected),
        "office_display_requested": run.office_display_requested,
        "office_display_applied": run.office_display_applied,
        "office_display_fallback_docs": run.office_display_fallback_docs,
        "office_display_profiles_keys": list(run.office_display_profiles),
    }


def _conv_cache_rep_delta(run: _BuildRun, before: dict) -> dict:
    """`_conv_cache_rep_snapshot()` からこの rel だけが動かした分の差分（キャッシュへ保存する値）。

    MD 自体は成功したが一部だけ書込失敗した場合のカウンタ増分も運ぶため、`converted` 以外の全カウンタ／リスト／dict の増分を丸ごと運ぶ。
    """
    return {
        "document_ir_generated": run.document_ir_generated - before["document_ir_generated"],
        "document_ir_failed": run.document_ir_failed - before["document_ir_failed"],
        "document_ir_failures": run.document_ir_failures[before["document_ir_failures_len"]:],
        "evidence_ir_generated": run.evidence_ir_generated - before["evidence_ir_generated"],
        "evidence_ir_failed": run.evidence_ir_failed - before["evidence_ir_failed"],
        "evidence_ir_failures": run.evidence_ir_failures[before["evidence_ir_failures_len"]:],
        "rag_generated": run.rag_generated - before["rag_generated"],
        "rag_failed": run.rag_failed - before["rag_failed"],
        "rag_failures": run.rag_failures[before["rag_failures_len"]:],
        "partial_extraction_suspected": run.partial_extraction_suspected[before["partial_extraction_suspected_len"]:],
        "office_display_requested": run.office_display_requested - before["office_display_requested"],
        "office_display_applied": run.office_display_applied - before["office_display_applied"],
        "office_display_fallback_docs": run.office_display_fallback_docs - before["office_display_fallback_docs"],
        "office_display_profiles": {
            k: v for k, v in run.office_display_profiles.items()
            if k not in before["office_display_profiles_keys"]
        },
    }


def _conv_cache_apply_rep_delta(run: _BuildRun, delta: dict) -> None:
    """キャッシュヒット時に保存済み差分を rep カウンタへ再生する（`converted` は呼び出し側が+1する）。"""
    run.document_ir_generated += delta["document_ir_generated"]
    run.document_ir_failed += delta["document_ir_failed"]
    run.document_ir_failures.extend(delta["document_ir_failures"])
    run.evidence_ir_generated += delta["evidence_ir_generated"]
    run.evidence_ir_failed += delta["evidence_ir_failed"]
    run.evidence_ir_failures.extend(delta["evidence_ir_failures"])
    run.rag_generated += delta["rag_generated"]
    run.rag_failed += delta["rag_failed"]
    run.rag_failures.extend(delta["rag_failures"])
    run.partial_extraction_suspected.extend(delta["partial_extraction_suspected"])
    run.office_display_requested += delta["office_display_requested"]
    run.office_display_applied += delta["office_display_applied"]
    run.office_display_fallback_docs += delta["office_display_fallback_docs"]
    run.office_display_profiles.update(delta["office_display_profiles"])


def _conv_cache_rebind_rep_delta(delta: dict, cached_rel: str, rel: str) -> dict:
    """内容一致で共有した集計の文書パスだけをコピー先へ付け替える。"""
    rebound = dict(delta)
    for key in ("document_ir_failures", "evidence_ir_failures", "rag_failures",
                "partial_extraction_suspected"):
        rebound[key] = [
            {**item, "doc": rel} if isinstance(item, dict) and item.get("doc") == cached_rel else item
            for item in delta.get(key, [])
        ]
    return rebound
