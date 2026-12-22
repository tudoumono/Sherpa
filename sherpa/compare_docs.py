"""`compare_documents` ツール本体: 2文書の RAG 正本（`.rag.md`）を突き合わせる素朴な決定的 diff。

レコード同定・業務キー対応付け・要約は行わない。対応文書が曖昧なときは候補一覧を返すだけで、確認は会話側が行う。
パス封じ込め（doc_id 検証→resolve+is_relative_to→字面パスと resolve() の一致で symlink 検知）は `worlds.rag_md_path` が行う。
"""
from __future__ import annotations

import contextvars
import difflib
import re
from pathlib import Path

from . import corpus_docs, doc_ledger, doc_reach, documents, layer as layer_mod, original_listing, path_rules, period_compare, scope as scope_mod, scope_infer, text_encoding, worlds
from .env_int import env_int
from .ingest import text_kind
from .ingest.rag_render import base


# rag.md 1件あたりの読み取り上限（バイト）。`agentic_search._READ_AROUND_FILE_CAP_BYTES` と同じ env 名・既定値
_RAG_MD_READ_CAP_BYTES = env_int("SHERPA_READ_AROUND_FILE_CAP_BYTES", 64 * 1024 * 1024, 65536, 64 * 1024 * 1024)

# 対応文書候補列挙（basename 類似度）の上限件数
_CANDIDATES_MAX = 10

# `rag_render.finalize._markdown` の固定ヘッダ書式（機械的な行一致だけで読み取る）
_HEADER_SHA_RE = re.compile(r"^原本SHA-256:\s*(\S+)")
_HEADER_PROFILE_RE = re.compile(r"^変換プロファイル:\s*(\S+)\s*/\s*(\S+)\s*$")
_HEADER_SCAN_LINES = 20  # ヘッダの走査上限


def _doc_exists(doc_id: str, world: str) -> bool:
    """doc_id が world 内に文書として実在するか（`status_document_reachable` の `True` 確定だけを実在とする＝fail-closed）。
    軽量テキスト枠の第2段も内容を読んで判定する（`allow_content_sniff=True`）。"""
    if text_kind.is_sensitive_doc_id(doc_id) or documents.resolve(doc_id, world, strict=True) is None:
        return False
    verdict = corpus_docs.status_document_reachable(doc_id, world, allow_content_sniff=True)
    if verdict is None:
        raise OSError
    return verdict


# 伏せた後の本文は同じだが元の本文は違うときの注記（差分は空のまま）
_REDACTED_ONLY_NOTICE = "秘密を伏せた範囲だけに違いがあるため差分には出していない"


def _read_raw_capped(path: Path, cap_bytes: int) -> tuple[bytes | None, bool]:
    """`path` を `cap_bytes` まで読んだバイト列と、上限を超えたか。読み取り失敗時は `(None, False)`。"""
    try:
        with path.open("rb") as f:
            data = f.read(cap_bytes + 1)
    except OSError:
        return None, False
    truncated = len(data) > cap_bytes
    return (data[:cap_bytes] if truncated else data), truncated


def _read_capped(path: Path, cap_bytes: int) -> tuple[str | None, bool]:
    """`path` を `cap_bytes` まで読む。戻り `(text, truncated)`。読み取り失敗時は `(None, False)`。

    cap を超えた側は冒頭 cap 分だけで比較し、呼び出し元が `notices[]` に積む。
    """
    data, truncated = _read_raw_capped(path, cap_bytes)
    if data is None:
        return None, False
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        text = data.decode("utf-8", errors="ignore")
    return text, truncated


def _parse_header(text: str) -> dict:
    """rag.md 冒頭ヘッダから SHA-256／変換プロファイル／`RAG_RENDERER_VERSION` を読み取る。"""
    sha256 = None
    parser_profile = None
    renderer_version = None
    for line in text.splitlines()[:_HEADER_SCAN_LINES]:
        if sha256 is None:
            m = _HEADER_SHA_RE.match(line)
            if m:
                sha256 = m.group(1)
                continue
        if renderer_version is None:
            m = _HEADER_PROFILE_RE.match(line)
            if m:
                parser_profile, renderer_version = m.group(1), m.group(2)
    return {"sha256": sha256, "parser_profile": parser_profile, "renderer_version": renderer_version}


