"""回答ワーカーの受付ループの応答を確認する。会話や回答の予約は作らない。"""
from __future__ import annotations

import logging
import re
import threading
import time
import uuid

from . import app_version, ops_stop
from .check_steps import step
from .store import worker_diagnostic as relay

_WAIT = 8
_log = logging.getLogger("sherpa")
_reading = threading.Lock()
_PLUGIN_FILES = ("manifest.json", "prompt.md", "schema.json", "columns.json")


def _reply_plugins(key):
    try:
        if not _reading.acquire(blocking=False):
            relay.finish(key, "busy")
            return
        try:
            from . import chat_extensions

            errors = {}
            loaded = chat_extensions.catalog(errors=errors, discover=True)
            result = {
                "revisions": {k: item.revision for k, item in loaded.items()},
                "errors": {k: next((f for f in _PLUGIN_FILES if f in msg), "definition")
                           for k, msg in errors.items()},
            }
        except Exception as exc:
            _log.warning("プラグインの版を確認できません: %s", type(exc).__name__)
            result = "error"
        finally:
            _reading.release()
        relay.finish(key, result)
    except Exception as exc:
        _log.warning("プラグインの照合結果を返せません: %s", type(exc).__name__)


def respond(version):
    try:
        key = relay.reply_to_answer_probe(version)
        if key:
            threading.Thread(target=_reply_plugins, args=(key,), daemon=True, name="plugin-check").start()
    except Exception as exc:
        _log.warning("回答の動作確認への返信に失敗: %s", type(exc).__name__)


def _exchange(key):
    deadline = time.monotonic() + _WAIT
    try:
        version = app_version.current()
        if not version:
            return "version", None
        if not relay.submit(key, "answer", version, _WAIT):
            return "busy", None
        try:
            while time.monotonic() < deadline and not ops_stop.stopping():
                row = relay.read(key)
                if not row:
                    break
                if row["claimed"] and row["result"] is not None:
                    return "ok", row["result"]
                time.sleep(0.25)
            return "timeout", None
        finally:
            relay.clear(key)
    except Exception as exc:
        _log.warning("受付処理の確認不能: %s", type(exc).__name__)
        return "error", None


def plugin_revisions() -> tuple[str, dict[str, str], dict[str, str]]:
    """回答ワーカーの版と読み込み失敗を、固定の区分だけで受け取る。"""
    status, data = _exchange(relay.PLUGIN_PREFIX + uuid.uuid4().hex)
    if status in ("timeout", "busy") or data == "busy":
        return ("busy" if data == "busy" else status), {}, {}
    if status != "ok" or not isinstance(data, dict):
        return "error", {}, {}
    versions, errors = data.get("revisions"), data.get("errors")
    if not isinstance(versions, dict) or not isinstance(errors, dict) or versions.keys() & errors.keys():
        return "error", {}, {}
    for key, revision in versions.items():
        if not re.fullmatch("[a-z][a-z0-9-]{0,31}", key) or not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{64}", revision):
            return "error", {}, {}
    for key, problem in errors.items():
        if key != "（無効な ID）" and not re.fullmatch("[a-z][a-z0-9-]{0,31}", key):
            return "error", {}, {}
        if problem not in (*_PLUGIN_FILES, "definition"):
            return "error", {}, {}
    return "ok", versions, errors


def probe():
    started = time.monotonic()
    stages = []
    key = uuid.uuid4().hex

    def result(label, text, status="incomplete"):
        stages.append(step(label, status, text))
        return {"id": "answer_loop", "status": status, "reason": text, "stages": stages,
                "elapsed_ms": int((time.monotonic() - started) * 1000)}

    status, reply = _exchange(key)
    if status == "version":
        return result("版の確認", "Web アプリの版を取得できません。")
    if status == "busy":
        return result("確認用の依頼", "別の確認が進行中です。")
    if status == "error":
        return result("確認用の記録", "確認用の記録を処理できませんでした。")
    stages.append(step("確認用の依頼", "ok", "今回だけの確認番号を登録しました。"))
    if status == "timeout":
        return result("返事の受信", "同じ版の受付処理から返事を確認できません。稼働状態を確認してください。")
    if reply != key:
        return result("返事の照合", "確認番号が一致しません。", "ng")
    return result("返事の照合", "同じ版の回答ワーカーが受付処理後に確認番号を返しました。AI は呼んでいません。", "ok")
