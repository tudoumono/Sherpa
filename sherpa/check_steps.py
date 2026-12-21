"""動作確認の実行ごとに、実測した段階と到達しなかった段階を分けて残す。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from . import model_diagnostics

_current = ContextVar("check_steps", default=None)


def step(label, status, detail):
    return {"label": label, "status": status, "detail": detail}


@dataclass
class _Trace:
    pending: list[str] = field(default_factory=list)
    done: list[dict] = field(default_factory=list)
    extra: list[dict] = field(default_factory=list)

    def finish(self, row):
        status, reason = row["status"], row.get("reason")
        if self.pending:
            label = self.pending.pop(0)
            detail = reason or ("確認できました。" if status == "ok" else "結果を取得できませんでした。")
            if label == "AI の応答" and status == "ng":
                code = model_diagnostics.identify(reason)
                if code in {"auth", "denied", "deployment", "path", "request", "service", "proxy"}:
                    self.done.append(step("通信経路", "ok", "経路上で HTTP 応答を受信しました。"))
                    label = {"auth": "認証", "denied": "利用権限", "deployment": "デプロイの確認",
                             "proxy": "プロキシ認証"}.get(code, "API の応答")
                elif code in {"dns", "refused", "network", "tls"}:
                    label = "ネットワーク接続"
            self.done.append(step(label, status, detail))
            self.done.extend(step(name, "skipped", "前の段階で停止したため未実施です。") for name in self.pending)
        elif status != "ok" and not any(s["status"] != "ok" for s in self.extra):
            self.done.append(step("確認の終了", status, reason or "結果を取得できませんでした。"))
        if self.done or self.extra:
            row["stages"] = self.done + self.extra


@contextmanager
def capture(row):
    trace = _Trace()
    token = _current.set(trace)
    try:
        yield
    finally:
        _current.reset(token)
    trace.finish(row)


def begin(*labels):
    if trace := _current.get():
        trace.pending = list(labels)


def advance(detail):
    trace = _current.get()
    if trace and trace.pending:
        trace.done.append(step(trace.pending.pop(0), "ok", detail))


def record(label, status, detail):
    if trace := _current.get():
        if trace.pending and trace.pending[0] == label:
            trace.done.append(step(trace.pending.pop(0), status, detail))
            return
        if label in trace.pending:
            trace.pending.remove(label)
        trace.extra.append(step(label, status, detail))


class InvalidList(ValueError):
    """HTTP 応答を受信したが一覧として扱えなかった。"""


def model_list(error=None, *, received=False):
    """一覧の確認では、プロキシなどからの HTTP 応答とモデルの利用可否を区別する。"""
    from urllib.error import HTTPError
    from .connectivity_base import classify

    stages = [step("接続設定", "ok", "接続先を決定しました。")]
    http = isinstance(error, HTTPError)
    if error and not (received or http or isinstance(error, InvalidList)):
        stages.append(step("接続と応答", "ng", classify(error) + "。接続先と通信経路を確認してください。"))
        stages.append(step("モデル一覧", "skipped", "応答を確認できなかったため未実施です。"))
        return stages
    stages.append(step("通信経路", "ok", "HTTP 応答を受信しました。"))
    if http:
        stages.append(step("一覧の要求", "ng", f"HTTP {error.code}。モデル一覧を要求できませんでした。"))
        stages.append(step("一覧の検証", "skipped", "一覧を取得できなかったため未実施です。"))
    elif error:
        stages.append(step("一覧の検証", "ng", "モデル一覧の形式やサイズを確認してください。"))
    else:
        stages.append(step("一覧の検証", "ok", "モデル一覧を読み取れました。個々のモデルの応答は未確認です。"))
    return stages
