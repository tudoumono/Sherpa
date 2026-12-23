"""起動時の検査（fixtures への到達・テスト用 DB の印・Codex sandbox・認証の形の設定・初期 admin パスワード・CHANGE_ME・本番の認証無効・複数 worker・フォルダ選択のルート・道具のサーバーの応答）。"""
from __future__ import annotations

import os
from pathlib import Path

from sherpa import auth, store, worlds
from sherpa.deps import _browse_roots


def _under_fixtures(p) -> bool:
    """path（env 値や registry root）が symlink 追跡後に fixtures コーパスを指すか（`.resolve()` で alias も実体まで辿る）。"""
    if not p:
        return False
    try:
        return "fixtures" in Path(p).resolve().parts
    except Exception:
        return False


def _warn_fixtures():
    """fixtures（架空 golden）に到達し得る設定なら起動時に大きく警告する（本番で silently ON にしない）。

    点検対象は `SHERPA_USE_FIXTURES`・`SHERPA_KB_DIR`/`SHERPA_DERIVED_DIR`・DB レジストリの world root_path（判定は symlink 追跡後）。
    `SHERPA_ENV` が prod/production でいずれか1つでも fixtures を指せば起動拒否（fail-closed）、dev は大警告のうえ続行する。
    """
    import logging
    reasons = ["SHERPA_USE_FIXTURES が有効"] if worlds._fixtures() else []
    for name in ("SHERPA_KB_DIR", "SHERPA_DERIVED_DIR"):
        val = os.environ.get(name)
        if _under_fixtures(val):
            reasons.append("%s=%s が fixtures を指す（symlink 追跡後）" % (name, val))
    try:  # 主経路＝登録 world の root_path が fixtures（DB best-effort）
        for row in store.list_worlds_db():
            if _under_fixtures(row["root_path"]):
                reasons.append("登録 world '%s' の root_path が fixtures を指す" % row["world_id"])
    except Exception:
        pass
    if not reasons:  # fixtures へ到達する設定が一切無い＝正常系
        return
    env = os.environ.get("SHERPA_ENV", "").strip().lower()
    is_prod = env in ("prod", "production")
    log = logging.getLogger("sherpa")
    banner = (
        "\n" + "!" * 72 + "\n"
        "!! DEV/TEST MODE: fixtures（架空 golden コーパス）に到達し得る設定です。\n"
        "!!   理由: " + " / ".join(reasons) + "\n"
        "!! これはテスト/開発専用です。本番環境では絶対に設定しないでください（本番非参照）。\n"
        "!! 本番起動は `make serve`（フラグ無し・SHERPA_ENV=production）を使用してください。\n"
        + "!" * 72)
    if is_prod:  # 本番マーカー＋fixtures 到達経路＝設定ミス → fail-closed
        log.error(banner)
        raise RuntimeError(
            "設定ミス: SHERPA_ENV=%s（本番）で fixtures に到達し得る設定があります（%s）。"
            "本番でテストデータを配信しないため起動を拒否します（該当を外すか `make serve` を使用）。"
            % (env, " / ".join(reasons)))
    log.warning(banner)


def _warn_test_db_isolated():
    """`SHERPA_TEST_DB_ISOLATED`（テスト用 DB 分離の内部フラグ）が起動時に立っていたら大きく警告する（本番なら起動拒否）。

    このフラグは孤児掃除（`reconcile_derivatives()`）を無警告で全面 skip させるため、実運用に残ると掃除が恒久的に無効になる。
    dev は大警告のうえ続行、`SHERPA_ENV=production` は起動拒否（`_warn_fixtures` と同じ流儀）。
    """
    import logging
    if not os.environ.get("SHERPA_TEST_DB_ISOLATED"):
        return
    env = os.environ.get("SHERPA_ENV", "").strip().lower()
    is_prod = env in ("prod", "production")
    log = logging.getLogger("sherpa")
    banner = (
        "\n" + "!" * 72 + "\n"
        "!! DEV/TEST MODE: SHERPA_TEST_DB_ISOLATED が有効です。\n"
        "!!   これが立っていると、孤児派生物の自動掃除（reconcile_derivatives）が\n"
        "!!   Neo4j/ES/data-derived について全面的に skip されます（テスト専用の安全策）。\n"
        "!! これはテスト専用です。本番/実運用プロセスでは絶対に設定しないでください。\n"
        + "!" * 72)
    if is_prod:
        log.error(banner)
        raise RuntimeError(
            "設定ミス: SHERPA_ENV=%s（本番）で SHERPA_TEST_DB_ISOLATED が有効です。"
            "孤児掃除が無効化されたまま本番稼働しないよう起動を拒否します（該当 env を外してください）。"
            % env)
    log.warning(banner)


