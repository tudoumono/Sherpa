"""埋め込みの接続先と送信条件の解決、Ollama の次元の実測。"""
from __future__ import annotations

import logging
import os
import time
import urllib.parse

from . import embedding_choice, embed_request, embed_vectors, llm


# 1 回の要求の待ち時間（システム設定 `embed_request_timeout_s`）と 1 回に送る件数の上限（`embed_batch_size`）の既定・範囲
EMBED_TIMEOUT_DEFAULT = embed_request._TIMEOUT
EMBED_TIMEOUT_MIN = 10
EMBED_TIMEOUT_MAX = 600
EMBED_BATCH_DEFAULT = embed_vectors._BATCH
EMBED_BATCH_MIN = 1
EMBED_BATCH_MAX = 200
# 並列度（システム設定 `embed_parallel`）の既定・範囲。env フォールバックは持たない
EMBED_PARALLEL_DEFAULT = 4
EMBED_PARALLEL_MIN = 1
EMBED_PARALLEL_MAX = 16
# OpenAI の埋め込みの次元（システム設定 `embed_dim`）の範囲。Ollama はモデルごとの固定次元でこの設定を使わない
EMBED_DIM_MIN = 64
EMBED_DIM_MAX = 4096
# OpenAI の埋め込みモデル名 → 既定の次元。表に無いモデル（Azure のデプロイ名など）は `_MODELS["openai"]` の次元
_OPENAI_MODEL_DIMS = {"text-embedding-3-small": 1536, "text-embedding-3-large": 3072}
# プロバイダ → (埋め込みモデル, 次元)
_MODELS = {"openai": ("text-embedding-3-small", 1536),
           "ollama": ("bge-m3", 1024)}
# 埋め込みの接続先（システム設定 `embed_provider`）。"auto"＝回答用に選んだクラウドに従う／"ollama"＝中央 Ollama を使う
EMBED_PROVIDERS = ("auto", "ollama")
EMBED_PROVIDER_DEFAULT = "auto"
_OLLAMA_DIM_FAIL_TTL = 60.0
_ollama_dim_cache: dict = {}  # (url, model) -> 実測次元
_ollama_dim_failed: dict = {}  # (url, model) -> 失敗時刻


def effective_embed_parallel(system_settings: dict | None) -> int:
    """埋め込み HTTP 送信の並列度。システム設定 `embed_parallel`（1〜16）を使い、未設定・範囲外・非整数は既定 4。"""
    configured = system_settings.get("embed_parallel") if isinstance(system_settings, dict) else None
    if isinstance(configured, bool) or not isinstance(configured, int):
        return EMBED_PARALLEL_DEFAULT
    if configured < EMBED_PARALLEL_MIN or configured > EMBED_PARALLEL_MAX:
        return EMBED_PARALLEL_DEFAULT
    return configured


def _effective_int(system_settings: dict | None, key: str, default: int, low: int, high: int) -> int:
    configured = system_settings.get(key) if isinstance(system_settings, dict) else None
    if isinstance(configured, bool) or not isinstance(configured, int) or not low <= configured <= high:
        return default
    return configured


def effective_embed_request_timeout(system_settings: dict | None) -> int:
    """1 回の埋め込み要求の待ち時間（秒）。システム設定 `embed_request_timeout_s`（10〜600）。未設定・範囲外・非整数は既定 60。"""
    return _effective_int(system_settings, "embed_request_timeout_s", EMBED_TIMEOUT_DEFAULT,
                          EMBED_TIMEOUT_MIN, EMBED_TIMEOUT_MAX)


def effective_embed_batch_size(system_settings: dict | None) -> int:
    """1 回の要求に載せる件数の上限。システム設定 `embed_batch_size`（1〜200）。未設定・範囲外・非整数は既定 50。"""
    return _effective_int(system_settings, "embed_batch_size", EMBED_BATCH_DEFAULT, EMBED_BATCH_MIN, EMBED_BATCH_MAX)


