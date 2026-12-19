"""会話共有と sanitized snapshot。
sanitized snapshot（`create_sanitized_snapshot` → `_safe_share_answer`）は allowlist で再構築し、通常の受領共有の読取（`get_conversation_for_read` → `_strip_shared_message`）は denylist で伏せる。重要度設定ファイルへの参照の除外は両経路が同じ共有ヘルパで独立に行う。
`accept_share` と `delete_conversation`（conversations.py）は同じ conversations 行を `SELECT ... FOR UPDATE` でロックして直列化する。
設計: docs/design/chat.md「共有」
"""
from __future__ import annotations

import hashlib

from psycopg.types.json import Json

from ..module_entrance import install as _install_entrance
from .conversations import SHARE_DEFAULT_EXPIRY_DAYS, SHARE_EFFECTIVE_EXPIRES_SQL, is_personal_tainted
from .db import _connect, _ensure
from .share_content import read as _share_content_read
from .share_content import snapshot as _share_content_snapshot

_install_entrance(__name__, "sherpa.store.share_content", {
    "_safe_claim": "evidence",
    "_safe_evidence_item": "evidence",
    "_safe_evidence_packet": "evidence",
    "_safe_locator": "evidence",
    "_safe_share_card_meta": "evidence",
    "_redact_importance_from_answer_data": "read",
    "_strip_shared_message": "read",
    "get_conversation_for_read": "read",
    "_REDACTED_FILES_TEXT": "snapshot",
    "_REDACTED_TEXT": "snapshot",
    "_SANITIZED_TITLE": "snapshot",
    "_SHARE_SAFE_LENS": "snapshot",
    "_redaction_text": "snapshot",
    "_safe_share_answer": "snapshot",
})
del _install_entrance


def _share_lock_key(share_id) -> int:
    """`accept_share`/`refresh_sanitized_share` 共通の advisory lock key。
    両関数は conversation 行と conversation_shares 行を逆順にロックするため、両関数の先頭（行ロックより前）でこの xact lock を取って直列化する。share_id を sha1 で 64bit キー空間へ写像する。
    """
    return int.from_bytes(hashlib.sha1(f"share_fork_refresh:{share_id}".encode("utf-8")).digest()[:8],
                          "big", signed=True)


def _create_sanitized_snapshot_tx(c, owner_uid: str, source_cid: int) -> int | None:
    """`create_sanitized_snapshot` の本体（呼び出し側が用意した接続 `c` 上で実行する）。新 snapshot の作成と共有/受領ラッパーの付け替えを1トランザクションにするために分離している。契約は `create_sanitized_snapshot` を参照。"""
    conv = c.execute(
        "SELECT version FROM conversations WHERE id=%s AND deleted_at IS NULL",
        (source_cid,)).fetchone()
    if not conv:
        return None
    new = c.execute(
        "INSERT INTO conversations (user_id, version, title, origin, read_only, "
        "  source_conversation_id, contains_personal_workspace) "
        "VALUES (%s,%s,%s,'sanitized_snapshot', TRUE, %s, FALSE) RETURNING id",
        (owner_uid, conv["version"], _share_content_snapshot._SANITIZED_TITLE, source_cid)).fetchone()
    new_cid = new["id"]
    msgs = c.execute(
        "SELECT role, content, lens, answer, personal, sent_to FROM messages "
        "WHERE conversation_id=%s ORDER BY id", (source_cid,)).fetchall()
    # taint 判定は `conversations.py::is_personal_tainted` に集約する。
    prepped = [{"m": m, "tainted": is_personal_tainted(m), "redaction": _share_content_snapshot._redaction_text(m["answer"])} for m in msgs]
    # 2nd pass: user 質問も、直後の assistant が taint なら伏字化する。
    for i, pm in enumerate(prepped):
        if pm["m"]["role"] == "user":
            nxt = next((prepped[j] for j in range(i + 1, len(prepped))
                        if prepped[j]["m"]["role"] == "assistant"), None)
            if nxt and nxt["tainted"]:
                pm["tainted"] = True
                pm["redaction"] = nxt["redaction"]
    for pm in prepped:
        m = pm["m"]
        if pm["tainted"]:  # 個人ターン: Q/A とも伏字・answer は最小化。
            content = pm["redaction"]
            answer = {"headline": content} if m["role"] == "assistant" else None
            lens = None
        else:  # 非個人ターン: content 保持・answer は allowlist 再構築。
            content = m["content"]
            answer = _share_content_snapshot._safe_share_answer(m["answer"])
            lens = m["lens"] if m["lens"] in _share_content_snapshot._SHARE_SAFE_LENS else None
        c.execute(
            "INSERT INTO messages (conversation_id, role, content, lens, route, trace, answer, personal, sent_to) "
            "VALUES (%s,%s,%s,%s,NULL,NULL,%s,FALSE,%s)",  # route/trace は常に落とす。送り先の印は写す。
            (new_cid, m["role"], content, lens,
             Json(answer) if answer is not None else None, m["sent_to"]))
    return new_cid


