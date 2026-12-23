"""背景の受付（`background.submit`）へ渡す共通の入口。"""
from __future__ import annotations

from fastapi import HTTPException

from sherpa.embedding_choice import CostConfirmationRequired
from sherpa.ingest import background
from sherpa.update_wait import UpdateWaiting

from . import base, run_summary


def _dispatch(wid: str, op: str, fingerprint: str, payload: dict | None = None, *,
             extra_registry_keys: tuple[str, ...] = (), initial_progress: dict | None = None,
             created_by: str = "admin") -> tuple[int, bool]:
    """`background.submit` へ委譲する共通ラッパー（登録/更新/削除/参照先変更/再取り込み等、world に触れる操作全般で共通）。
    受付時に O(1) で `ingest_runs` へ `queued` の依頼（操作名＋`payload`）を積み、run_id を戻り値で返す。実行は取り込みワーカーが拾ってから始まる。run 行は常に実際の `wid` に紐付ける。`extra_registry_keys` は多重クリック仲裁で `wid` に加えて見る別名キー（`world_create` の未登録 root 分岐が `_NEW_WORLD_REGISTRY_KEY` を渡す）。
    `initial_progress` は受付時に run 行へ書く進捗（省略時は `_initial_progress()`）。
    同じ資料フォルダに queued／extracting の run があり `op`/`fingerprint` が不一致なら 409、終了処理中（`background.stop_accepting()` 済み）は 503。
    """
    if (payload or {}).get("embedding") == "defer":
        from sherpa import embed_config
        config = embed_config.cfg(probe=False) or {}
        if config.get("provider") == "ollama" and not config.get("dim"):
            raise HTTPException(409, "Ollama の埋め込みの次元が未確認のため、初回は通常の取り込みを行ってください。")
    try:
        accepted = background.submit(wid, op, fingerprint, payload, extra_keys=extra_registry_keys,
                                     created_by=created_by, progress=initial_progress or base._initial_progress())
        run_summary._run_state_forget(wid)
        return accepted
    except CostConfirmationRequired as exc:
        raise HTTPException(409, str(exc)) from exc
    except background.ConflictError as exc:
        raise HTTPException(409, "別の処理が実行中です。しばらくしてからもう一度お試しください") from exc
    except UpdateWaiting as exc:
        raise HTTPException(503, str(exc)) from exc
    except background.ShuttingDownError as exc:
        raise HTTPException(
            503, "サーバーの終了処理中のため受け付けられません。しばらくしてからお試しください") from exc
