"""Codex の構成（Ollama／OpenAI 系）ごとの「モデルが画像を読めるか」の判定。
設定 `codex_image_input`（システム設定）は `{"ollama": bool, "openai": bool}`。未設定・型違いの項目は既定（Ollama は読めない・OpenAI 系は読める）。
モデルを登録した場合は接続方式とモデルの両方で許可されたときだけ使う。
設計: docs/design/codex.md「実行の構成」
"""
from __future__ import annotations

import hashlib
import os
import stat
import time
from pathlib import Path

# 構成 → 既定。ローカルの文字専用モデルを既定の想定にする
DEFAULTS = {"ollama": False, "openai": True}


def codex_image_input(system_settings: dict | None, *, ollama: bool, ollama_url: str | None = None) -> bool:
    """この構成のモデルが画像を読めるか。`system_settings` が None なら保存済みの設定を読む（読めなければ既定）。"""
    if system_settings is None:
        try:
            from . import store
            system_settings = store.get_system_settings()
        except Exception:
            system_settings = {}
    kind = "ollama" if ollama else "openai"
    configured = system_settings.get("codex_image_input") if isinstance(system_settings, dict) else None
    value = configured.get(kind) if isinstance(configured, dict) else None
    allowed = value if isinstance(value, bool) else DEFAULTS[kind]
    if not allowed or not isinstance(system_settings, dict) or "ai_registry" not in system_settings:
        return allowed
    from . import keys, model_catalog
    addr = (ollama_url or keys.resolve_ollama_url(None, system_settings)) if ollama else "cloud"
    model = model_catalog.codex_model(kind, system_settings)
    models = system_settings["ai_registry"].get(addr, {}).get("models", [])
    return any(m.get("name") == model and m.get("chat") is True and m.get("image") is True for m in models)


# MCP の子（道具のサーバー）へ渡す env。Codex を起こす側が上の判定を 1 回だけ解決して渡す（子は DB を読めない）。
MCP_ENV = "SHERPA_MCP_IMAGE_INPUT"


def mcp_env(system_settings: dict | None, *, ollama: bool, ollama_url: str | None = None) -> dict:
    """画像を読めない構成のときだけ子へ渡す env。読める構成は何も渡さない（従来どおり）。"""
    return {} if codex_image_input(system_settings, ollama=ollama, ollama_url=ollama_url) else {MCP_ENV: "0"}


def mcp_image_input() -> bool:
    """MCP の子の側の判定。env が "0" のときだけ偽。"""
    from . import mcp_context
    return mcp_context.current().get(MCP_ENV) != "0"


def _asset_key(path: Path, st: os.stat_result) -> tuple:
    return path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _asset_digest(fd: int, deadline: float | None) -> str | None:
    from .ingest import ocr_router
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb", closefd=False) as stream:
        if not ocr_router.raster_media_type(stream.read(16)):
            return None
        stream.seek(0)
        while deadline is None or time.monotonic() < deadline:
            block = stream.read(256 * 1024)
            if not block:
                return digest.hexdigest()
            digest.update(block)
    return None


def asset_hint(world: str, doc_id: str, image_id: str, digest: str, *,
               deadline: float | None = None, digests: dict | None = None) -> dict | None:
    """範囲確認済みの原本に属し、指定のハッシュと合う派生画像だけを案内する。"""
    if not mcp_image_input() or (deadline is not None and time.monotonic() >= deadline):
        return None
    from . import derived_suffixes, pdf_page_image, safe_open, worlds
    from .ingest import text_kind

    for value in (doc_id, image_id):
        if (not value or "\\" in value or "\x00" in value or any(p in ("", ".", "..") for p in value.split("/"))
                or text_kind.is_sensitive_doc_id(value)):
            return None
    root = worlds.derived_rag_dir(world)
    relative = Path(doc_id + derived_suffixes.ASSETS) / image_id
    try:
        fd = safe_open.open_file_nofollow_walk(root, relative.parts)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= pdf_page_image.MAX_PNG_BYTES:
                return None
            key = _asset_key(root / relative, st)
            actual = digests.get(key) if digests is not None else None
            if actual is None:
                actual = _asset_digest(fd, deadline)
                if actual is None or _asset_key(root / relative, os.fstat(fd)) != key:
                    return None
                if digests is not None:
                    digests[key] = actual
            if actual != digest.removeprefix("sha256:"):
                return None
        finally:
            os.close(fd)
    except OSError:
        return None
    return {"tool": "view_image", "path": str(root / relative)}


_NO_IMAGE_NOTE = "この構成では画像を読めない。画像の中身は確かめられないと書き、文字層から推定して補わない"


def pdf_view_hint(hint: str) -> str:
    """`pdf_pages` の `view_hint`。画像を読めない構成では画像で確かめる案内を外す。"""
    return hint if mcp_image_input() else "view_pages のページは文字層だけでは図・矢印・画像の中が読めない。" + _NO_IMAGE_NOTE


def pdf_pages_description(desc: str) -> str:
    """`pdf_pages` の道具の説明。画像を読めない構成では `pdf_page_image` への案内を外す。"""
    if mcp_image_input():
        return desc
    return desc.replace("文字で足りない図だけ画像で見る＝pdf_page_image でページを画像にして確かめる。", f"{_NO_IMAGE_NOTE}。")


def pdf_page_image_next(next_text: str) -> str:
    """`pdf_page_image` の結果の `next`。画像を読めない構成では画像を開く案内を外す。"""
    return next_text if mcp_image_input() else _NO_IMAGE_NOTE


def pdf_page_image_defs(defs: list) -> list:
    """道具の一覧へ足す、画像を返す道具（`pdf_thumbnails`・`pdf_page_image`）の定義。画像を読めない構成では空。"""
    return defs if mcp_image_input() else []
