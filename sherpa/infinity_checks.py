"""登録した Infinity のモデルの動作確認。架空の短文だけを送り、選んだ用途を実際の推論で確かめる。
設計: docs/proposals/2026-12-23-AI接続先とモデルの割り当て.md「1. 接続先と通信」

守ること: 送信のたびに登録・許可リスト・その接続先の鍵を DB から読み直す。確認で設定や公開中の索引を変えない。
"""
from __future__ import annotations

import os
import time

from . import check_steps, infinity, infinity_keys, llm_hosts, model_diagnostics, store

KIND = infinity_keys.KIND
TARGET = "infinity_check_target"  # 確認する接続先とモデルを、保存しない設定の写しに添えて渡す鍵
ITEMS = [{"group": "機能別", "id": f"{KIND}.{use}", "label": label, "path": KIND, "may_charge": False,
          "temporary_write": False} for use, label in (
              ("embed", "架空の短文を埋め込み、件数・次元・値を確認"),
              ("rerank", "架空の質問と候補を再ランキングし、候補の番号と点数を確認"))]
_STAGES = ("接続先の確認", "推論の要求", "応答の検証")
_TEXTS = ["架空の倉庫で在庫を数える手順です。", "架空の会議室を予約する手順です。"]
_QUERY = "在庫を数える方法は？"


def require_registered(system, addr):
    """`addr` が登録済みの Infinity の接続先で、許可リストにもあることを確かめる。違えば `SsrfBlocked`。"""
    if ((system.get("ai_registry") or {}).get(addr) or {}).get("kind") != KIND:
        raise llm_hosts.SsrfBlocked("登録済みの Infinity の接続先ではありません")
    llm_hosts.assert_ollama_url_allowed(addr, system_settings=system)


def disabled(use):
    return use == "embed" and bool(os.environ.get("SHERPA_DISABLE_EMBED"))


def run(ids, settings):
    """`settings` は確認を始めたときの設定の写し。結果はこの写しの鍵で確かめたものとして記録される。"""
    target = settings[TARGET]
    mark = infinity_keys.marks(settings).get(target["connection"])
    return [_check(use, mark, **target) for use in ids]


def result_target(connection, model, registered_only=False):
    """結果の行に残す確認の相手。下書きの結果は登録モデルの履歴に混ぜないため、相手を付けない。"""
    return {"target": {"connection": connection, "model": model}} if registered_only else {}


def _registered(system, use, connection, model):
    conn = (system.get("ai_registry") or {}).get(connection) or {}
    return conn.get("kind") == KIND and any(m["name"] == model and m.get(use) for m in conn["models"])


def _check(use, mark, connection, model, registered_only=False):
    """`registered_only` は登録モデルの確認（一括・個別）。登録前の下書きの確認では付けない。"""
    started = time.monotonic()
    row = {"id": use, "host": connection, "route": "直接", "paid": False,
           **result_target(connection, model, registered_only)}
    status, reason, failed, detail = "ok", None, len(_STAGES), None
    try:
        if disabled(use):
            status, reason, failed = "skipped", "埋め込みを使わない設定になっている", 0
        elif (system := fresh_settings()) is None:
            status, reason, failed = "incomplete", "設定を読めなかったため、送信していません", 0
        elif registered_only and not _registered(system, use, connection, model):
            status, reason, failed = "incomplete", "モデルまたは用途の登録が解除されたため、送信していません", 0
        else:
            require_registered(system, connection)
            if infinity_keys.marks(system).get(connection) != mark:
                status, reason, failed = "incomplete", "確認を始めた後に API キーが変更されたため、送信していません", 0
            else:
                row["note"] = f"{model} / {_infer(use, infinity_keys.endpoint(system, connection), model)}"
    except llm_hosts.PreflightRejected as exc:
        status, reason, failed, detail = "ng", model_diagnostics.GUIDE["local"][0], 0, str(exc)
    except infinity.InfinityError as exc:
        failed = 1 if exc.kind in ("http", "redirect", "timeout", "transport") else 2
        status, reason, detail = "ng", _reason(use, exc), str(exc)
    return {**row, "status": status, "reason": reason, "stages": _stages(failed, status, detail or reason),
            "elapsed_ms": int((time.monotonic() - started) * 1000)}


def fresh_settings(**limits):
    """送信の直前に DB から読み直した設定。読めなければ None。`limits` は DB の待ちの上限（`_read_system_settings_fresh` の引数）。"""
    try:
        return store._read_system_settings_fresh(**limits)
    except Exception:  # DB の例外の種類によらず、許可を確かめられなければ送らない
        return None


def _infer(use, endpoint, model):
    if use == "embed":
        vectors = infinity.embed(endpoint, model, _TEXTS, allowed_urls=[endpoint.base_url])
        return f"{len(vectors[0])}次元"
    ranked = infinity.rerank(endpoint, model, _QUERY, _TEXTS, allowed_urls=[endpoint.base_url])
    return f"候補{len(ranked)}件の点数を確認"


def _reason(use, exc):
    """`model_diagnostics` が次の確認点を選べる決まった言葉。分類できない HTTP の応答は通信部品の文言を使う。"""
    if exc.kind in ("http", "redirect"):
        code = model_diagnostics.http_code(exc.status)
        return model_diagnostics.GUIDE[code][0] if code else str(exc)
    code = {"timeout": "timeout", "transport": "network", "model": "answered_model"}.get(
        exc.kind, "vector" if use == "embed" else "rerank")
    return model_diagnostics.GUIDE[code][0]


def _stages(failed, status, detail):
    return [check_steps.step(label, "ok", "確認できました。") if i < failed else
            check_steps.step(label, status, detail) if i == failed else
            check_steps.step(label, "skipped", "前の段階で停止したため未実施です。")
            for i, label in enumerate(_STAGES)]
