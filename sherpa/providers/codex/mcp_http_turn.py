"""Codex の `mcp_servers.sherpa` の組み方（常に動く HTTP の窓口）とターンごとの鍵の扱い。
サンドボックスを使わない経路（`SHERPA_CODEX_SANDBOX=0`）は `-c` の引数で窓口を登録する。
設計: docs/design/codex.md「MCP の道具」
"""
from __future__ import annotations

import http.client
import time
from dataclasses import dataclass
from types import SimpleNamespace

from ...mcp_http import endpoint
from ..base import _log
from . import write_stage
from .mcp import _mcp_env, _toml_str

KEY_ENV = "SHERPA_MCP_HTTP_KEY"   # 守ること: Codex のプロセスの環境変数でだけ鍵を渡す（config.toml・引数・モデルのシェルへ出さない）
PROBE_SEC = 1.0
PROBE_TRIES = 3
PROBE_WAIT_SEC = 0.5
PROBE_LIMIT_SEC = 3.0   # これを過ぎたら確かめ直さない
CLOSE_TIMEOUT_SEC = 30.0
TTL_MARGIN_SEC = 600.0
NO_LIMIT_TTL_SEC = 24 * 3600.0

ATTEMPT_HEADER = "X-Sherpa-Attempt-No"
STATE_HTTP = "http"
STATE_UNREACHABLE = "unreachable"
STATE_DIRECT = "direct_read"   # 窓口を使わず、資料を直接読む形へ切り替えたターン
UNREACHABLE_MESSAGE = "道具のサーバーにつながらなかったため、今回は調べていません。しばらくしてからもう一度お試しください。"

class McpHttpUnreachable(RuntimeError):
    """窓口へつなげなかった（Codex を起動しないでターンを失敗として終える）。"""


class McpPreparationError(McpHttpUnreachable):
    def __init__(self, stage: str):
        self.stage = stage
        super().__init__(f"MCP に接続しましたが、{stage}に失敗しました。")


@dataclass
class HttpTurn:
    """このターンの窓口との関係。`key` は閉じて無効にした後は None。"""
    state: str
    port: int
    key: str | None = None

    @property
    def url(self) -> str:
        return endpoint.mcp_url(self.port)


def _request(port: int, method: str, path: str, headers: dict, timeout: float) -> int:
    """窓口への 1 回の HTTP（プロキシを通さない）。返事の状態コード。つながらなければ OSError。"""
    conn = http.client.HTTPConnection(endpoint.HOST, port, timeout=timeout)
    try:
        conn.request(method, path, headers=headers)
        return conn.getresponse().status
    finally:
        conn.close()


def _reachable(port: int) -> bool:
    """そのポートで窓口が応答するか（別のものが応答していれば偽）。"""
    return endpoint.reachable(port, PROBE_SEC)


def wait_reachable(port: int, stop_event=None) -> bool:
    """窓口が応答するか。届かなければ短い間をおいて確かめ直す（合計数秒以内・停止の操作があればやめる）。"""
    started = time.monotonic()
    for left in range(PROBE_TRIES - 1, -1, -1):
        if _reachable(port):
            return True
        if not left or time.monotonic() - started > PROBE_LIMIT_SEC:
            break
        if stop_event is None:
            time.sleep(PROBE_WAIT_SEC)
        elif stop_event.wait(PROBE_WAIT_SEC):
            break
    return False


def _close_and_revoke(port: int, key: str, tag: str) -> None:
    """窓口へ鍵を閉じさせ（印の行を書き終えて返事が来る）、鍵を無効にする。閉じる口が応答しなくても鍵は無効にする。"""
    try:
        status = _request(port, "POST", endpoint.CLOSE_PATH, {"Authorization": f"Bearer {key}"}, CLOSE_TIMEOUT_SEC)
        if status != 200:
            _log.warning("mcp http close refused: status=%s %s", status, tag)
    except (OSError, http.client.HTTPException) as exc:
        _log.warning("mcp http close failed: %s %s", type(exc).__name__, tag)
    from ...store import mcp_keys
    try:
        mcp_keys.revoke_key(key)
    except Exception as exc:
        mcp_keys.defer_revocation(key)
        _log.warning("mcp key revoke failed: %s %s", type(exc).__name__, tag)
    _retry_revocations(tag)


def _retry_revocations(tag: str) -> None:
    from ...store import mcp_keys
    try:
        mcp_keys.retry_revocations()
    except Exception as exc:
        _log.error("mcp key revoke retry failed: %s %s", type(exc).__name__, tag)


