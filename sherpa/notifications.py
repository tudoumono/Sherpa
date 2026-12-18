"""非同期処理の完了/要対応の通知。既存のイベント源を読み出すだけで、既読管理はしない（呼ぶたびに現在の状態から組み立てる）。

  a) 取り込み run の完了/失敗（`ingest_runs`）。全利用者に見せる。
  b) OCR の読み取りの一部失敗（`ocr_documents.progress_counts`）。admin のみ。読み終えた文字は文書ごとの公開で grep 用の平文になる。
  c) 自分が所有する共有の期限が近い通知。所有者のみ。
  AI 整形（rag.md の LLM 成形）の完了は通知しない。利用量の記録は整形の成否と独立で、完了の証拠にならない。
admin 限定イベントは `list_notifications(is_admin=...)` が絞る。
"""
from __future__ import annotations

from datetime import datetime, timezone

from . import store, worlds
from .ingest.derived import ocr_routes
from .store import ocr_documents


def _iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return value.isoformat()


_UNNAMED_WORLD_LABEL = "名称未設定の資料フォルダ"


def _world_labels() -> dict[str, str]:
    # world_id を生で見せない。ラベル未設定（空/null）のときだけ平文のプレースホルダに丸める
    out = {}
    for row in store.list_worlds_db():
        wid = row["world_id"]
        label = row.get("label") or ""
        out[wid] = label if label else _UNNAMED_WORLD_LABEL
    return out


def _item(*, kind: str, world: str, world_label: str, status: str, message: str, at,
         admin_only: bool, action: dict | None = None, link: str | None = None) -> dict:
    at_iso = _iso(at) or datetime.now(timezone.utc).isoformat()
    return {
        "id": f"{kind}:{world}:{at_iso}",
        "kind": kind,
        "world": world,
        "world_label": world_label,
        "status": status,
        "message": message,
        "created_at": at_iso,
        "admin_only": admin_only,
        "action": action,
        "link": link,
    }


# ---- a) 取り込み run の完了/失敗（全利用者） ----

def _ingest_run_notifications(labels: dict[str, str]) -> list[dict]:
    items = []
    for wid, label in labels.items():
        run = store.get_latest_run_summary(wid)
        if not run or run.get("status") in ("queued", "extracting"):
            continue
        status = str(run.get("status") or "")
        failed = "failed" in status
        flagged = status == "auto_published_with_flags"
        message = (f"「{label}」の取り込みに失敗しました。取り込み状況をご確認ください。" if failed
                  else f"「{label}」の取り込みは終了しましたが、うまくいかなかった部分があります。取り込み状況をご確認ください。" if flagged
                  else f"「{label}」の取り込みが完了しました。")
        items.append(_item(
            kind="ingest_run", world=wid, world_label=label,
            status="failed" if failed else "warn" if flagged else "done", message=message,
            at=run.get("created_at"), admin_only=False))
    return items


# ---- b) OCR の読み取りの一部失敗（admin のみ） ----

def _ocr_notifications(labels: dict[str, str]) -> list[dict]:
    if not ocr_routes.ocr_enabled():
        return []
    items = []
    for wid, label in labels.items():
        if worlds.observation_tree_dir(wid) is None:
            continue
        counts = ocr_documents.progress_counts(wid)
        if counts["reading_jobs"] > 0:
            continue
        failed = counts["failed"]
        if not failed:
            continue
        message = (f"「{label}」の画像文字認識（OCR）は{counts['processed']}件成功、{failed}件失敗しました。"
                   "失敗した画像の文字は検索に出ません。")
        items.append(_item(
            kind="ocr_pending", world=wid, world_label=label, status="warn", message=message,
            at=counts["updated_at"], admin_only=True))
    return items


_SHARE_LABEL = "会話の共有"


def _share_expiry_notifications(uid: str) -> list[dict]:
    """c) 自分が所有する共有の期限が近い（7 日以内）通知。所有者本人にだけ出す。"""
    now = datetime.now(timezone.utc)
    items = []
    for r in store.list_expiring_shares_for_owner(uid):
        exp = r["expires_at"]
        days = max(1, -(-int((exp - now).total_seconds()) // 86400))  # 切り上げ（残り 0 日表示を避ける）
        title = r.get("title") or "会話"
        items.append(_item(
            kind="share_expiring", world=str(r["share_id"]), world_label=_SHARE_LABEL, status="warn",
            message=f"共有『{title}』の期限が{days}日後（{exp.astimezone().strftime('%Y-%m-%d')}）に切れます。延長できます。",
            at=now, admin_only=False,
            link=f"/ui/chat.html?conv={r['conversation_id']}&share=1"))
    return items


def list_notifications(*, is_admin: bool, uid: str | None = None) -> list[dict]:
    """ホーム画面向けの通知一覧（新しい順）。`is_admin=False` は a)（＋uid 指定時は c）のみ返す。"""
    labels = _world_labels()
    items = _ingest_run_notifications(labels)
    if uid:
        items += _share_expiry_notifications(uid)
    if is_admin:
        items += _ocr_notifications(labels)
    items.sort(key=lambda it: it["created_at"], reverse=True)
    return items
