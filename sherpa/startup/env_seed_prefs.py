"""env の画面と調査の設定（調べる深さの基準値・画面の運用設定・個人設定の頭脳）を一生に一度だけ取り込む。"""
from __future__ import annotations

import logging
import os

from sherpa import store

from . import common


# 調べる深さの基準値3項目の env→system_settings 初回シード。独立した完了マーカーを持つ。値は env（有効な値のみ）→各モジュールのコード既定の順で決め、
# シード後は管理画面の基準値編集が唯一の真実源（実行時は env を読まない）。Codex 推論のみ env 由来の自由文字列のため語彙検証する
_DEPTH_PROFILE_SEED_MARKER_KEY = "depth_profile_seed_version"


_DEPTH_PROFILE_SEED_VERSION = 1


def _seed_depth_profile_from_env():
    """調べる深さの基準値3項目を system_settings へ一生に一度だけ取り込む。

    完了マーカー（`depth_profile_seed_version`）があれば env は読まない。DB 到達不可などで例外になったらマーカーを立てず return する。
    `SHERPA_CODEX_REASONING` は `strip().lower()` 正規化後に `depth_profile.CODEX_REASONING_LEVELS` に無ければエラーログのみ出し、
    3項目・マーカーとも書かず終了する（env 修正後の次回起動または `healthz()` の再試行で確定する）。
    """
    from sherpa import agentic_search, depth_profile
    log = logging.getLogger("sherpa")
    try:
        sysset = store.get_system_settings()
    except Exception as e:
        log.warning("起動時シード（depth_profile）に失敗しました（DB 不達の可能性）: %s", e)
        return
    if sysset.get(_DEPTH_PROFILE_SEED_MARKER_KEY) is not None:
        return
    reasoning_env = (os.environ.get("SHERPA_CODEX_REASONING") or depth_profile.CODEX_REASONING_DEFAULT).strip().lower()
    if reasoning_env not in depth_profile.CODEX_REASONING_LEVELS:
        log.error(
            "起動時シード（depth_profile）を見送りました: SHERPA_CODEX_REASONING の値が不正です"
            "（%r）。選べる値: %s。env を修正してください（基準値3項目は未シードのまま残り、"
            "修正後の再起動または healthz の再試行で一括シードされます）。",
            reasoning_env, ", ".join(depth_profile.CODEX_REASONING_LEVELS))
        return
    try:
        keys = depth_profile.BASE_SETTINGS_KEYS

        def _pick(env_name: str, lo: int, hi: int, default: int) -> int:
            v = common._env_int_in_range(env_name, lo, hi)
            return default if v is None else v

        candidate = {
            keys["grep_max_hits"]: _pick("SHERPA_GREP_MAX_HITS", 1, agentic_search.MAX_HITS_ABS_MAX,
                                         agentic_search.MAX_HITS),
            keys["read_window"]: _pick("SHERPA_READ_WINDOW", 10, agentic_search.READ_WINDOW_ABS_MAX,
                                       agentic_search.READ_WINDOW),
            keys["codex_reasoning"]: reasoning_env,
            _DEPTH_PROFILE_SEED_MARKER_KEY: _DEPTH_PROFILE_SEED_VERSION,
        }
        applied, _conflicts = store.seed_system_settings_once(
            candidate, guard_key=_DEPTH_PROFILE_SEED_MARKER_KEY)
        copied = sorted(k for k in applied if k != _DEPTH_PROFILE_SEED_MARKER_KEY)
        if copied:
            log.info("起動時シード: 調べる深さの基準値を system_settings へ取り込みました（%s）", ", ".join(copied))
    except Exception as e:
        log.warning("起動時シード（depth_profile）に失敗しました（DB 不達の可能性）: %s", e)


# 画面で変えられる運用設定（同時実行の上限・取り込みの読み取り方式・旧形式の変換・個人ファイルの上限と保持日数）の env→system_settings 初回シード。
# 独立した完了マーカーを持つ。env が設定され有効なものだけを取り込み（未設定・不正な項目は取り込まない＝コード既定）、
# シード後は管理画面が唯一の真実源（実行時は env を読まない）。
_SCREEN_SETTINGS_SEED_MARKER_KEY = "screen_settings_seed_version"


_SCREEN_SETTINGS_SEED_VERSION = 1


