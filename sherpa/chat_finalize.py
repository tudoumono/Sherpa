"""回答の仕上げ（経路・終了理由・0 件の案内・縮退と取り込み途中の注記・所要時間の内訳）。
設計: docs/design/chat.md「1ターンの流れ」
"""
from __future__ import annotations

import logging

from . import agentic_search, answer_kinds, answer_shape, app_version, path_rules, store
from . import stop_kind as stop_kind_mod
from . import tools_pref as tools_pref_mod

_log = logging.getLogger("sherpa")

# 経路チップ：レンズ→使った経路（専門用語を出さない）。
_ROUTE_PATH = {name: list(path) for name, path in answer_kinds.table("route_path").items()}


# 出典 0 件時の案内: 「絞られている軸だけ」を範囲→探す対象の順で 1 つの案内にまとめる（既に最も緩い設定の軸は含めない）。
_NO_RESULTS_EVEN_AT_LOOSEST_HEADLINE = "範囲・種類を変えても見つかりませんでした（確証なし）。"
# Codex 構成では本文を捨てず、出典が無いことだけを冒頭に前置する。
_CODEX_NO_SOURCES_NOTICE = "確認できた出典はありません（内容は未確認です）。"


def _no_genuine_results(env: dict) -> bool:
    """出典 0 件で、かつ通常の検索結果 envelope か。
    AI 未接続・busy・下調べ設定不正・下調べ失敗・層を強制できない構成・Neo4j 安全弁（timeout/緊急天井）などの honest failure は `data: {}`（空 dict）で返る。通常の検索結果（0 件含む）は検索の返り値を `data` に積む非空 dict になる。
    「出典 0 件」だけを見ると明示エラーにも再検索案内が付くため、`data` が空でないことも確認する。
    """
    return not env.get("sources") and bool(env.get("data"))


def _retry_hints(env: dict) -> list:
    """`env["sources"]`（共有 KB 出典）が 0 件かつ範囲/探す対象/検索経路が絞られているときの再検索案内。呼び出し前に `_no_genuine_results(env)` を確認する（`_finalize`）。表示順は範囲→探す対象→検索経路。
    - 層（探す対象）は `layer_applied`（このレンズで層フィルタが実効したか）が真のときだけ含める（impact/troubleshoot は層を適用しない）。
    """
    sm = env.get("scope") or {}
    hints = []
    if sm.get("source") == "explicit":  # フォルダを選んで絞っている（全体を選んでいる・何も選ばないときは出さない）
        hints.append({"kind": "scope", "label": "範囲を全体に広げる", "action": {"scope_all": True}})
    layer = sm.get("layer")
    if sm.get("layer_applied") and layer in ("docs", "code"):  # 探す対象が限定・かつこのレンズで実効
        label = "コードも含めて探す（今は資料のみ）" if layer == "docs" else "資料も含めて探す（今はコードのみ）"
        hints.append({"kind": "layer", "label": label, "action": {"layer": "both"}})
    tools = sm.get("tools")  # 検索経路トグルが非既定のときだけ
    if tools and not tools_pref_mod.is_default(tools):
        hints.append({"kind": "tools", "label": "OFF にした検索を戻す",
                      "action": {"tools": dict(tools_pref_mod.DEFAULT_TOOLS_PREF)}})
    return hints


def _is_budget_exhausted(env: dict) -> bool:
    """`providers/base.py::_agentic_run` が調査予算到達（turns_exhausted/budget_exceeded/tools_per_turn_exceeded）で既に固定 headline を据えているターンか。
    予算切れは「恒久的に見つからない」とは別の状態のため、真なら `_finalize` の「見つからない」断定で headline を上書きしない。
    `task_id == "main"`（`stop_kind_mod.is_main_task` と共有する述語）に限定する。ハイブリッド（`"sub:{profile_id}"`）は provider 側のガードが固定 headline を据えないため、従来どおり 0 件時の断定文言を適用する。
    """
    packet = (env.get("data") or {}).get("evidence_packet") or {}
    return (stop_kind_mod.is_main_task(packet)
           and packet.get("stop_reason") in agentic_search._BUDGET_EXHAUSTED_STOP_REASONS)