def _warn_codex_sandbox_disabled():
    """production で Codex sandbox（`agents._codex_sandbox_enabled()`）が無効なら起動を拒否する。

    無効だと読取封じ込め（permission profile）が外れ、旧 `-s workspace-write` へフォールバックする（緊急時専用の逃げ道）。
    dev は大警告のうえ続行、`SHERPA_ENV=production` は起動拒否。
    """
    import logging
    from sherpa import agents
    if agents._codex_sandbox_enabled():
        return
    env = os.environ.get("SHERPA_ENV", "").strip().lower()
    is_prod = env in ("prod", "production")
    log = logging.getLogger("sherpa")
    banner = (
        "\n" + "!" * 72 + "\n"
        "!! SHERPA_CODEX_SANDBOX が無効です（Codex sandbox off）。\n"
        "!!   Codex 実行時の読取封じ込め（permission profile・KB＋authoring 限定）が外れ、\n"
        "!!   旧 `-s workspace-write`（読取全開）へフォールバックします。\n"
        "!! これは緊急時専用の逃げ道です。通常運用・本番では有効にしてください。\n"
        + "!" * 72)
    if is_prod:
        log.error(banner)
        raise RuntimeError(
            "設定ミス: SHERPA_ENV=%s（本番）で SHERPA_CODEX_SANDBOX が無効です。"
            "Codex の読取封じ込めが外れたまま本番稼働しないよう起動を拒否します"
            "（SHERPA_CODEX_SANDBOX を未設定にするか有効値にしてください）。"
            % env)
    log.warning(banner)


def _check_auth_mode():
    """認証の形の設定（`SHERPA_AUTH_MODE`・`SHERPA_AUTH_DISABLED`・`SHERPA_AUTH_FRONT_SECRET`）が誤っていれば起動を拒否する。

    拒否するのは ① 形の値が 3 つのどれでもない ② cookie・front_header なのに `SHERPA_AUTH_DISABLED` が真
    ③ front_header で秘密が空・空白だけ・16 文字未満。文に秘密の値と長さを出さない。
    """
    mode = auth.auth_mode_setting()
    if mode and mode not in auth.AUTH_MODES:
        raise RuntimeError(
            "設定ミス: SHERPA_AUTH_MODE の値が cookie・disabled・front_header のどれでもありません。"
            "意図と違う認証の形で動かないよう起動を拒否します。")
    if mode in ("cookie", "front_header") and auth.legacy_disabled_flag():
        raise RuntimeError(
            "設定ミス: SHERPA_AUTH_MODE=%s なのに SHERPA_AUTH_DISABLED が有効です。"
            "意図と違う認証の形で動かないよう起動を拒否します（どちらかを直してください）。" % mode)
    if mode == "front_header" and len(os.environ.get("SHERPA_AUTH_FRONT_SECRET", "").strip()) < 16:
        raise RuntimeError(
            "設定ミス: SHERPA_AUTH_MODE=front_header なのに SHERPA_AUTH_FRONT_SECRET が未設定か短すぎます"
            "（16 文字以上が必要です）。前段のサーバーと分け合う秘密なしで動かないよう起動を拒否します。")


def _check_pg_config():
    """`SHERPA_ENV=production` で DB の接続設定（`SHERPA_PG_DSN`・`DATABASE_URL`・`PGPASSWORD`・`POSTGRES_PASSWORD`）が1つも無ければ、DB に触る前に起動を拒否する。

    開発の既定の接続値（localhost・sherpa_dev）へ黙って繋がないための検査。`scripts/check-production.sh` と同じ判定
    （systemd など `make start` を通らない起動でも止める）。dev・試験は既定のまま繋ぐ。
    """
    if os.environ.get("SHERPA_ENV", "").strip().lower() not in ("prod", "production"):
        return
    if any(os.environ.get(k, "").strip() for k in ("SHERPA_PG_DSN", "DATABASE_URL", "PGPASSWORD", "POSTGRES_PASSWORD")):
        return
    raise RuntimeError(
        "設定ミス: SHERPA_ENV=production（本番）なのに DB の接続設定がありません。開発用の既定の接続値で"
        "繋がないよう起動を拒否します（SHERPA_PG_DSN・DATABASE_URL・PGPASSWORD・POSTGRES_PASSWORD のいずれかを env ファイルに設定してください）。")