def create_sanitized_snapshot(owner_uid: str, source_cid: int) -> int | None:
    """会話の sanitized コピー（共有用・凍結スナップショット）を作る。
    - title は固定文言（元 title を漏らさない）。
    - 個人ターン（messages.personal=TRUE）は Q/A とも伏字。非個人ターンは content 保持＋answer を allowlist 再構築。
    - route/trace は常に落とす。lens は enum allowlist のみ。
    - origin='sanitized_snapshot'・read_only・contains_personal_workspace=FALSE。
    利用者が手入力した個人情報は伏字対象外（共有者の責任）。新 conversation id を返す（元が無ければ None）。共有はこの snapshot を指すので取消/期限は snapshot に効く。
    """
    _ensure()
    with _connect() as c:
        return _create_sanitized_snapshot_tx(c, owner_uid, source_cid)


def create_share(cid, owner_uid, token_hash, expires_at, invitee_uids, created_by=None) -> int:
    """共有リンクを作成し招待を登録して share id を返す。`expires_at=None` は作成から既定日数後。"""
    _ensure()
    with _connect() as c:
        sid = c.execute(
            "INSERT INTO conversation_shares (conversation_id, owner_user_id, token_hash, expires_at, created_by) "
            "VALUES (%s,%s,%s,COALESCE(%s, now() + make_interval(days => %s)),%s) RETURNING id",
            (cid, owner_uid, token_hash, expires_at, SHARE_DEFAULT_EXPIRY_DAYS,
             created_by or owner_uid)).fetchone()["id"]
        for iu in invitee_uids:
            c.execute("INSERT INTO conversation_share_invites (share_id, invitee_user_id, invited_by) "
                      "VALUES (%s,%s,%s) ON CONFLICT (share_id, invitee_user_id) DO NOTHING",
                      (sid, iu, created_by or owner_uid))
        return sid


def resolve_share_by_token(token_hash) -> dict | None:
    """token hash → share 行（`active`＝未取消・期限内 を含む）。存在しなければ None。`expires_at` は実効期限。"""
    _ensure()
    with _connect() as c:
        return c.execute(
            "SELECT id, conversation_id, owner_user_id, "
            f"{SHARE_EFFECTIVE_EXPIRES_SQL} AS expires_at, revoked_at, "
            f"(revoked_at IS NULL AND {SHARE_EFFECTIVE_EXPIRES_SQL}>now()) AS active "
            "FROM conversation_shares WHERE token_hash=%s", (token_hash,)).fetchone()


def is_invited(share_id, uid) -> bool:
    _ensure()
    with _connect() as c:
        return bool(c.execute("SELECT 1 FROM conversation_share_invites "
                              "WHERE share_id=%s AND invitee_user_id=%s", (share_id, uid)).fetchone())


class ShareUnavailableError(Exception):
    """受領時の再確認で共有が使えなくなっていた（取消・期限切れ・招待外）。`args[0]` が reason。"""