def _is_codex_stopped_early(env: dict) -> bool:
    """Codex CLI が正常終了したのに、自動継続を尽くしてもなお agent_message が作業宣言だけで終わったターンか（`providers/codex/provider.py::_run_authoring` が立てる `env["codex_stopped_early"]`）。
    `_is_budget_exhausted` と同型のガードで、`evidence_packet.stop_reason` の語彙は流用せず独立したフラグにする。真なら `_finalize` の断定文言で headline を上書きしない。
    """
    return bool(env.get("codex_stopped_early"))


# グラフ縮退（Codex 本体の世代不一致検知）の閉じたコード → `answer.limits` の bool 項目（利用統計「打ち切りの内訳」）。
_GRAPH_DEGRADED_LIMIT_FIELD = {
    agentic_search.GRAPH_REINGEST_ERROR_CODE: "graph_reingest_required",
    "graph_unavailable": "backend_unavailable_graph",
}


def _apply_graph_degraded(env: dict) -> None:
    """`env["graph_degraded"]`（閉じたコード・本文なし）を利用者向けの冒頭告知と統計フラグへ変換する。
    グラフを使わず grep／原本直読で調べ切ったターンは固定文言で終端していないため、回答本体は残し、冒頭に「なぜグラフを使っていないか」の 1 文だけを足す。反復ツール検索（`providers/base.py::_agentic_run`）は配信時に自分で前置するため、このキーを載せない。
    """
    code = env.pop("graph_degraded", None)
    notice = agentic_search.graph_degraded_notice(code)
    if not notice:
        return
    answer_shape.add_notice(env, "graph_degraded", notice)
    field = _GRAPH_DEGRADED_LIMIT_FIELD.get(code)
    if field:
        env["limits"] = {**(env.get("limits") or {}), field: True}


_INGEST_INCOMPLETE_NOTICES = {
    "whole": "この資料フォルダは取り込みが途中で止まっているため、検索の一部が古い内容のままの可能性があります。",
    "doc": "この資料フォルダは取り込みが途中で止まっているため、一部の資料が古いままの可能性があります。",
}
_INGEST_STATE_TIMEOUT = 1.5   # 取り込みの状態を読む接続・文の上限（秒）


def _apply_ingest_incomplete(env: dict) -> None:
    """調べた資料フォルダの取り込みが途中で止まっていれば、古い内容が混ざりうる旨の注記を足す。
    資料参照オフ・資料フォルダなし、および読み取りの失敗では足さない（失敗は警告にして回答は返す）。
    設計: docs/design/chat.md「回答の形」
    """
    scope = env.get("scope") or {}
    world = scope.get("world")
    if not world or scope.get("source") == "off":
        return
    try:
        state = store.unfinished_state(world, connect_timeout=_INGEST_STATE_TIMEOUT,
                                       statement_timeout_ms=int(_INGEST_STATE_TIMEOUT * 1000))
    except Exception:
        _log.warning("取り込みの状態を読めませんでした（注記なしで回答を返す）: world=%s", world, exc_info=True)
        return
    if state in _INGEST_INCOMPLETE_NOTICES:
        answer_shape.add_notice(env, "ingest_incomplete", _INGEST_INCOMPLETE_NOTICES[state])