def _warn_default_admin_password():
    """`SHERPA_ENV=production` で初期 admin パスワード（`SHERPA_ADMIN_PASSWORD`）が未設定なら、`_ensure_initial_admin()` が DB に刻む前に起動拒否する。

    判定は env のみ（DB のハッシュは見ない）。空白のみは未設定と同じ扱い。明示設定があれば開発既定と同値でも起動を許す
    （初回ログインでパスワード変更が強制されるため）。前段のヘッダーの形では初期 admin を作らないので確かめない。
    """
    import logging
    if auth.front_header_mode():
        return
    env = os.environ.get("SHERPA_ENV", "").strip().lower()
    is_prod = env in ("prod", "production")
    configured = os.environ.get("SHERPA_ADMIN_PASSWORD")
    if configured is not None and configured.strip():
        return  # 明示設定あり＝起動許可
    log = logging.getLogger("sherpa")
    reason = "SHERPA_ADMIN_PASSWORD が未設定です"
    banner = (
        "\n" + "!" * 72 + "\n"
        "!! " + reason + "（初期 admin パスワードの明示設定が必要）。\n"
        "!! .env（または SHERPA_ENV_FILE の env ファイル）に SHERPA_ADMIN_PASSWORD を実際の値で設定してください。\n"
        + "!" * 72)
    if is_prod:
        log.error(banner)
        raise RuntimeError(
            "設定ミス: SHERPA_ENV=%s（本番）で%s。"
            "開発既定パスワードのまま本番稼働しないよう起動を拒否します"
            "（SHERPA_ADMIN_PASSWORD を実際の値に設定してください）。"
            % (env, reason))
    log.warning(banner)


def _warn_change_me_placeholders():
    """`SHERPA_ENV=production` で env の値に配布テンプレのプレースホルダ（`CHANGE_ME`）が残っていたら起動拒否する。

    該当したキー名はログへ平文で出し、値は伏せる。
    """
    import logging
    hit_keys = sorted(k for k, v in os.environ.items() if v and "CHANGE_ME" in v)
    if not hit_keys:
        return
    env = os.environ.get("SHERPA_ENV", "").strip().lower()
    is_prod = env in ("prod", "production")
    log = logging.getLogger("sherpa")
    keys_text = ", ".join(hit_keys)
    banner = (
        "\n" + "!" * 72 + "\n"
        "!! env にプレースホルダ（CHANGE_ME）が残っています: " + keys_text + "\n"
        "!!   .env.example の「0. 本番チェックリスト」節を埋め忘れていませんか？\n"
        "!! 配布テンプレの値のままです。実際の値に置き換えてください。\n"
        + "!" * 72)
    if is_prod:
        log.error(banner)
        raise RuntimeError(
            "設定ミス: SHERPA_ENV=%s（本番）で CHANGE_ME プレースホルダが残っている env があります"
            "（%s）。テンプレの値のまま本番稼働しないよう起動を拒否します（実際の値に置き換えてください）。"
            % (env, keys_text))
    log.warning(banner)


def _warn_auth_disabled_in_production():
    """本番プロファイルで `SHERPA_AUTH_DISABLED` か `SHERPA_AUTH_MODE=disabled` が設定されていたら起動時に1回だけ ERROR ログを残す（検知のみで起動は止めない）。

    `auth.auth_disabled()` は production ではどちらも無視する。
    """
    import logging
    env = os.environ.get("SHERPA_ENV", "").strip().lower()
    if env not in ("prod", "production"):
        return
    if os.environ.get("SHERPA_AUTH_DISABLED"):
        name = "SHERPA_AUTH_DISABLED"
    elif auth.auth_mode_setting() == "disabled":
        name = "SHERPA_AUTH_MODE=disabled"
    else:
        return
    logging.getLogger("sherpa").error(
        "設定ミス: SHERPA_ENV=%s（本番）で %s が設定されていますが無視されます"
        "（本番プロファイルでは合成 admin の互換モードは常に無効です・env から削除してください）。",
        env, name)


