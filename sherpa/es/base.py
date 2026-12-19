"""ES への接続・索引名・設定の読み取り（`_req`・`available`）。"""
from __future__ import annotations

import contextvars
import hashlib
import http.client
import io
import json
import logging
import os
import re
import urllib.error
import urllib.request
from contextlib import contextmanager


_log = logging.getLogger("sherpa")
_TIMEOUT = 30
_embed_log = logging.getLogger("sherpa.embed")  # 埋め込み進捗はここへ（log_setup.py の embed.log 行き）
_refused: contextvars.ContextVar[list | None] = contextvars.ContextVar("es_refused", default=None)   # `bulk.watch_refusals` の中で 429 で断られた要求
_unconfirmed: contextvars.ContextVar[list | None] = contextvars.ContextVar("es_unconfirmed", default=None)   # `watch_unconfirmed` の中で ES の状態を確かめられなかった要求


def _settings(s):
    """渡された設定、無ければシステムの処理の設定（`store.get_system_run_settings`）。"""
    if s is not None:
        return s
    from .. import store
    return store.get_system_run_settings()


def _embed_system_settings_snapshot() -> dict | None:
    """`embeddings.cfg()`／`cloud_selected_but_unavailable()` へ渡す system_settings スナップショットを 1 回だけ読む。`SHERPA_DISABLE_EMBED` が有効な間は読まず `None` を返す。"""
    if os.environ.get("SHERPA_DISABLE_EMBED"):
        return None
    from .. import store as _store
    return _store.get_system_settings()


def _url() -> str:
    # `ES_URL` の明示を最優先し、無ければ `SHERPA_ES_PORT`（docker-compose.yml と共用）に追随する
    url = os.environ.get("ES_URL")
    if not url:
        url = f"http://localhost:{os.environ.get('SHERPA_ES_PORT') or '9200'}"
    return url.rstrip("/")


def _index(world: str) -> str:
    """ES index 名（小文字）。資料フォルダ ID の大小文字違いで衝突しないよう厳密ハッシュを付す。"""
    from ..publication.binding import storage
    return physical_index(storage(world))


def physical_index(world: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]", "-", world.lower())[:40].strip("-._") or "w"
    return f"sherpa-kb-{slug}-{hashlib.sha1(world.encode('utf-8')).hexdigest()[:10]}"


def overloaded(e: BaseException) -> bool:
    """ES が混んでいる・メモリやディスクが足りないと断った（HTTP 429）例外か。"""
    return getattr(e, "code", None) == 429


def _req(method: str, path: str, body=None, ndjson: bool = False, timeout: int = _TIMEOUT):
    """ES への要求。`bulk.watch_refusals` の中で 429 で断られたら、`watch_unconfirmed` の中で状態を確かめられなかったら、その要求を見張りに残してから例外を通す。"""
    try:
        return _http(method, path, body, ndjson, timeout)
    except Exception as e:
        if overloaded(e):
            note_refused(path)
        if (seen := _unconfirmed.get()) is None:
            raise
        if isinstance(e, urllib.error.HTTPError) and e.code == 404:
            try:
                raw = e.read()
            except (OSError, http.client.HTTPException):
                seen.append(path)
                raise
            if not _index_not_found(path, raw):
                seen.append(path)
            raise urllib.error.HTTPError(e.url, e.code, e.msg, e.hdrs, io.BytesIO(raw)) from None   # 読んだ本文を呼び出し元も読めるように
        if unconfirmable(e):
            seen.append(path)
            seen.refused += connection_refused(e)
        raise


def unconfirmable(e: BaseException) -> bool:
    """ES の状態を確かめられなかった失敗か（接続の失敗・時間切れ・応答が途中で切れた・5xx・429）。"""
    if isinstance(e, urllib.error.HTTPError):
        return e.code == 429 or e.code >= 500
    return isinstance(e, (OSError, http.client.HTTPException))


def connection_refused(e: BaseException) -> bool:
    """ES に接続を断られた（全く届かない）失敗か。"""
    return isinstance(e, ConnectionRefusedError) or isinstance(getattr(e, "reason", None), ConnectionRefusedError)


def _index_not_found(path: str, raw: bytes) -> bool:
    """404 の本文が、ES の「索引が無い」（`error.type` が `index_not_found_exception`）か、別名 1 つの読み取りの「その別名が無い」（`error` が `alias [<別名>] missing`）か。"""
    try:
        err = json.loads(raw).get("error")
    except (ValueError, AttributeError):
        return False
    if isinstance(err, dict):
        return err.get("type") == "index_not_found_exception"
    name = path.split("?")[0][len("/_alias/"):] if path.startswith("/_alias/") else ""
    return bool(name) and not any(c in name for c in ",*") and err == f"alias [{name}] missing"


def unconfirmed_now() -> bool:
    """`watch_unconfirmed` の中で、ここまでに ES の状態を確かめられなかった要求があったか（外では False）。"""
    return bool(_unconfirmed.get())


class Unconfirmed(list):
    """`watch_unconfirmed` の中で ES の状態を確かめられなかった要求の path。`refused` はそのうち接続を断られた（全く届かない）数。"""
    refused = 0

    def only_refused(self) -> bool:
        """記録が無いか、全部が接続を断られただけか。"""
        return len(self) == self.refused


@contextmanager
def watch_unconfirmed():
    """この中で ES の状態を確かめられなかった要求（`unconfirmable` と、索引・別名が無い以外の 404）の path を数える（握りつぶした要求も数える）。
    入れ子の内側で数えた要求は、抜けるときに外側にも足す。"""
    seen, outer = Unconfirmed(), _unconfirmed.get()
    token = _unconfirmed.set(seen)
    try:
        yield seen
    finally:
        _unconfirmed.reset(token)
        if outer is not None:
            outer.extend(seen)
            outer.refused += seen.refused


def note_refused(path: str) -> None:
    """ES が 429 で断った要求を、`bulk.watch_refusals` の中なら見張りに残す（外では何もしない）。"""
    if (seen := _refused.get()) is not None:
        seen.append(path)


def _http(method: str, path: str, body=None, ndjson: bool = False, timeout: int = _TIMEOUT):
    if ndjson:
        data = body.encode("utf-8")
        ctype = "application/x-ndjson"
    else:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        ctype = "application/json"
    req = urllib.request.Request(_url() + path, data=data, method=method, headers={"Content-Type": ctype})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


_AVAILABLE_TIMEOUT = 1.0  # 秒


def available() -> bool:
    """ES に到達できるか（未起動なら False＝各処理は no-op／空になる）。
    timeout は短め（1 秒）。不達時にこの呼び出しを待つ全経路（`agentic_search.tool_availability` の single-flight lock 内を含む）の待ち時間上限になる。
    """
    try:
        _req("GET", "/", timeout=_AVAILABLE_TIMEOUT)
        return True
    except Exception:
        return False
