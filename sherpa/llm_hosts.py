"""LLM 接続先のホスト判定と URL の検証。"""
from __future__ import annotations

import ipaddress
from urllib.parse import urlparse


class PreflightRejected(RuntimeError, ValueError):
    """権威あるガード（`assert_openai_io_allowed`/`assert_openai_base_url_allowed`/`assert_ollama_url_allowed`）が「この I/O は許可されていない」と判定したことを示す共通の例外基底。
    `RuntimeError`・`ValueError` の両方を継承するため、既存の except がそのまま捕捉できる。「未送信」を型で判定したい呼び出し元はこの型を狙って捕捉する。
    """


class SsrfBlocked(PreflightRejected):
    """Ollama 接続先が宛先ポリシー（loopback／中央の既定接続先／admin allowlist）を満たさない。`PreflightRejected` 派生で、各呼び出し側の既存 except に乗って degrade する。"""


def _canonical_host_port(url: str) -> tuple[str, int] | None:
    """`url` を `(host, port)` に正規化する（解釈不能・不正なら None）。
    - userinfo を含む URL は解釈不能（資格情報を黙って捨てない）。scheme は http/https のみ。末尾ドットは除去する。
    - path が空/`"/"` 以外、または query/fragment を含む URL は解釈不能（`base` は host:port だけを表す）。
    - ポートは明示指定を優先し、無指定なら scheme の既定ポート（http=80・https=443）を補う（allowlist エントリと接続先の両方に同じ正規化を適用）。
    """
    try:
        p = urlparse(url or "")
    except ValueError:  # 例: 不正な IPv6 リテラル
        return None
    if p.scheme not in ("http", "https"):
        return None
    if p.path not in ("", "/") or p.query or p.fragment:
        return None
    if p.username or p.password:
        return None
    host = (p.hostname or "").rstrip(".")
    if not host:
        return None
    try:
        port = p.port
    except ValueError:  # 例: ポートが数値でない/範囲外
        return None
    if port is not None:
        return host, port
    return host, 80 if p.scheme == "http" else 443


def format_host_port(host: str, port: int) -> str:
    """`(host, port)` を再パース可能な `host:port` 文字列へ整形する（IPv6 は角括弧で囲む）。"""
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def ollama_url_fingerprint(url: str) -> str | None:
    """`url` を「正規化 host:port」の指紋へ縮約する（`_canonical_host_port` と同じ規則・解釈不能なら None）。
    ポート省略の有無などの表記ゆれがあっても同じ接続先なら同じ指紋になる。VLM の Ollama 接続先シードが中央接続先との一致判定に使う。
    """
    hp = _canonical_host_port(url)
    return format_host_port(hp[0], hp[1]) if hp is not None else None


def is_loopback_host(host: str) -> bool:
    """host が loopback（localhost・127.0.0.0/8・::1）か。"""
    h = (host or "").lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:  # IP リテラルでない（非 IP ホスト名は loopback と判定しない）
        return False


def _allowlisted_hosts(system_settings: dict | None = None) -> set[tuple[str, int]]:
    """非 loopback 接続先の許可リスト（`(host, port)` の集合）。admin が管理画面で決めた値だけを使う＝中央の既定接続先 `ollama_url`・埋め込みの接続先 `ollama_embed_url`・`system_settings.ollama_allowlist`。
    `OLLAMA_URL` の env はこの許可リストへ加算しない（初回シードだけ）。VLM の送信も同じ許可リストで検証する。
    `system_settings` を渡すとそのスナップショットを使う。
    """
    allowed: set[tuple[str, int]] = set()
    try:
        if system_settings is None:
            from . import store  # 遅延 import（循環回避）
            system_settings = store.get_system_settings()
        entries = system_settings.get("ollama_allowlist") or []
        centrals = [str(system_settings.get(k) or "").strip() for k in ("ollama_url", "ollama_embed_url")]
    except Exception:  # DB 未接続等でも fail-closed（allowlist 空扱い＝loopback 以外は拒否）
        entries, centrals = [], []
    for entry in entries:
        hp = _canonical_host_port(f"http://{entry}")
        if hp is not None:
            allowed.add(hp)
    for central in centrals:
        if central:
            hp = _canonical_host_port(central)
            if hp is not None:
                allowed.add(hp)
    return allowed


