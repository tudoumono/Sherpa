"""外部への送信の確認: 質問・外部連携の仕事を、その実際の送り先で、通す・止める・Ollama に差し替える。
設計: docs/design/settings.md「外部への送信の確認」
守ること: 設定が読めない・壊れているときは承認待ちとして止める。差し替えた Ollama が使えなくても外部へ切り替えない。
"""
from __future__ import annotations

from . import ollama_transition, send_target
from .store import external_send as es

PASS, HOLD, LOCAL = "pass", "hold", "local"
HELD_MESSAGE = "管理者の確認を待っています。この質問は送っていません"


class ExternalSendHeld(RuntimeError):
    """管理者の確認を待っているため、外部へ送らずに止めた。"""


def state(system_settings: dict | None) -> dict | None:
    """全体設定から確認の状態を読む。設定が無ければ None（確認は要らない）。値が壊れていれば 4 経路とも承認待ち。"""
    s = system_settings or {}
    if es.KEY not in s:
        return None
    value = s[es.KEY]
    return es.normalize(value if value is not None else "broken")


def turn_routes(settings: dict | None, *, personal_only: bool) -> set[str]:
    """質問が当たる経路（簡易回答を選んだ人／AI を選んでいない人／個人ファイルだけの質問）。"""
    raw = (settings or {}).get("agent")
    routes = set()
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        routes.add(es.ROUTE_UNSELECTED)
    elif isinstance(raw, str) and raw.strip().lower() == "simple":
        routes.add(es.ROUTE_SIMPLE)
    if personal_only:
        routes.add(es.ROUTE_PERSONAL_ONLY)
    return routes


def decide(review: dict | None, routes: set[str], target: str | None) -> str:
    """確認の状態・当たる経路・実際の送り先から、通す（PASS）・止める（HOLD）・Ollama に差し替える（LOCAL）を返す。
    簡易回答を選んだ人は送り先が決まらないが、承認待ちの間は止める（AI の選び直しを案内すると、確認を飛ばして外部へ送れてしまう）。
    """
    if review and review.get("state") == es.PENDING and es.ROUTE_SIMPLE in routes & set(review.get("routes") or ()):
        return HOLD
    if review is None or target is None or send_target.is_internal(target):
        return PASS
    if not routes & set(review.get("routes") or ()):
        return PASS
    if review.get("state") == es.APPROVED:
        return PASS
    if review.get("state") == es.LOCAL:
        return LOCAL
    return HOLD


def _apply(settings: dict | None, system_settings: dict | None, routes: set[str], *, user_id=None) -> tuple[dict, str]:
    s = dict(settings or {})
    review = state(system_settings)
    # 簡易回答から自動へ変換した人だけは、移行前の経路が残る間も確認する。
    if review and user_id and es.ROUTE_UNSELECTED in routes and es.ROUTE_SIMPLE in review["routes"]:
        if any(e["user_id"] == user_id and e.get("set") for e in review.get("simple_users", [])):
            review = {**review, "routes": [*review["routes"], es.ROUTE_UNSELECTED]}
    verdict = decide(review, routes, send_target.current(s, system_settings))
    if verdict == LOCAL:
        s["codex_model_provider"] = "ollama"
    return s, verdict


def review_turn(settings: dict | None, system_settings: dict | None, *, personal_only: bool, user_id: str | None = None) -> tuple[dict, str]:
    """チャットの質問の判定。返り値は（その質問に使う設定の写し, 判定）。LOCAL のときだけ写しの接続先を Ollama にする。"""
    if not ollama_transition.permits(settings, system_settings):
        return dict(settings), HOLD
    return _apply(settings, system_settings, turn_routes(settings, personal_only=personal_only), user_id=user_id)


def review_job(settings: dict, system_settings: dict | None) -> dict:
    """外部連携の仕事の判定。止めるときは `ExternalSendHeld`。LOCAL のときは接続先を Ollama にした写しを返す。"""
    s, verdict = _apply(settings, system_settings, {es.ROUTE_JOBS})
    if verdict == HOLD:
        raise ExternalSendHeld(HELD_MESSAGE)
    return s
