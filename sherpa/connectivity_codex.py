"""Codex の実行と道具の呼び出しを確認する。"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from . import mcp_context, ops_probes, ops_stop, scope_sel
from .connectivity_base import _Incomplete, _Ng, _Skip, route_for

if TYPE_CHECKING:
    from .connectivity import _Ctx


_CODEX_TIMEOUT_S = 90
_CODEX_TOOLS_TIMEOUT_S = 150
_TOOLS_TURN_ID = "connectivity-check"
_TOOLS_PROMPT = "list_docs を 1 回だけ呼び、返ってきた資料の件数（count）の数字だけを答えてください。"

_CODEX_FAILURES = (
    (r"(?:sandbox-exec|bwrap):.{0,40}execvp",
     "Codex のサンドボックスが Codex 自身を起動できない（Codex の導入先を読ませる許可を確認）"),
    (r"certificate|self[- ]signed|local issuer|\bssl\b|tls handshake", "証明書の検証に失敗"),
    (r"\b407\b|proxy authentication", "プロキシの認証に失敗（407）"),
    (r"\b40[13]\b|unauthorized|invalid api key|invalid_api_key|not logged in|forbidden", "認証に失敗（401/403）"),
    (r"\b429\b|rate limit|quota", "利用の上限に達している（429）"),
    (r"model is not supported|not supported when using|unsupported model|model_not_supported",
     "モデルがこの使い方では使えない（使えるモデルの設定を確認）"),
    (r"\b404\b|model.{0,20}not found|does not exist", "モデルまたは宛先が見つからない（404）"),
    (r"connection refused|connectionrefused", "接続を拒否された"),
    (r"name or service not known|nodename nor servname|failed to lookup|dns error|could not resolve|temporary failure in name",
     "名前を引けない"),
    (r"timed out|timeout|deadline", "時間切れ"),
)


def _codex_failure_reason(text: str) -> str:
    """Codex の出力（判定にだけ使い、どこにも出さない）から、決まった言葉の理由を選ぶ。"""
    import re
    low = text.lower()
    for pat, reason in _CODEX_FAILURES:
        if re.search(pat, low):
            return reason
    return "つながらない（Codex が応答を返さなかった）"


def _run_codex_once(argv: list, env: dict, cwd: Path, *, prompt: str = "OK とだけ返してください。",
                    timeout_s: float = _CODEX_TIMEOUT_S) -> tuple[int | None, str]:
    """`codex exec` を 1 回起こして（返り値, 出力の全文）を返す。上限を超えたらプロセスグループごと止めて返り値 None。"""
    import signal
    if ops_stop.stopping():
        return None, ""
    p = subprocess.Popen(argv, env=env, cwd=str(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, start_new_session=True)
    def stop() -> None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        out, err = ops_stop.communicate(p, timeout_s, prompt)
        return p.returncode, (out or "") + "\n" + (err or "")
    except subprocess.TimeoutExpired:
        stop()
        out, err = p.communicate()
        return None, (out or "") + "\n" + (err or "")
    except BaseException:   # 途中の例外でも、Codex とその先の道具のサーバーをプロセスグループごと残さない
        stop()
        p.wait()
        raise


class _CodexTarget:
    """Codex の確認が使う、本物のターンと同じ選び方の提供元・宛先・有料か。"""

    def __init__(self, provider, user_s: dict, sys_s: dict, is_paid: bool, route, host, note: str):
        self.provider, self.user_s, self.sys_s = provider, user_s, sys_s
        self.is_paid, self.route, self.host, self.note = is_paid, route, host, note

    def ng(self, reason: str) -> _Ng:
        return _Ng(reason, route=self.route, host=self.host, paid=self.is_paid)


def _codex_target(ctx: _Ctx, paid: bool) -> _CodexTarget:
    """本物のターンと同じ選び方（`providers._select_provider`）で、システムの設定（`store.get_system_run_settings`）から Codex の提供元を決める。
    有料で `paid` でなければ「流さない」。守ること: 確認を押した管理者の個人設定を読まない。
    """
    import shutil
    from . import ai_targets, llm, store
    from .providers import _select_provider
    from .providers.codex import sandbox
    from .providers.codex.provider import CodexProvider
    sys_s = ctx.need()
    if not shutil.which("codex"):
        raise _Ng("Codex CLI が見つからない")
    if not sandbox._codex_sandbox_enabled():
        raise _Incomplete("サンドボックスを使わない設定のため、本物と同じ起動で確かめられない")
    defaults = ctx.run_settings if ctx.run_settings is not None else store.get_system_run_settings()
    user_s = {**defaults, "agent": "codex"}
    provider = _select_provider(user_s, sys_s)
    if not isinstance(provider, CodexProvider):
        raise _Ng("Codex を使える状態になっていない（設定画面の AI の選択と、管理画面の接続先・使えるモデルを確認）")
    base = provider._ollama_base_url
    is_paid = base is None
    host = route = None
    try:
        if base:
            host, route = ctx.host(base), route_for(base, "http")
        else:  # OpenAI 本家は組み込みの既定の接続先（Codex が自分で行く先と同じ）
            url = llm.openai_base_url(sys_s)
            host, route = ctx.host(url), route_for(url, "https")
    except Exception:
        host = route = None
    if is_paid and not paid:
        raise _Skip("有料のため流していない", paid=True, route=route, host=host)
    note = f"{ai_targets.codex_target(user_s, sys_s).provider} / {provider.model}"
    return _CodexTarget(provider, user_s, sys_s, is_paid, route, host, note)


class _CodexRun:
    """Codex を 1 回起こした結果（終了コード・出力の全文・返事があったか・道具の呼び出しの記録）。出力は判定にだけ使いどこにも出さない。"""

    def __init__(self, code, text: str, answered: bool, calls):
        self.code, self.text, self.answered, self.calls = code, text, answered, calls


def _codex_exec(target: _CodexTarget, *, tools: bool = False, prompt: str = "", timeout_s: float = 0.0,
                probe: str = "", include_paid: bool = False) -> _CodexRun:
    """使い捨ての作業フォルダで Codex を 1 回起こす。本物のターンと同じ洗い方の env・設定ファイルの書き方・引数。
    `tools` が真なら本物のターンと同じ道具の登録（台帳なし・質問なし）を足し、道具の呼び出しの記録を確認専用の置き場へ向けて、終わりにまとめて返す。
    道具を足すときは窓口の鍵を作り、作業フォルダを窓口からも書ける置き場（RUN_DIR）に作る。作業フォルダは必ず消し、鍵は必ず閉じる。
    """
    import shutil
    from . import log_setup, tool_call_log
    from .providers.codex import codex_cli, mcp_http_turn, sandbox
    from .providers.codex.mcp import _mcp_env
    provider = target.provider
    base = provider._ollama_base_url
    shared = None
    if tools:
        shared = log_setup.run_dir()
        shared.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="sherpa-codexchk-", dir=shared))
    http_turn = None
    try:
        codex_home, run_dir = root / "codexhome", root / "run"
        tmp = run_dir / ".tmp"
        tmp.mkdir(parents=True)
        calls_dir = codex_home / "toolcalls"
        if tools:
            extra_env = {"SHERPA_MCP_TOOLSET": "plan", tool_call_log.ENV_DIR: str(calls_dir.resolve()),
                         mcp_context.CHECK_PAID_ENV: "1" if include_paid else "0",
                         "SHERPA_MCP_TURN_ID": _TOOLS_TURN_ID}
            try:
                http_turn = mcp_http_turn.open_key({**_mcp_env(_mcp_world(), scope_sel.ALL, True), **extra_env},
                                                   user_id="connectivity", world=_mcp_world(),
                                                   ttl_sec=_CODEX_TOOLS_TIMEOUT_S + 600.0)
            except mcp_http_turn.McpHttpUnreachable:
                raise target.ng("道具のサーバーが動いていない")
        try:
            sandbox._write_codex_authoring_config(
                codex_home, [], "low", tools, _mcp_world() if tools else "", None, False, True,
                ollama_base_url=base, system_settings=provider._system_settings,
                direct_read_roots=[], mcp_http=http_turn)
        except Exception:
            raise target.ng("Codex の設定を組み立てられない（接続先・キーの確かめで止まった）")
        last = tmp / "last-message.txt"
        argv = codex_cli.sandboxed_exec_argv(
            last_message_path=last, run_dir=run_dir, model=provider.model, reasoning="low",
            ephemeral=True)
        if probe:
            prompt = ops_probes.prepare(probe, root, codex_home, argv)
        argv.append("-")
        env = sandbox._codex_clean_env(codex_home, tmp, openai_api_key=provider._openai_api_key)
        if http_turn is not None:
            env[mcp_http_turn.KEY_ENV] = http_turn.key
        try:
            if tools or probe:
                code, text = _run_codex_once(argv, env, run_dir, prompt=prompt, timeout_s=timeout_s)
            else:
                code, text = _run_codex_once(argv, env, run_dir)
        except OSError:
            raise target.ng("Codex を起動できなかった")
        try:
            answer = last.read_text(encoding="utf-8").strip()
            answered = bool(answer)
            if probe and code == 0 and answered:
                ops_probes.verify(probe, root, answer)
        except OSError:
            answered = False
        calls = tool_call_log.merge_call_logs(calls_dir, _TOOLS_TURN_ID) if tools else None
        return _CodexRun(code, text, answered, calls)
    finally:
        if http_turn is not None:
            mcp_http_turn.close_key(http_turn)
        shutil.rmtree(root, ignore_errors=True)


def _check_codex(ctx: _Ctx, paid: bool) -> dict:
    """回答を作る Codex CLI を、本物のターンと同じ起動（`_codex_exec`・道具なし）で最小の 1 往復を流す。
    システムの設定で流す。OpenAI 系は有料（`paid` のときだけ）。Ollama は無料で流す。
    """
    target = _codex_target(ctx, paid)
    run = _codex_exec(target)
    if run.code is None:
        raise target.ng("時間切れ（90 秒）")
    if run.code != 0 or not run.answered:
        raise target.ng(_codex_failure_reason(run.text))
    return {"route": target.route, "host": target.host, "note": target.note, "paid": target.is_paid}


def _mcp_events(text: str) -> list[dict]:
    """Codex の実行イベント（`--json` の 1 行 1 件）から、道具の呼び出し（`mcp_tool_call`）の item だけを取り出す。"""
    out = []
    for line in text.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        item = ev.get("item") if isinstance(ev, dict) else None
        if isinstance(item, dict) and item.get("type") == "mcp_tool_call":
            out.append(item)
    return out


def _check_codex_tools(ctx: _Ctx, paid: bool) -> dict:
    """本物のターンと同じ道具の登録で Codex を 1 回起こし、`list_docs` を呼ばせる。呼ばれたかは返事の文でなく、
    道具のサーバーが書く呼び出しの記録（なければ Codex の実行イベント）で判定する。
    設計: docs/design/operations.md「システム状態とつながりの確認」
    """
    target = _codex_target(ctx, paid)
    run = _codex_exec(target, tools=True, prompt=_TOOLS_PROMPT, timeout_s=_CODEX_TOOLS_TIMEOUT_S, include_paid=paid)
    if run.code is None:
        raise target.ng(f"時間切れ（{int(_CODEX_TOOLS_TIMEOUT_S)} 秒）")
    rows = [r for r in run.calls.rows if r.get("tool") == "list_docs"]
    good = [r for r in rows if r.get("status") in ("ok", "truncated")]
    if good:
        return {"route": target.route, "host": target.host, "note": target.note, "paid": target.is_paid}
    if rows:
        kind = rows[-1].get("error_kind")
        raise target.ng("道具がエラーを返した" + (f"（{kind}）" if isinstance(kind, str) else ""))
    if any(i.get("tool") == "list_docs" for i in _mcp_events(run.text)):
        raise target.ng("道具のサーバーを起こせなかった、または呼び出しに失敗した（呼び出しの記録が無い）")
    if run.code != 0 or not run.answered:
        raise target.ng(_codex_failure_reason(run.text))
    raise target.ng("道具を呼ばなかった（使えるモデルが道具の呼び出しに対応しているか確認）")


def _mcp_world() -> str:
    from . import worlds
    try:
        return next(iter(worlds.discover_world_ids()), None) or worlds.default_world()
    except Exception:
        return worlds.default_world()
