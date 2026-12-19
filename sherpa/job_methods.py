"""外部ジョブの調べ方を公開設定から解決し、送信前に同じ割り当てを要求する。"""
from __future__ import annotations

import hashlib

from . import ai_targets, external_send_review, store


class MethodUnavailable(ValueError):
    pass


def _run_settings():
    return {**store.get_system_run_settings(), "agent": "codex"}


def _route(system, token):
    from fastapi import HTTPException

    from . import chat_methods

    try:
        selected, pending = chat_methods.resolve(system, _run_settings(), "user", token, False)
        reviewed = external_send_review.review_job(selected, pending)
        if reviewed["codex_model_provider"] != selected["codex_model_provider"]:
            raise MethodUnavailable
        return selected, pending
    except (HTTPException, external_send_review.ExternalSendHeld, ValueError) as exc:
        raise MethodUnavailable from exc


def _identity(item):
    return hashlib.sha256(item["label"].encode()).hexdigest()


def options(system):
    from . import chat_methods

    try:
        default = ai_targets.codex_target(external_send_review.review_job(_run_settings(), system), system)
    except (external_send_review.ExternalSendHeld, ValueError):
        default = None
    for addr, item in chat_methods._published(system, "user", external=True):
        try:
            _route(system, item["id"])
        except MethodUnavailable:
            continue
        yield {"method_id": _identity(item), "label": item["label"], "description": item["description"],
               "default": bool(default and (default.base or "cloud", default.model) == (addr, item["model"])),
               "revision": item["id"]}


def resolve(system, method_id, revision):
    from . import chat_methods

    for _, item in chat_methods._published(system, "user", external=True):
        if item["id"] == revision and _identity(item) == method_id:
            return _route(system, revision)
    raise MethodUnavailable
