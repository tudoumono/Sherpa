"""道具のサーバーの窓口に届かないターンを、道具なしで資料を直接読む形へ切り替える（1 ターン 1 回）。
指示文・AGENTS.md・出力の形は素の Codex（plain）の形を使い、切り替えたことは `st._direct_fallback` に別に持つ。
守ること: 読める範囲（permission profile の deny）は通常のターンと同じ値を使う。道具でしか守れない条件のターンは切り替えない。
設計: docs/design/codex.md「MCP の道具」
"""
from __future__ import annotations

import shutil

from ...answer_shape import add_notice
from ..base import _log, _log_codex
from . import mcp_http_turn, personal_tools, plan_ledger, sandbox, write_stage

PERSONAL_NOTICE = "個人ファイルを読めなかったため、社内資料だけを調べました。"
PERSONAL_PROMPT = "\n\n【個人ファイル（本人のみ・共有不可）】\n今回は個人ファイルを読めない。個人ファイルは確かめられなかったと書く。"

_NOT_RUN = "今回は調べていません。"
PERSONAL_ONLY_MESSAGE = ("検索機能が使えないため、個人ファイルを読めません。" + _NOT_RUN
                         + "しばらくしてからもう一度お試しください。")
UNSUPPORTED_MESSAGE = ("検索機能が使えず、この条件では資料を直接読む調べ方にも切り替えられません。" + _NOT_RUN
                      + "管理者に確認を依頼してください。")
NO_DIRECT_READ_MESSAGE = ("検索機能が使えず、資料を直接読む準備もできませんでした。" + _NOT_RUN
                          + "管理者に確認を依頼してください。")

SETTINGS_MARK = {"mcp_fallback": "direct_read"}  # 利用統計の設定（`activity.settings`）に足す印


def refusal(st) -> str | None:
    """切り替えられないターンの、利用者に見せる理由（切り替えられるなら None）。"""
    if st._personal.only:
        return PERSONAL_ONLY_MESSAGE
    if not sandbox._codex_sandbox_enabled() or st._layer not in (None, "both"):
        return UNSUPPORTED_MESSAGE
    return None if st._direct_read_ok else NO_DIRECT_READ_MESSAGE


def unreachable_text(st, exc) -> str:
    """窓口の失敗で止めたターンの注記の文。窓口には届いた準備の失敗は、その失敗の文のまま出す。"""
    if isinstance(exc, mcp_http_turn.McpPreparationError):
        return str(exc)
    return refusal(st) or str(exc)


def due(ctx, st) -> bool:
    """起動の準備の前に、このターンを切り替えるか（切り替えられるターンで、窓口に届かない）。"""
    return refusal(st) is None and not mcp_http_turn.wait_reachable(
        mcp_http_turn.endpoint.port_from_env(), ctx.stop_event)


def switch(ctx, st, phase: str) -> None:
    """ターンの状態を直接読む形へ変える。指示文と起動の引数は、この後に組む。`phase` はログ用（`prepare`／`launch`）。"""
    st._direct_fallback = st._plain = True
    st._ledger_style = plan_ledger.effective_style(plain=True, schema_level=0)
    st._mcp_http = mcp_http_turn.HttpTurn(mcp_http_turn.STATE_DIRECT, mcp_http_turn.endpoint.port_from_env())
    write_stage.arm(st)
    _log.warning("mcp http window unreachable; reading documents directly conv=%s turn=%s",
                 ctx.conversation_id, st.turn_uid)
    _log_codex.info("mcp_fallback conv=%s turn=%s to=direct_read phase=%s", ctx.conversation_id, st.turn_uid, phase)


def reset_launch(st) -> None:
    """組み終えた通常の起動の準備を捨てる（起動の直前に切り替えるとき）。"""
    personal_tools.cleanup(st)
    st._personal = personal_tools.TurnPersonal()
    if st.codex_home is not None and not st._session_persistence_enabled:
        shutil.rmtree(st.codex_home, ignore_errors=True)
    st._late_schema, st._schema_argv = False, []


def personal_skipped(ctx, st) -> bool:
    """個人ファイルも選んだが、道具が無くて見ていないターンか。"""
    return st._direct_fallback and bool(ctx.personal) and not ctx.personal_facts


def put_notices(ctx, st, env) -> None:
    """選択された個人ファイルを読めなかった場合にだけ知らせる。"""
    if personal_skipped(ctx, st) and (st.ran or st.answer):
        add_notice(env, "personal_unreadable", PERSONAL_NOTICE)