def _assert_host_port_allowed(host: str, port: int, allowed: set[tuple[str, int]]) -> None:
    """`(host, port)` が `allowed` に対して許可されるか（loopback は常に許可・それ以外は集合所属）。`assert_ollama_url_allowed` の判定。"""
    if is_loopback_host(host):
        return
    if (host, port) in allowed:
        return
    raise SsrfBlocked(f"許可されていない接続先です: {host}:{port}（admin allowlist 未登録）")


def assert_ollama_url_allowed(base: str, *, extra_allowed: set[tuple[str, int]] | None = None,
                              system_settings: dict | None = None) -> None:
    """`base`（Ollama のベース URL）が接続許可ポリシーを満たすか検証する（I/O なし）。
    loopback は許可。それ以外は `_allowlisted_hosts()` に host:port が正規化一致するものだけ許可する。
    `extra_allowed` は呼び出し側が個別に許可した追加の宛先集合（一般の allowlist には影響しない）。不正 URL／不許可の宛先は `SsrfBlocked`。
    `system_settings` は `_allowlisted_hosts()` へ渡す。エラー文言に生の `base` は含めない（`_redact_url_for_error` の安全な host 表現か固定文言のみ）。
    """
    hp = _canonical_host_port(base)
    if hp is None:
        safe = _redact_url_for_error(base) or "（解析できません）"
        raise SsrfBlocked(f"不正な接続先 URL です: {safe}")
    allowed = _allowlisted_hosts(system_settings)
    if extra_allowed:
        allowed = allowed | extra_allowed
    _assert_host_port_allowed(hp[0], hp[1], allowed)


# 非公開 TLD の代表例（.local に加え、社内で慣習的な .internal/.lan）。網羅は目指さず、判定不能はクラウド側へ倒す。
_PRIVATE_HOST_TLDS = frozenset({"local", "internal", "lan"})
# CGNAT／Shared Address Space（RFC 6598・100.64.0.0/10）。`is_private` に含まれないため別途判定する。
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def endpoint_locality(base_url: str | None) -> str:
    """`base_url` のホストが私有/ローカル範囲か公開範囲かを判定する（`"on_prem"`／`"cloud"`）。`agent_constructs.is_local()` が `"custom"` のときにここへ委ねる。
    DNS 解決はせず、URL 上のホスト表記だけで判定する。
    on_prem: ① private/loopback/link-local/CGNAT な IP ② ホスト名 `"localhost"` ③ 非公開 TLD（`_PRIVATE_HOST_TLDS`・末尾ドットは正規化）④ ドットを含まない裸のホスト名。
    それ以外（公開 FQDN・グローバル IP）と、ホストを解決できない場合（空・不正）は cloud。
    """
    try:
        host = (urlparse(base_url or "").hostname or "").strip().lower()
    except ValueError:
        host = ""
    host = host.rstrip(".")  # DNS ルートドット（FQDN 末尾の "."）を正規化してから判定する
    if not host:
        return "cloud"
    if host == "localhost":
        return "on_prem"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass  # IP リテラルではない＝ホスト名として下で判定する
    else:
        if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
            return "on_prem"
        return "on_prem" if (ip.is_private or ip.is_loopback or ip.is_link_local) else "cloud"
    labels = host.split(".")
    if len(labels) < 2:
        return "on_prem"  # DNS サフィックス無しの裸のホスト名
    return "on_prem" if labels[-1] in _PRIVATE_HOST_TLDS else "cloud"