def accept_share(share_id, uid, *, audit: dict | None = None) -> int:
    """クリックした uid の履歴に受領ラッパー行を作る（同 uid×share は1行・冪等）。wrapper id を返す。
    `audit`（`{"ip_hash","user_agent"}`）を渡すと `share.accepted` の監査を同一トランザクションで書く（失敗すればラッパー作成ごと rollback）。
    取消・有効期限・招待は同一トランザクション内で再確認し、使えなければ `ShareUnavailableError`（状態も監査も書かない）。
    新規 wrapper を作る前に共有元 conversation 行を `SELECT ... FOR UPDATE OF c` でロックし（`delete_conversation` と直列化）、共有元が既に無ければ ValueError。
    `refresh_sanitized_share` とロック順が逆になるため、先頭で `_share_lock_key` の advisory lock を取る。
    """
    _ensure()
    with _connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_share_lock_key(share_id),))
        existing = c.execute(
            "SELECT id FROM conversations WHERE user_id=%s AND share_id=%s "
            "AND origin='received_share' AND deleted_at IS NULL", (uid, share_id)).fetchone()
        # ロック順は 共有元会話 → 共有行（delete_conversation と同順）。
        src = c.execute(
            "SELECT c.id FROM conversation_shares s JOIN conversations c ON c.id=s.conversation_id "
            "WHERE s.id=%s FOR UPDATE OF c", (share_id,)).fetchone()
        if not src:
            raise ValueError(f"共有元の会話が見つかりません（share_id={share_id}）")
        # 共有行を FOR SHARE で押さえたまま、取消/期限切れ/招待外になっていないかを再確認する。
        st = c.execute(
            f"SELECT (revoked_at IS NULL) AS live, ({SHARE_EFFECTIVE_EXPIRES_SQL}>now()) AS fresh "
            "FROM conversation_shares WHERE id=%s FOR SHARE", (share_id,)).fetchone()
        if not st or not st["live"] or not st["fresh"]:
            raise ShareUnavailableError("revoked" if st and not st["live"] else "expired")
        if not c.execute("SELECT 1 FROM conversation_share_invites "
                         "WHERE share_id=%s AND invitee_user_id=%s", (share_id, uid)).fetchone():
            raise ShareUnavailableError("not_invited")
        if existing:
            wid = existing["id"]
        else:
            row = c.execute(
                "INSERT INTO conversations (user_id, version, title, origin, source_conversation_id, "
                "  share_id, shared_by_user_id, received_at, read_only) "
                "SELECT %s, c.version, c.title, 'received_share', c.id, s.id, s.owner_user_id, now(), true "
                "FROM conversation_shares s JOIN conversations c ON c.id=s.conversation_id WHERE s.id=%s "
                "RETURNING id", (uid, share_id)).fetchone()
            wid = row["id"]
        c.execute("UPDATE conversation_share_invites SET accepted_at=now() "
                  "WHERE share_id=%s AND invitee_user_id=%s AND accepted_at IS NULL", (share_id, uid))
        c.execute("UPDATE conversation_shares SET last_used_at=now() WHERE id=%s", (share_id,))
        if audit is not None:
            from sherpa import store as _facade
            srow = c.execute("SELECT conversation_id FROM conversation_shares WHERE id=%s",
                             (share_id,)).fetchone()
            _facade._audit_insert(
                c, uid, "share.accepted", "share", f"share:{share_id}",
                detail={"wrapper_conversation_id": wid, "source_conversation_id": srow["conversation_id"]},
                outcome="success", ip_hash=audit.get("ip_hash"), user_agent=audit.get("user_agent"))
        return wid


def revoke_share(share_id, owner_uid, *, audit: dict | None = None) -> bool:
    """所有者が共有を取消す（行は消さず revoked_at を立てる）。
    `audit` を渡すと、取消が成立したときだけ `share.revoked` の監査を同一トランザクションで書く（失敗すれば取消ごと rollback）。
    """
    _ensure()
    with _connect() as c:
        n = c.execute("UPDATE conversation_shares SET revoked_at=now() "
                      "WHERE id=%s AND owner_user_id=%s AND revoked_at IS NULL",
                      (share_id, owner_uid)).rowcount
        if n > 0 and audit is not None:
            from sherpa import store as _facade
            _facade._audit_insert(c, owner_uid, "share.revoked", "share", f"share:{share_id}",
                                  outcome="success", ip_hash=audit.get("ip_hash"),
                                  user_agent=audit.get("user_agent"))
    return n > 0


