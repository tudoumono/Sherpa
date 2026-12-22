"""回答のワーカー（取り出しのループ）。受付が表（`chat_turn_runs`）に公開した依頼を取り出し、ターンごとにスレッドで実行する。
外部 API の Codex ジョブ（`codex_jobs`）の取り出しと実行（`codex_jobs_worker`）も、このプロセスで別のループとして動かす。
入口は `python -m sherpa.answer_worker`（`main`）。API とは別のプロセスで動く。
設計: docs/design/chat.md「停止と同時実行」

- 起動: 自分の名前（`claimed_by` に書く値）を決め、生きている間だけ持つ lock を 1 本持ち、心拍（役割 `answer`）を打ち、回収を 1 回走らせる。
  その後は回収のスレッドが `chat_run_journal.recover_loop` で周期の回収を続ける（取り出しを回収で止めない）。外部ジョブの取り出しのループ（`codex_jobs_worker.start`）を起こす。
- 取り出し: `POLL_SECONDS` ごとに、自分と同じ版の公開済みの依頼を全部取り出し、`turn_runner.launch` でスレッドを起こす。取り出しの側に上限は置かない（数は受付が数える）。
  ターンごとに、実行の前にプロキシを通さない宛先を作り直す（全体設定の保存は API のプロセスで行われるため）。
  取り出しの結果が分からなかった回の後は、自分が持つ実行中の行のうち起動していないものを先に起動する（`_Claimer`）。
- 止め方: `stop` が立ったら（`main` では SIGTERM・SIGINT）チャットと外部ジョブの取り出しをやめ、自分が取り出したターンと実行中のジョブに停止を求めて
  合わせて最大 `turn_runner.SHUTDOWN_WAIT_SECONDS` 待ち、終わらないターンは途中経過つきで中断にし、積んだ書き込みを 1 回試し、lock を閉じる。
  停止で止まったジョブは `failed(interrupted)` で終わる。終わらなかったジョブは `running` のまま残り、持ち主が死んだ後の回収が `failed(interrupted)` にする。
- 生死の lock を失ったとき: 心拍のたびに lock の接続で問い合わせを 1 つ送り、失敗したら同じ止め方で止まって、`main` は 0 でない終了コードで終える。
- 守ること: `fastapi`・`starlette` を import しない。
"""
from __future__ import annotations

import logging
import os
import signal
import socket
import sys
import threading
import time
import uuid

from . import app_version, chat_run, chat_run_journal, codex_jobs_worker, proxy_bypass, turn_runner
from .store import chat_runs
from .store import workers as store_workers

_log = logging.getLogger("sherpa")

# 取り出しの間隔（秒）。
POLL_SECONDS = 0.3
# 心拍の間隔（秒）。
BEAT_SECONDS = 10.0
# DB に届かないときに起動をやり直す間隔（秒）。
RETRY_SECONDS = 2.0


def new_worker_id() -> str:
    return f"answer:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


def _beat(worker_id: str, version: str | None, state: str) -> None:
    try:
        store_workers.beat(worker_id, role="answer", app_version=version, state=state, pid=os.getpid())
    except Exception:
        _log.debug("回答のワーカーの心拍の記録に失敗しました（best-effort）", exc_info=True)


def _run_turn(row: dict):
    """取り出した行 1 件の実行の本体（スレッドの中で、プロキシを通さない宛先を今の全体設定で作り直してから、依頼の中身から組み立てる）。"""
    def run(stop_event, emit) -> None:
        proxy_bypass.apply()
        from contextlib import nullcontext

        from . import log_setup
        from .publication.answers import execution
        request = row["request"]
        personal_only = (request.get("candidate") is None and request.get("personal")
                         and request.get("scope_all") is False and request.get("scope_paths") == [])
        access = nullcontext() if personal_only else execution(request["world"], request.get("candidate"), row["user_id"])
        with log_setup.operation("回答処理", turn_id=row.get("turn_id"), conv=row["conversation_ref"]), access:
            chat_run.run_fn_factory_from_request(request)(row["conversation_ref"])(stop_event, emit)
    return run


def _launch(row: dict, worker_id: str) -> None:
    try:
        turn_runner.launch(turn_id=row["turn_id"], uid=row["user_id"], conversation_id=row["conversation_ref"],
                           started_at=row["started_at"], run_fn=_run_turn(row), owner=worker_id,
                           stop_requested=row["stop_requested_at"] is not None)
    except Exception as e:
        _log.warning("チャットのターンを起動できませんでした: turn_id=%s %s: %s", row["turn_id"], type(e).__name__, e)


class _Claimer:
    """取り出しと起動。取り出しの結果が分からなかった回の後は、自分が持つ `running` の行のうち、起動した行より後に取り出したものを先に起動する。
    守ること: 取り出した行は全部 `_launch` へ渡す（起動しないまま持たない）。
    """

    def __init__(self, worker_id: str, version: str | None):
        self.worker_id = worker_id
        self.version = version
        self.launched_upto = None   # 起動まで渡した行の claimed_at の最大
        self.unsure = False

    def cycle(self) -> None:
        if self.unsure:
            self._launch_all(chat_runs.list_claimed(self.worker_id, self.launched_upto))
            self.unsure = False
        self.unsure = True
        rows = chat_runs.claim_turns(self.worker_id, self.version)
        self.unsure = False
        self._launch_all(rows)

    def _launch_all(self, rows: list[dict]) -> None:
        for row in rows:
            _launch(row, self.worker_id)
            if self.launched_upto is None or row["claimed_at"] > self.launched_upto:
                self.launched_upto = row["claimed_at"]


