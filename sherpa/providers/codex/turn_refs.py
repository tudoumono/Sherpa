"""回答に挙がった資料と主張を検証し、出典と照合結果を回答に載せる。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import extra_sources
from ... import answer_kinds, citation_marks, investigation_ledger
from ... import layer as layer_mod
from ...answer_shape import add_notice
from ..base import _evidence_gate_note, _verified_sources
from .citations import (MENTION_MAX, MENTION_SCAN_MAX, code_block_lines, extract_doc_tokens, normalize_doc_ref,
                        plausible_doc_tokens, resolve_referenced_docs,
                        resolve_referenced_docs_detail, same_name_ambiguous, scope_name_indexes, screen_by_layer,
                        index_paths, REASON_AMBIGUOUS)
from .call_log import (REFERENCED_DOCS_MAX, found_docs_for_answer,
                       referenced_docs_for_answer)
from . import personal_tools, plan_ledger
from .structured import _INVALID_CLAIMS_NOTE, _apply_codex_evidence_gate, _claims_vs_ledger, verify_reconciliation
from .turn_candidates import _pick_structured_claims, _pick_structured_claims_invalid, _pick_structured_reconciliation


# 「確認できなかった資料」に載せる件数の上限（超えた分は件数だけ）。
_SOURCES_UNVERIFIED_MAX = 20


def _flat_strings(v) -> list[str]:
    """入れ子のリストの中の文字列を順に並べる（「参照した資料:」の行の候補群）。"""
    if isinstance(v, str):
        return [v]
    return [x for item in (v if isinstance(v, (list, tuple)) else []) for x in _flat_strings(item)]


def _is_sensitive_ref(ref: str, world: str) -> bool:
    """資料名の候補が秘匿名の資料を指すか（指す資料が分からなければ候補の名前で判定する）。"""
    from ...ingest import text_kind
    try:
        return text_kind.is_sensitive_doc_id(normalize_doc_ref(ref, world) or ref)
    except ValueError:
        return False


def _verify_listed_docs(listed, seen: set, candidates: list, verified: list, world, sp, layer) -> list:
    """一覧に出た資料のうち参照・精読で扱っていないものだけを確かめ、確かめ済み `verified` に足した一覧を返す（`seen`・`candidates` にも足す）。"""
    new: list[str] = []
    for r in listed:
        if r and r not in seen:
            seen.add(r)
            candidates.append(r)
            new.append(r)
    out = list(verified)
    if new:
        for d in resolve_referenced_docs(new, world, sp, layer)[0]:
            if d not in verified and d not in out:
                out.append(d)
    return out


def _maybe_names(text: str) -> bool:
    """資料の名前やパスが書かれていそうな文か（引用符・かぎ括弧・パスの区切りを含む）。"""
    return bool(text) and any(c in text for c in "`「『/")


@dataclass
class _AnswerRefs:
    """回答の参照の解決の結果（本文・候補・確かめた資料・確かめられなかった資料・本文に名前が出た資料）。"""
    body: str
    ref_candidates: list
    ref_detail: dict
    verified_refs: list
    unverified_refs: list
    sensitive_refs: int
    listed_only_ids: set
    mention_new: list
    mention_unverified: list
    mention_hidden: int
    mention_skipped: int
    layer_out: list
    listed_lines: list  # 回答の「参照した資料:」の欄の行（候補群）だけ。計画書の結論・道具の読みは含めない
    indexes: tuple | None  # （範囲の名前の索引, 層に絞った名前の索引）。作っていなければ None


def _research_author(st, kind) -> bool:
    """調査計画を伴う作成では通常の出典・根拠の検証も使う。"""
    return kind.keeps_files and bool(getattr(getattr(st, "_plan_final", None), "rows", None))


def _resolve_answer_refs(ctx, st, decision, env, sp, _mcp_read_docs, _mcp_listed_docs, mention_max=MENTION_MAX) -> _AnswerRefs:
    """回答の「参照した資料:」・計画書の結論・本文に名前が出る資料を集め、確かめた結果を返す。"""
    # 直読した資料は MCP の結果に載らず env["sources"] に反映されない。回答末尾の「参照した資料:」ブロックを解析し、read 系 MCP ツール引数から拾った doc_id（記載漏れの補完・出現順で後ろに合流）と合わせて機械検証（実在・文書種別・scope・秘匿名除外）を通ったものだけを sources の先頭へ足す（`_gather` 由来の既存 sources は後ろに残す・doc_id 重複は除外）。参照ブロックは本文から外す（本文が空になるときだけ外さない）。
    _body, _listed_lines = personal_tools.take_answer_refs(st, env, st.answer)  # 個人ファイルの行は外し、個人の枠へ
    _ref_candidates: list = list(_listed_lines)
    _ref_layer = layer_mod.effective_layer(ctx.scope_meta, decision["lens"])
    # ① 計画書の結論に書かれた資料を参照の候補に足す。② 本文（参照の欄を除く）に名前が出る資料を拾う（資料参照オンで調査を伴うとき）。
    # 拾うのは、バッククォート・「」・『』で囲まれた名前と、範囲にある資料のパスとそのまま一致するものだけ。
    _name_idx = None
    _scope_idx: dict = {}
    _layer_out: list = []
    _kind = answer_kinds.kind(decision["lens"])
    _want_mentions = bool(ctx.make_sources) and (_kind.cites_sources or _research_author(st, _kind))
    _mention_tokens: list = []
    _conclusion_paths: list = []
    _conc_text = plan_ledger.conclusion_text(st) if _kind.checks_conclusion or _research_author(st, _kind) else ""
    _listed_strs = _flat_strings(_listed_lines)
    _listed_text = "\n".join(_listed_strs)
    _listed_docs = set(_listed_strs) | {d for d in (normalize_doc_ref(x, ctx.world) for x in _listed_strs) if d}
    if _maybe_names(_conc_text) or (_want_mentions and _maybe_names(_body)):
        # パスの照らし合わせは範囲だけで行い（層の外のものは後の層の確かめで分ける）、名前の索引は今回の層に絞る
        _scope_idx, _name_idx = scope_name_indexes(ctx.world, sp, _ref_layer)
        _paths = index_paths(_scope_idx)
        if _want_mentions:
            _mention_tokens = personal_tools.drop_refs(extract_doc_tokens(_body, limit=MENTION_SCAN_MAX, paths=_paths), st)
        # 結論の資料のうち、回答の「参照した資料:」に書かれているものは除く
        _conclusion_paths = [t for t in personal_tools.drop_refs(extract_doc_tokens(_conc_text, limit=MENTION_SCAN_MAX, paths=_paths), st)
                             if t not in _listed_docs and normalize_doc_ref(t, ctx.world) not in _listed_docs]
        _conclusion_paths, _layer_out = screen_by_layer(
            plausible_doc_tokens(_conclusion_paths, _name_idx), ctx.world, _ref_layer)
        _mention_tokens, _mention_layer_out = screen_by_layer(
            plausible_doc_tokens(_mention_tokens, _name_idx), ctx.world, _ref_layer)
        _layer_out += _mention_layer_out
        _ref_candidates += [[[p]] for p in _conclusion_paths]
    _ref_seen: set[str] = set()
    for _r in _mcp_read_docs:
        if _r and _r not in _ref_seen:
            _ref_seen.add(_r)
            _ref_candidates.append(_r)
    # `xlsx_sheets`（シート一覧のみ）の doc_id も参照候補（sources）には合流させる。ただし「参照した資料:」にも書かれておらず本文精読ツール（`_mcp_read_docs`）でも読まれていない doc_id は、根拠ゲート（sources_verified）に数えない。参照ブロック＋本文精読ツールだけで確定する「精読済み」集合を先に確定させ、`xlsx_sheets` を足した後の verified との差分（`_listed_only_ids`）として区別する。
    _ref_detail = personal_tools.drop_shadowed(st, resolve_referenced_docs_detail(
        _ref_candidates, ctx.world, sp, _ref_layer, index=_name_idx))
    _verified_listed, _unverified_refs, _sensitive_refs = (_ref_detail[k] for k in ("verified", "unverified", "hidden"))
    _verified_before_listed = set(_verified_listed)
    _verified_refs = _verify_listed_docs(_mcp_listed_docs, _ref_seen, _ref_candidates, _verified_listed,
                                         ctx.world, sp, _ref_layer)
    _listed_only_ids = set(_verified_refs) - _verified_before_listed
    # 本文に名前が出る資料: 参照に載った資料と同じ名前のものは除き、残りを同じ確かめにかける。通ったもので参照に無いものは「本文で名前が出た資料」として足す（根拠の区分には数えない）。
    _mention_new: list[str] = []
    _mention_unverified: list = []
    _mention_hidden = 0
    _verified_set = set(_verified_refs)
    _layer_out = [r for r in _layer_out if r["path"] not in _verified_set]
    _ref_names = {d.rsplit("/", 1)[-1] for d in _verified_refs}
    # 「参照した資料:」に挙げて確かめられなかった資料も、本文の候補から先に除く（同じ資料を二度数えない）
    _listed_failed = {r.get("path") for r in _unverified_refs if isinstance(r, dict)}
    _mention_tokens = [t for t in _mention_tokens
                       if t not in _verified_set and ("/" in t or t not in _ref_names)
                       and t not in _listed_failed and normalize_doc_ref(t, ctx.world) not in _listed_failed
                       and not (t in _listed_text and _is_sensitive_ref(t, ctx.world))]
    # 確かめるのは先頭の MENTION_MAX 件まで。残りは「確認できなかった資料」の件数に入れる
    _mention_skipped = max(0, len(_mention_tokens) - mention_max)
    _mention_tokens = _mention_tokens[:mention_max]
    # ファイル名だけの候補は、範囲で同じ名前が 2 つ以上あれば（資料フォルダ直下の同名を含む）どれにも当てない
    _same_name = [t for t in _mention_tokens if same_name_ambiguous(t, _scope_idx)]
    _mention_tokens = [t for t in _mention_tokens if t not in _same_name]
    if _mention_tokens:
        _m_detail = personal_tools.drop_shadowed(st, resolve_referenced_docs_detail(
            [[[t]] for t in _mention_tokens], ctx.world, sp, _ref_layer, index=_name_idx))
        _mention_new = [d for d in _m_detail["verified"] if d not in _verified_set]
        _mention_unverified, _mention_hidden = _m_detail["unverified"], _m_detail["hidden"]
    _mention_unverified = list(_mention_unverified) + [{"path": t, "reason": REASON_AMBIGUOUS} for t in _same_name]
    return _AnswerRefs(_body, _ref_candidates, _ref_detail, _verified_refs, _unverified_refs, _sensitive_refs,
                       _listed_only_ids, _mention_new, _mention_unverified, _mention_hidden, _mention_skipped,
                       _layer_out, list(_listed_lines), (_scope_idx, _name_idx) if _name_idx is not None else None)


def _put_refs_to_env(ctx, st, decision, env, sp, refs: _AnswerRefs, guard):
    """確かめた参照から出典・参照した資料・見つかった資料・確認できなかった資料の欄を env へ置き、本文から参照の欄を外す。"""
    _body, _ref_candidates, _ref_detail = refs.body, refs.ref_candidates, refs.ref_detail
    _verified_refs, _unverified_refs, _sensitive_refs = refs.verified_refs, refs.unverified_refs, refs.sensitive_refs
    _listed_only_ids, _mention_new, _mention_unverified = refs.listed_only_ids, refs.mention_new, refs.mention_unverified
    _mention_hidden, _mention_skipped, _layer_out = refs.mention_hidden, refs.mention_skipped, refs.layer_out
    _ref_ids: set = set()
    _ref_sources: list = []
    if _verified_refs and ctx.make_sources:
        _ref_sources, _ = _verified_sources(ctx.make_sources, set(_verified_refs), ctx.world, sp)
        # 参照ブロックの記載順（→ MCP 引数の順）に並べ直し、既存（`_gather` 由来）と重複する資料は先頭側（参照した資料）を残す。
        _order = {d: i for i, d in enumerate(_verified_refs)}
        _ref_sources = sorted(_ref_sources, key=lambda s: _order.get(s.get("doc_id"), len(_order)))
        _ref_ids = {s.get("doc_id") for s in _ref_sources}
    _mention_sources: list = []
    if _mention_new and ctx.make_sources:
        _mention_sources, _ = _verified_sources(ctx.make_sources, set(_mention_new), ctx.world, sp)
        _order = {d: i for i, d in enumerate(_mention_new)}
        _mention_sources = sorted((s for s in _mention_sources if s.get("doc_id") not in _ref_ids),
                                  key=lambda s: _order.get(s.get("doc_id"), len(_order)))
    if _ref_sources or _mention_sources:
        _all_ids = _ref_ids | {s.get("doc_id") for s in _mention_sources}
        env["sources"] = _ref_sources + _mention_sources + [s for s in (env.get("sources") or [])
                                                           if s.get("doc_id") not in _all_ids]
    if _verified_refs and ctx.make_sources:
        # 実際に開いて根拠にした資料＝API 経路の「精読済み」と同じ意味＝出典の 2 区分（根拠／参考）に載せる。`xlsx_sheets` だけで到達した doc_id（`_listed_only_ids`）と、本文で触れただけの資料は除く。
        env["sources_verified"] = sorted(_ref_ids - _listed_only_ids)
    _kind = answer_kinds.kind(decision["lens"])
    # 出典の記録（本文の印と取得の記録の照らし合わせ）。
    if ctx.make_sources and (_kind.cites_sources or _research_author(st, _kind)):
        _cit = citation_marks.for_turn(ctx, st, layer_mod.effective_layer(ctx.scope_meta, decision["lens"]), _body,
                                       refs.listed_lines, _pick_structured_claims(st), known=_ref_detail["mappings"],
                                       indexes=refs.indexes)
        if _cit is not None:
            env["citations"] = _cit
            guard(st, extra_sources.collect, ctx, st, env, sp, decision)
    env["codex_referenced_docs"] = {"listed": len(_ref_candidates), "verified": len(_verified_refs)}
    if _ref_detail["mappings"]:  # 参照行の対応付け（入力・資料 ID・分類）。評価で分類ごとに数える
        env["codex_reference_resolution"] = _ref_detail["mappings"][:_SOURCES_UNVERIFIED_MAX * 5]
    # 新しい形の「参照した資料」（資料ごとの開いた行の範囲）。資料参照がオンの作成以外のターンだけ・0 件でも欄を入れる。本文で触れただけの資料は `mentioned_only` を付けて後ろに足す。
    if ctx.make_sources and (_kind.cites_sources or _research_author(st, _kind)):
        _ref_rows, _ref_more = referenced_docs_for_answer(st, _verified_refs)
        if _mention_new:
            _m_rows, _m_more = referenced_docs_for_answer(st, _mention_new)
            _all_rows = _ref_rows + [{**r, "mentioned_only": True} for r in _m_rows]
            _ref_more += _m_more + max(0, len(_all_rows) - REFERENCED_DOCS_MAX)
            _ref_rows = _all_rows[:REFERENCED_DOCS_MAX]
        env["referenced_docs"] = _ref_rows
        if _ref_more:
            env["referenced_docs_more"] = _ref_more
    # 検索で見つかったが Sherpa の読み取り道具で開かれず「参照した資料」にも無い資料（秘匿の資料名は件数）。
    _found, _found_hidden, _found_more = found_docs_for_answer(st, [_verified_refs, _ref_candidates, _mention_new])
    if _found:
        env["found_docs"] = _found
    if _found_hidden:
        env["found_docs_hidden"] = _found_hidden
    if _found_more:
        env["found_docs_more"] = _found_more
    # 「参照した資料」の行・本文に名前が出た資料のうち検証を通らなかったもの（理由つき・自由な文や解釈できない行だけ件数）。注記は「参照した資料」の行の分だけ数える。
    _unverified_total = len(_unverified_refs) + _sensitive_refs
    _unverified_rows = list(_unverified_refs)
    for _r in personal_tools.drop_unverified(st, _layer_out + _mention_unverified):
        if _r not in _unverified_rows:
            _unverified_rows.append(_r)
    _hidden_total = _sensitive_refs + _mention_hidden
    if _unverified_rows or _hidden_total or _mention_skipped:
        env["sources_unverified"] = _unverified_rows[:_SOURCES_UNVERIFIED_MAX]
        if _hidden_total:
            env["sources_unverified_hidden"] = _hidden_total
        _more = max(0, len(_unverified_rows) - _SOURCES_UNVERIFIED_MAX) + _mention_skipped
        if _more:
            env["sources_unverified_more"] = _more
    if _unverified_total:
        add_notice(env, "sources_unverified",
                   f"回答が出典として挙げた資料のうち {_unverified_total} 件は、確認できなかったため出典に載せていません"
                   "（出典の欄の下の「確認できなかった資料」を参照）"
                   + ("。名前を表示できない資料があります。" if _sensitive_refs else "。"))
    env["headline"] = _body if _body.strip() else st.answer  # 参照の欄は本文から外す（空本文には差し替えない）


_NO_INFERENCE = re.compile(
    r"^ {0,3}(?:[-*・#]+[ \t]*)?(?:\*\*)?推定[ \t：:は]*(?:なし|ありません)(?:\*\*)?[ \t]*(?:[：:]|。?$)")


def _demotion_note(body: str, source: int, ledger: int, documents: int) -> str:
    """主張の本文や識別子を転載せず、推定とした理由別に件数を知らせる。"""
    if not source and not ledger:
        return ""
    note = ""
    if documents:
        note += f"{documents}件は資料だけが根拠で、ソースとの一致は未確認です。"
    if source > documents:
        if documents:
            note += "ほかに、"
        note += f"ソースが根拠に挙がっていない記述が{source - documents}件あります。"
    if ledger:
        note += f"根拠を調査台帳の確認済み項目と照合できなかった記述が{ledger}件あります。"
    lines = body.splitlines()
    if any(not code and _NO_INFERENCE.match(line) for line, code in zip(lines, code_block_lines(lines))):
        note += "本文に「推定なし」とありますが、"
    return note + "該当する記述は推定として扱ってください。"


def _put_claims(ctx, st, decision, env, sp):
    """出力スキーマの主張に根拠種別のゲートと台帳の突き合わせをかけ、env へ置いて注記を足す。"""
    # v2 のときだけ主張配列を持つ（v1 は常に空リスト）。区分と理由コードを envelope にも載せる（共有・監査で消えないよう `sherpa/store/shares.py::_safe_claim` が既知フィールドのみで再構築する）。
    _claims = _pick_structured_claims(st)
    _claims_invalid = _pick_structured_claims_invalid(st)
    # 正当な 0 件（挨拶など）は何も付けない。不正で除かれた主張があったターンは、残りの主張を通常どおり検証し、件数を残して注記する。
    if _claims or _claims_invalid:
        # API 経路と同じ最終ゲートを Codex にも掛ける。確定主張のうち必須の根拠種別を欠くものを推定へ格下げし、ターン単位の不足を headline 冒頭に前置する（本文は書き換えない・作成系は成果物の中身に混ざるため注記を出さない）。
        from .source_notice import evidence_notice, source_observed
        _before_gate = _claims
        _claims, _gate_meta, _gate_missing, _gate_unavailable = _apply_codex_evidence_gate(
            _claims, lens=decision["lens"], world=ctx.world, scope_paths=sp,
            layer=layer_mod.effective_layer(ctx.scope_meta, decision["lens"]),
            personal_read=bool(st._personal.read_rels), source_observed_in_scope=source_observed(st, sp))
        _documents = sum(
            1 for old, new in zip(_before_gate, _claims)
            if old["status"] == "confirmed" and new["status"] == "inferred"
            and old.get("evidence_kinds") and set(old["evidence_kinds"]) <= {"spec_doc", "definition", "log_config"})
        # 台帳突合（claims は台帳からの投影）は根拠種別ゲートの後に適用する（両方の格下げが独立に効く）。
        _claims_ledger_check = {}
        if st._ledger_style == "json":
            _claims, _claims_ledger_check = _claims_vs_ledger(
                _claims,
                investigation_ledger.load_ledger(investigation_ledger.trusted_dir(st)),
                manifest_file_exists=investigation_ledger.manifest_file_exists(st))
        env.setdefault("data", {})["claims"] = _claims
        env["data"]["evidence_gate"] = _gate_meta
        if _claims_invalid:
            env["data"]["claims_invalid"] = _claims_invalid
        if st._investigation_verdict is not None:
            env["investigation"]["claims_check"] = _claims_ledger_check
        _omitted = _claims_ledger_check.get("omitted_items") or []
        _omitted_hidden = _claims_ledger_check.get("omitted_hidden", 0)
        # 形式不正で除いた主張が項目を指していた可能性があるターンは数えない。
        if (_omitted or _omitted_hidden) and not _claims_invalid and st._investigation_verdict is not None:
            env["investigation"]["omitted_items"] = _omitted
            if _omitted_hidden:
                env["investigation"]["omitted_hidden"] = _omitted_hidden
            add_notice(env, "claims_omitted",
                       f"調べたが回答に入っていない項目が {len(_omitted) + _omitted_hidden} 件あります。")
        env["limits"] = {**(env.get("limits") or {}),
                         "claims_unmatched": _claims_ledger_check.get("downgraded", 0) > 0}
        _kind = answer_kinds.kind(decision["lens"])
        if _kind.checks_conclusion or _research_author(st, _kind):
            documents_only = _documents and _documents == _gate_meta["demoted"] and set(_gate_missing) == {"source"}
            _gate_note = "" if documents_only else _evidence_gate_note(_gate_missing, ())
            _gate_note += _demotion_note(
                env["headline"], _gate_meta["demoted"], _claims_ledger_check.get("downgraded", 0), _documents)
            if _gate_meta["demoted"]:
                _gate_note += evidence_notice(st, sp)
            if _claims_invalid:
                _gate_note = _INVALID_CLAIMS_NOTE + _gate_note
            if _gate_note:
                add_notice(env, "evidence_gate", _gate_note)


def _put_reconciliation(ctx, st, env, sp):
    """出力スキーマの照らし合わせの表を env へ置き、注記を足す。"""
    # 設計書とソースの照らし合わせ: 根拠の参照を検証した行だけを表に出す（落とした・未確認に下げた件数は注記で伝える）。
    _recon_rows, _recon_invalid = _pick_structured_reconciliation(st)
    if _recon_rows:
        _recon_rows, _recon_meta = verify_reconciliation(_recon_rows, ctx.world, sp, stop_event=getattr(ctx, "stop_event", None))
        env.setdefault("data", {})["reconciliation"] = _recon_rows
        if _recon_meta["unverified"]:
            add_notice(env, "reconciliation_unverified",
                       f"設計書とソースの照らし合わせのうち {_recon_meta['unverified']} 件は、根拠の資料か、その中の位置を確かめられなかったため「未確認」にしています。")
        if _recon_meta["more"]:
            add_notice(env, "reconciliation_more",
                       f"設計書とソースの照らし合わせは件数が多いため、{_recon_meta['more']} 件を表に出していません。")
    if _recon_invalid:
        add_notice(env, "reconciliation_invalid",
                   f"設計書とソースの照らし合わせのうち {_recon_invalid} 件は形式が不正で、表に出せませんでした。")
