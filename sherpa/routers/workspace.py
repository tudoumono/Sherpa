"""個人ワークスペースのエンドポイント: `POST/GET /workspace/files`・`DELETE /workspace/files/{file_id}`・`GET /workspace/files/{file_id}/download`・`GET /workspace/search`。
sweep/GC 系（`_sweep_expired_workspace`・`_gc_orphan_workspace_files`・`_run_workspace_maintenance`・`_sweep_expired_on_startup`）は lifespan.py が `maintenance._X()` で呼ぶ（実体は `sherpa/startup/maintenance.py`）。
`sherpa.api` を import しない。
設計: docs/design/users.md「個人の作業領域（workspace）」
"""
from __future__ import annotations

import hashlib
import logging
import os
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from sherpa import store, workspace_limits
from sherpa.deps import _current_user, ensure_workspace
from sherpa.parts.read import personal
from sherpa.schemas_workspace import (
    WorkspaceFileDeleteResponse,
    WorkspaceFilesListResponse,
    WorkspaceFileUploadResponse,
    WorkspaceSearchResponse,
)

_log = logging.getLogger("sherpa")

# router に tags を持たせない（各デコレータの tags と二重になりルート表 golden が一致しなくなる）。
router = APIRouter()

# 個人 workspace のアップロード許可拡張子。テキストと、Office（xlsx・docx・pptx）・PDF。Office・PDF は原本のまま置き MD にしない（古い形式 xls・doc・ppt は読む部品が無いので受け付けない）。
# 上げたものは必ず検索・個人ファイルの道具で読める（許可 ⊆ 検索対象）。workspace 専用の判定で、共有 KB grep（`grep_tool._TEXT_EXT`）とは独立（workspace を RAG に索引化しない）。
_WORKSPACE_ALLOWED_EXT = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".yaml", ".yml",
    ".cbl", ".cob", ".cobol", ".cpy", ".copybook", ".jcl",
    ".sql", ".py", ".sh", ".bat",
    ".xlsx", ".docx", ".pptx", ".pdf",
}
# 検索対象＝個人ファイルの道具が読める形式（`parts/read/personal.READABLE_EXT`）。
_WORKSPACE_SEARCHABLE_EXT = personal.READABLE_EXT
_SEARCH_HITS_MAX = 50
_SEARCH_MAX_BYTES = 256 * 1024
_SEARCH_DEADLINE_SEC = 30.0
# アップロードファイル名の安全チェック（パス成分・制御文字を拒否）。
_SAFE_FILENAME_CHARS = set("._-() ")


def _workspace_files_dir(uid: str) -> Path:
    """個人 workspace の files/ ディレクトリ（必ず base 配下に閉じる）。files/ 自体が symlink なら全エンドポイント（upload/list/delete/search/download）で fail-closed にする（`_confined_path` は symlink 先を信頼ルートにしてしまうため）。"""
    d = ensure_workspace(uid) / "files"
    if d.is_symlink():
        raise HTTPException(404, "ファイルが見つかりません")
    return d


def _flat_name(rel_path) -> bool:
    """台帳の rel_path が files/ 直下の 1 つの名前か（区切り・`..`・`.`・NUL・空を拒む）。"""
    return (isinstance(rel_path, str) and rel_path not in ("", ".", "..")
            and not any(c in rel_path for c in ("/", "\\", "\x00")))


def _confined_path(files_dir: Path, filename: str) -> Path | None:
    """ファイル名を resolve して files_dir 配下に収まることを確認する（symlink 脱出防止）。収まれば確認済みパスを返し、問題があれば None。"""
    target = (files_dir / filename).resolve()
    try:
        target.relative_to(files_dir.resolve())
        return target
    except ValueError:
        return None


