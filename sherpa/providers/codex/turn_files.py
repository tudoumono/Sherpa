"""作業領域の新規ファイルを回収し、作成の依頼であれば個人領域に登録する。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from ... import answer_kinds, workspace_limits
from ..base import _log
from .process import _masked_run_dir_path
from . import answer_body, author_outputs, plan_ledger, write_stage
from .turn_consts import _SKILLS_BASE


def _new_run_files(run_dir, before) -> list:
    """作業領域（Codex の cwd）に、実行前の一覧 `before` に無い新規ファイルがあれば昇順で返す。`.tmp`・`.agents`・AGENTS.md は対象外（`before` を作る側と対）。"""
    if not run_dir.is_dir():
        return []
    after = {
        p for p in run_dir.rglob("*")
        if p.is_file() and not p.is_symlink()
        and p.relative_to(run_dir) != Path("AGENTS.md")
        and not ({".tmp", ".agents"} & set(p.relative_to(run_dir).parts))
    }
    return sorted(after - before)


def _question_to_close(ctx, st, env, run_dir, _before_ws_files, _last_message_path):
    """確認で終えるターンの後始末（`-o` の一時ファイルの削除・利用統計・捨てたファイルの件数・計画書の報告）をして、出す確認を返す。"""
    codex_question = st.codex_question
    # `-o` 一時ファイル（last-message-*.txt）の削除を通常経路と同じ best-effort で先に消す（早期 return で .tmp/ に蓄積しないように）。
    try:
        _last_message_path.unlink(missing_ok=True)
    except Exception:
        pass
    # 利用統計 activity: この経路は env/_result を出さないため、finally で確定済みの `env["activity"]` は question イベント経由で運ぶ（運ばないと chat_service の確認カード保存側が source:"none" で作り直す）。
    if env.get("activity") is not None:
        codex_question["activity"] = env["activity"]
    # 確認で終えるターンに作られたファイルは保存しない（作らせない方針）。捨てた件数は確認カードに添える。
    try:
        _discarded_for_question = len(_new_run_files(run_dir, _before_ws_files))
    except OSError:
        _discarded_for_question = 0
    if _discarded_for_question:
        codex_question["discarded_files"] = _discarded_for_question
    plan_ledger.finish_report(st, ctx, env)
    return codex_question


def _collect_new_files(st, decision, run_dir, _before_ws_files, codex_created_files, marp_bin, chrome_path, ctx=None):
    """run_dir の新規ファイルを作成ファイルに足し（作成の依頼でなければ捨てる）、Marp の原稿をスライドに書き出す。"""
    # `.tmp`（TMPDIR）配下・`.agents`（配備したスキル）配下・ルート直下の AGENTS.md は台帳登録しない（before 側と対）。
    new_authoring = _new_run_files(run_dir, _before_ws_files)
    if not answer_kinds.kind(decision["lens"]).keeps_files and new_authoring:
        # 作成の依頼（画面の「資料を作成」／依頼文が作成と判定）以外では成果物にしない。登録せず、run_dir の削除で一緒に消す。
        _log.info("codex created %d file(s) in a non-authoring turn; discarded",
                  len(new_authoring))
        st._discarded_files = len(new_authoring)
        new_authoring = []
    for fp in new_authoring:
        codex_created_files.append(str(fp))
    # Marp レンダは sandbox の外＝Sherpa 本体が network 隔離（unshare）下で実行する（Codex は .md を書くだけ）。ベストエフォート（fail-open）: 失敗しても .md 自体は台帳登録対象に入っている。
    try:
        from ... import marp_render
        _mds = [p for p in new_authoring if p.suffix.lower() == ".md"]
        if not _mds or (ctx is not None and not _completed(ctx, st)):
            return
        _rendered = marp_render.render_outputs(
            _mds, marp_bin=marp_bin(), chrome_path=chrome_path(),
            theme_dirs=[_SKILLS_BASE / "marp" / "themes"],
            containment_root=run_dir, notices=st._marp_notices, stop=ctx.stop_event if ctx else None)
        codex_created_files.extend(str(p) for p in _rendered)
    except Exception as e:
        st._marp_failed = True
        _log.warning("marp_render: レンダ処理が例外で終了（fail-open）: %s", e)


def register_extension_output(ctx, st, decision, spec):
    """拡張で指定したファイルは正常終了と検証の両方を満たす場合のみ登録する。"""
    from ...extension_outputs import OutputError, validated_file

    if not answer_kinds.kind(decision["lens"]).keeps_files or not _completed(ctx, st):
        st._answer_notices.append(("created_files_failed", "処理が完了しなかったためファイルを登録していません。"))
        return
    try:
        path, data = validated_file(st.run_dir, st._before_ws_files, spec, workspace_limits.max_bytes())
    except (OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, OutputError) else "ファイルを安全に読み取れません。"
        st._answer_notices.append(("created_files_failed", f"{spec['format'].upper()} を保存できませんでした。{reason}"))
        return
    if ctx.stop_event is not None and ctx.stop_event.is_set():
        return
    st.codex_created_files.append(str(path))
    register_created_files(ctx, st, decision, validated=data)


def _save_validated(dst, data):
    # 検査後に作業ファイルが差し替わっても、検査したバイト列だけを登録する。
    stream = dst.open("xb")
    try:
        with stream:
            stream.write(data)
    except OSError:
        dst.unlink(missing_ok=True)
        raise


def _save_one(st, path, data, expires, stop_event):
    from ... import store

    uid = st.uid
    sha = hashlib.sha256(data).hexdigest()
    for index in range(10001):
        rel = path.name if not index else f"{path.stem}_{index}{path.suffix}"
        dst = st.ws_files / rel
        with store.workspace_file_lock(uid, rel):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError
            if st.ws_files.is_symlink():
                raise ValueError
            if dst.exists() or dst.is_symlink() or not store.no_live_upload_for_path(uid, rel):
                continue
            _save_validated(dst, data)
            try:
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError
                row = store.record_workspace_file(
                    uid, rel, str(dst), len(data), sha, expires_at=expires, origin="ai")
            except Exception:
                dst.unlink(missing_ok=True)
                raise
            st._created_file_rows.append(row)
            return
    raise FileExistsError


def _completed(ctx, st):
    return (st.run_dir and st.answer and not st._turn_failed and not st._stream_error
            and not st._codex_stopped_early and st.attempt_returncode == 0
            and not st._wall_clock_state["hit"] and not write_stage.stopped(st)
            and not st._invalid_output_events and answer_body.genuine(st._body)
            and not st._body.cut and st._body.origin not in {"rejected", "salvaged"}
            and not (ctx.stop_event is not None and ctx.stop_event.is_set()))


def register_created_files(ctx, st, decision, *, validated=None):
    """通常の作成と拡張の検査済み出力を同じ保存手順で登録する。"""
    import datetime as dt

    if not answer_kinds.kind(decision["lens"]).keeps_files:
        return
    if not _completed(ctx, st):
        if st.codex_created_files:
            st._answer_notices.append(("created_files_failed", "処理が完了しなかったためファイルを登録していません。"))
        return
    if not st.codex_created_files:
        st._answer_notices.append(("created_files_failed", "作成したファイルが見つからないため保存していません。"))
        return
    if st.ws_files is None or not st.ws_files.is_dir() or st.ws_files.is_symlink():
        st._created_files_failed = True
        return
    days = workspace_limits.ttl_days()
    expires = dt.datetime.now(dt.UTC) + dt.timedelta(days=days) if days > 0 else None
    limit = workspace_limits.max_bytes()
    required = author_outputs.expected_formats(ctx.message) if validated is None else set()
    produced = {Path(f).suffix.lower() for f in st.codex_created_files}
    mismatch = required and not required.intersection(produced) and not st._marp_failed and not st._marp_notices
    rejected = 0
    for fp in st.codex_created_files:
        path = Path(fp)
        if ctx.stop_event is not None and ctx.stop_event.is_set():
            rejected += 1
            break
        data = validated
        if data is None:
            if mismatch:
                rejected += 1
                continue
            if author_outputs.is_work_file(path, st.run_dir, ctx.message):
                continue
            try:
                data = author_outputs.validated_bytes(st.run_dir, path, ctx.message, limit)
            except Exception as exc:
                _log.warning("created file validation failed: type=%s", type(exc).__name__)
                rejected += 1
                continue
        try:
            _save_one(st, path, data, expires, ctx.stop_event)
        except Exception as exc:
            st._created_files_failed = True
            _log.warning("codex created file registration failed for %s: type=%s errno=%s",
                         _masked_run_dir_path(fp, st.run_dir), type(exc).__name__, getattr(exc, "errno", None))
    saved = {Path(row["rel_path"]).suffix.lower() for row in st._created_file_rows}
    if rejected or required - saved or (not saved and not st._created_files_failed):
        st._answer_notices.append(("created_files_failed",
            "指定の形式の成果物がないか、作業用ファイル・内容・容量の検査で保存できないファイルがありました。"))