def _redact_url_for_error(base: str) -> str | None:
    """エラー文言・ログ・監査に埋め込む前の URL を「安全な host 表現」（`host[:port]`）へ切り詰める。
    `ParseResult` は経由せず、`hostname`／`port` から文字列を組み立てる（scheme は含めない・IPv6 は `format_host_port()` で角括弧を復元）。`;params` 経由の漏洩を避けるため。
    パース不能・host が空なら `None`（呼び出し側が固定文言を使う）。
    """
    try:
        p = urlparse(base)
    except ValueError:
        return None
    host = p.hostname or ""
    if not host:
        return None
    try:
        port = p.port
    except ValueError:
        port = None
    if port is not None:
        return format_host_port(host, port)
    return f"[{host}]" if ":" in host else host


def assert_openai_base_url_allowed(base: str) -> None:
    """`base`（管理画面「接続先」欄の `openai_base_url`）が妥当か検証する（I/O なし）。`_select_provider` の codex 分岐と `sandbox.py::_openai_compat_base_url()` が、Codex 側へ書く/キーを渡す前に同じ検証を通す。
    検証内容:
    - ホスト名は必須。userinfo は禁止。ポートは明示指定時のみ検証する（非数値/範囲外は拒否）。
    - クエリ・フラグメントは禁止（`openai_url()` が `f"{base}/{path}"` で単純連結するため。API バージョンは `openai_api_version` に一本化する）。
    - scheme は `https://` のみ（API キーを平文 HTTP で送らない）。
    - ASCII の印字文字のみ許可し、空白（Unicode 空白含む）・バックスラッシュ・制御文字は拒否する（`urlparse` がこれらを構造区切りとして扱わないため）。
    不正なら `PreflightRejected`。エラー文言に生の `base` は含めない（`_redact_url_for_error` の host 表現か固定文言のみ）。
    """
    if any(c.isspace() or c == "\\" or ord(c) < 0x20 or ord(c) > 0x7E for c in base):
        raise PreflightRejected("接続先 URL に空白・バックスラッシュ・制御文字・ASCII 印字文字以外の"
                                "文字を含められません")
    try:
        p = urlparse(base)
    except ValueError:  # 例: 不正な IPv6 リテラル
        raise PreflightRejected("不正な接続先 URL です（解析できません）") from None
    host = p.hostname or ""
    safe = _redact_url_for_error(base) or "（解析できません）"
    if not host:
        raise PreflightRejected(f"接続先 URL にホスト名がありません: {safe!r}")
    if p.username or p.password:
        raise PreflightRejected(f"接続先 URL にユーザー情報（user:pass@）を含められません: {safe!r}")
    try:
        p.port
    except ValueError:
        raise PreflightRejected(f"接続先 URL のポート番号が不正です: {safe!r}") from None
    if p.query or p.fragment:
        raise PreflightRejected(
            "接続先 URL にクエリ/フラグメントを含められません"
            f"（API バージョンは別欄の openai_api_version で設定してください）: {safe!r}")
    if p.scheme == "https":
        return
    raise PreflightRejected(
        f"接続先 URL は https:// のみ許可されます（API キーを平文 HTTP で送らないため）: {safe!r}")


JSON_HEADERS = {"Content-Type": "application/json"}  # Ollama（ローカル・認証なし）


def ollama_url(base: str, path: str, *, extra_allowed: set[tuple[str, int]] | None = None,
               system_settings: dict | None = None) -> str:
    """`base` の末尾スラッシュを正規化して `path`（例 `/api/chat`）を連結する。
    URL 構築前に `assert_ollama_url_allowed(base, extra_allowed=..., system_settings=...)` で宛先ポリシーを検証する（全シンク共通の単一チョークポイント）。
    `system_settings` を渡すと `_allowlisted_hosts()` がそれを使う（省略時は自分で読む・DB 書き込み経路に入らないよう、取得済みの呼び出し元は明示的に渡す）。
    """
    assert_ollama_url_allowed(base, extra_allowed=extra_allowed, system_settings=system_settings)
    return base.rstrip("/") + path
