"""env の資格情報と接続先（OpenAI のキー・`OLLAMA_URL`・OpenAI の接続先・旧 VLM の Ollama 接続先）を system_settings へ一生に一度だけ取り込む。"""
from __future__ import annotations

import logging
import os

from sherpa import store


# env → system_settings への初回シードのみ（以後 env は読まない）。対象は `sherpa.keys` が使うキー（openai の API キー）・
# 個人キー許可フラグ・Web 検索管理者許可フラグ。`OLLAMA_URL` は `_seed_ollama_url_from_env()` が独立マーカーで扱う
_SEED_ENV_KEYS = (
    ("OPENAI_API_KEY", "openai_api_key"),
)


_SEED_SECRET_KEYS = frozenset({"openai_api_key"})


# 資格情報シード完了マーカー。存在すれば env は二度と読まない（`store.seed_system_settings_once` が全 INSERT をこのキーの存在で条件付ける）
_CREDENTIAL_SEED_MARKER_KEY = "credential_seed_version"


_CREDENTIAL_SEED_VERSION = 1


def _seed_settings_from_env():
    """env の資格情報を system_settings へ一生に一度だけ取り込む（`OLLAMA_URL` は対象外）。

    完了マーカー（`credential_seed_version`）の事前チェックは安価な早期 return で、不変条件は `store.seed_system_settings_once`
    （INSERT 文自身がマーカー有無を `WHERE NOT EXISTS` で確認する）が保証する。
    DB 到達不可などで例外になったら何も書かず、次回起動または `healthz()` の再試行に委ねる。
    env のキーの向け先は lock の中で読み直した保存値で決め（`_seeded_key_target`）、曖昧なく決まらないときは資格情報を何も書かず、完了マーカーも立てない。
    DB の値と env が食い違えば、無視されたキー名を集約して1行だけ警告する。
    """
    global _last_key_seed_hold, _last_embed_switch_hold
    from sherpa import agent_constructs, store
    log = logging.getLogger("sherpa")
    try:
        sysset = store.get_system_settings()
    except Exception as e:
        log.warning("起動時シード（env→system_settings）に失敗しました（DB 不達の可能性）: %s", e)
        return
    if sysset.get(_CREDENTIAL_SEED_MARKER_KEY) is not None:
        return  # 安価な早期 return（上書き防止自体はここに依存しない）
    try:
        candidate: dict[str, object] = {}
        env_name_of: dict[str, str] = {}  # sys_key -> env_name（不一致警告の逆引き用）
        for env_name, sys_key in _SEED_ENV_KEYS:
            raw = os.environ.get(env_name)
            if raw is None:
                continue
            value = raw.strip()
            if not value:
                continue
            if sys_key == "openai_api_key" and not agent_constructs.is_real_api_key(value):
                continue  # .env.example のプレースホルダはシードしない
            candidate[sys_key] = value
            env_name_of[sys_key] = env_name
        raw_personal = os.environ.get("SHERPA_PERSONAL_API_KEYS")
        if raw_personal is not None:
            candidate["personal_api_keys_allowed"] = raw_personal.strip().lower() in ("1", "true", "yes", "on")
            env_name_of["personal_api_keys_allowed"] = "SHERPA_PERSONAL_API_KEYS"
        # Codex の web_search 管理者許可フラグ（env は初回シードのみ）
        raw_web_search = os.environ.get("SHERPA_ALLOW_WEB_SEARCH")
        if raw_web_search is not None:
            candidate["web_search_allowed"] = raw_web_search.strip().lower() in ("1", "true", "yes", "on")
            env_name_of["web_search_allowed"] = "SHERPA_ALLOW_WEB_SEARCH"
        if _key_seed_switches_embed(sysset, candidate):
            if not _last_embed_switch_hold:
                _last_embed_switch_hold = True
                log.warning("起動時シード: OPENAI_API_KEY を取り込むと埋め込みの接続先が今の Ollama から替わるため、"
                            "env の資格情報を取り込みません。管理画面で先に埋め込みの接続先を選べば次の起動で取り込みます。")
            return
        candidate[_CREDENTIAL_SEED_MARKER_KEY] = _CREDENTIAL_SEED_VERSION
        held: list[str] = []

        def _key_target(stored: dict) -> str | None:
            target, mismatched = _seeded_key_target(stored)
            held[:] = mismatched
            return target

        # キーとその接続先の印は lock の中で読み直した保存値で決め、同じ書き込みで入れる。向け先が曖昧なら資格情報は何も入れず完了の印も立てない
        applied, conflicts = store.seed_system_settings_once(
            candidate, guard_key=_CREDENTIAL_SEED_MARKER_KEY,
            secret_keys=_SEED_SECRET_KEYS & set(candidate),
            **({"key_target": _key_target} if "openai_api_key" in candidate else {}))
        if held:
            if tuple(held) != _last_key_seed_hold:
                _last_key_seed_hold = tuple(held)
                log.warning("起動時シード: OPENAI_API_KEY を向ける接続先が決まらないため、env の資格情報を取り込みません"
                            "（食い違い: %s）。env か管理画面の接続先を直せば次の起動で取り込みます。",
                            "・".join(held))
            return
        copied = sorted(k for k in applied if k != _CREDENTIAL_SEED_MARKER_KEY)
        if copied:
            log.info("起動時シード: env から system_settings へ取り込みました（%s）", ", ".join(copied))
        ignored_env_names = sorted(
            env_name_of[k] for k, cur in conflicts.items()
            if k in env_name_of and cur != candidate[k])
        if ignored_env_names:
            log.warning("起動時シード: env の %s は無視されます（管理画面の設定が有効です）",
                       "/".join(ignored_env_names))
    except Exception as e:
        log.warning("起動時シード（env→system_settings）に失敗しました（DB 不達の可能性）: %s", e)