def _seed_screen_settings_from_env():
    """画面で変えられる運用設定のうち env に値があるものを system_settings へ一生に一度だけ取り込む（既存の保存値は上書きしない）。

    対象: `SHERPA_CHAT_MAX_TURNS_PER_USER`/`_GLOBAL`・`SHERPA_ARMS`（既知のアーム名のみ）・`SHERPA_LEGACY_BACKEND`（既知の値のみ）・
    `SHERPA_WORKSPACE_MAX_BYTES`・`SHERPA_WORKSPACE_TTL_DAYS`。完了マーカーがあれば env は読まない。DB 不達ならマーカーを立てず return する。
    """
    from sherpa import workspace_limits
    from sherpa.ingest import arms as ingest_arms
    from sherpa.ingest.arms.legacy_convert import settings
    log = logging.getLogger("sherpa")
    try:
        sysset = store.get_system_settings()
    except Exception as e:
        log.warning("起動時シード（screen_settings）に失敗しました（DB 不達の可能性）: %s", e)
        return
    if sysset.get(_SCREEN_SETTINGS_SEED_MARKER_KEY) is not None:
        return
    try:
        candidate: dict = {}
        for env_name, key, lo, hi in (
                ("SHERPA_CHAT_MAX_TURNS_PER_USER", "chat_max_turns_per_user", 1, 16),
                ("SHERPA_CHAT_MAX_TURNS_GLOBAL", "chat_max_turns_global", 1, 64),
                ("SHERPA_WORKSPACE_MAX_BYTES", workspace_limits.MAX_BYTES_KEY,
                 workspace_limits.MAX_BYTES_MIN, workspace_limits.MAX_BYTES_MAX),
                ("SHERPA_WORKSPACE_TTL_DAYS", workspace_limits.TTL_DAYS_KEY,
                 workspace_limits.TTL_DAYS_MIN, workspace_limits.TTL_DAYS_MAX)):
            v = common._env_int_in_range(env_name, lo, hi)
            if v is not None:
                candidate[key] = v
        raw_arms = os.environ.get("SHERPA_ARMS")
        if raw_arms is not None:
            known = set(ingest_arms.known_arm_names())
            names = list(dict.fromkeys(n.strip() for n in raw_arms.split(",") if n.strip() in known))
            if names:
                candidate["arms_enabled"] = names
        raw_backend = (os.environ.get("SHERPA_LEGACY_BACKEND") or "").strip()
        if raw_backend in settings.KNOWN_BACKENDS:
            candidate["legacy_backend"] = raw_backend
        candidate[_SCREEN_SETTINGS_SEED_MARKER_KEY] = _SCREEN_SETTINGS_SEED_VERSION
        applied, _conflicts = store.seed_system_settings_once(
            candidate, guard_key=_SCREEN_SETTINGS_SEED_MARKER_KEY)
        copied = sorted(k for k in applied if k != _SCREEN_SETTINGS_SEED_MARKER_KEY)
        if copied:
            log.info("起動時シード: 運用設定を system_settings へ取り込みました（%s）", ", ".join(copied))
    except Exception as e:
        log.warning("起動時シード（screen_settings）に失敗しました（DB 不達の可能性）: %s", e)


# 個人設定の頭脳（agent）の env→user_settings 初回シード。独立した完了マーカーを持つ。
_USER_AGENT_SEED_MARKER_KEY = "user_agent_seed_version"


_USER_AGENT_SEED_VERSION = 1


def _seed_user_agent_from_env():
    """`SHERPA_AGENT` があれば、頭脳が未選択の既存利用者全員へその値を一生に一度だけ保存する（選択済みの利用者・新規利用者は変えない）。

    標準の頭脳（codex）以外（簡易・閉じた頭脳・不正値）は保存しない。完了マーカーがあれば env は読まない。env が無い・保存できない値のときは何もしない（マーカーも立てない）。DB 不達ならマーカーを立てず return する。
    """
    from sherpa import agent_constructs
    log = logging.getLogger("sherpa")
    try:
        sysset = store.get_system_settings()
    except Exception as e:
        log.warning("起動時シード（個人設定の頭脳）に失敗しました（DB 不達の可能性）: %s", e)
        return
    if sysset.get(_USER_AGENT_SEED_MARKER_KEY) is not None:
        return
    raw = (os.environ.get("SHERPA_AGENT") or "").strip().lower()
    try:
        if raw in agent_constructs.STANDARD_AGENTS:
            n = store.seed_user_agent_once(raw, _USER_AGENT_SEED_MARKER_KEY, _USER_AGENT_SEED_VERSION)
            if n:
                log.info("起動時シード: 頭脳が未選択の利用者 %d 人へ SHERPA_AGENT の値を保存しました", n)
        elif raw:
            log.warning("起動時シード: SHERPA_AGENT=%r は保存できる頭脳ではないため無視します", raw)
    except Exception as e:
        log.warning("起動時シード（個人設定の頭脳）に失敗しました（DB 不達の可能性）: %s", e)
