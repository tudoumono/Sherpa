"""作業領域の新規ファイルを回収し、作成の依頼であれば個人領域に登録する。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from ... import answer_kinds, workspace_limits
from ..base import _log
from .process import _masked_run_dir_path
from . import plan_ledger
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


def _collect_new_files(st, decision, run_dir, _before_ws_files, codex_created_files, marp_bin, chrome_path):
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
        _mds = [p for p in new_authoring if p.suffix == ".md"]
        _marp_failed_formats: list = []
        _rendered = marp_render.render_outputs(
            [p for p in _mds if marp_render.is_marp_markdown(p)],
            marp_bin=marp_bin(), chrome_path=chrome_path(),
            theme_dirs=[run_dir / ".agents" / "skills" / "marp" / "themes",
                        _SKILLS_BASE / "marp" / "themes"],
            containment_root=run_dir, failures=_marp_failed_formats)  # 入出力を run_dir 内実体に強制
        codex_created_files.extend(str(p) for p in _rendered)
        st._marp_failed_formats = sorted(set(_marp_failed_formats))
        # marp の原稿があるのに 1 つも書き出せなかった（marp 未導入・全形式の失敗）ときは注記する。
        if any(marp_render.is_marp_markdown(p) for p in _mds) and not _rendered:
            st._marp_failed = True
    except Exception as e:
        st._marp_failed = True
        _log.warning("marp_render: レンダ処理が例外で終了（fail-open）: %s", e)


def register_extension_output(ctx, st, decision, spec):
    """拡張で指定したファイルは正常終了と検証の両方を満たす場合のみ登録する。"""
    from ...extension_outputs import validated_file

    if (not st.run_dir or not answer_kinds.kind(decision["lens"]).keeps_files or not st.answer
            or st._turn_failed or st._stream_error or st._codex_stopped_early or st.attempt_returncode != 0
            or st._wall_clock_state["hit"] or (ctx.stop_event is not None and ctx.stop_event.is_set())):
        st._answer_notices.append(("created_files_failed", "処理が完了しなかったためファイルを登録していません。"))
        return
    try:
        path, data = validated_file(st.run_dir, st._before_ws_files, spec, workspace_limits.max_bytes())
    except (OSError, ValueError):
        st._answer_notices.append(("created_files_failed",
            f"{spec['format'].upper()} の成果物がないか、件数・形式・容量が不正なため保存していません。"))
        return
    if ctx.stop_event is not None and ctx.stop_event.is_set():
        return
    st.codex_created_files.append(str(path))
    register_created_files(st, validated=data)


def _save_validated(dst, data):
    # 検査後に作業ファイルが差し替わっても、検査したバイト列だけを登録する。
    stream = dst.open("xb")
    try:
        with stream:
            stream.write(data)
    except OSError:
        dst.unlink(missing_ok=True)
        raise


def register_created_files(st, *, validated=None):
    """作成されたファイルを `files/` へ移して台帳に登録する（失敗は `st._created_files_failed` に印を残して続行）。"""
    uid, run_dir, ws_files = st.uid, st.run_dir, st.ws_files
    codex_created_files = st.codex_created_files
    _created_file_rows = st._created_file_rows
    try:
        from ... import store as _store
        import datetime as _dt
        import shutil as _shutil
        _ttl_days = workspace_limits.ttl_days()
        _expires = (
            _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=_ttl_days)
            if _ttl_days > 0 else None
        )
        # ws_files が有効（非 symlink）なら files/ に移動して登録する。symlink の場合は登録スキップ（fail-closed）。files/ 移動時に同名ファイルが存在する場合は別名化する（上書き禁止）。
        _dest_dir = ws_files if (ws_files is not None and ws_files.is_dir()) else None
        if _dest_dir is None:
            # symlink or files/ が使えない → fail-closed（登録なし・grep/delete 対象外）。成果物は run_dir に残ったままなので、保存失敗として run_dir を消さず残し、回答へ注記する。
            st._created_files_failed = True
            _log.warning("codex created files could not be registered: files/ unavailable "
                        "(run_dir=%s)", run_dir.name)
        else:
            for _fp in codex_created_files:
                try:
                    _p = Path(_fp)
                    if validated is None and not _p.is_file():
                        continue
                    _stem, _suf = _p.stem, _p.suffix
                    # 同名回避の名前確定も lock 内で行う（並行 HTTP upload と衝突して live ファイルを move で上書きするのを防ぐ）。候補名ごとに lock を取り、「物理未存在かつ生きた台帳なし」を確認できた名前にだけ move+登録する。
                    _i = 0
                    while _i <= 10000:  # 無限ループ防止
                        _rel = _p.name if _i == 0 else f"{_stem}_{_i}{_suf}"
                        _dst = _dest_dir / _rel
                        with _store.workspace_file_lock(uid, _rel):
                            if _dst.exists() or not _store.no_live_upload_for_path(uid, _rel):
                                _i += 1
                                continue  # この名前は埋まっている → 次 suffix へ
                            if validated is not None:
                                _save_validated(_dst, validated)
                            else:
                                _shutil.move(str(_p), str(_dst))
                            try:
                                _data = validated if validated is not None else _dst.read_bytes()
                                _sha = hashlib.sha256(_data).hexdigest()
                                _row = _store.record_workspace_file(
                                    uid, _rel, str(_dst), len(_data), _sha, expires_at=_expires, origin="ai")
                                _created_file_rows.append(_row)  # created_files カード用
                            except Exception:
                                # move は成功したが台帳登録に失敗した場合は、files/ に台帳の無い孤児を残さないよう同じ lock 内で run_dir 側へ戻す（回収は run_dir 保持側の責務に一本化する）。
                                try:
                                    if validated is not None:
                                        _dst.unlink(missing_ok=True)
                                    else:
                                        _shutil.move(str(_dst), str(_p))
                                except Exception as _move_back_err:
                                    # 差し戻し（2回目の move）にも失敗した場合は、黙って握り潰さず明示的に記録する。`OSError`/`shutil.Error` は絶対パスを本文に含むため、相対パスと型・errno だけ残す。
                                    st._created_files_failed = True
                                    _log.warning(
                                        "codex created file could not be moved back to "
                                        "run_dir after registration failure (orphaned in "
                                        "files/): %s: type=%s errno=%s",
                                        _masked_run_dir_path(_fp, run_dir),
                                        type(_move_back_err).__name__,
                                        getattr(_move_back_err, "errno", None))
                                raise
                        break
                    else:
                        # 同名回避の候補（`_i` が 10001 通り）をすべて使い切った＝この成果物は保存できていない。
                        st._created_files_failed = True
                        _log.warning("codex created file: no free file name after %d candidates: %s",
                                    _i, _masked_run_dir_path(_fp, run_dir))
                except Exception as e:
                    # 通常の move 失敗も、差し戻し失敗と同じく型と errno だけ記録する（フルパスは出さない）。
                    st._created_files_failed = True
                    _log.warning("codex created file move/registration failed for %s: type=%s errno=%s",
                                _masked_run_dir_path(_fp, run_dir),
                                type(e).__name__, getattr(e, "errno", None))
    except Exception as e:
        # 個別ファイルのループへ入る前の設定段階（store import・_expires 計算等）の失敗。この時点で全件が run_dir に残ったまま。
        st._created_files_failed = True
        _log.warning("codex created files registration setup failed (run_dir=%s): %s",
                    run_dir.name, e)