def openai_model_max_dim(model: str | None) -> int:
    """OpenAI の埋め込みモデルが返せる最大の次元。モデル名から分からなければ `_MODELS["openai"]` の次元。"""
    return _OPENAI_MODEL_DIMS.get((model or "").strip(), _MODELS["openai"][1])


def openai_model_default_dim(model: str | None) -> int:
    """設定が空欄のときの次元。どのモデルでも `_MODELS["openai"]` の次元（1536・モデルの最大を超えない）。
    守ること: モデルの最大（`-large` は 3072）を既定にしない（空欄のまま版を上げただけで次元が変わり、全部の埋め込みが使えなくなる）。
    """
    return min(_MODELS["openai"][1], openai_model_max_dim(model))


def effective_embed_dim(system_settings: dict | None, model: str | None = None) -> int:
    """OpenAI の埋め込みの次元。システム設定 `embed_dim`（64〜4096）を使い、未設定・範囲外・非整数は既定（1536）。
    モデルの最大より大きい値は最大に丸める（`dimensions` はモデルの最大以下でないと API が失敗する）。
    """
    default = openai_model_default_dim(model)
    limit = openai_model_max_dim(model)
    configured = system_settings.get("embed_dim") if isinstance(system_settings, dict) else None
    if isinstance(configured, bool) or not isinstance(configured, int):
        return default
    if configured < EMBED_DIM_MIN or configured > EMBED_DIM_MAX:
        return default
    if configured > limit:
        embed_request._log.warning("embed_dim=%d is larger than the model maximum; using %d (model=%s)", configured, limit, model)
        return limit
    return configured


class InvalidEmbedProviderConfigError(ValueError):
    """保存済みの `embed_provider` が非空の不正値のとき、`effective_embed_provider(strict=True)` が送出する。"""


def invalid_embed_provider(system_settings: dict | None) -> str | None:
    """保存済みの `embed_provider` が非空の不正値ならその文字列、未設定（なし・空）と正しい値は None（管理画面の警告用）。"""
    value = system_settings.get("embed_provider") if isinstance(system_settings, dict) else None
    if value is None or (isinstance(value, str) and not value.strip()) or value in EMBED_PROVIDERS:
        return None
    return str(value)


def effective_embed_provider(system_settings: dict | None, *, strict: bool = False) -> str:
    """埋め込みの接続先（`embed_provider`）。未設定は "auto"。
    非空の不正値は `strict=True` のときだけ `InvalidEmbedProviderConfigError`。`strict=False`（既定）は表示・診断向けに "auto" で返す。
    実際に送る入口は `strict=True` で呼び、不正値では接続先を選ばない。
    """
    if strict and invalid_embed_provider(system_settings) is not None:
        raise InvalidEmbedProviderConfigError("embed_provider の保存値が不正です")
    value = system_settings.get("embed_provider") if isinstance(system_settings, dict) else None
    return value if value in EMBED_PROVIDERS else EMBED_PROVIDER_DEFAULT


def remember_ollama_dim(url: str, model: str, dim: int) -> None:
    """応答の長さから分かった Ollama の次元を保存し、測れなかった印を消す。"""
    _ollama_dim_cache[(url, model)] = dim
    _ollama_dim_failed.pop((url, model), None)


