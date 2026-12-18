"""クラウド AI プロバイダのキー／接続先の解決。

運用ポリシーと資格情報は system_settings（DB・中央）が唯一の真実源。env は初回起動時のシード（`sherpa.api._seed_settings_from_env`）
にのみ使い、本モジュールは env を読まない。個人キーは `personal_api_keys_allowed`（既定 false）が真で本人の保存キーがある
ときだけ優先。クラウド側の選択肢は openai（Azure OpenAI を含む）だけで、Ollama は対象外（常時併用・`resolve_ollama_url`）。
閉じたプロバイダ（gemini/bedrock）が `cloud_provider` に残っていても例外にせず「未選択」として扱う（`retired_cloud_provider`）。
設計: docs/design/settings.md「プロバイダ＋接続先」
"""
from __future__ import annotations

import hashlib
import json

CLOUD_PROVIDERS = ("openai",)

# 閉じたクラウドプロバイダ（保存値として残りうるだけ・選べない）
RETIRED_CLOUD_PROVIDERS = ("gemini", "bedrock")

# provider 名 → system_settings/user_settings の実キー列名
_KEY_FIELD = {"openai": "openai_api_key"}

DEFAULT_CLOUD_PROVIDER = "openai"
DEFAULT_OLLAMA_URL = "http://localhost:11434"

# honest failure 用の定型メッセージ（黙って env を読まない・他プロバイダへ倒れない）
NO_CENTRAL_KEY_MESSAGE = "管理者が AI プロバイダのキーを設定してください"


class InvalidCloudProviderConfigError(ValueError):
    """`cloud_provider` が非空の不正値のとき、`selected_cloud_provider(strict=True)` が送出する。"""


def _system_settings() -> dict:
    from sherpa import store  # 循環回避のため関数内 import
    return store.get_system_settings()


def selected_cloud_provider(system_settings: dict | None = None, *, strict: bool = False) -> str:
    """現在選択中のクラウドプロバイダ（未設定は既定 `openai`）。

    非空の不正値（廃止済みの gemini/bedrock の保存値を含む）は `strict=True` のときだけ `InvalidCloudProviderConfigError`。
    `strict=False`（既定）は表示/診断/監査向けに既定 `openai` へ倒す。実際に送る入口・接続テストなど、拒否が必要な呼び出しはすべて `strict=True` で呼ぶ。
    """
    s = system_settings if system_settings is not None else _system_settings()
    raw = s.get("cloud_provider")
    # 文字列以外の非 None（設定破損）は truthiness 判定に先立って拒否する
    if raw is not None and not isinstance(raw, str):
        if strict:
            raise InvalidCloudProviderConfigError(
                f"cloud_provider の値が不正です（{raw!r}）。選べる値: {', '.join(CLOUD_PROVIDERS)}。"
                "設定画面で選び直してください。")
        return DEFAULT_CLOUD_PROVIDER
    value = str(raw or "").strip().lower()
    if value in RETIRED_CLOUD_PROVIDERS:
        # 廃止済みプロバイダ: 表示（strict=False）は既定へ倒すが、実行（strict=True）は黙って OpenAI へ切り替えず未接続にする
        if strict:
            raise InvalidCloudProviderConfigError(
                f"cloud_provider に廃止済みのプロバイダ（{value!r}）が保存されています。"
                f"選べる値: {', '.join(CLOUD_PROVIDERS)}。設定画面で選び直してください。")
        return DEFAULT_CLOUD_PROVIDER
    if not value:
        return DEFAULT_CLOUD_PROVIDER
    if value in CLOUD_PROVIDERS:
        return value
    if strict:
        raise InvalidCloudProviderConfigError(
            f"cloud_provider の値が不正です（{value!r}）。選べる値: {', '.join(CLOUD_PROVIDERS)}。"
            "設定画面で選び直してください。")
    return DEFAULT_CLOUD_PROVIDER


def cloud_provider_raw(system_settings: dict | None = None) -> str | None:
    """`cloud_provider` の生の保存値（未選択なら None）。表示専用で妥当性は検証しない（`cloud.provider_raw` の実体）。"""
    s = system_settings if system_settings is not None else _system_settings()
    raw = s.get("cloud_provider")
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw.strip() or None
    return str(raw)


def retired_cloud_provider(system_settings: dict | None = None) -> str | None:
    """保存済みの `cloud_provider` が閉じたプロバイダ（gemini/bedrock）ならその名前、それ以外は None（管理画面の警告用）。"""
    raw = cloud_provider_raw(system_settings)
    value = (raw or "").strip().lower()
    return value if value in RETIRED_CLOUD_PROVIDERS else None


def cloud_provider_explicitly_selected(system_settings: dict | None = None) -> bool:
    """`cloud_provider` を admin が明示的に触ったか（`cloud_provider_raw()` が非 None か）。

    真のときだけ、選択が解決できない場合に Ollama へ倒さず未接続（None）を返す（`llm.resolve_auto_provider`/`llm.select_provider`）。
    偽（クラウドを一度も選んでいない・Ollama 専用構成）なら Ollama への自動フォールバックを維持する。
    """
    return cloud_provider_raw(system_settings) is not None


def personal_keys_allowed(system_settings: dict | None = None) -> bool:
    """個人 API キーの利用を管理者が許可しているか（既定 false）。"""
    s = system_settings if system_settings is not None else _system_settings()
    return bool(s.get("personal_api_keys_allowed") or False)


KEY_TARGET_FIELD = "openai_api_key_target"