def _safe_workspace_filename(raw_name: str) -> str | None:
    """ブラウザアップロード名を workspace 直下の安全なファイル名に正規化する。日本語名は許可し、パス成分は落とし、制御文字・隠しファイル・特殊記号は拒否する。"""
    raw = (raw_name or "").strip()
    if not raw:
        return None
    name = Path(raw.replace("\\", "/")).name.strip()
    name = unicodedata.normalize("NFKC", name)
    if not name or name in (".", "..") or name.startswith(".") or len(name) > 128:
        return None
    if "/" in name or "\\" in name:
        return None
    for ch in name:
        if ord(ch) < 32 or ord(ch) == 127:
            return None
        if ch.isalnum() or ch in _SAFE_FILENAME_CHARS:
            continue
        return None
    return name


# 個人 workspace（アップロード・一覧・削除・grep）。workspace ファイルは共有 KB（ES/Neo4j）へ索引化せず、RAG の引用元に出さない。検索結果は「個人ファイル内ヒット」として別枠で返す。

@router.post("/workspace/files", tags=["個人ワークスペース"], response_model=WorkspaceFileUploadResponse)
async def workspace_file_upload(request: Request, file: UploadFile = File(...)):
    """個人 workspace へファイルをアップロードする（current user のみ）。
    - パストラバーサル・危険なファイル名・サイズ超過・許可外拡張子を拒否する。
    - 同名は上書きする（台帳は upsert）。
    - ES/Neo4j へは索引化しない（台帳のみ）。
    """
    u = await run_in_threadpool(_current_user, request)
    uid = u["uid"]

    # ファイル名の安全確認。
    raw_name = (file.filename or "").strip()
    if not raw_name:
        raise HTTPException(422, "ファイル名が空です")
    # Path 成分を取り出してベース名のみ使う（パストラバーサル防止）。
    safe_name = _safe_workspace_filename(raw_name)
    if not safe_name:
        raise HTTPException(422, "使用できないファイル名です（日本語・英数字・記号 ._-()スペースのみ）")
    ext = Path(safe_name).suffix.lower()
    if ext not in _WORKSPACE_ALLOWED_EXT:
        raise HTTPException(422, f"この形式のファイルは受け付けていません（{ext}）")

    # アップロード上限・有効期間（日数・0 は無期限）は管理画面の設定。
    max_bytes = workspace_limits.max_bytes()
    ttl_days = workspace_limits.ttl_days()

    # チャンク読みで上限を監視し、超えた時点で中断して 413 にする（全読みでの OOM を避ける）。
    chunks: list[bytes] = []
    total = 0
    chunk_size = 65536  # 64KB チャンク。
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(413, f"ファイルサイズが上限（{max_bytes // 1024 // 1024}MB）を超えています")
        chunks.append(chunk)
    data = b"".join(chunks)

    def _finalize() -> dict:
        """workspace dir 確認・sha256・advisory lock 待ち・書込・台帳登録・監査をまとめて threadpool へ退避する（event loop を塞がない）。"""
        # workspace ディレクトリを冪等に確保する。
        files_dir = _workspace_files_dir(uid)
        dest = _confined_path(files_dir, safe_name)
        if dest is None:
            raise HTTPException(422, "ファイルパスが不正です")

        # sha256 を計算する。
        sha = hashlib.sha256(data).hexdigest()
        size = len(data)

        # expires_at を計算する（TTL_DAYS=0 は無期限=NULL）。
        expires_at = (
            datetime.now(timezone.utc) + timedelta(days=ttl_days)
            if ttl_days > 0 else None
        )

        # ファイル書き込み＋台帳登録を、(uid, rel_path) 単位の advisory lock（`workspace_file_lock`）で直列化する。sweep も同じ lock を取る。
        with store.workspace_file_lock(uid, safe_name):
            dest.write_bytes(data)
            # 台帳に登録する（upsert）。`record_workspace_file` は personal_workspace_files だけを書く。
            row = store.record_workspace_file(uid, safe_name, str(dest), size, sha, expires_at=expires_at)

        # 監査（ファイル内容は保存しない）。
        try:
            store.audit(uid, "workspace.file_uploaded", "workspace_file", f"pwf:{row['id']}",
                        detail={"rel_path": safe_name, "size_bytes": size, "sha256": sha[:16] + "…"},
                        outcome="success", severity="info")
        except Exception:
            _log.warning("audit write failed for workspace.file_uploaded (best-effort)")

        return {"ok": True, "id": row["id"], "rel_path": row["rel_path"],
                "size_bytes": row["size_bytes"], "sha256": row["sha256"]}

    return await run_in_threadpool(_finalize)


