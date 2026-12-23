"""道具の文脈（依頼ごとの設定と、プロセス寿命で数えていた状態）。`sherpa/mcp_server.py` の道具はここから読む。
設計: docs/design/codex.md「MCP の道具」

- 設定は `environ`（キーは道具のサーバーの環境変数と同じ名前）から読む。窓口は鍵から作った dict を渡して道具を呼ぶ。調べ用の入口（`mcp_server.serve`）は `os.environ` の既定の文脈を使う。
- 状態（質問カードの回数・記録の書き込み失敗の印・呼び出し記録の書き手・検索ヒットの点数と順位・取り込み後の走査の結果・グラフの続きの世代・外側の切り詰めの印・今の呼び出しの事実・同じ呼び出しの記録）は文脈ごとに持つ。文脈どうしで共有しない。
- 画像として開いたページの記録（`view_record`）だけは、窓口が同じ鍵の文脈どうしで 1 つを共有させる。
"""
from __future__ import annotations

import contextvars
import hashlib
import json
from contextlib import contextmanager
import os
import sys
from collections import OrderedDict
from typing import Mapping

from . import mcp_same_call, mcp_view_record, scope_sel

CALL_LOG_DIR_ENV = "SHERPA_MCP_CALL_LOG_DIR"
CHECK_PAID_ENV = "SHERPA_MCP_CHECK_PAID"
CHECK_EMBED_ENV = "SHERPA_MCP_CHECK_EMBED"
PERSONAL_TOOLSET = "personal"

_TRUE_WORDS = ("1", "true", "yes", "on")


class CheckEmbeddingBlocked(Exception):
    """確認を許可された接続先と道具の埋め込み設定が合わない。"""


def check_embed_id(ec: dict) -> str:
    """接続先とモデルの一致を照合する。認証情報や接続先そのものは道具の文脈に渡さない。"""
    from . import llm
    endpoint = ec.get("url")
    if ec["provider"] == "openai":
        endpoint = llm.openai_url("embeddings", system_settings=ec.get("system_settings", {}))
    data = json.dumps([ec["provider"], ec["model"], endpoint])
    return hashlib.sha256(data.encode()).hexdigest()


class McpContext:
    def __init__(self, environ: Mapping[str, str] | None = None):
        self.environ = os.environ if environ is None else environ
        self.ask_state = {"count": 0}
        self.call_log_writer = None
        self.call_log_write_failed_once = False
        self.log_id: int | None = None  # 呼び出し記録の proc。None は調べ用の入口（プロセス番号）
        self.hit_scores: list = []
        self.hit_ranks: list = []
        self.read_version: tuple[int, ...] | None = None  # 平文の読取前後で一致した原本の版。応答と記録には出さない
        self.after_ingest_walks: dict = {}
        self.page_tokens: "OrderedDict[str, tuple[str, float]]" = OrderedDict()
        self.run_tool_hook = None  # 道具の本体を別の所（プロセスのプール）で動かす窓口が差す。None は同じプロセスで動かす
        self.queue_wait_sec = 0.0  # 窓口で、文脈の順番と待ち行列を待った秒数（道具の期限に含める）
        self.call_started: tuple[float, float] | None = None  # 窓口が先に道具を動かしたときの呼び出しの始まり（壁時計・monotonic）
        self.outer_clipped = False  # 今の呼び出しの結果を窓口の外側の切り詰めが切ったか（呼び出しの記録だけが使う）
        self.call_facts: dict = {}  # 今の呼び出しの事実（呼び出しの記録の行の `facts`）
        self.view_record = mcp_view_record.ViewRecord()  # 画像として開いたページの記録。窓口は鍵ごとの 1 つに差し替える
        self.same_calls = mcp_same_call.SameCalls()  # 同じ呼び出しへの短い返しの記録（文脈ごと・本文は持たない）

    def get(self, name: str, default: str = "") -> str:
        return self.environ.get(name, default)

    def int_override(self, name: str) -> int | None:
        """正の整数の設定値。未設定・数値でない・0 以下は None。"""
        raw = self.get(name).strip()
        try:
            v = int(raw) if raw else 0
        except ValueError:
            return None
        return v if v > 0 else None

    def int_or_none(self, name: str) -> int | None:
        raw = self.get(name).strip()
        try:
            return int(raw) if raw else None
        except ValueError:
            return None

    @property
    def world(self) -> str:
        return self.get("SHERPA_MCP_WORLD", "v1")

    @property
    def scope(self):
        if self.get("SHERPA_MCP_SCOPE_ALL") == "1":  # 全体は明示の印だけ。無指定・空は未選択（共有資料を見ない）
            return scope_sel.ALL
        return [s.strip() for s in self.get("SHERPA_MCP_SCOPE").split("\n") if s.strip()]

    @property
    def layer(self):
        return self.get("SHERPA_MCP_LAYER") or None

    @property
    def toolset(self) -> str:
        v = self.get("SHERPA_MCP_TOOLSET").strip().lower()
        return v if v in ("plain", "plan", PERSONAL_TOOLSET) else "full"

    @property
    def ask_disabled(self) -> bool:
        return self.get("SHERPA_MCP_ASK_DISABLED").strip().lower() in _TRUE_WORDS

    @property
    def coverage_no_query(self) -> bool:
        return self.get("SHERPA_MCP_COVERAGE_NO_QUERY") == "1"

    @property
    def call_log_dir(self) -> str | None:
        return self.get(CALL_LOG_DIR_ENV).strip() or None

    @property
    def turn_id(self) -> str:
        return self.get("SHERPA_MCP_TURN_ID")

    @property
    def conversation_id(self) -> str:
        return self.get("SHERPA_MCP_CONVERSATION_ID")

    def warn_once(self, flag: str, message: str) -> None:
        """書込失敗の warning を文脈ごとに 1 回だけ stderr へ出す（`flag` は `*_write_failed_once` の属性名）。"""
        if not getattr(self, flag):
            setattr(self, flag, True)
            print(message, file=sys.stderr)


_current: contextvars.ContextVar[McpContext | None] = contextvars.ContextVar("sherpa_mcp_context", default=None)
DEFAULT = McpContext()


def is_check() -> bool:
    """今の呼び出しが管理者の動作確認か（回答の調査ではない）。"""
    return bool(current().get(CHECK_PAID_ENV))


def current() -> McpContext:
    """いま処理している依頼の文脈。`use` の外では調べ用の入口の既定の文脈。"""
    return _current.get() or DEFAULT


@contextmanager
def use(ctx: McpContext):
    """HTTP の窓口と検索プロセスで同じターンの公開先を使う。"""
    tok = _current.set(ctx)
    try:
        if ctx.get("SHERPA_MCP_PUBLICATION"):
            from .publication import binding
            with binding.restore_env():
                yield ctx
        else:
            yield ctx
    finally:
        _current.reset(tok)