def _key_seed_switches_embed(sysset: dict, candidate: dict) -> bool:
    """env のキーを取り込むと、埋め込みの接続先が自動のまま今の Ollama から替わるか（`ai_targets.embed_switch_blocked`）。"""
    from sherpa import ai_targets, keys
    if "openai_api_key" not in candidate or sysset.get("openai_api_key"):
        return False
    target, _mismatched = _seeded_key_target(sysset)
    if target is None:
        return False
    after = {**sysset, "openai_api_key": candidate["openai_api_key"], keys.KEY_TARGET_FIELD: target}
    return ai_targets.embed_switch_blocked(sysset, after)


def _seeded_key_target(sysset: dict) -> tuple[str | None, list[str]]:
    """env のキーを向ける接続先の印。向け先が曖昧なく決まらなければ `(None, 食い違った項目の名前)`。

    ① env の接続先の指定が正しい ② 実効の接続先（接続先の取り込みが済んでいれば保存値、まだなら保存値を優先して env で埋めたもの）の
    種別・URL・認証ヘッダが env の明示した値とずれない ③ env が示す接続先（env の指定・指定の無い項目は既定）の印と実効の接続先の印が
    `keys.key_usable_for` で一致する、のすべてを満たすときだけ印を返す。
    """
    from sherpa import keys, llm
    try:
        env_endpoint = _openai_endpoint_seed_candidate()
    except ValueError:
        return None, ["OpenAI 接続先の env の指定（形式が不正）"]
    fields = ("openai_endpoint_kind", "openai_base_url", "openai_auth_header")
    implied = {k: v for k, v in env_endpoint.items() if k in fields}
    stored = {k: sysset.get(k) for k in fields if sysset.get(k) is not None}
    if sysset.get(_OPENAI_ENDPOINT_SEED_MARKER_KEY) is not None:
        effective = stored
    else:
        effective = {**implied, **stored}
    try:
        explicit_mismatched = _env_explicit_endpoint_mismatches(env_endpoint, effective)
    except ValueError:
        return None, ["保存済みの OpenAI 接続先（形式が不正）"]
    if explicit_mismatched:
        return None, explicit_mismatched
    env_target = keys.openai_key_target(implied)
    if env_target is None:
        return None, ["OpenAI 接続先の env の指定（形式が不正）"]
    target = keys.openai_key_target(effective)
    if target is None:
        return None, ["保存済みの OpenAI 接続先（形式が不正）"]
    if keys.key_usable_for(env_target, effective):
        return target, []
    mismatched = [name for name, part in (("SHERPA_OPENAI_ENDPOINT_KIND", llm.openai_endpoint_kind),
                                          ("OPENAI_BASE_URL", llm.openai_base_url),
                                          ("SHERPA_OPENAI_AUTH_HEADER", llm.openai_auth_header_style))
                  if part(implied) != part(effective)]
    return None, mismatched or ["OpenAI 接続先"]


def _env_explicit_endpoint_mismatches(env_endpoint: dict, effective: dict) -> list[str]:
    """env が明示した種別・URL・認証ヘッダのうち、実効の接続先で打ち消される（実効の値が明示と違う）項目の env 名。保存値が不正なら `ValueError`。"""
    from sherpa import llm
    mismatched: list[str] = []
    env_kind = env_endpoint.get("openai_endpoint_kind")
    if env_kind is not None and llm.openai_endpoint_kind(effective) != env_kind:
        mismatched.append("SHERPA_OPENAI_ENDPOINT_KIND")
    env_base = llm.normalize_openai_base_url(os.environ.get("OPENAI_BASE_URL"))
    if env_base:
        both_default = (llm.openai_endpoint_kind(effective) == "openai"
                        and llm.openai_endpoint_kind({"openai_base_url": env_base}) == "openai")
        if llm.openai_base_url(effective) != env_base and not both_default:
            mismatched.append("OPENAI_BASE_URL")
    env_auth = env_endpoint.get("openai_auth_header")
    if env_auth is not None and llm.openai_auth_header_style(effective) != env_auth:
        mismatched.append("SHERPA_OPENAI_AUTH_HEADER")
    return mismatched