def _generation_and_suffix(doc_id: str) -> tuple[str, str]:
    """rel_path の第1セグメント（世代＝トップフォルダ）とそれ以降。"""
    if "/" not in doc_id:
        return doc_id, ""
    gen, suffix = doc_id.split("/", 1)
    return gen, suffix


# `compare` の間だけ入る管理者の除外。完全一致・曖昧な候補・読む直前のすべてが `_in_scope` を通るので、ここで拒否する
_RULES: contextvars.ContextVar = contextvars.ContextVar("compare_docs_path_rules", default=path_rules.EMPTY)


def _in_scope(doc_id: str, scope_paths) -> bool:
    if _RULES.get().excluded(doc_id):
        return False
    return scope_mod.in_scope(doc_id, scope_paths)


# `compare` の間だけ入る会話のターンの層（docs／code／both）。読む doc_id はすべて `_in_layer` を通す
_LAYER: contextvars.ContextVar = contextvars.ContextVar("compare_docs_layer", default="both")


def _in_layer(doc_id: str, world: str) -> bool:
    """doc_id がターンの層に入るか（層を絞っていなければ常に真）。判定はほかの読み取りの道具と同じ `doc_reach.in_layer_confirmed`。"""
    layer = _LAYER.get()
    return layer == "both" or doc_reach.in_layer_confirmed(doc_id, world, layer)


def _basename_candidates(world: str, source_doc_id: str, target_generation: str, scope_paths,
                         deadline: float | None) -> tuple[list, int]:
    """厳密一致が0件のときの対応文書候補の列挙（`difflib.get_close_matches` による basename 類似度・順位付けはしない）。
    戻り `(候補（先頭 `_CANDIDATES_MAX` 件）, 類似の閾値を超えた候補の総数)`。"""
    rows = doc_ledger.listing_documents(
        world, deadline=deadline if deadline is not None else scope_infer.user_op_deadline()).rows
    names = []
    for r in rows:
        rel = r.get("name")
        if not rel or "/" not in rel:
            continue
        if rel.split("/", 1)[0] != target_generation:
            continue
        if not _in_scope(rel, scope_paths):
            continue
        names.append(rel)
    if not names:
        return [], 0
    source_base = Path(source_doc_id).name
    basenames = [Path(n).name for n in names]
    close_all = difflib.get_close_matches(source_base, basenames, n=len(basenames), cutoff=0.4)
    matches = {name: [] for name in close_all}
    out = []
    for rel in names:
        name = Path(rel).name
        if name in matches and _in_layer(rel, world):
            matches[name].append(rel)
    total = 0
    for group in matches.values():
        total += len(group)
        out.extend(group[:_CANDIDATES_MAX - len(out)])
    return out, total


def _discover(world: str, source_doc_id: str, target_generation: str, scope_paths,
             deadline: float | None) -> tuple[str | None, list, int]:
    """明示ペア以外の対応文書の同定。戻り `(right_doc_id|None, candidates, candidates_total)`。

    世代を除いた相対 suffix の完全一致（0件か1件）を、構築した候補パスの実在確認で判定し、無ければ basename 類似度の候補列挙へ倒す。
    設計: docs/design/scope.md「同一性＝パス」
    """
    _gen, suffix = _generation_and_suffix(source_doc_id)
    candidate_id = f"{target_generation}/{suffix}" if suffix else target_generation
    if _in_scope(candidate_id, scope_paths) and _in_layer(candidate_id, world) and _doc_exists(candidate_id, world):
        return candidate_id, [], 0
    candidates, total = _basename_candidates(world, source_doc_id, target_generation, scope_paths, deadline)
    return None, candidates, total


def compare(world: str, args: dict, *, scope_paths, deadline: float | None = None, layer=None) -> dict:
    """管理者の除外（`path_rules`）と会話のターンの層（`layer`）を当てた `_compare`。"""
    token = _RULES.set(path_rules.rules_for(world))
    layer_token = _LAYER.set(layer_mod.normalize_layer(layer))
    try:
        return _compare(world, args, scope_paths=scope_paths, deadline=deadline)
    finally:
        _LAYER.reset(layer_token)
        _RULES.reset(token)