def _warn_multi_worker_chat_turns():
    """チャットターンのバックグラウンド実行はプロセス内レジストリ（`sherpa.chat_turns`）のため uvicorn workers=1 前提。

    workers>1 だと別 worker がレジストリを共有せず 404 や取りこぼしが起きる（`ratelimit` の状態も同様）。
    production では起動拒否、非 production は大きく警告するだけ。
    """
    import logging
    try:
        workers = int(os.environ.get("SHERPA_UVICORN_WORKERS", "1") or "1")
    except ValueError:
        return
    if workers <= 1:
        return
    env = os.environ.get("SHERPA_ENV", "").strip().lower()
    is_prod = env in ("prod", "production")
    log = logging.getLogger("sherpa")
    banner = (
        "\n" + "!" * 72 + "\n"
        "!! SHERPA_UVICORN_WORKERS=%s（複数 worker）が設定されています。\n"
        "!! チャットターンのバックグラウンド実行（背景実行・覗き窓方式）はプロセス内レジストリのため\n"
        "!! 複数 worker 構成は非対応です（ターンの購読/停止が別 worker に届くと 404 になり得ます）。\n"
        "!! workers=1 での運用を推奨します（将来 Redis 等の共有レジストリ導入まで）。\n"
        + "!" * 72)
    if is_prod:
        log.error(banner, workers)
        raise RuntimeError(
            "設定ミス: SHERPA_ENV=%s（本番）で SHERPA_UVICORN_WORKERS=%s（複数 worker）です。"
            "チャットターンのバックグラウンド実行・ratelimit はプロセス内レジストリのため複数 worker "
            "構成は非対応です。起動を拒否します（workers=1 で運用してください）。"
            % (env, workers))
    log.warning(banner, workers)


def _warn_browse_roots_missing():
    """フォルダ選択の許可ルート（既定 `/mnt:/srv:/home:/Users`）が1つも存在しなければ起動時に警告する（fail-closed にはしない）。"""
    import logging
    roots = _browse_roots()

    def _is_dir_safe(r: Path) -> bool:
        # 判定不能（権限エラー・壊れたマウント等の OSError）は「存在しない」扱いにする
        try:
            return r.is_dir()
        except Exception:
            return False

    if any(_is_dir_safe(r) for r in roots):
        return
    log = logging.getLogger("sherpa")
    log.warning(
        "\n" + "!" * 72 + "\n"
        "!! フォルダ選択のルート（%s）が存在しません。\n"
        "!! Linux サーバ等（WSL の /mnt 自動マウント前提が成り立たない環境）や macOS では\n"
        "!! SHERPA_BROWSE_ROOTS 環境変数で資料フォルダの親ディレクトリを指定してください\n"
        "!!   例（Linux サーバ）: SHERPA_BROWSE_ROOTS=/srv/sherpa-data\n"
        "!!   例（macOS）:       SHERPA_BROWSE_ROOTS=/Users\n"
        + "!" * 72,
        ":".join(str(r) for r in roots))


def _warn_mcp_window_unreachable():
    """道具のサーバー（HTTP の窓口）を使う構成（Codex を使う・`codex_usage.codex_in_use`）で窓口が応答しなければ、起こし方をログに出す（起動は止めない）。"""
    import logging
    from sherpa import codex_usage
    from sherpa.health import MCP_HTTP_HINT
    from sherpa.mcp_http import endpoint
    if not codex_usage.codex_in_use():
        return
    port = endpoint.port_from_env()
    state = endpoint.probe(port)
    if state == endpoint.OTHER:
        logging.getLogger("sherpa").warning(
            "道具のサーバーのポート（127.0.0.1:%s）を、道具のサーバーでない別のものが使っています。"
            "そのプログラムを止めるか SHERPA_MCP_HTTP_PORT を変えてください。停止中は、直接読める共有資料に限って調査を続けます", port)
    elif state != endpoint.WINDOW:
        logging.getLogger("sherpa").warning("道具のサーバー（127.0.0.1:%s）が応答しません。%s", port, MCP_HTTP_HINT)


def _warn_answer_worker_missing():
    """同じ版の回答のワーカーの心拍が無ければ、起こし方をログに出す（起動は止めない・動いていない間は受付が 503）。"""
    import logging
    from sherpa import health
    try:
        health._ping_answer_worker()
    except Exception:
        logging.getLogger("sherpa").warning("回答のワーカーが動いていません。%s", health.ANSWER_WORKER_HINT)
