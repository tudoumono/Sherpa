"""Codex 1 回分の実行（`codex exec` の起動・`--json` イベントの翻訳・後始末）と、`-o` 最終メッセージの取り込み。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import time

from ...mcp_server import LISTED_DOC_TOOLS, READ_DOC_TOOLS, compare_read_doc_ids
from ..base import _answer_partial, _log, _node
from . import personal_tools, process, skill_read, tool_detail, write_stage
from .mcp_http_turn import ATTEMPT_HEADER, STATE_DIRECT, STATE_HTTP
from .mcp import (
    GRAPH_SUMMARY_MAX_CHARS, _codex_ask_capture, _graph_schema_era_from_item, _graph_tool_failure, _graph_tool_summary, _mcp_neighbors_from,
)
from .process import (
    _CONTEXT_WINDOW_EXCEEDED_CODE,
    context_overflow,
    overflow_text,
    _humanize_cmd,
    _killpg,
    _log_startup_stderr,
    _read_last_message_fallback,
    _spawn_stop_watcher,
    _spawn_wall_clock_watcher,
    _strip_control_markers,
)
from .turn_candidates import _unfenced_json
from .usage import _accumulate_codex_usage, _usage_from_turn_completed


# 思考ノードに出す道具の名前。folder_tree/compare_documents は MCP 経由で Codex にも公開済み（`mcp_server.py::_tool_defs`）のため、ここにも対応を持たせる。
# agentic_search の `_ORIGINAL_READ_LABELS`／改善ログの `_TOOL_CALL_LABELS` と同じ文言（`xlsx_sheets` はシート一覧のみで `xlsx_range` とは別ラベル・`_FILES_READ_LABEL` からも外れる）。
_TOOL_LABELS = {"graph_neighbors": "関係グラフをたどる", "graph_resolve": "影響調査の起点を探す",
                "graph_impact": "影響先をたどる", "ripgrep_search": "資料を検索（語句そのまま）",
                "es_search": "資料を検索（全文）", "read_around": "該当箇所を精読",
                "list_docs": "資料の一覧を確認", "folder_tree": "フォルダ構成を確認", "name_lookup": "名前からソースを探す",
                "compare_documents": "世代間の差分を比較",
                "read_doc": "文書を通読", "doc_outline": "見出し構造を確認",
                "glob_search": "ファイル名で検索",
                "xlsx_sheets": "原本のシート一覧を確認", "xlsx_range": "原本を読む（Excel）",
                "docx_paragraphs": "原本を読む（Word）",
                "pptx_slides": "原本を読む（PowerPoint）",
                "pdf_pages": "原本を読む（PDF）",
                "pdf_page_image": "原本のページを画像で確認（PDF）",
                "pdf_page_ocr": "原本のページを OCR で読む（PDF）",
                "pdf_bookmarks": "原本のしおりを確認（PDF）",
                "pdf_thumbnails": "原本のページの縮小一覧を確認（PDF）",
                "file_head": "原本を読む（先頭）",
                "personal_search": "個人ファイルを検索", "personal_read": "個人ファイルを読む"}


def _compare_result(item: dict) -> dict | None:
    """完了した `compare_documents` の mcp_tool_call item の結果（読めなければ None）。"""
    try:
        data = json.loads(item["result"]["content"][0]["text"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _compare_status(item: dict):
    """完了した `compare_documents` の mcp_tool_call item の結果の `status`（読めなければ None）。"""
    data = _compare_result(item)
    return data.get("status") if data else None


def _build_argv(st, use_resume: bool, shape: bool = False) -> list:
    """codex exec を組み立てる。resume 分岐は `codex exec resume [SESSION_ID] [PROMPT]` の位置引数どおり、共通オプションの後・末尾プロンプトの前に `resume <sid>` を挿む。resume 先 id は `thread_id`（`thread.started` で捕捉した最新値）を優先し、未捕捉なら `resume_sid` を使う。
    プロンプト本文は argv に載せず（`ps` で読まれるため）、`-` だけを置いて標準入力から読ませる。本文は `_attempt` が Popen 後に `proc.stdin` へ書く。
    """
    av = [*st.argv_base, *(st._schema_argv if shape else ())]  # まとめる実行だけ `--output-schema` を付ける
    # 何回目の実行か（ターン内の通し番号）を MCP サーバーの環境変数へ足す。
    # 窓口（url の設定）は env を持てないので、HTTP のヘッダーで渡す。
    if st._mcp_http is not None and st._mcp_http.state == STATE_HTTP:
        av += ["-c", f'mcp_servers.sherpa.http_headers.{ATTEMPT_HEADER}="{st._attempt_no}"']
    elif st._mcp_http is None or st._mcp_http.state != STATE_DIRECT:
        av += ["-c", f'mcp_servers.sherpa.env.SHERPA_MCP_ATTEMPT_NO="{st._attempt_no}"']
    if use_resume:
        sid = st.thread_id or st.resume_sid
        if sid:
            av += ["resume", sid]
    av.append("-")
    return av


class _AttemptTally:
    """このプロセス内だけで完結する id 集合（run-level `_mcp_calls` への合算は finally で行う）。item id は attempt ごとに振り直される。"""

    __slots__ = ("node_n", "mcp_seen", "mcp_seq_done", "mcp_read_done", "mcp_open", "mcp_max_in_flight",
                 "fail_codes", "fail_text_overflow")

    def __init__(self):
        self.node_n = 0  # id 無し item に振る通し番号
        self.mcp_seen: set = set()
        self.mcp_seq_done: set = set()  # 親の道具名の並びに足した item id
        self.mcp_read_done: set = set()  # 収集済み item id（同じ item の再送で二重に数えない）
        self.mcp_open: set = set()
        self.mcp_max_in_flight = 0
        self.fail_codes: list = []  # この実行の失敗の明示のコード（文脈枠超過は実行ごとに決める）
        self.fail_text_overflow = False


def _begin_attempt(ctx, st) -> _AttemptTally:
    """実行ごとの状態を初めに戻し、前の実行の未完の本文を退避して境界を引き、`-o` の古いファイルを消す。戻り値はこの実行の道具の呼び出しの記録。"""
    _agent_msgs = st._agent_msgs
    _last_message_path = st._last_message_path
    st.got_any_line = False
    st.attempt_returncode = None
    st._attempt_ran_tools = False
    st._turn_failed = False
    st._turn_failed_code = None
    st._attempt_no += 1
    # 前 attempt の未完 message（item.updated だけで completed が来なかった分）は履歴へ退避してから境界を引く（最新 attempt の判定に前 attempt の途中経過が混ざらないように）。
    if st._agent_partial.strip():
        _agent_msgs.append(st._agent_partial)
    st._agent_partial = ""
    st._attempt_msgs_start = len(_agent_msgs)
    # `-o` は attempt をまたいで同じパス。前 attempt の内容を残すと、何も書かずに終わった attempt が古い文を回答として吸収してしまう。消せないときは残った本文を控え、終了後の吸収でその本文だけ読み飛ばす。
    st._stale_last_message = None
    try:
        _last_message_path.unlink(missing_ok=True)
    except OSError as exc:
        st._stale_last_message = _read_last_message_fallback(_last_message_path, st._answer_notices, st._attempt_no)
        _log.warning("codex last-message cleanup failed: %s errno=%s conv=%s uid=%s",
                     type(exc).__name__, getattr(exc, "errno", None), ctx.conversation_id, st.uid)
    return _AttemptTally()


def _assert_openai_io(self) -> None:
    """Popen 直前の最終防衛線（`_select_provider` の選択時チェックを迂回する経路があっても、起動直前にもう一度確認する）。Codex(Ollama) 構成は OpenAI 系 I/O ではないため対象外。"""
    if self._ollama_base_url is None:
        from ... import llm
        llm.assert_openai_io_allowed()


def _popen(st, argv, stderr_f, use_resume: bool):
    """codex exec を独立のプロセスグループで起動する（標準入力は開いたまま返す）。resume で起動したら回数を数える。"""
    # start_new_session で独立プロセスグループにし、停止/後始末で MCP subprocess / shell child まで group ごと確実に殺す。
    # stderr は名前の無い一時ファイルへ向け、`--json` のイベントを1件も出さずに異常終了したときだけ先頭を読んでログに残す（`_log_startup_stderr`）。それ以外は読まずに捨てる（応答が流れ始めた後の stderr には資料名・本文が混ざり得るため）。
    proc = subprocess.Popen(
        argv, env=st.popen_env, cwd=str(st.run_dir), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=stderr_f, text=True,
        start_new_session=True)
    if use_resume and (st.thread_id or st.resume_sid):
        st._resume_count += 1
    return proc


def _write_stdin(_p, _text) -> None:
    """プロンプト本文を標準入力へ書いて閉じる（失敗は握る）。"""
    # プロンプト本文を標準入力へ書いて即座に閉じる（argv には `-` しか載っていない）。書き込みは別スレッドにする（本文が大きいとパイプバッファでブロックし、直後の `proc.stdout` の読み取りと双方向でデッドロックするため）。
    try:
        _p.stdin.write(_text)
    except Exception:
        pass
    finally:
        try:
            _p.stdin.close()
        except Exception:
            pass


def _load_event(st, line: str):
    """1 行を JSON として読む（読めなければ不正な出力として数えて None）。"""
    try:
        return json.loads(line)
    except ValueError:
        st._invalid_output_events += 1
        st._tool_use.record_unreliable = True
        return None


def _event_shape_ok(st, e) -> bool:
    """イベントが辞書で、`item` があれば辞書か（違えば不正な出力として数える）。"""
    if not isinstance(e, dict) or not isinstance(e.get("item", {}), dict):
        st._invalid_output_events += 1
        st._tool_use.record_unreliable = True
        return False
    return True


def _item_type_ok(st, e) -> bool:
    """`item.*` のイベントに item の型があるか（無ければ不正な出力として数える）。"""
    _et = e.get("type")
    if isinstance(_et, str) and _et.startswith("item."):
        _item_type = (e.get("item") or {}).get("type")
        if not isinstance(_item_type, str) or not _item_type.strip():
            st._invalid_output_events += 1
            st._tool_use.record_unreliable = True
            return False
    return True


def _count_event(st, e) -> None:
    """読めたイベントを数える（1 行でも読めた印と、種類ごとの件数）。"""
    _et = e.get("type")
    st.got_any_line = True
    if isinstance(_et, str):
        st._event_type_counts[_et] = st._event_type_counts.get(_et, 0) + 1


def _add_turn_usage(self, st, e) -> None:
    """`turn.completed` のトークン使用量を、自動継続の attempt をまたいで合算する。"""
    _u = _usage_from_turn_completed(
        e, self.model,
        codex_model_provider="ollama" if self._ollama_base_url is not None else "openai",
        system_settings=self._system_settings)
    # 自動継続の attempt をまたいで合算する。
    st.codex_usage = _accumulate_codex_usage(st.codex_usage, _u)


def _note_turn_failed(st, e, tally: _AttemptTally) -> None:
    """失敗終了の明示（`turn.failed`／`error`）を控える。文脈枠超過かは、この実行で集めた明示のコードと本文で決める
    （コードは最初の 1 件・文脈枠超過と分かれば置き換え、後から別の明示のコードで否定されたら戻す）。警告は実行の終わりに 1 回（`_note_reaped`）。"""
    st._turn_failed = True
    _err = e.get("error")
    _err_dict = _err if isinstance(_err, dict) else {}
    # `codex_error_info`（`error` dict 内・トップレベルのどちらでも拾う）は `error.code` より粒度が細かい診断コード。本文は保存もログ出力もせず、分類にだけ使う。
    _info = _err_dict.get("codex_error_info") or e.get("codex_error_info")
    for _c in (_err_dict.get("codex_error_info"), e.get("codex_error_info"), _err_dict.get("code"), e.get("code")):
        if isinstance(_c, str) and _c and _c not in tally.fail_codes:
            tally.fail_codes.append(_c)
    tally.fail_text_overflow = tally.fail_text_overflow or overflow_text(_err_dict.get("message") or e.get("message"))
    _overflow = context_overflow(tally.fail_codes, text_overflow=tally.fail_text_overflow)
    _here = _info if isinstance(_info, str) and _info else (_err_dict.get("code") or e.get("code"))
    _code = (_CONTEXT_WINDOW_EXCEEDED_CODE if _overflow
             else st._turn_failed_code if st._turn_failed_code not in (None, _CONTEXT_WINDOW_EXCEEDED_CODE)
             else _here or next((c for c in tally.fail_codes if c != "other"), None))
    st._turn_failed_code = _code


def _note_command(st, e, item):
    """Codex 自身のコマンドの実行を数え、表示の文を作る。戻り値は (見出し, 詳細, 完了したか)。"""
    st.ran = True
    st._attempt_ran_tools = True
    command = item.get("command", "")
    if not isinstance(command, str):
        st._invalid_output_events += 1
        st._tool_use.record_unreliable = True
        command = ""
    if not skill_read.only_reads_skills(st, command):
        st._tool_use.parent_shell_events += 1
    label, detail = _humanize_cmd(command)
    if item.get("status") == "completed" or e.get("type") == "item.completed":
        ec = item.get("exit_code")
        return label, detail + (f"  → exit {ec}" if ec is not None else ""), True
    return label, detail, False


def _item_node_id(st, tally: _AttemptTally, item) -> str:
    """item の表示ノードの id（id 無し item には通し番号・2 回目以降の attempt は前置きで分ける）。"""
    iid = item.get("id")
    if not iid:  # id 無し item でも node を上書き衝突させない
        iid = f"cx-auto-{tally.node_n}"
        tally.node_n += 1
    if st._attempt_no > 1:  # 2回目以降の attempt は id 空間を分離する（前 attempt のノードを上書きしない）
        iid = f"a{st._attempt_no}-{iid}"
    return iid


def _collect_mcp(st, tally: _AttemptTally, e, item):
    """MCP の道具の呼び出しを数え、読んだ資料の doc_id を集める。戻り値は (道具の名前, 引数, 完了したか)。"""
    _mcp_read_docs = st._mcp_read_docs
    _mcp_listed_docs = st._mcp_listed_docs
    st.ran = True
    st._attempt_ran_tools = True
    tool = item.get("tool", "")
    if tool != "ask_user":  # 質問は資料を調べたことにならない
        st._tool_use.parent_sherpa_events += 1
    a = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}  # 非 dict 引数で落とさない
    done = e.get("type") == "item.completed" or item.get("status") in ("completed", "failed")
    _mcp_id = item.get("id")
    # read 系ツールの引数から実際に読んだ資料の doc_id を集める（「参照した資料:」の記載漏れの補完）。読取が成功して完了した item だけ（失敗・エラー結果・進行中は出典にも根拠にも載せない）。
    _read_ok = (e.get("type") == "item.completed"
                and item.get("status") not in ("failed", "error")
                and not (isinstance(item.get("result"), dict) and item["result"].get("isError"))
                and not item.get("error"))
    if _read_ok and (not _mcp_id or _mcp_id not in tally.mcp_read_done):
        if _mcp_id:
            tally.mcp_read_done.add(_mcp_id)
        # 原本読取ツール（xlsx_range/docx_paragraphs/pptx_slides/pdf_pages/file_head）も doc_id 引数を取る読取ツールとして収集する。`xlsx_sheets` はシート一覧だけで本文を読んでいないため、`_mcp_listed_docs`（sources には合流するが sources_verified には数えない）へ分ける。
        if tool in READ_DOC_TOOLS:
            _d = a.get("doc_id")
            if isinstance(_d, str) and _d:
                _mcp_read_docs.append(_d)
        elif tool in LISTED_DOC_TOOLS:
            _d = a.get("doc_id")
            if isinstance(_d, str) and _d:
                _mcp_listed_docs.append(_d)
        elif tool in personal_tools.TOOL_NAMES:
            personal_tools.note_parent_read(st, tool, a, item)
        elif tool == "compare_documents" and _compare_status(item) == "comparable":
            _mcp_read_docs.extend(compare_read_doc_ids(a, _compare_result(item)))
    return tool, a, done


def _count_mcp(st, tally: _AttemptTally, item, tool, done) -> None:
    """親の道具の呼び出しの並びと、並走の数（このプロセス内のみ）を数える。"""
    _mcp_id = item.get("id")
    # 並走計測（このプロセス内のみ・run 全体への合算は `_attempt` の finally）。id が無い item は対象外。初見かつ未完了のときだけ in-flight に加える（初見でいきなり完了した item は total には数えるが in-flight 幅には寄与しない）。再送は seen 済みなので二重に数えない。
    if (done or tool == "ask_user") and (not _mcp_id or _mcp_id not in tally.mcp_seq_done):
        # 親の道具の呼び出しの並び（道具の名前の順）。プロセスごとの記録と突き合わせて親のプロセスを決める。
        if _mcp_id:
            tally.mcp_seq_done.add(_mcp_id)
        st._parent_mcp_tools.setdefault(st._attempt_no, []).append(tool)
    if _mcp_id and _mcp_id not in tally.mcp_seen:
        tally.mcp_seen.add(_mcp_id)
        if not done:
            tally.mcp_open.add(_mcp_id)
            tally.mcp_max_in_flight = max(
                tally.mcp_max_in_flight, len(tally.mcp_open))
    elif _mcp_id and done:
        tally.mcp_open.discard(_mcp_id)


def _ask_user_node(st, item, iid, a, done):
    """ask_user の質問を捕まえ（1 実行 1 回）、表示ノードを作る。戻り値は (ノード, 質問を捕まえたか)。"""
    # ask_user は question 優先（agentic の {"question":..}→return と同じ意味論）。確認ID 付き再送では無視し、1実行1回（codex_question is None で強制）。質問を捕まえたらループを抜け、finally で proc を後始末してから emit してターンを終える。
    codex_question = st.codex_question
    if codex_question is None:
        codex_question = st.codex_question = _codex_ask_capture(item, st._ask_disabled)
    # 捕捉して break する場合は item.completed を待たずに抜けるため、実際の done フラグに関わらずノードを "done" で確定表示する。
    node_done = done or (codex_question is not None)
    node = _node(f"cx-{iid}", "tool", "ユーザに確認",
                 f"「{str(a.get('prompt') or '確認が必要です')[:60]}」",
                 "done" if node_done else "active")
    return node, codex_question is not None


def _mcp_tool_node(ctx, st, decision, item, tool, a, done, iid):
    """MCP の道具の表示ノードを作る（グラフの道具は近傍・要約・旧世代の印もここで集める）。"""
    tlabel = _TOOL_LABELS.get(tool, "その他の処理")
    comparison = _compare_result(item) if tool == "compare_documents" and done else None
    detail = tool_detail.describe(tool, a, st.sp, private=bool(ctx.personal or ctx.personal_facts),
                                  comparison=comparison)
    if done and tool in ("graph_neighbors", "graph_resolve", "graph_impact") and item.get("status") == "completed":
        # 旧世代グラフの構造化エラー（`mcp_server.py::handle` が isError で返す）を先に見る。検知したら `_mcp_neighbors_from` は呼ばない。
        _era_err = _graph_schema_era_from_item(
            item, ctx.world, decision.get("lens") if decision else None)
        if _era_err is not None:
            st._graph_schema_era_error = _era_err
            if tool != "graph_neighbors":
                detail = "調べられませんでした"
        elif tool == "graph_neighbors":
            st.mcp_neighbors.extend(_mcp_neighbors_from(item))
        elif _graph_tool_failure(item):
            detail = _graph_tool_failure(item)  # 失敗応答では起点の識別子などの引数を記録しない
        else:
            _summary = _graph_tool_summary(tool, item)
            if _summary:
                st.mcp_graph_results.append({"tool": tool, "summary": _summary})
                prefix = tool_detail.impact_page(a) if tool == "graph_impact" else detail
                detail = f"{prefix} {_summary}".strip()[:GRAPH_SUMMARY_MAX_CHARS]
    return _node(f"cx-{iid}", "tool", tlabel, detail, "done" if done else "active")


def _reasoning_text(item) -> str | None:
    """考えの item の最後の行（80 字まで・空なら None）。"""
    txt = [ln for ln in (_strip_control_markers(ln).strip() for ln in
                         (item.get("text") or "").splitlines()) if ln]
    return txt[-1][:80] if txt else None


def _take_agent_message(st, e, item):
    """agent_message を集める（完了分はリストへ・未完分は partial に保持）。本文が文字列でなければ不正な出力として数えて None。"""
    # 最後の1件で上書きせず集める（完了分はリストへ・未完分は partial に保持）。結論の選択は loop 後に `_pick_codex_headline` で決定的に行う。
    if not isinstance(item.get("text"), str):
        st._invalid_output_events += 1
        st._tool_use.record_unreliable = True
        return None
    _txt = (item.get("text") or "").strip()
    _done = e.get("type") == "item.completed"
    if _done and _txt:
        st._agent_msgs.append(_txt)
    st._agent_partial = "" if _done else _txt   # item.updated＝成長中の未完 message（打ち切り保険）
    return _txt


def _note_collect_error(st, exc) -> None:
    """出力の回収中の例外を、回答の注記とログに残す。"""
    st._stream_error = True
    st._tool_use.record_unreliable = True
    st._answer_notices.append(f"回答の回収中にエラーが発生しました（{type(exc).__name__}）。")
    _log.warning("codex output collection failed: type=%s errno=%s", type(exc).__name__, getattr(exc, "errno", None))


def _merge_mcp_calls(st, tally: _AttemptTally) -> None:
    """このプロセスで観測した分だけ run-level へ合算する（例外で打ち切られても、見えていた分は計測に残す）。"""
    st._mcp_calls["total"] += len(tally.mcp_seen)
    st._mcp_calls["max_in_flight"] = max(st._mcp_calls["max_in_flight"], tally.mcp_max_in_flight)


def _note_reaped(ctx, st, proc) -> None:
    """回収した後の終了コードと、終わった時刻を控え、失敗終了の実行はこの実行で確定したコードで 1 回だけ警告する。"""
    st.attempt_returncode = proc.returncode  # fallback 判定の材料（回収後の値）
    if st._turn_failed:
        _log.warning("codex turn failed: code=%s conv=%s uid=%s", st._turn_failed_code, ctx.conversation_id, st.uid)
    # 利用統計 activity: 直近の wait 完了直後を終端にする（attempt ごとに更新＝最後の attempt の終端が残る）。
    st._agent_end_mono = time.monotonic()


def _attempt(self, ctx, st, decision, use_resume: bool, prompt_text: str | None = None, shape: bool = False):
    """1回分の codex exec 実行（node/answer_delta を yield）。proc はこの1回限りのローカル状態。`prompt_text` は自動継続用（省略時は通常プロンプト）。`shape` はまとめる実行（`late_schema`）。
    守ること: `yield`・`break`・`continue`・`try`/`finally`・ロック・スレッドの開始はこの関数に置く（割った先は値を返すだけ）。"""
    if ctx.stop_event is not None and ctx.stop_event.is_set():
        return
    _stderr_f = None
    tally = _begin_attempt(ctx, st)
    argv = _build_argv(st, use_resume, shape)
    _stdin_text = st.prompt if prompt_text is None else prompt_text
    proc = None
    # finally（reap する側）と監視スレッド（waitid で覗く側）の間で「回収済みか」を直列化する。回収済みの後は sid が再利用され得るため、判定・実行はこのロックの中でだけ行う。
    _reap_lock = threading.Lock()
    _reaped = {"done": False}
    try:
        _assert_openai_io(self)
        if st._agent_start_mono is None:  # 利用統計 activity: 最初の Popen だけを起点にする
            st._agent_start_mono = time.monotonic()
        _stderr_f = tempfile.TemporaryFile()
        proc = _popen(st, argv, _stderr_f, use_resume)
        # 途中停止の有無によらず常に起動する（別グループの子が pipe を握って離さないケースの pipe 閉じ役も兼ねる・`_spawn_stop_watcher` 参照）。
        _spawn_stop_watcher(proc, ctx.stop_event, _reap_lock, _reaped)
        threading.Thread(target=_write_stdin, args=(proc, _stdin_text), daemon=True).start()
        if st._wall_clock_limit_s > 0:
            # 1ターン全体（自動継続込み）の壁時計上限。継続 attempt も最初の Popen 直前に確定した `_agent_start_mono` からの残り時間で打ち切る。
            _spawn_wall_clock_watcher(proc, st._agent_start_mono + st._wall_clock_limit_s, _reap_lock, _reaped,
                                      st._wall_clock_state)
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            e = _load_event(st, line)
            if e is None:
                continue
            if not _event_shape_ok(st, e):
                continue
            if not _item_type_ok(st, e):
                continue
            _count_event(st, e)
            if e.get("type") == "thread.started":  # session/thread id 捕捉（resume 先の id）
                st.thread_id = e.get("thread_id") or st.thread_id
                continue
            if e.get("type") == "turn.completed":  # ターンのトークン使用量（item ではない）
                _add_turn_usage(self, st, e)
                continue
            if e.get("type") in ("turn.failed", "error"):  # 失敗終了の明示
                _note_turn_failed(st, e, tally)
                continue
            item = e.get("item") or {}
            it = item.get("type")
            write_stage.stop_if_due(st, e, item, proc, _reap_lock, _reaped, shape)  # 期限の後も道具を使い続ける実行を止める
            iid = _item_node_id(st, tally, item)
            if it in ("web_search", "file_change"):  # ネイティブ Web 検索／ファイル変更もツール実行（継続打ち切り判定用・表示ノードは追加しない）
                st._attempt_ran_tools = True
            if it == "command_execution":  # Codex 自身の grep/参照を逐次表示
                label, detail, finished = _note_command(st, e, item)
                if finished:
                    yield _node(f"cx-{iid}", "tool", label, detail, "done")
                else:
                    yield _node(f"cx-{iid}", "tool", label, detail, "active")
            elif it == "mcp_tool_call":  # Codex の MCP ツール呼びを可視化＋近傍を収集
                tool, a, done = _collect_mcp(st, tally, e, item)
                _count_mcp(st, tally, item, tool, done)
                if tool == "ask_user":
                    _ask_node, _captured = _ask_user_node(st, item, iid, a, done)
                    yield _ask_node
                    if _captured:
                        break
                    continue
                yield _mcp_tool_node(ctx, st, decision, item, tool, a, done, iid)
            elif it == "reasoning" and e.get("type") == "item.completed":
                if (_last := _reasoning_text(item)):
                    yield _node(f"cx-{iid}", "think", "考える", _last, "done")
            elif it == "agent_message" and e.get("type") in ("item.completed", "item.updated"):
                _txt = _take_agent_message(st, e, item)
                if _txt is None:
                    continue
                if not shape and (_p := _answer_partial(_unfenced_json(_txt) if st._schema_on else _txt)):  # まとめる実行の短い結論は途中の本文として流さない
                    yield _p
    except Exception as exc:
        _note_collect_error(st, exc)
    finally:
        _merge_mcp_calls(st, tally)
        if proc:
            try:
                _killpg(proc)  # group ごと（MCP child 含む）確実に後始末
            except Exception:
                pass
            # proc（このセッションのリーダー）を `wait()` で回収する前に呼ぶ（回収後は pid が再利用されうるため）。監視スレッドと直列化するため `_reap_lock` の中で行う。
            with _reap_lock:
                process._kill_session(proc.pid)  # setpgid で group を抜けた孤児を session 単位で回収
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
                _reaped["done"] = True
            _note_reaped(ctx, st, proc)
        if _stderr_f is not None:
            _log_startup_stderr(_stderr_f, st.attempt_returncode, st.got_any_line,
                                ctx.conversation_id, st.uid)


def _absorb_last_message_fallback(st) -> None:
    """attempt が `--json` に agent_message を出さず `-o` 最終メッセージファイルにだけ結論を書いたケースを拾う（毎 attempt 終了直後に呼ぶ）。`_last_message_path` は attempt をまたいで使い回すため、最新 attempt の分（`_agent_msgs[_attempt_msgs_start:]`）と同一（strip 比較）なら追加しない（過去の attempt と同文だからと落とすと、この attempt の結論が判定対象から消える）。"""
    _last_message_path = st._last_message_path
    _agent_msgs = st._agent_msgs
    _fb = _read_last_message_fallback(_last_message_path, st._answer_notices, st._attempt_no)
    if _fb and _fb == st._stale_last_message:
        return
    if _fb and _fb.strip() not in {m.strip() for m in _agent_msgs[st._attempt_msgs_start:]}:
        _agent_msgs.append(_fb)