def _compare(world: str, args: dict, *, scope_paths, deadline: float | None = None) -> dict:
    """`compare_documents` ツール本体（決定的・LLM 呼び出しなし）。

    引数は明示ペア（`left_doc_id`+`right_doc_id`・最優先）か世代発見（`source_doc_id`+`target_generation`）か期の比べ（`path`＋任意の `against_periods`）。
    `scope_paths` で範囲外の doc_id、`compare` が入れた層の外の doc_id は拒否する。`deadline` は台帳が無いときの走査（`doc_ledger.listing_documents`）へ転送する。

    戻り値の `status`: `"comparable"`（`diff`/`notices`/`compare_conditions`）／`"needs_disambiguation"`（`candidates[]`）／
    `"unsupported"`（片側以上に `.rag.md` が無い）／`"period_state"`（期の比べで中身を読まずに返す状態）。引数不備・範囲外は `{"error": ...}`。
    """
    args = args or {}
    left_doc_id = str(args.get("left_doc_id") or "").strip()
    right_doc_id = str(args.get("right_doc_id") or "").strip()
    source_doc_id = str(args.get("source_doc_id") or "").strip()
    target_generation = str(args.get("target_generation") or "").strip()
    path = str(args.get("path") or "").strip()

    if path and not (left_doc_id and right_doc_id) and not (source_doc_id and target_generation):
        return _compare_period(world, path, args.get("against_periods"), scope_paths=scope_paths, deadline=deadline)
    if left_doc_id and right_doc_id:
        pass  # 明示ペア最優先（発見処理を経由しない）
    elif source_doc_id and target_generation:
        if not _in_scope(source_doc_id, scope_paths) or not _in_layer(source_doc_id, world):
            return {"error": "指定 doc_id は対象範囲外です"}
        try:
            with original_listing.observe() as walk:
                resolved, candidates, candidates_total = _discover(
                    world, source_doc_id, target_generation, scope_paths, deadline)
        except original_listing.RootUnavailable as exc:
            return exc.result()
        except scope_infer.ScopeWalkDeadlineExceeded:
            raise
        except Exception:
            return {"error": "比較する相手の検索に失敗しました。候補の有無は未確認です。",
                    "error_code": "candidate_search_failed"}
        if resolved is None:
            out = {"status": "needs_disambiguation", "source_doc_id": source_doc_id,
                   "target_generation": target_generation, "candidates": candidates}
            walk.annotate(out)
            if candidates_total > len(candidates):
                out["candidates_total"] = candidates_total  # 候補は先頭だけ・類似の候補はほかにもある
                out["truncated"] = True
            return out
        left_doc_id, right_doc_id = source_doc_id, resolved
    else:
        return {"error": "left_doc_id+right_doc_id か source_doc_id+target_generation のどちらかを指定してください"}

    if not _in_scope(left_doc_id, scope_paths) or not _in_scope(right_doc_id, scope_paths):
        return {"error": "指定 doc_id は対象範囲外です"}
    if not _in_layer(left_doc_id, world) or not _in_layer(right_doc_id, world):
        return {"error": "指定 doc_id は対象範囲外です"}

    return _compare_text(world, left_doc_id, right_doc_id, scope_paths, deadline)