def ollama_embed_dim(url: str, model: str, *, probe: bool = True, index_dim: int | None = None,
                     timeout_s: int = embed_request._TIMEOUT) -> int | None:
    """Ollama 埋め込みモデルの次元。実測（通常の送信と同じ経路で 1 件を埋め込み、応答の長さを採る・成功のみキャッシュ）が唯一の正。
    実測できなければ None（モデル名からの推測も 768 の仮定もしない）。
    `probe=False`（検索の経路）はネットワークへ出ない。保存済みの実測値、無ければ `index_dim`（索引のメタの次元）だけを返す。
    測るときの待ち時間は `timeout_s`（1 回の要求の待ち時間と同じ設定）。
    """
    key = (url, model)
    if key in _ollama_dim_cache:
        return _ollama_dim_cache[key]
    if not probe or embedding_choice.deferred():
        return index_dim
    failed_at = _ollama_dim_failed.get(key)
    if failed_at is not None and time.monotonic() - failed_at < _OLLAMA_DIM_FAIL_TTL:
        return None
    vecs, _failure = embed_request.reach_with_failure(
        ["dimension probe"], {"provider": "ollama", "url": url, "model": model, "dim": None, "timeout_s": timeout_s},
        deadline_s=timeout_s)
    dim = len(vecs[0]) if vecs else 0
    if dim <= 0:
        _ollama_dim_failed[key] = time.monotonic()
        return None
    _ollama_dim_cache[key] = dim
    return dim


def _ollama_model(sys_s: dict) -> str:
    from . import model_catalog
    return model_catalog.resolve_model("ollama", "embed", None, system_settings=sys_s) or _MODELS["ollama"][0]


def _tuning(sys_s: dict) -> dict:
    """待ち時間と件数の上限のうち、既定と違うものだけ（既定のままなら接続設定は何も増えない）。"""
    t, b = effective_embed_request_timeout(sys_s), effective_embed_batch_size(sys_s)
    return {**({"timeout_s": t} if t != EMBED_TIMEOUT_DEFAULT else {}),
            **({"batch": b} if b != EMBED_BATCH_DEFAULT else {})}


def cfg(settings: dict | None = None, *, system_settings: dict | None = None,
        probe: bool = True, index_dim: int | None = None) -> dict | None:
    """埋め込み設定 `{provider, key/url, model, dim}`（無ければ None）。選択中のクラウドプロバイダで自動解決する（個人設定のプロバイダは読まない）。
    None は「埋め込みを使わない・設定が成立しない」だけ。クラウドを明示選択していて解決できない場合は Ollama へ倒さず None。`SHERPA_DISABLE_EMBED` で無効化できる。
    Ollama は接続先が決まれば、次元を測れなくても `dim=None` で返す（次元が要る呼び出し元が `dim` を確かめる）。
    `system_settings` を渡すと、その読み取り済みスナップショットを使う（`cloud_selected_but_unavailable()` と同じ値で判定するため）。
    `probe=False`（検索の経路）は Ollama の次元をネットワークで測らず、保存済みの実測値か `index_dim`（索引のメタの次元）を使う。無ければ `dim=None`。
    """
    if os.environ.get("SHERPA_DISABLE_EMBED"):
        return None
    # 同じ system_settings スナップショットを `select_provider()` と送信時の接続先解決で使う。
    # 読取失敗を `{}` に縮退させない（未選択と読取不能は別状態）。例外はそのまま呼び出し元へ伝える
    from . import store
    sys_s = system_settings if system_settings is not None else store.get_system_settings()
    from .publication import binding, models
    record = binding.current()
    if record:
        return models.configured(record, sys_s, settings, probe=probe, index_dim=index_dim)
    parallel = effective_embed_parallel(sys_s)
    tuning = _tuning(sys_s)

    def openai_config(key):
        m, _d = _MODELS["openai"]
        # Azure OpenAI は `model` にデプロイ名を送る。上書き元は `model_catalog`（openai/embed）
        from . import model_catalog
        model = model_catalog.resolve_model("openai", "embed", None, system_settings=sys_s) or m
        d = effective_embed_dim(sys_s, model)  # OpenAI だけ設定で次元を選べる（`dimensions` で送る）
        return {"provider": "openai", "key": key, "model": model, "dim": d, "parallel": parallel, **tuning,
                "system_settings": sys_s}  # `_embed_batch` の接続先解決へ引き継ぐ

    def L(_personal_url=None):
        # 接続先は管理者の埋め込みの接続先で決める（select_provider が渡す個人の接続先は使わない）
        from . import keys as _k
        url = _k.resolve_ollama_url(None, system_settings=sys_s, purpose="embed")
        model = _ollama_model(sys_s)
        timeout_s = effective_embed_request_timeout(sys_s)
        dim = ollama_embed_dim(url, model, probe=probe, index_dim=index_dim, timeout_s=timeout_s)  # 実測が正。測れなければ None（768 を仮定しない）
        return {"provider": "ollama", "url": url, "model": model, "dim": dim, "parallel": parallel, **tuning}

    # 管理者が埋め込みを「ローカル（Ollama）」にしているときは、クラウド選択に関わらず中央 Ollama を使う。
    # クラウドへは倒さない。保存値が不正なら接続先を選ばず None（`cloud_selected_but_unavailable` が真になる）
    try:
        embed_provider = effective_embed_provider(sys_s, strict=True)
    except InvalidEmbedProviderConfigError:
        embed_request._log.warning("embeddings.cfg: embed_provider の保存値が不正なため埋め込みを無効化しました。管理画面で接続先を選び直してください")
        return None
    if embed_provider == "ollama":
        return L()

    # `cloud_provider` が不正値のときは、黙って既定キーで送信しない（fail-closed）。None は「埋め込み未設定」として扱われる
    from . import keys as _keys
    try:
        return llm.select_provider(settings, openai=openai_config, ollama=L, system_settings=sys_s,
                                   strict=True)
    except _keys.InvalidCloudProviderConfigError:
        embed_request._log.warning("embeddings.cfg: cloud_provider の値が不正（廃止済みの保存値を含む）なため埋め込みを無効化しました。設定画面で選び直してください")
        return None