SHARE_EXPIRY_NOTICE_DAYS = 7  # 所有者へ「もうすぐ期限切れ」を通知する残り日数。


def extend_share(share_id, owner_uid, days: int, *, audit: dict | None = None):
    """所有者が共有の期限を `now()+days` 日へ延ばす（取消済みは不可・期限切れは可）。
    成立すれば新しい実効期限（tz-aware datetime）を返す。存在しない/所有者不一致/取消済みは None。`audit` を渡すと `share.extended` の監査を同一トランザクションで書く（失敗すれば rollback）。
    """
    _ensure()
    with _connect() as c:
        row = c.execute(
            "UPDATE conversation_shares SET expires_at=now() + make_interval(days => %s) "
            "WHERE id=%s AND owner_user_id=%s AND revoked_at IS NULL RETURNING expires_at",
            (days, share_id, owner_uid)).fetchone()
        if row is None:
            return None
        if audit is not None:
            from sherpa import store as _facade
            _facade._audit_insert(c, owner_uid, "share.extended", "share", f"share:{share_id}",
                                  detail={"days": days, "expires_at": row["expires_at"].isoformat()},
                                  outcome="success", ip_hash=audit.get("ip_hash"),
                                  user_agent=audit.get("user_agent"))
        return row["expires_at"]


def list_expiring_shares_for_owner(owner_uid, within_days: int = SHARE_EXPIRY_NOTICE_DAYS) -> list[dict]:
    """`owner_uid` が所有し、実効期限が今から `within_days` 日以内に来る（未取消・未失効の）共有を期限が近い順に返す。
    サニタイズ共有は元会話のタイトル・id を返す。返す列: share_id・conversation_id・title・expires_at。
    """
    _ensure()
    eff = SHARE_EFFECTIVE_EXPIRES_SQL.replace("expires_at", "s.expires_at").replace("created_at", "s.created_at")
    with _connect() as c:
        return c.execute(
            f"SELECT s.id AS share_id, src.id AS conversation_id, src.title, {eff} AS expires_at "
            "FROM conversation_shares s JOIN conversations t ON t.id=s.conversation_id "
            "JOIN conversations src ON src.id = COALESCE(t.source_conversation_id, t.id) "
            "WHERE s.owner_user_id=%s AND s.revoked_at IS NULL AND src.deleted_at IS NULL "
            f"  AND {eff}>now() AND {eff}<=now() + make_interval(days => %s) "
            f"ORDER BY {eff}", (owner_uid, within_days)).fetchall()


# フォーク（「この会話を引き継いで質問」）。

class ForkNotAllowedError(Exception):
    """フォーク不可。`args[0]` に reason: `"not_received_share"`（受領共有ラッパーでない）・`"share_unavailable"`（共有が取消/期限切れ/招待外）・`"personal_blocked"`（元会話が個人 workspace を参照）。"""


def _fork_title(conv: dict, messages: list) -> str:
    """フォーク先タイトル。通常共有からは元 title をそのまま複製する。
    サニタイズ共有（固定文言）からは、複製する messages のうち最初の伏字でない user 発言の先頭40文字（`strip()[:40]`）を title にし、無ければ「引き継いだ会話」。元会話の title は参照しない。
    """
    if conv["title"] != _share_content_snapshot._SANITIZED_TITLE:
        return conv["title"]
    for m in messages:
        if m["role"] == "user" and m["content"] not in _share_content_snapshot._REDACTED_TEXTS:
            t = (m["content"] or "").strip()[:40]
            if t:
                return t
    return "引き継いだ会話"