def _compare_text(world, left_doc_id, right_doc_id, scope_paths, deadline):
    left_path = worlds.rag_md_path(world, left_doc_id)
    right_path = worlds.rag_md_path(world, right_doc_id)
    left_text, left_trunc = _read_capped(left_path, _RAG_MD_READ_CAP_BYTES) if left_path else (None, False)
    right_text, right_trunc = _read_capped(right_path, _RAG_MD_READ_CAP_BYTES) if right_path else (None, False)
    notices = []
    if not left_text or not right_text:
        from .parts.read.kb_tools import direct_text
        pair, failure = direct_text.original_pair(world, (left_doc_id, right_doc_id), scope_paths, deadline)
        if failure:
            if left_path and right_path and "error_code" not in failure:
                failure = {"error_code": "read_io_failed", "reason": "変換済みの本文を読み取れませんでした。"}
            return {"status": "unsupported", "left_doc_id": left_doc_id, "right_doc_id": right_doc_id, **failure}
        left_text, right_text = pair
        if "[REDACTED]" in left_text or "[REDACTED]" in right_text:
            notices.append("伏せ字にした部分の一致は確認できません。")
        left_meta, right_meta = {}, {}
        left_trunc = right_trunc = False
        notices.append("両方の原本から読み取れた文字だけを比較しました。画像や書式の違いは確認していません。")
    else:
        left_meta = _parse_header(left_text)
        right_meta = _parse_header(right_text)

    if left_trunc:
        notices.append(f"{left_doc_id} の RAG 正本が大きすぎるため冒頭のみで比較した")
    if right_trunc:
        notices.append(f"{right_doc_id} の RAG 正本が大きすぎるため冒頭のみで比較した")
    for doc_id, meta in ((left_doc_id, left_meta), (right_doc_id, right_meta)):
        rv = meta.get("renderer_version")
        # 停止せず注記だけ添えて実施する（機械的に検出できた事実のみ）
        if rv and rv != base.RAG_RENDERER_VERSION:
            gen, _suffix = _generation_and_suffix(doc_id)
            notices.append(f"片側({gen})の表現バージョンが古い({rv})")

    # 守ること: 差分を取る前に両方の本文を伏せる（行の数は保つ）。差分の行に後から伏せ字をかけると、行頭の +・- で鍵の本文を取りこぼす
    from .parts.read.kb_tools import base as kb_base
    left_red, right_red = kb_base._redact_keep_lines(left_text), kb_base._redact_keep_lines(right_text)
    if left_red == right_red and left_text != right_text:
        notices.append(_REDACTED_ONLY_NOTICE)
    left_text, right_text = left_red, right_red
    diff_lines = list(difflib.unified_diff(
        left_text.splitlines(), right_text.splitlines(),
        fromfile=left_doc_id, tofile=right_doc_id, lineterm=""))

    return {
        "status": "comparable",
        "diff": "\n".join(diff_lines),
        "notices": notices,
        "compare_conditions": {
            "left": {"doc_id": left_doc_id, "sha256": left_meta.get("sha256"),
                    "renderer_version": left_meta.get("renderer_version")},
            "right": {"doc_id": right_doc_id, "sha256": right_meta.get("sha256"),
                     "renderer_version": right_meta.get("renderer_version")},
        },
    }


_PERIOD_REASONS = {
    period_compare.NOT_IN_PERIOD: "期の中のファイルではないため、期で相手を決められない（left_doc_id／right_doc_id で指定する）",
    period_compare.NOT_FOUND: "比べる原本が台帳に無い",
    period_compare.NO_EARLIER: "最も古い期のファイルで、前の時点が無い",
    period_compare.PARENT_UNDETERMINED: "親の期が決まらないため相手を決めない（against_periods で期の名前 2 つを渡す）",
    period_compare.UNKNOWN_PERIOD: "期の名前（path の期か against_periods）が、このファイルの置き場の期に無い",
}
_INHERITED_NOTICE = "前の期から引き継いだ版を使った。その期までの削除・改名は確かめていない"
_ORDER_NOTICE = "親の期を名前の順で決めた（変更一覧では確かめていない）"
_ABSENT_NOTICE = "比べる相手の時点にだけあり、基準の時点に無い。削除は確かめていない"
_DELETED_NOTICE = "基準の時点までの変更一覧に削除の行がある（置いていないだけのファイルは削除にしない）"
_LATEST_NOTICE = ("path の期は最新の時点ではない。最新の時点（{latest}）とその直前（{prev}）の比べの状態を latest_compare に添えた"
                  "（中身の差分は against_periods で呼び直す）")


def _period_side(side, hidden: bool = False) -> dict | None:
    if side is None:
        return None
    out = {"period": side.period}
    if not hidden:
        out.update({"doc_id": side.rel, "basis": side.basis, "chain": side.chain})
    return out


def _period_notices(cp) -> list:
    notices: list = []
    sides = [s for s in (cp.before, cp.after) if s is not None]
    if any(s.rel and s.basis == period_compare.overlay.INHERITED for s in sides):
        notices.append(_INHERITED_NOTICE)
    if any(s.chain == period_compare.overlay.ORDER for s in sides):
        notices.append(_ORDER_NOTICE)
    if cp.state == period_compare.UNDECLARED_ABSENT:
        notices.append(_ABSENT_NOTICE)
    if cp.state == period_compare.DELETED:
        notices.append(_DELETED_NOTICE)
    return notices