@router.get("/workspace/files", tags=["個人ワークスペース"], response_model=WorkspaceFilesListResponse)
def workspace_file_list(request: Request):
    """個人 workspace のファイル一覧を返す（current user のみ）。"""
    u = _current_user(request)
    rows = store.list_workspace_files(u["uid"])
    return {"files": [
        {"id": r["id"], "rel_path": r["rel_path"],
         "size_bytes": r["size_bytes"], "created_at": str(r["created_at"]),
         "expires_at": str(r["expires_at"]) if r.get("expires_at") is not None else None}
        for r in rows
    ]}


@router.delete("/workspace/files/{file_id}", tags=["個人ワークスペース"], response_model=WorkspaceFileDeleteResponse)
def workspace_file_delete(file_id: int, request: Request):
    """個人 workspace ファイルを削除する（本人のみ）。物理ファイルも削除する。"""
    u = _current_user(request)
    uid = u["uid"]
    # 台帳から論理削除する（所有者確認込み）。
    row = store.delete_workspace_file(uid, file_id)
    if not row:
        raise HTTPException(404, "ファイルが見つかりません（または削除済み）")
    # 物理ファイルを削除する。台帳は削除済みなので失敗してもエラーにはせず、消せなかったことを応答と監査に残す。
    physical_deleted = True
    try:
        # 実物は今の置き場＋利用者＋rel_path で探す（台帳の original_path は置き場を変える前の絶対パスでありうる）。
        files_dir = _workspace_files_dir(uid)
        if not _flat_name(row["rel_path"]):
            raise ValueError("rel_path")
        p = files_dir / row["rel_path"]
        # relative_to で workspace/files 配下に収まることを確認してから削除する（symlink 脱出・prefix 衝突対策）。
        try:
            p.resolve().relative_to(files_dir.resolve())
            p.unlink(missing_ok=True)
        except ValueError:
            _log.warning("workspace delete: path outside files_dir, skipping unlink: %s", p)
            physical_deleted = False
    except Exception as e:
        _log.warning("workspace file physical delete failed for uid=%s file_id=%s: %s", uid, file_id, e)
        physical_deleted = False
    # 監査。
    try:
        store.audit(uid, "workspace.file_deleted", "workspace_file", f"pwf:{file_id}",
                    detail={"rel_path": row["rel_path"], "physical_deleted": physical_deleted},
                    outcome="success" if physical_deleted else "error",
                    reason=None if physical_deleted else "physical_delete_failed",
                    severity="info" if physical_deleted else "warning")
    except Exception:
        _log.warning("audit write failed for workspace.file_deleted (best-effort)")
    return {"ok": physical_deleted, "id": file_id, "rel_path": row["rel_path"],
            "physical_deleted": physical_deleted}


@router.get("/workspace/files/{file_id}/download", tags=["個人ワークスペース"])
def workspace_file_download(file_id: int, request: Request):
    """個人 workspace ファイルをダウンロードする（本人のみ）。Codex が作成して files/ へ移し台帳登録したファイルを、チャットの「作成したファイル」カードから取得する先でもある。監査に失敗したらダウンロードを許可しない。"""
    u = _current_user(request)
    uid = u["uid"]
    row = store.get_workspace_file(uid, file_id)
    if not row:
        raise HTTPException(404, "ファイルが見つかりません（または削除済み）")
    files_dir = _workspace_files_dir(uid)  # symlink な files/ はヘルパー側で一律 404。
    if not files_dir.is_dir():
        raise HTTPException(404, "ファイルが見つかりません")
    p = _confined_path(files_dir, row["rel_path"])
    # `_confined_path` は resolve 済みパスを返すため `p.is_symlink()` は常に False になる。symlink 拒否は未解決パス側で行う。
    if p is None or (files_dir / row["rel_path"]).is_symlink() or not p.is_file():
        raise HTTPException(404, "ファイルが見つかりません")
    try:
        store.audit(uid, "workspace.file_downloaded", "workspace_file", f"pwf:{file_id}",
                    detail={"rel_path": row["rel_path"]}, outcome="success")
    except Exception:
        # fail-closed: 監査できないダウンロードは許可しない（`doc_download` と同じ）。
        _log.critical("audit write failed for workspace.file_downloaded – blocking download")
        raise HTTPException(500, "ダウンロード処理中にエラーが発生しました")
    return FileResponse(p, filename=row["rel_path"])