def _finalize(env, decision):
    # `env["data"]["claims"]` はここでは触らない（`data` はそのまま永続化され、共有時の再構築は `shares.py::_safe_claim` が行う）。
    env["lens"] = decision["lens"]
    env["route"] = {"lens": decision["lens"], "reason": decision["reason"],
                    "path": _ROUTE_PATH.get(decision["lens"], [])}
    # 終了理由を閉じた語彙（8 値）へ正規化して `messages.answer.stop_kind` に残す（`stop_kind_mod.resolve`）。`resolve` が None（busy／型を特定できない honest failure）のときは立てず、集計側の `unknown` に落とす。
    env["completion"] = stop_kind_mod.derive_completion(env)
    _stop_kind = stop_kind_mod.resolve(env)
    if _stop_kind is not None:
        env["stop_kind"] = _stop_kind
    _codex_stopped_early = _is_codex_stopped_early(env)
    if _no_genuine_results(env):
        hints = _retry_hints(env)
        if hints:
            env["retry_hints"] = hints
        elif (decision["lens"] in ("qa", "investigate", "author") and not _is_budget_exhausted(env)
              and not _codex_stopped_early):
            # 全軸が既に最も緩い設定（全体・資料＋コード・最大）でなお 0 件のとき、これ以上緩める軸が無いため案内を出す。予算到達・Codex の作業宣言止まりの途中結果、および impact/troubleshoot（headline が十分具体的）は上書きしない。
            _head = answer_shape.body_of(env).strip()
            if _head:
                # 本文があるときは provider を問わず置き換えず、出典なしの注記だけを足す。
                answer_shape.add_notice(env, "no_sources", _CODEX_NO_SOURCES_NOTICE)
            else:
                answer_shape.set_body(env, _NO_RESULTS_EVEN_AT_LOOSEST_HEADLINE)
    # 縮退の告知は 0 件案内（headline の全置換）より後で前置する（先に付けると置換で消える）。
    _apply_graph_degraded(env)
    _apply_ingest_incomplete(env)
    if _codex_stopped_early:
        # 「続きから調べ直せる」案内は、出典 0 件時の案内と同じボタン機構（retry_hints・data-retry-kind）に載せ、0 件案内とは独立に常に追加する。クリック時は kind="resume" 専用分岐（`web/chat.js`）が固定文言を送り、`codex_session_id` の継続に委ねる。
        env.setdefault("retry_hints", []).append(
            {"kind": "resume", "label": "続きを調べる", "action": {"message": "続きを調べて"}})
    _world = (env.get("scope") or {}).get("world")
    if _world:  # 外へ出る境界の最後の網（チャットの回答・Codex ジョブが通る）: 管理者の除外の資料を落とす。設定が無ければ何もしない
        env = path_rules.filter_output(env, _world)
    return answer_shape.seal(env)


def _finalize_activity_phases(answer: dict, duration_ms: int) -> None:
    """`answer["activity"]` の `app_version`／`phases_ms.total`／`phases_ms.post` を保存直前に埋める（全経路共通）。取れない値は 0 や仮の文字列で埋めず、キー自体を置かない。
    - provider が作らなかった経路（API／Ollama・Codex 未起動・clarify）は `{v:1, source:"none", phases_ms:{"total":duration_ms}}`（prepare/agent は 0 埋めしない）。
    - provider が作った経路は `phases_ms` の prepare/agent を保ち、`post` は両方が数値（bool を除く）のときだけ `total - prepare - agent` として足す。`app_version` も取れなければキーを置かない。
    """
    version = app_version.current()
    activity = answer.get("activity")
    if not isinstance(activity, dict):
        activity = {"v": 1, "source": "none", "phases_ms": {"total": duration_ms}}
        if version is not None:
            activity["app_version"] = version
        answer["activity"] = activity
        return

    if version is not None:
        activity["app_version"] = version
    phases = activity.get("phases_ms")
    if not isinstance(phases, dict):
        phases = {}
    phases["total"] = duration_ms
    prepare = phases.get("prepare")
    agent = phases.get("agent")
    if (isinstance(prepare, (int, float)) and not isinstance(prepare, bool)
            and isinstance(agent, (int, float)) and not isinstance(agent, bool)):
        phases["post"] = max(0, duration_ms - prepare - agent)
    activity["phases_ms"] = phases
    answer["activity"] = activity