def _issue(menv, st, user_id, world, ttl):
    try:
        deadline = write_stage.arm(st)
    except Exception as exc:
        raise McpPreparationError("制限時間の設定") from exc
    try:
        from ...store import mcp_keys
        context = mcp_keys.context_from_env({**menv, **deadline})
        return mcp_keys.issue_key(context, user_id=user_id, world=world, ttl_sec=ttl)
    except Exception as exc:
        raise McpPreparationError("鍵の発行") from exc


def open_key(menv: dict, *, user_id: str, world: str, ttl_sec: float) -> HttpTurn:
    """窓口が応答すれば、`menv`（道具のサーバーへ渡す env）のうち文脈に入れてよい設定で鍵を作る。
    応答しない・鍵を作れないときは `McpHttpUnreachable`。"""
    turn = HttpTurn(STATE_UNREACHABLE, endpoint.port_from_env())
    if not _reachable(turn.port):
        raise McpHttpUnreachable(UNREACHABLE_MESSAGE)
    st = SimpleNamespace(_wall_clock_limit_s=ttl_sec, _wall_clock_state={"hit": False})
    turn.key = _issue(menv, st, user_id, world, ttl_sec)
    turn.state = STATE_HTTP
    return turn


def close_key(turn: HttpTurn) -> None:
    """`open_key` の鍵を閉じて無効にする。2 回呼んでも 2 回目は何もしない。"""
    if turn.key is not None:
        key, turn.key = turn.key, None
        _close_and_revoke(turn.port, key, "check")


def open_turn(ctx, st) -> HttpTurn:
    """ターンの鍵を作り、Codex のプロセスの環境変数へ置く。
    窓口が応答しない・鍵を作れないときは `McpHttpUnreachable`（作った鍵があれば `finish_turn` が無効にする）。"""
    port = endpoint.port_from_env()
    turn = HttpTurn(STATE_UNREACHABLE, port)
    st._mcp_http = turn
    if not wait_reachable(port, getattr(ctx, "stop_event", None)):
        _log.warning("mcp http window unreachable conv=%s turn=%s", ctx.conversation_id, st.turn_uid)
        raise McpHttpUnreachable(UNREACHABLE_MESSAGE)
    try:
        menv = _mcp_env(ctx.world, st.sp, st._ask_disabled, layer=st._layer, rules=st._rules)
        menv.update(st._mcp_budget_env or {})
        limit = st._wall_clock_limit_s
        ttl = (limit if limit > 0 else NO_LIMIT_TTL_SEC) + TTL_MARGIN_SEC
    except Exception as exc:
        raise McpPreparationError("調査範囲と設定の準備") from exc
    turn.key = _issue(menv, st, st.uid, ctx.world, ttl)
    turn.state = STATE_HTTP
    st.popen_env[KEY_ENV] = turn.key
    return turn


def finish_turn(st) -> None:
    """ターンの終わり: 窓口へ鍵を閉じさせ（印の行を書き終えて返事が来る）、鍵を無効にする。
    閉じる口が応答しなくても鍵は無効にする。呼び出しの記録をまとめる・事実を取り込む前に呼ぶこと。2 回呼んでも 2 回目は何もしない。"""
    turn = st._mcp_http
    if turn is None:
        return
    if turn.key is None:
        _retry_revocations(f"turn={st.turn_uid}")
        return
    key, turn.key = turn.key, None
    if st.popen_env is not None:
        st.popen_env.pop(KEY_ENV, None)
    _close_and_revoke(turn.port, key, f"turn={st.turn_uid}")


def transport_log_suffix(st) -> str:
    """ターンの終わりの道具の呼び出しの要約の行へ足す印。窓口へつなぐ前に終わったターンは空。"""
    turn = st._mcp_http
    return "" if turn is None else f" mcp_transport={turn.state}"


def http_config_args(port: int) -> list[str]:
    """サンドボックスなしの経路で窓口を登録する `-c` の引数（鍵は名前だけ・モデルのシェルの env に鍵を載せない）。"""
    return ["-c", f"mcp_servers.sherpa.url={_toml_str(endpoint.mcp_url(port))}",
            "-c", f"mcp_servers.sherpa.bearer_token_env_var={_toml_str(KEY_ENV)}",
            "-c", 'shell_environment_policy.inherit = "core"',
            "-c", f"shell_environment_policy.exclude = [{_toml_str(KEY_ENV)}]",
            "-c", 'mcp_servers.sherpa.default_tools_approval_mode = "approve"',
            "-c", 'approval_policy = "never"']


def http_server_lines(turn: HttpTurn) -> list[str]:
    return ['', '[mcp_servers.sherpa]', f'url = {_toml_str(turn.url)}',
            f'bearer_token_env_var = {_toml_str(KEY_ENV)}', 'default_tools_approval_mode = "approve"']