def _start(worker_id: str, version: str | None, stop: threading.Event):
    """① 生死の lock ② 心拍 ③ 回収。DB に届かなければ `RETRY_SECONDS` ごとにやり直す。lock の接続を返す（止まったら None）。"""
    while not stop.is_set():
        try:
            liveness = store_workers.hold_liveness_lock(worker_id)
        except Exception as e:
            _log.warning("回答のワーカーを始められませんでした（DB 不達の可能性・やり直します）: %s: %s", type(e).__name__, e)
            stop.wait(RETRY_SECONDS)
            continue
        _beat(worker_id, version, "idle")
        try:
            recovered = chat_run_journal.recover_unfinished()
            if recovered:
                _log.warning("持ち主の居ないチャットを回収しました: turn_ids=%s", recovered)
        except Exception as e:
            _log.warning("持ち主の居ないチャットの回収に失敗しました: %s: %s", type(e).__name__, e)
        return liveness
    return None


def _liveness_alive(liveness) -> bool:
    """生死の lock の接続で問い合わせを 1 つ送り、通れば True。"""
    try:
        liveness.execute("SELECT 1")
        return True
    except Exception:
        return False


def run(stop: threading.Event, *, worker_id: str | None = None) -> bool:
    """取り出しのループ本体。`stop` が立つまで取り出して実行し、立ったら自分のターンを止めて返る。
    生死の lock を失ったら同じ止め方で止まって True を返す（それ以外は False）。
    """
    worker_id = worker_id or new_worker_id()
    version = app_version.current()
    liveness = _start(worker_id, version, stop)
    if liveness is None:
        return False
    logging.getLogger("sherpa.operations").info("回答のワーカーを開始しました: worker=%s 版=%s", worker_id, version)
    beat_stop = threading.Event()
    lost = threading.Event()

    def _beat_loop() -> None:
        while not beat_stop.wait(BEAT_SECONDS):
            if not _liveness_alive(liveness):
                _log.error("回答のワーカーの生死の lock を失いました。自分のターンを止めて終了します: worker=%s", worker_id)
                lost.set()
                return
            _beat(worker_id, version, "idle")

    beater = threading.Thread(target=_beat_loop, daemon=True, name="answer-worker-heartbeat")
    beater.start()
    recoverer = threading.Thread(target=chat_run_journal.recover_loop, args=(beat_stop,), daemon=True,
                                 name="answer-worker-recover")
    recoverer.start()
    codex_jobs_worker.start(worker_id)
    from .answer_diagnostic import respond
    next_probe = 0.0
    claimer = _Claimer(worker_id, version)
    failures = 0
    try:
        while not stop.is_set() and not lost.is_set():
            try:
                claimer.cycle()
                if time.monotonic() >= next_probe:
                    next_probe = time.monotonic() + 2
                    respond(version)
                failures = 0
            except Exception as e:
                failures += 1
                if failures <= 3:
                    _log.warning("チャットの依頼を取り出せませんでした: %s: %s", type(e).__name__, e)
            stop.wait(POLL_SECONDS)
    finally:
        beat_stop.set()
        _beat(worker_id, version, "stopping")
        # ① 外部ジョブの取り出しを止めて停止の合図 ② チャットを止めて待つ ③ 残りの時間でジョブを待つ（待ち時間は合わせて 1 回分）
        deadline = time.monotonic() + turn_runner.SHUTDOWN_WAIT_SECONDS
        codex_jobs_worker.stop_dispatch()
        interrupted = turn_runner.shutdown_turns(max(0.0, deadline - time.monotonic()), owner=worker_id)
        if interrupted:
            _log.warning("停止時に終わらなかったチャットを中断として記録しました: turn_ids=%s", interrupted)
        left = codex_jobs_worker.wait_jobs(deadline)
        if left:
            _log.warning("停止時に終わらなかった外部ジョブを running のまま残します（回収が failed(interrupted) にします）: job_ids=%s", left)
        turn_runner.flush_pending()
        try:
            liveness.close()
        except Exception:
            pass
    return lost.is_set()


def main(argv: list[str] | None = None) -> int:
    """回答のワーカーのプロセスの入口。① ログ（持ち主 `answer`）② 表の初期化 ③ プロキシを通さない宛先 ④ OpenAI の接続先の確定の印
    （API の起動時と同じ確かめ）⑤ 取り出しのループ。SIGTERM・SIGINT で止まったら終了コードは 0、生死の lock を失って止まったら 1。
    """
    from . import log_setup, proxy_bypass, startup, store
    try:
        log_setup.configure_logging(owner="answer")
    except Exception as e:
        _log.warning("サブシステム別ログの設定に失敗しました（続行します）: %s", e)
    stop = threading.Event()

    def _on_signal(signum, _frame) -> None:
        stop.set()
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    store.init_schema()
    proxy_bypass.apply()
    startup.seed_openai_endpoint_from_env()
    return 1 if run(stop) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