def openai_key_target(settings: dict) -> str | None:
    """OpenAI 互換 API のキーを送る接続先の同一性（種別・base URL・認証ヘッダの形式の要約値・秘密ではない）。
    保存の側の検証（種別と URL の整合・URL の許可）を通らない接続先は None。種別を URL から推定するときは、既定へ置き換える前の URL も検証する（種別を本家と明示したときは使わない URL を見ない）。
    キーを送ってよい接続先かの唯一の判定（None でなければ送ってよい）。保存・通常の実行・接続テスト・診断が共有する。
    """
    from sherpa import llm
    raw_kind = settings.get("openai_endpoint_kind")
    if isinstance(raw_kind, str) and raw_kind.strip() and raw_kind.strip().lower() not in ("openai", "azure", "custom"):
        return None
    try:
        kind = llm.openai_endpoint_kind(settings)
        base = llm.openai_base_url(settings)
        explicit_default = str(settings.get("openai_endpoint_kind") or "").strip().lower() == "openai"
        if not explicit_default:
            saved_base = llm.normalize_openai_base_url(settings.get("openai_base_url"))
            if kind != "openai":
                llm.assert_openai_endpoint_consistent(kind, saved_base)
            elif saved_base:
                llm.assert_openai_base_url_allowed(saved_base)
        llm.assert_openai_base_url_allowed(base)
        ident = [kind, base, llm.openai_auth_header_style(settings)]
    except ValueError:
        return None
    return hashlib.sha256(json.dumps(ident).encode()).hexdigest()


def central_key_target(system_settings: dict) -> str | None:
    """保存済みの中央キーを向けた接続先。印が無いキーは今の接続先に向けたものとみなす。"""
    return system_settings.get(KEY_TARGET_FIELD) or openai_key_target(system_settings)


def personal_key_target() -> str | None:
    """個人キーを向けた接続先（OpenAI 本家）。"""
    return openai_key_target({})


def personal_keys_usable(system_settings: dict | None = None) -> bool:
    """個人キーを今の接続先へ送ってよいか（個人キーの利用の許可があり、今の接続先が個人キーの向け先と同じ）。実行時と診断が共有する唯一の判定。"""
    s = system_settings if system_settings is not None else _system_settings()
    return personal_keys_allowed(s) and key_usable_for(personal_key_target(), s)


def key_usable_for(bound_target: str | None, target_settings: dict) -> bool:
    """`bound_target` に向けたキーを `target_settings` の接続先へ送ってよいか。接続テスト・保存・通常の実行が共有する唯一の判定。
    どちらかの印を決められなければ常に偽。
    """
    return bound_target is not None and bound_target == openai_key_target(target_settings)


def central_key_on_invalid_endpoint(system_settings: dict | None = None) -> bool:
    """選択中の OpenAI の中央キーが保存されているのに、今の接続先の保存値が不正で印を決められないか。
    `resolve_api_key` はこのキーを返さない。呼び出し元は「キーが無い」でなく「接続先の設定が不正」として扱う。
    """
    sys_s = system_settings if system_settings is not None else _system_settings()
    if selected_cloud_provider(sys_s) != "openai" or retired_cloud_provider(sys_s) is not None:
        return False
    return bool(sys_s.get(_KEY_FIELD["openai"])) and openai_key_target(sys_s) is None


def resolve_api_key(provider: str, user_settings: dict | None,
                    system_settings: dict | None = None, *, strict: bool = False) -> str | None:
    """provider（openai）の実行時キーを解決する（env は読まない）。

    順序: (1) `provider` が選択中のクラウドプロバイダでなければ常に None。(2) `personal_api_keys_allowed` が真で本人の保存キーが
    あり、今の接続先が本家ならそれ。(3) それ以外は中央（system_settings）の同名キー（キーを向けた接続先が今の接続先と同じときだけ）。
    (4) どちらも無ければ None（別プロバイダへ倒れない）。
    `strict` は `selected_cloud_provider(strict=...)` へ転送する（実際に送信する経路は `strict=True`）。
    `system_settings` は呼び出し側が読み済みのスナップショットを共有するための引数（省略時は自分で読む）。
    """
    provider = str(provider).strip().lower()
    field = _KEY_FIELD.get(provider)
    if field is None:
        raise ValueError(f"unknown cloud provider: {provider!r}")
    sys_s = system_settings if system_settings is not None else _system_settings()
    if selected_cloud_provider(sys_s, strict=strict) != provider:
        return None
    if retired_cloud_provider(sys_s) is not None:
        # 廃止済みプロバイダの保存値は送信に使える鍵を返さない（管理者が選び直すまで送信できない）
        return None
    us = user_settings or {}
    if personal_keys_usable(sys_s):
        personal = us.get(field)
        if personal:
            return personal
    central = sys_s.get(field)
    if central and key_usable_for(central_key_target(sys_s), sys_s):
        return central
    return None


def resolve_ollama_url(user_settings: dict | None, system_settings: dict | None = None,
                       purpose: str | None = None) -> str:
    """Ollama 接続先（常時併用）。個人保存 → 中央既定 → 組み込み既定の順。env は読まない。
    `purpose="embed"`（埋め込み）は個人の接続先を読まず、管理者の埋め込みの接続先（`ollama_embed_url`）→ 中央既定 → 組み込み既定の順。
    """
    sys_s = system_settings if system_settings is not None else _system_settings()
    if purpose == "embed":
        return sys_s.get("ollama_embed_url") or sys_s.get("ollama_url") or DEFAULT_OLLAMA_URL
    us = user_settings or {}
    personal = us.get("ollama_url")
    if personal:
        return personal
    return sys_s.get("ollama_url") or DEFAULT_OLLAMA_URL
