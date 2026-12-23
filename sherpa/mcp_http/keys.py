"""窓口の鍵の確かめと、鍵 × MCP セッションごとの道具の文脈。
鍵の台帳は `sherpa.store.mcp_keys`。文脈に無い設定（秘密・管理者の除外の規則）は窓口が自分の DB・環境から読む。
設計: docs/design/codex.md「MCP の道具」
"""
from __future__ import annotations

import itertools
import logging
import os
import threading
import time
from dataclasses import dataclass, field

import anyio.to_thread
from mcp.server.auth.provider import AccessToken

from .. import mcp_context, mcp_view_record, path_rules
from ..store import mcp_keys
from .close_journal import CloseJournal
from .limits import TurnLine

_log = logging.getLogger(__name__)
_LOG_IDS = itertools.count((os.getpid() << 20) + 1)   # 守ること: 窓口を起こし直しても前のプロセスの記録の番号と重ねない
ATTEMPT_ENV = "SHERPA_MCP_ATTEMPT_NO"
ATTEMPT_HEADER = "x-sherpa-attempt-no"
SWEEP_INTERVAL_SEC = 30.0
MAX_PENDING_CLOSES = 4096
CLEAR_LOCK_WAIT_SEC = 5.0
PURGE_INTERVAL_SEC = 3600.0
PROCESS_FALLBACK_ENV = ("SHERPA_MCP_TOOL_DEADLINE_SEC", "SHERPA_MCP_RERANK")


def purge_stale_keys() -> int:
    """鍵の台帳から、期限切れ・無効化から時間の経った行を消して件数を返す。DB が失敗したら警告を 1 行出して 0。"""
    try:
        return mcp_keys.purge_stale()
    except Exception as e:
        _log.warning("鍵の台帳の古い行を消せませんでした（%s）", type(e).__name__)
        return 0


def parse_attempt_no(value) -> int | None:
    """何回目の実行かのヘッダーの値。正の整数（9 桁まで）だけ受け付け、ほかは捨てる。"""
    text = (value or "").strip()
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 9 and int(text) > 0 else None


class KeyVerifier:
    """Bearer の鍵を台帳で確かめる（`TokenVerifier`）。無効化・期限切れ・知らない鍵は None＝401。"""

    def __init__(self, registry: ContextRegistry):
        self.registry = registry

    def _lookup(self, token: str):
        row = mcp_keys.lookup_key(token)
        if row is None or self.registry.denied(token, int(row["id"])):
            return None
        return row

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            row = await anyio.to_thread.run_sync(self._lookup, token)
        except Exception:
            # 共通認証の失敗時も /close には終了要求を記録させる。/mcp は未認証で拒否する。
            return None
        if row is None:
            return None
        return AccessToken(token=token, client_id=str(row["id"]), scopes=[], subject=row["user_id"],
                           expires_at=int(row["expires_at"].timestamp()))


@dataclass
class Entry:
    key_id: int
    expires_at: float
    ctx: mcp_context.McpContext
    key_hash: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)
    turn: TurnLine = field(default_factory=TurnLine)   # ふつうの道具の呼び出しの順番（待ち行列の枠を取る前に待つ）
    closed: bool = False   # 捨てた文脈。順番を待つ呼び出しは待ちをやめ、待ち行列にいた呼び出しは錠を取った直後に見て、動かさずに断る


def build_context(row: dict, attempt_no: int | None = None) -> mcp_context.McpContext:
    """鍵の行から文脈を作る（`attempt_no` は何回目の実行かで、鍵の文脈の値より優先する）。管理者の除外の規則は、鍵の文脈に無ければ窓口が DB から読む（読めなければ `PathRulesUnavailable`）。"""
    env = {k: v for k in PROCESS_FALLBACK_ENV if (v := os.environ.get(k))}
    env.update(row["context"])
    env["SHERPA_MCP_WORLD"] = row["world"]
    if attempt_no:
        env[ATTEMPT_ENV] = str(attempt_no)
    if path_rules.ENV_KEY not in env:
        env.update(path_rules.snapshot_env(row["world"]))
    ctx = mcp_context.McpContext(env)
    ctx.log_id = next(_LOG_IDS)
    return ctx


def _close_context(entry: Entry, wait_sec: float | None = None) -> None:
    """捨てる文脈の呼び出し記録の、書けなかった分の印の行を、文脈の錠の中（走っている呼び出しが終わってから）で書く。
    `wait_sec` を超えても錠が取れなければ、錠なしで書く（終了処理を止めない）。"""
    got = entry.lock.acquire(timeout=-1 if wait_sec is None else wait_sec)
    try:
        if entry.ctx.call_log_writer is not None:
            entry.ctx.call_log_writer.flush_marker()
    finally:
        if got:
            entry.lock.release()