# 直前に警告した、env の資格情報を取り込まなかった理由（healthz の再試行のたびに同じ警告を出さない）
_last_key_seed_hold: tuple[str, ...] | None = None
# 埋め込みの接続先が替わるため env の資格情報を取り込まなかったことを警告済みか
_last_embed_switch_hold = False


# OLLAMA_URL の env→system_settings 初回シード。独立した完了マーカーを持つ（不正な間はこのマーカーだけ確定しない）
_OLLAMA_URL_SEED_MARKER_KEY = "ollama_url_seed_version"


_OLLAMA_URL_SEED_VERSION = 1


def _seed_ollama_url_from_env():
    """`OLLAMA_URL` を system_settings（`ollama_url`）へ一生に一度だけ取り込む。

    未設定なら正常としてマーカーだけ確定する。DB 到達不可・形式不正（userinfo/path/query 混入・不正 scheme 等）ならマーカーを立てず
    warning を残して return する（env を直せば次回起動で再評価）。
    正当な値は host:port へ正規化して保存する（中央の接続先は許可一覧への登録が要らない）。
    """
    from sherpa import llm, store
    log = logging.getLogger("sherpa")
    try:
        sysset = store.get_system_settings()
    except Exception as e:
        log.warning("起動時シード（OLLAMA_URL）に失敗しました（DB 不達の可能性）: %s", e)
        return
    if sysset.get(_OLLAMA_URL_SEED_MARKER_KEY) is not None:
        return
    raw = (os.environ.get("OLLAMA_URL") or "").strip()
    try:
        if not raw:
            store.seed_system_settings_once(
                {_OLLAMA_URL_SEED_MARKER_KEY: _OLLAMA_URL_SEED_VERSION},
                guard_key=_OLLAMA_URL_SEED_MARKER_KEY)
            return
        hp = llm._canonical_host_port(raw)
        if hp is None:
            log.warning("起動時シード: OLLAMA_URL の形式が不正なため無視します"
                       "（userinfo・path・query は指定できません・host:port のみ）。env を直せば"
                       "次回起動時に再評価されます。")
            return
        from urllib.parse import urlparse as _urlparse
        scheme = _urlparse(raw).scheme.lower()
        normalized = f"{scheme}://{llm.format_host_port(hp[0], hp[1])}"
        candidate = {"ollama_url": normalized, _OLLAMA_URL_SEED_MARKER_KEY: _OLLAMA_URL_SEED_VERSION}
        applied, _conflicts = store.seed_system_settings_once(
            candidate, guard_key=_OLLAMA_URL_SEED_MARKER_KEY)
        if "ollama_url" in applied:
            log.info("起動時シード: env から system_settings へ取り込みました（ollama_url）")
    except Exception as e:
        log.warning("起動時シード（OLLAMA_URL）に失敗しました（DB 不達の可能性）: %s", e)


# OpenAI 接続先の env→system_settings 初回シード。独立した完了マーカーを持つ
_OPENAI_ENDPOINT_SEED_MARKER_KEY = "openai_endpoint_seed_version"


_OPENAI_ENDPOINT_SEED_VERSION = 1


def _openai_endpoint_seed_candidate() -> dict:
    """env からシード候補を組み立てる薄い委譲（I/O なし）。実体は `sherpa.llm.openai_endpoint_seed_candidate()`。"""
    from sherpa import llm
    return llm.openai_endpoint_seed_candidate()