@router.get("/workspace/search", tags=["個人ワークスペース"], response_model=WorkspaceSearchResponse)
def workspace_search(request: Request, q: str = Query(..., min_length=1)):
    """個人 workspace の全文検索（current user のみ）。検索範囲は current user の workspace/files/ 配下だけで、共有 KB は混ぜない。返り値は「個人ファイル内ヒット」として明示ラベルを付ける（RAG citation ではない）。
    探し方は個人ファイルの道具（`personal_search`）と同じ部品で、テキストは行を、Office・PDF は中の文字を見る。台帳上 status='uploaded' で、秘匿名でなく読める形式のファイルだけを対象にし、鍵らしい値は伏せる。
    設計: docs/design/users.md「個人の作業領域（workspace）」
    """
    u = _current_user(request)
    uid = u["uid"]
    # 空白のみの q は min_length=1 を通るが全行にマッチしてしまうため拒否する。
    if not q.strip():
        raise HTTPException(422, "検索語が空です")
    ensure_workspace(uid)  # 存在しない場合は冪等に作成する。
    files_dir = _workspace_files_dir(uid)
    q_stripped = q.strip()
    if not files_dir.is_dir():
        return {"query": q_stripped, "source": "個人ファイル内ヒット", "hits": []}
    # 台帳の「生きた」rel_path だけを対象にする（FS の残骸・論理削除済みは探さない）。開くときの symlink 拒否・files/ への封じ込めは部品が行う。
    allowed = frozenset(r for r in store.live_workspace_rel_paths(uid) if personal.valid_rel(r))
    ctx = personal.PersonalContext(Path(os.path.realpath(files_dir)), allowed)
    unsearched: list[str] = []  # 台帳にあるのに読めず、検索できなかったファイル（文字の層の無いページなど一部を読めなかったものを含む）。
    out = personal.search_files(ctx, [q_stripped], deadline=time.monotonic() + _SEARCH_DEADLINE_SEC,
                                max_bytes=_SEARCH_MAX_BYTES, hits_max=_SEARCH_HITS_MAX, skipped=unsearched)
    hits = [{"rel_path": personal.rel_of(h["id"]) or "", "line": h["loc"].get("line"),
             "where": _hit_where(h["loc"]), "text": h["text"].strip(), "match": q_stripped}
            for h in out["hits"]]
    # このヒットは個人 workspace 専用（`personal_workspace_files` 台帳のみ由来で ES/Neo4j は参照しない）。
    return {"query": q_stripped, "source": "個人ファイル内ヒット", "hits": hits, "unsearched": sorted(unsearched)}


def _hit_where(loc: dict) -> str | None:
    """Office・PDF のヒットの位置を画面向けの言葉にする（テキストは行番号で示すので None）。"""
    if loc.get("cell"):
        return f"シート「{loc.get('sheet') or ''}」の {loc['cell']}"
    if loc.get("paragraph") is not None:
        return f"{int(loc['paragraph']) + 1} 段落目"
    if loc.get("table") is not None:
        return f"{int(loc['table']) + 1} 番目の表の {int(loc.get('row') or 0) + 1} 行目"
    if loc.get("slide") is not None:
        return f"{loc['slide']} 枚目のスライド"
    if loc.get("page") is not None:
        return f"{loc['page']} ページ"
    return None
