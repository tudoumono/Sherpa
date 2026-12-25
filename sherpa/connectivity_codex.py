"""Codex の実行と道具の呼び出しを確認する。"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from . import check_steps as steps
from . import mcp_context, model_diagnostics, ops_probes, ops_stop, scope_sel
from .connectivity_base import _Incomplete, _Ng, _Skip, route_for

if TYPE_CHECKING:
    from .connectivity import _Ctx


_CODEX_TIMEOUT_S = 90
_CODEX_TOOLS_TIMEOUT_S = 150
_TOOLS_TURN_ID = "connectivity-check"
_TOOLS_PROMPT = "list_docs を 1 回だけ呼び、返ってきた資料の件数（count）の数字だけを答えてください。"

_codex_failure_reason = model_diagnostics.codex_reason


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


class CheckDeadline(_Ng):
    """確認側の制限時間で停止し、実行結果が確定していない。"""


class _CodexTarget:
    """Codex の確認が使う、本物のターンと同じ選び方の提供元・宛先・有料か。"""

    def __init__(self, provider, user_s: dict, sys_s: dict, is_paid: bool, route, host, note: str):
        self.provider, self.user_s, self.sys_s = provider, user_s, sys_s
        self.is_paid, self.route, self.host, self.note = is_paid, route, host, note

    def deadline(self, seconds):
        return CheckDeadline(f"時間切れ（{int(seconds)} 秒）", route=self.route, host=self.host, paid=self.is_paid)

    def ng(self, reason: str) -> _Ng:
        return _Ng(reason, route=self.route, host=self.host, paid=self.is_paid)


def _plan(*checks):
    steps.begin("設定の読み込み", "Codex CLI の導入", "サンドボックス", "モデルの選択",
                "送信条件", "実行の準備", "Codex の起動", *checks)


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
    steps.advance("システム設定を取得しました。")
    if not shutil.which("codex"):
        raise _Ng("Codex CLI が見つからない")
    steps.advance("実行可能な Codex CLI が見つかりました。")
    if not sandbox._codex_sandbox_enabled():
        raise _Incomplete("サンドボックスを使わない設定のため、本物と同じ起動で確かめられない")
    steps.advance("隔離実行が有効です。")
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
    steps.advance("使用するモデルと接続方式を決定しました。")
    if is_paid and not paid:
        raise _Skip("有料のため流していない", paid=True, route=route, host=host)
    note = f"{ai_targets.codex_target(user_s, sys_s).provider} / {provider.model}"
    return _CodexTarget(provider, user_s, sys_s, is_paid, route, host, note)


class _CodexRun:
    """Codex を 1 回起こした結果（終了コード・出力の全文・返事があったか・道具の呼び出しの記録）。出力は判定にだけ使いどこにも出さない。"""

    def __init__(self, code, text: str, answered: bool, calls, *, sample: bool):
        self.sample = sample
        self.code, self.text, self.answered, self.calls = code, text, answered, calls


def _tools_world(root: Path, target: _CodexTarget) -> tuple[str, Path | None]:
    """登録も実在する資料フォルダもない場合だけ、確認用の架空資料を用意する。"""
    import uuid
    from . import mcp_samples, store, worlds
    try:
        ids = {row["world_id"] for row in store.list_worlds_db()}
        ids.update(worlds.discover_fs_world_ids_strict())
    except Exception as exc:
        raise target.ng("資料フォルダの一覧を取得できませんでした。") from exc
    if ids:
        return min(ids), None
    sample = root / "sample"
    sample.mkdir()
    mcp_samples.write_sample(sample)
    return "mcpcheck" + uuid.uuid4().hex, sample.resolve()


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
    steps.advance("今回の確認で送信できる設定です。")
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
        world, sample = _tools_world(root, target) if tools else ("", None)
        if tools:
            extra_env = {"SHERPA_MCP_TOOLSET": "plan", tool_call_log.ENV_DIR: str(calls_dir.resolve()),
                         mcp_context.CHECK_PAID_ENV: "1" if include_paid else "0",
                         "SHERPA_MCP_TURN_ID": _TOOLS_TURN_ID}
            if sample is not None:
                extra_env["SHERPA_MCP_WORLD_ROOT"] = str(sample)
            try:
                http_turn = mcp_http_turn.open_key({**_mcp_env(world, scope_sel.ALL, True), **extra_env},
                                                   user_id="connectivity", world=world,
                                                   ttl_sec=_CODEX_TOOLS_TIMEOUT_S + 600.0)
            except mcp_http_turn.McpPreparationError as exc:
                raise target.ng(str(exc)) from exc
            except mcp_http_turn.McpHttpUnreachable:
                raise target.ng("道具のサーバーが動いていない")
        try:
            sandbox._write_codex_authoring_config(
                codex_home, [], "low", tools, world, None, False, True,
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
        steps.advance("確認用の作業領域と実行設定を準備しました。")
        try:
            if tools or probe:
                code, text = _run_codex_once(argv, env, run_dir, prompt=prompt, timeout_s=timeout_s)
            else:
                code, text = _run_codex_once(argv, env, run_dir)
        except OSError:
            raise target.ng("Codex を起動できなかった")
        if code is not None or not ops_stop.stopping():
            steps.advance("Codex のプロセスを起動しました。")
        try:
            answer = last.read_text(encoding="utf-8").strip()
            answered = bool(answer)
            if code == 0 and answered and not tools:
                steps.advance("回答を受信しました。")
            if probe and code == 0 and answered:
                try:
                    ops_probes.verify(probe, root, answer)
                except _Ng as exc:
                    raise target.ng(exc.reason) from None
        except OSError:
            answered = False
        calls = tool_call_log.merge_call_logs(calls_dir, _TOOLS_TURN_ID) if tools else None
        return _CodexRun(code, text, answered, calls, sample=sample is not None)
    finally:
        if http_turn is not None:
            mcp_http_turn.close_key(http_turn)
        shutil.rmtree(root, ignore_errors=True)


def _check_codex(ctx: _Ctx, paid: bool) -> dict:
    """回答を作る Codex CLI を、本物のターンと同じ起動（`_codex_exec`・道具なし）で最小の 1 往復を流す。
    システムの設定で流す。OpenAI 系は有料（`paid` のときだけ）。Ollama は無料で流す。
    """
    _plan("AI の応答")
    target = _codex_target(ctx, paid)
    run = _codex_exec(target)
    if run.code is None:
        raise target.deadline(_CODEX_TIMEOUT_S)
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
    _plan("AI の応答", "資料一覧の呼び出し")
    target = _codex_target(ctx, paid)
    run = _codex_exec(target, tools=True, prompt=_TOOLS_PROMPT, timeout_s=_CODEX_TOOLS_TIMEOUT_S, include_paid=paid)
    rows = [r for r in run.calls.rows if r.get("tool") == "list_docs"]
    called = any(i.get("tool") == "list_docs" for i in _mcp_events(run.text))
    if rows or called:
        steps.advance("資料一覧の呼び出しを確認しました。")
    elif run.code == 0 and run.answered:
        steps.advance("回答を受信しました。")
    good = [r for r in rows if r.get("status") in ("ok", "truncated")]
    if run.code is None:
        if good:
            steps.advance("資料一覧を取得しました。")
        elif rows:
            steps.record("資料一覧の呼び出し", "ng", "道具がエラーを返しました。")
        elif called:
            steps.record("資料一覧の呼び出し", "incomplete", "呼び出し後の結果を確認できませんでした。")
        if rows or called:
            steps.begin("Codex の終了")
        raise target.deadline(_CODEX_TOOLS_TIMEOUT_S)
    if good:
        note = target.note
        if run.sample:
            if not any(row["status"] == "ok" and row.get("count") == 1 for row in good):
                raise target.ng("架空資料 1 件の一覧を最後まで取得できませんでした。")
            note += "（資料未登録のため架空資料 1 件で確認）"
        return {"route": target.route, "host": target.host, "note": note, "paid": target.is_paid}
    if rows:
        kind = rows[-1].get("error_kind")
        raise target.ng("道具がエラーを返した" + (f"（{kind}）" if isinstance(kind, str) else ""))
    if called:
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