def fork_received_share(uid, wid, *, ip_hash=None, user_agent=None) -> int:
    """受領共有ラッパー `wid` を、`uid` 自身の新しい会話として複製する。
    複製元は `get_conversation_for_read(uid, wid)` と同じ検証・同じ本文（伏字済み）。新会話は `origin='own'`・`read_only=FALSE`・`contains_personal_workspace=FALSE` で、`forked_from_share_id`/`forked_from_user_id`/`forked_at` を持つ。同じラッパーから何度でもフォークできる。
    複製と監査（`share.forked`）は同一トランザクションで書く（監査が失敗すれば複製も rollback）。`_audit_insert` は facade 属性経由で実行時に解決する。
    returns 新会話 id。raises `LookupError`（`wid` が存在しない/自分のものでない/削除済み）、`ForkNotAllowedError`（受領共有でない・共有が無効・個人ブロック）。監査 INSERT の失敗はそのまま伝播する。
    """
    _ensure()
    from sherpa import store as _facade
    got = _share_content_read.get_conversation_for_read(uid, wid)
    if got is None:
        raise LookupError(f"会話が見つかりません（wid={wid}）")
    conv = got["conversation"]
    if conv["origin"] != "received_share":
        raise ForkNotAllowedError("not_received_share")
    if got.get("share_status") in ("unavailable", "personal_blocked"):
        raise ForkNotAllowedError(got["share_status"])
    with _connect() as c:
        new = c.execute(
            "INSERT INTO conversations (user_id, version, title, origin, read_only, "
            "  contains_personal_workspace, forked_from_share_id, forked_from_user_id, forked_at) "
            "VALUES (%s,%s,%s,'own', FALSE, FALSE, %s,%s, now()) RETURNING id",
            (uid, conv["version"], _fork_title(conv, got["messages"]), conv["share_id"], conv["shared_by_user_id"])
        ).fetchone()
        new_cid = new["id"]
        from . import fork_messages
        fork_messages.copy_messages(c, new_cid, got["messages"])
        _facade._audit_insert(
            c, uid, "share.forked", "share",
            f"share:{conv['share_id']}" if conv.get("share_id") is not None else None,
            detail={"wrapper_conversation_id": wid, "new_conversation_id": new_cid,
                    "source_conversation_id": conv.get("source_conversation_id")},
            outcome="success", severity="info", ip_hash=ip_hash, user_agent=user_agent)
        return new_cid


# 再共有（「スナップショットを更新」）。

class ShareNotSanitizedError(Exception):
    """通常共有（元会話をライブ参照）への refresh 要求（409 相当）。"""


