"""取り込みワーカーは配送待ちに保存した通知を API の送り手に任せる。"""
from types import SimpleNamespace


def test_worker_exits_without_claiming_outbox(monkeypatch):
    from sherpa import log_setup, outbox_sender
    from sherpa.ingest import ingest_worker as worker

    events = []
    monkeypatch.setattr(log_setup, "configure_logging", lambda **kw: None)
    monkeypatch.setattr(worker.signal, "signal", lambda *a: None)
    monkeypatch.setattr(worker.store, "init_schema", lambda: None)
    monkeypatch.setattr(worker.proxy_bypass, "apply", lambda: None)
    monkeypatch.setattr(worker.store_workers, "hold_liveness_lock",
                        lambda wid: SimpleNamespace(close=lambda: events.append("closed")))
    monkeypatch.setattr(worker.store_workers, "purge_old", lambda: None)
    monkeypatch.setattr(worker._Beat, "start", lambda self: None)
    monkeypatch.setattr(worker._Beat, "stop", lambda self, state: None)
    monkeypatch.setattr(worker, "recover_orphans", lambda: None)
    monkeypatch.setattr(worker, "_resume", lambda: None)
    monkeypatch.setattr(worker, "_wait_and_process", lambda *a: events.append("processed"))
    monkeypatch.setattr(outbox_sender, "run_due", lambda *a, **kw: events.append("delivery"))
    monkeypatch.setattr(worker.webhooks.outbox, "pending_count", lambda kinds: 1)
    assert worker.main() == 0
    assert events == ["processed", "closed"]