class ContextRegistry:
    """(鍵の id, MCP セッション, 何回目の実行か) → 文脈。鍵が失効・期限切れになったら捨てる。
    画像として開いたページの記録は鍵ごとに 1 つで、同じ鍵の文脈（別の MCP セッション・別の回）が同じものを持つ。"""

    def __init__(self, sweep_interval: float = SWEEP_INTERVAL_SEC):
        self._entries: dict[tuple[int, str, int], Entry] = {}
        self._closed: set[int] = set()   # 閉じ口で閉じた鍵。無効にするまでの間に文脈を作り直させない
        self._key_locks: dict[int, threading.Lock] = {}   # 鍵ごとに 1 件だけ動かす道具（`limits.WAITING_TOOLS`）の錠
        self._view_records: dict[int, mcp_view_record.ViewRecord] = {}   # 鍵ごとの、画像として開いたページの記録
        self._journal = CloseJournal()
        self._pending_closes, self._overflow, self._closed_through = self._journal.load()
        self._unsaved = None
        self._guard = threading.Lock()
        self._sweep_interval = sweep_interval
        self._last_sweep = time.monotonic()

    def __len__(self) -> int:
        return len(self._entries)

    def defer_close(self, token: str) -> None:
        """DB 不通時に届いた終了要求。確認できていないハッシュは追い出さない。"""
        digest = mcp_keys.hash_key(token)
        with self._guard:
            try:
                self._pending_closes, self._overflow, self._closed_through = self._journal.update(
                    add=digest, limit=MAX_PENDING_CLOSES)
            except (OSError, ValueError, KeyError, TypeError):
                self._unsaved = object()
                _log.error("道具の終了要求を保存できませんでした。鍵の利用を停止します")
            ids = {e.key_id for e in self._entries.values() if e.key_hash == digest}
        for key_id in ids:
            self.close_key(key_id)

    def _denied(self, digest: str, key_id: int) -> bool:
        return (self._unsaved is not None or key_id in self._closed or digest in self._pending_closes
                or self._overflow is not None or key_id <= self._closed_through)

    def denied(self, token: str, key_id: int) -> bool:
        digest = mcp_keys.hash_key(token)
        with self._guard:
            if self._denied(digest, key_id):
                return True
        hashes, mark, cutoff = self._journal.load()
        return digest in hashes or mark is not None or key_id <= cutoff

    def _sweep_closes(self) -> None:
        with self._guard:
            pending, overflow, unsaved = self._pending_closes.copy(), self._overflow, self._unsaved
        if not pending and overflow is None and not unsaved:
            return
        revoked, cutoff = mcp_keys.complete_closes(pending, overflow is not None or unsaved is not None)
        with self._guard:
            self._closed.update(revoked)
            self._pending_closes, self._overflow, self._closed_through = self._journal.update(
                completed=pending, overflow=overflow, cutoff=cutoff)
            if self._unsaved is unsaved:
                self._unsaved = None

    def entry_for(self, token: str, key_id: int, session_id: str | None, attempt_no: int | None = None) -> Entry:
        self.sweep_if_due()
        digest = mcp_keys.hash_key(token)
        slot = (key_id, session_id or "", attempt_no or 0)
        with self._guard:
            hit = self._entries.get(slot)
            closed = self._denied(digest, key_id)
        if closed:
            raise PermissionError("鍵は閉じられました")
        if hit is not None:
            return hit
        row = mcp_keys.lookup_key(token)
        if row is None:
            raise PermissionError("鍵が無効です")
        built = Entry(key_id, row["expires_at"].timestamp(), build_context(row, attempt_no), key_hash=digest)
        with self._guard:
            if self._denied(digest, key_id):
                raise PermissionError("鍵は閉じられました")
            entry = self._entries.setdefault(slot, built)
            entry.ctx.view_record = self._view_records.setdefault(key_id, entry.ctx.view_record)
            return entry

    def key_lock(self, key_id: int) -> threading.Lock:
        """鍵ごとの錠（同じ鍵の別の MCP セッション・別の回も同じ錠）。"""
        with self._guard:
            return self._key_locks.setdefault(key_id, threading.Lock())

    def close_key(self, key_id: int) -> int:
        """鍵のすべての文脈を捨てて、捨てた数を返す（印の行を書き終えてから戻る）。以後この鍵では文脈を作らない。"""
        with self._guard:
            self._closed.add(key_id)
            self._key_locks.pop(key_id, None)
            self._view_records.pop(key_id, None)
            gone = [self._entries.pop(s) for s in [s for s, e in self._entries.items() if e.key_id == key_id]]
            for e in gone:
                e.closed = True
        for e in gone:
            _close_context(e)
        return len(gone)

    def sweep_if_due(self) -> None:
        if time.monotonic() - self._last_sweep >= self._sweep_interval:
            self.sweep()

    def sweep(self) -> int:
        """失効・期限切れの鍵の文脈を捨てて、捨てた数を返す。
        ① いまある鍵の id を控える ② DB に生きている鍵を聞く ③ 控えた鍵のうち生きていない分だけを捨てる。
        守ること: ②の間に増えた鍵・閉じられた鍵は DB に聞いていないので、③で捨てない・忘れない。"""
        self._last_sweep = time.monotonic()
        with self._guard:
            ids = {e.key_id for e in self._entries.values()} | self._closed
        try:
            self._sweep_closes()
            live = mcp_keys.live_key_ids(ids)
        except Exception as e:
            _log.warning("失効した鍵の文脈を片付けられませんでした（%s）", type(e).__name__)
            return 0
        lost = ids - live
        now = time.time()
        with self._guard:
            self._closed -= lost
            dead = [s for s, e in self._entries.items() if e.key_id in lost or e.expires_at <= now]
            gone = [self._entries.pop(s) for s in dead]
            live_keys = {e.key_id for e in self._entries.values()}
            for key_id in [k for k in self._key_locks if k not in live_keys]:
                del self._key_locks[key_id]
            for key_id in [k for k in self._view_records if k not in live_keys]:
                del self._view_records[key_id]
            for e in gone:
                e.closed = True
        for e in gone:
            _close_context(e)
        return len(dead)

    def clear(self) -> None:
        with self._guard:
            gone = list(self._entries.values())
            self._entries.clear()
            self._key_locks.clear()
            self._view_records.clear()
            for e in gone:
                e.closed = True
        for e in gone:
            _close_context(e, CLEAR_LOCK_WAIT_SEC)