def _compare_period(world: str, path: str, against, *, scope_paths, deadline: float | None) -> dict:
    """期の比べ: path の期の時点とその前の時点（against_periods があればその 2 つの時点）を比べる。
    期を省き、path の期が最新の時点でなければ、最新の時点とその直前の比べを `latest_compare` に添える。
    設計: docs/proposals/2026-12-17-差分保存の重ね合わせ方式.md「7.5 比べ（R3）」
    """
    if not _in_scope(path, scope_paths):
        return {"error": "指定 doc_id は対象範囲外です"}
    try:
        loaded = period_compare.load(world)
    except period_compare.PeriodUnavailable:
        return {"error": "資料台帳または原本を確認できず、期の比較は未実施です。",
                "error_code": "period_unavailable"}
    result = _compare_period_at(world, path, against, loaded, scope_paths=scope_paths, deadline=deadline)
    if against is not None or "error" in result or loaded is None:
        return result
    pair = period_compare.latest_pair(loaded.ps, path)
    if pair is None:
        return result
    latest = _compare_period_at(world, path, list(pair), loaded, scope_paths=scope_paths, deadline=deadline,
                                state_only=True)
    latest = {**latest, "against_periods": list(pair)}
    notice = _LATEST_NOTICE.format(prev=pair[0], latest=pair[1])
    return {**result, "latest_compare": latest, "notices": list(result.get("notices") or []) + [notice]}


def _compare_period_at(world, path, against, loaded, *, scope_paths, deadline, state_only=False) -> dict:
    """期の比べの 1 組: 対応表で path の相手を決め、ソースは原本の行の差分、文書は MD の比べを返す（決定的・LLM 呼び出しなし）。
    path は台帳に無くてもよい（その期に置いていないファイルは、その期の時点で有効な版を使う）。
    ① 引数と path の範囲・秘匿を確かめる ② 相手を決める ③ 相手の除外・秘匿・範囲を確かめる ④ 状態を決める ⑤ 中身を比べる。
    守ること: 除外に当たる相手は名前を出さない。範囲の外の相手は読まずに期の名前と件数だけ。秘匿は中身を出さない。
    台帳にある path はターンの層の外なら断る（台帳に無い path は、比べる相手の原本で層を確かめる）。
    """
    if against is not None:
        if (not isinstance(against, (list, tuple)) or len(against) != 2
                or not all(isinstance(x, str) and x.strip() for x in against)):
            return {"error": "against_periods は期の名前 2 つ（比べる相手の期・基準の期）で指定してください"}
        against = (against[0].strip(), against[1].strip())
    if not _in_layer(path, world) and (loaded is None or path in loaded.rels):
        return {"error": "指定 doc_id は対象範囲外です"}
    if text_kind.is_sensitive_doc_id(path):
        return {"status": "period_state", "path": path, "state": None, "withheld": "sensitive",
                "reason": "秘匿のファイルのため中身を返さない"}
    if loaded is None:
        return {"status": "unsupported", "path": path, "reason": "この資料フォルダでは期を見分けていません。"}
    # 守ること: 削除の行は、書いた変更一覧が除外・範囲の外・秘匿なら使わない
    deleted = period_compare.usable_deleted(
        loaded.deleted, lambda src: _in_scope(src, scope_paths) and not text_kind.is_sensitive_doc_id(src))
    cp = period_compare.counterpart(loaded.ps, loaded.rels, path, against, cache=loaded.maps, deleted=deleted)
    if cp.reason:
        out = {"status": "unsupported", "path": path, "reason": _PERIOD_REASONS.get(cp.reason, cp.reason),
               "reason_code": cp.reason}
        if cp.before is not None and cp.after is not None:
            out["periods"] = [cp.before.period, cp.after.period]
        return out
    sides = cp.rels()
    if any(_RULES.get().excluded(rel) for rel in sides):
        return {"status": "period_state", "path": path, "state": None, "withheld": "excluded",
                "reason": "比べる相手は読めない設定です"}
    if any(text_kind.is_sensitive_doc_id(rel) for rel in sides):
        return {"status": "period_state", "path": path, "state": None, "withheld": "sensitive",
                "reason": "秘匿のファイルのため中身を返さない"}
    hidden = [rel for rel in sides if not scope_mod.in_scope(rel, scope_paths)]
    if hidden:
        info = {"state": None,
                "before": _period_side(cp.before, cp.before is not None and cp.before.rel in hidden),
                "after": _period_side(cp.after, cp.after is not None and cp.after.rel in hidden)}
        return {"status": "period_state", "path": path, "state": None, "withheld": "out_of_scope",
                "out_of_scope": {"periods": sorted({loaded.ps.period_of(rel) for rel in hidden}), "count": len(hidden)},
                "period_compare": info}
    if any(not _in_layer(rel, world) for rel in sides):
        return {"status": "period_state", "path": path, "state": None, "withheld": "out_of_layer",
                "reason": "比べる相手がこの会話の対象（資料／ソース）の外のため読まない"}
    digest = period_compare.file_digest(world)
    cp = period_compare.settle(cp, digest)
    info = {"state": cp.state, "before": _period_side(cp.before), "after": _period_side(cp.after)}
    notices = _period_notices(cp)
    if cp.state is None:
        return {"status": "unsupported", "path": path, "reason": "原本の読み取りに失敗しました",
                "error_code": "read_io_failed", "period_compare": info}
    if cp.state != period_compare.CHANGED:
        return {"status": "period_state", "path": path, "state": cp.state, "notices": notices, "period_compare": info}
    if state_only:
        return {"status": "period_state", "path": path, "state": cp.state, "notices": notices,
                "period_compare": info, "diff_omitted": True}
    left, right = cp.before.rel, cp.after.rel
    from .original_read import DIRECT_FORMATS
    if (all(Path(rel).suffix.lower() in DIRECT_FORMATS for rel in (left, right))
            or (worlds.rag_md_path(world, left) and worlds.rag_md_path(world, right))):
        result = _compare_text(world, left, right, scope_paths, deadline)
    else:
        result = _source_diff(world, left, right, digest)
    result = {**result, "path": path, "state": cp.state, "period_compare": info}
    if notices:
        result["notices"] = list(result.get("notices") or []) + notices
    return result