def refresh_sanitized_share(owner_uid, share_id, *, audit: dict | None = None) -> dict:
    """サニタイズ共有のスナップショットを最新の内容へ取り直す。リンク・招待・期限は不変。
    `audit` を渡すと `share.refreshed` の監査を同一トランザクションで書く（失敗すれば更新ごと rollback）。
    通常共有には `ShareNotSanitizedError` を送出する。
    手順（1トランザクション）:
    ① 対象 share 行を `FOR UPDATE` でロックする。
    ② 所有者確認と、現行 snapshot の `source_conversation_id` から元会話が生きているかの確認を行う。
    ③ 新 snapshot を `_create_sanitized_snapshot_tx` で作る。
    ④ `conversation_shares.conversation_id`/`refreshed_at` を新 snapshot へ更新する。
    ⑤ 受領ラッパーの `source_conversation_id` を新 snapshot へ付け替える。
    ⑥ 旧 snapshot 行を `deleted_at=now()`（soft delete）にする。⑤は⑥より先に行う。
    期限切れでも更新は許す。存在しない/取消済み/元会話が削除済みは `LookupError`、所有者不一致は `PermissionError`（行の存在を確かめた後で判定する）。
    returns `{"share_id", "old_snapshot_id", "new_snapshot_id", "source_conversation_id", "refreshed_at"}`。
    `accept_share` とロック順が逆のため、先頭で `_share_lock_key` の advisory lock を取る。
    """
    _ensure()
    with _connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_share_lock_key(share_id),))
        share = c.execute(
            "SELECT id, conversation_id, owner_user_id, revoked_at "
            "FROM conversation_shares WHERE id=%s FOR UPDATE", (share_id,)).fetchone()
        if not share:
            raise LookupError(f"共有が見つかりません（share_id={share_id}）")
        if share["owner_user_id"] != owner_uid:
            raise PermissionError("所有者のみ更新できます")
        if share["revoked_at"] is not None:
            raise LookupError(f"共有が見つかりません（share_id={share_id}）")
        old_snapshot = c.execute(
            "SELECT id, origin, source_conversation_id FROM conversations "
            "WHERE id=%s AND deleted_at IS NULL", (share["conversation_id"],)).fetchone()
        if not old_snapshot:
            raise LookupError(f"共有対象の会話が見つかりません（share_id={share_id}）")
        if old_snapshot["origin"] != "sanitized_snapshot":
            raise ShareNotSanitizedError("この共有は常に最新の内容を表示します")
        source_cid = old_snapshot["source_conversation_id"]
        source_conv = c.execute(
            "SELECT id FROM conversations WHERE id=%s AND deleted_at IS NULL",
            (source_cid,)).fetchone() if source_cid is not None else None
        if not source_conv:
            raise LookupError(f"元会話が見つかりません（source_conversation_id={source_cid}）")
        new_snapshot_id = _create_sanitized_snapshot_tx(c, owner_uid, source_cid)
        if new_snapshot_id is None:
            raise LookupError(f"元会話が見つかりません（source_conversation_id={source_cid}）")
        refreshed = c.execute(
            "UPDATE conversation_shares SET conversation_id=%s, refreshed_at=now() "
            "WHERE id=%s RETURNING refreshed_at", (new_snapshot_id, share_id)).fetchone()
        c.execute(
            "UPDATE conversations SET source_conversation_id=%s "
            "WHERE origin='received_share' AND share_id=%s AND deleted_at IS NULL",
            (new_snapshot_id, share_id))
        c.execute("UPDATE conversations SET deleted_at=now() WHERE id=%s", (old_snapshot["id"],))
        if audit is not None:
            from sherpa import store as _facade
            _facade._audit_insert(
                c, owner_uid, "share.refreshed", "share", f"share:{share_id}",
                detail={"old_snapshot_id": old_snapshot["id"], "new_snapshot_id": new_snapshot_id,
                        "source_conversation_id": source_cid},
                outcome="success", severity="info", ip_hash=audit.get("ip_hash"),
                user_agent=audit.get("user_agent"))
        return {"share_id": share_id, "old_snapshot_id": old_snapshot["id"],
                "new_snapshot_id": new_snapshot_id, "source_conversation_id": source_cid,
                "refreshed_at": refreshed["refreshed_at"]}


def list_shares_for_conversation(owner_uid, cid) -> list[dict]:
    """`cid`（所有者の元会話）を対象にした共有一覧（所有者専用）。
    通常共有（`share.conversation_id=cid`）とサニタイズ共有（現行 snapshot の `source_conversation_id=cid`）の両方を返す。招待者一覧（`invitees`）の表示名は `users.display_name` の LEFT JOIN で解決する。
    """
    _ensure()
    with _connect() as c:
        rows = c.execute(
            "SELECT s.id AS share_id, (t.origin='sanitized_snapshot') AS sanitized, "
            "  s.created_at, "
            f"  COALESCE(s.expires_at, s.created_at + interval '{SHARE_DEFAULT_EXPIRY_DAYS} days') AS expires_at, "
            "  s.revoked_at, s.refreshed_at, s.last_used_at "
            "FROM conversation_shares s JOIN conversations t ON t.id = s.conversation_id "
            "WHERE s.owner_user_id=%s AND (t.id=%s OR t.source_conversation_id=%s) "
            "ORDER BY s.created_at DESC",
            (owner_uid, cid, cid)).fetchall()
        out = []
        for r in rows:
            invitees = c.execute(
                "SELECT i.invitee_user_id AS uid, u.display_name AS name, i.accepted_at "
                "FROM conversation_share_invites i LEFT JOIN users u ON u.uid=i.invitee_user_id "
                "WHERE i.share_id=%s ORDER BY i.created_at", (r["share_id"],)).fetchall()
            out.append({**r, "invitees": invitees})
        return out