def cloud_selected_but_unavailable(system_settings: dict | None = None) -> bool:
    """`cfg()` が None の理由が「クラウドを選んでいない」でなく「Ollama でない設定が成立しない」（保存値の不正・廃止済み・明示選択したクラウドが解決できない）ことを示すか。
    後者のとき `sherpa/es/` は再索引を失敗させ（既存索引を BM25 のみで上書きしない）、検索は明示エラーを返す。
    `SHERPA_DISABLE_EMBED` が有効な間は常に偽。
    """
    if os.environ.get("SHERPA_DISABLE_EMBED"):
        return False
    from .publication import binding
    if binding.current():
        return bool(binding.current()["settings"].get("provider"))
    from . import keys as _keys, store
    sys_s = system_settings if system_settings is not None else store.get_system_settings()
    if invalid_embed_provider(sys_s) is not None:
        return True  # 埋め込みの接続先の保存値が不正＝管理者が選び直すまで未接続（auto・OpenAI へ黙って倒さない）
    if _keys.retired_cloud_provider(sys_s) is not None:
        return True  # 廃止済みプロバイダの保存値＝管理者が選び直すまで未接続（BM25 へ黙って降格しない）
    return _keys.cloud_provider_explicitly_selected(sys_s)


def describe(ec: dict) -> str:
    """ログ用の 1 行（接続先・モデル・次元）。URL は host:port だけで、認証情報・パス・鍵は含めない。"""
    host = ""
    if ec.get("url"):
        try:
            p = urllib.parse.urlsplit(str(ec["url"]))
            host = f" host={p.hostname}" + (f":{p.port}" if p.port else "")
        except ValueError:
            host = " host=?"
    return f"provider={ec.get('provider')}{host} model={ec.get('model')} dim={ec.get('dim')}"


def log_target(ec: dict | None, world: str) -> dict | None:
    """取り込みの開始時に 1 回、埋め込みの接続先・モデル・次元を embed ログへ 1 行残す。`ec` はそのまま返す。"""
    logging.getLogger("sherpa.embed").info("embed 接続先 %s（world=%s）", describe(ec) if ec else "なし（BM25 のみ）", world)
    return ec