def _seed_openai_endpoint_from_env():
    """OpenAI 互換 API の接続先（`OPENAI_BASE_URL`/`SHERPA_OPENAI_AUTH_HEADER`/`SHERPA_OPENAI_API_VERSION`/`SHERPA_OPENAI_ENDPOINT_KIND`）を
    system_settings へ一生に一度だけ取り込む（以後 env は読まない。`OPENAI_EMBED_MODEL` は `model_catalog.seed_catalog_once` が扱う）。

    候補が不正なら完了マーカーを立てず warning を残して return する（env を直せば再評価）。候補が空なら正常としてマーカーだけ確定する。
    DB 到達不可でもマーカーを立てず return する。候補が不正で確定できないときは `llm.set_openai_endpoint_seed_blocked()` で
    プロセス内フラグを立てて OpenAI 系 I/O を fail-closed にし、候補が確定した／DB 一時障害だった場合は以前のブロックを解除する。
    """
    from sherpa import llm, store
    log = logging.getLogger("sherpa")
    try:
        sysset = store.get_system_settings()
    except Exception as e:
        log.warning("起動時シード（openai_endpoint）に失敗しました（DB 不達の可能性）: %s", e)
        return
    if sysset.get(_OPENAI_ENDPOINT_SEED_MARKER_KEY) is not None:
        # マーカーが既にある＝確定済み。この worker のプロセス内フラグが blocked のままなら解除する
        if llm.openai_endpoint_seed_blocked_reason() is not None:
            log.info("起動時シード（openai_endpoint）: マーカー確定済みを検知し、このプロセスの"
                    "ブロックを解除します")
            llm.set_openai_endpoint_seed_blocked(None)
        return
    try:
        candidate = _openai_endpoint_seed_candidate()
    except ValueError as e:
        log.error(
            "起動時シード: OpenAI 接続先の env 設定が不正なため取り込みません。"
            "OpenAI 系の通信を停止します（env を修正して再起動してください）: %s", e)
        llm.set_openai_endpoint_seed_blocked(str(e))
        return
    try:
        candidate[_OPENAI_ENDPOINT_SEED_MARKER_KEY] = _OPENAI_ENDPOINT_SEED_VERSION
        applied, _conflicts = store.seed_system_settings_once(
            candidate, guard_key=_OPENAI_ENDPOINT_SEED_MARKER_KEY)
        copied = sorted(k for k in applied if k != _OPENAI_ENDPOINT_SEED_MARKER_KEY)
        if copied:
            log.info("起動時シード: OpenAI 接続先を system_settings へ取り込みました（%s）", ", ".join(copied))
        llm.set_openai_endpoint_seed_blocked(None)  # 以前のブロックが残っていれば解除
    except Exception as e:
        log.warning("起動時シード（openai_endpoint）に失敗しました（DB 不達の可能性）: %s", e)


# 旧 `SHERPA_VLM_OLLAMA_URL` の env→system_settings（中央の `ollama_url`）初回シード。独立した完了マーカーを持つ。
_VLM_OLLAMA_URL_SEED_MARKER_KEY = "vlm_ollama_url_seed_version"


_VLM_OLLAMA_URL_SEED_VERSION = 1


def _seed_vlm_ollama_url_from_env():
    """旧 `SHERPA_VLM_OLLAMA_URL` を、中央の `ollama_url` が未保存のときだけ中央の値として一生に一度だけ保存する。
    中央の値が既にあり旧値と違うときは警告を 1 行だけ残す（自動では変えない）。`_seed_ollama_url_from_env` の後に呼ぶ。env が無い・形式不正・DB 不達のときはマーカーを立てず return する。
    """
    from sherpa import llm
    log = logging.getLogger("sherpa")
    try:
        sysset = store.get_system_settings()
    except Exception as e:
        log.warning("起動時シード（VLM の Ollama 接続先）に失敗しました（DB 不達の可能性）: %s", e)
        return
    if sysset.get(_VLM_OLLAMA_URL_SEED_MARKER_KEY) is not None:
        return
    raw = (os.environ.get("SHERPA_VLM_OLLAMA_URL") or "").strip()
    marker = {_VLM_OLLAMA_URL_SEED_MARKER_KEY: _VLM_OLLAMA_URL_SEED_VERSION}
    try:
        if not raw:
            return
        hp = llm._canonical_host_port(raw)
        if hp is None:
            log.warning("起動時シード: SHERPA_VLM_OLLAMA_URL の形式が不正なため無視します（host:port のみ）。")
            return
        central = str(sysset.get("ollama_url") or "").strip()
        if central:
            if llm.ollama_url_fingerprint(central) != llm.format_host_port(hp[0], hp[1]):
                log.warning("SHERPA_VLM_OLLAMA_URL は中央の Ollama 接続先と異なりますが、画像の読み取りは中央の接続先を使います。"
                            "必要なら管理画面で中央の接続先を直してください。")
            store.seed_system_settings_once(marker, guard_key=_VLM_OLLAMA_URL_SEED_MARKER_KEY)
            return
        from urllib.parse import urlparse as _urlparse
        normalized = f"{_urlparse(raw).scheme.lower()}://{llm.format_host_port(hp[0], hp[1])}"
        applied, _conflicts = store.seed_system_settings_once(
            {"ollama_url": normalized, **marker}, guard_key=_VLM_OLLAMA_URL_SEED_MARKER_KEY)
        if "ollama_url" in applied:
            log.info("起動時シード: SHERPA_VLM_OLLAMA_URL を中央の Ollama 接続先へ取り込みました（ollama_url）")
    except Exception as e:
        log.warning("起動時シード（VLM の Ollama 接続先）に失敗しました（DB 不達の可能性）: %s", e)