def _source_readable(rel: str, world: str) -> bool:
    """原本を本文として読めるか（Office・画像でなく、原本の読み取りと同じ `classify_document` の確定判定を満たす）。"""
    from .parts.read.kb_tools import base as kb_base
    ext = Path(rel).suffix.lower()
    if ext in kb_base._OFFICE_MD:
        return False
    p = doc_ledger.original_path(rel, world)
    if p is None:
        return False
    verdict = corpus_docs.classify_document(
        rel, ext, lambda p=p, size=4096: corpus_docs._read_head(p, size),
        text_quality=lambda p=p: corpus_docs._text_quality_for(p))
    return corpus_docs._classify_verdict_reachable(verdict)


def _source_diff(world: str, left: str, right: str, digest) -> dict:
    """MD の無いソースの原本 2 つの行の unified diff。原本は `doc_ledger.original_path` の安全な解決で開き、上限までだけ読む。"""
    for rel in (left, right):
        if not _source_readable(rel, world):
            return {"status": "unsupported", "left_doc_id": left, "right_doc_id": right,
                    "reason": "テキストとして読めない原本のため、行の差分を取らない"}
    texts, notices, truncated = [], [], False
    for rel in (left, right):
        p = doc_ledger.original_path(rel, world)
        raw, cut = _read_raw_capped(p, _RAG_MD_READ_CAP_BYTES) if p is not None else (None, False)
        if raw is None:
            return {"status": "unsupported", "left_doc_id": left, "right_doc_id": right,
                    "reason": "原本の読み取りに失敗しました", "error_code": "read_io_failed"}
        if cut:
            truncated = True
            notices.append(f"{rel} の原本が大きすぎるため冒頭のみで比較した")
        texts.append(text_encoding.decode(raw, text_encoding.detect_bytes(raw, complete=not cut)))
    # 守ること: 差分を取る前に両方の本文を伏せる（行の数は保つ）
    from .parts.read.kb_tools import base as kb_base
    left_red, right_red = kb_base._redact_keep_lines(texts[0]), kb_base._redact_keep_lines(texts[1])
    if left_red == right_red and texts[0] != texts[1]:
        notices.append(_REDACTED_ONLY_NOTICE)
    diff_lines = list(difflib.unified_diff(
        left_red.splitlines(), right_red.splitlines(), fromfile=left, tofile=right, lineterm=""))
    out = {
        "status": "comparable",
        "diff": "\n".join(diff_lines),
        "notices": notices,
        "compare_conditions": {"left": {"doc_id": left, "sha256": digest(left)},
                               "right": {"doc_id": right, "sha256": digest(right)}},
    }
    if truncated:
        out["truncated"] = True
    return out
