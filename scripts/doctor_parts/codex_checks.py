"""環境の診断のうち、Codex の認証・設定の整合・サンドボックスの確認。"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from . import base, consumption, cloud_probe


# ---------------------------------------------------------------------------
# 4. Codex 経路
# ---------------------------------------------------------------------------


# `_codex_openai_compat_block_reason` の「キー実在」チェックだけを強制的に通すためのダミー値。
# サンドボックス／URL／デプロイ名の各検査はこの値の中身に依存しない（`is_real_api_key()` に通る
# 非空文字列でありさえすればよい）。ここでの呼び出しは常に `system_settings=sys_s` を明示するため
# `store.get_system_settings()` への読み直しは発生しない（`system_settings` 省略時は自分で読みに
# 行く契約＝関数自体が無条件に I/O なしとは限らない）。この値が実際の接続・保存・監査ログの
# いずれにも使われることはない。
_CODEX_KEY_PRESENCE_PROBE = "sk-doctor-key-presence-probe-only-never-sent-anywhere"


@base._guarded_check("codex_auth", "Codex 認証・設定の整合")
def _check_codex_azure_compat(sys_s: dict, rows: list[dict] | None, required: bool,
                               probe_cloud: bool) -> base.CheckResult:
    """Codex(Azure/custom) の認証・設定を確認する。

    `_codex_openai_compat_block_reason` は判定順（サンドボックス有効性→base URL 妥当性→実キー→
    デプロイ名）で**早い者勝ち**に理由を返すため、中央キーが無い構成では「キー未設定」しか現れない。
    `explicit_openai_api_key` へダミーの実在キーを渡してキー実在チェックだけを通した状態で同じ判定を
    もう一度呼び、キー以外の不備があればそちらを返す。個人キーは本家に向けたもので、本家以外のこの
    接続先では使われない（`keys.personal_keys_usable`）。
    """
    cid, label = "codex_auth", "Codex 認証・設定の整合"
    from sherpa.providers import _codex_openai_compat_block_reason
    reason = _codex_openai_compat_block_reason({}, system_settings=sys_s)
    if reason is not None:
        non_key_reason = _codex_openai_compat_block_reason(
            {}, explicit_openai_api_key=_CODEX_KEY_PRESENCE_PROBE, system_settings=sys_s)
        if non_key_reason is not None:
            # キーの有無に関わらず残る不備＝個人キー運用でも解消しない実在の設定不備。
            return base.CheckResult(cid, label, "ng" if required else "skip", non_key_reason)
        return base.CheckResult(cid, label, "ng" if required else "skip", reason)
    if not probe_cloud:
        return base.CheckResult(cid, label, "skip",
                            "設定形式は妥当です（実接続は課金の可能性があるため既定スキップ・"
                            "make doctor PROBE_CLOUD=1 で確認）")
    from sherpa import keys as _keys
    if _keys.retired_cloud_provider(sys_s) is not None:
        return base.CheckResult(cid, label, "ng", cloud_probe._RETIRED_CLOUD_DETAIL)   # 何も送信しない
    e = cloud_probe._run_raw_llm_probe("openai", sys_s, purpose="codex")
    if e is not None:
        return base.CheckResult(cid, label, "ng", f"接続に失敗しました: {cloud_probe._classify_llm_probe_failure(e)}")
    return base.CheckResult(cid, label, "ok", "接続OK")


def _check_codex_auth(sys_s: dict, rows: list[dict] | None, required: bool, note: str,
                       probe_cloud: bool) -> base.CheckResult:
    """Codex の OpenAI/Azure 側の認証・接続先の整合を、実行時契約と同じ判定部品で確認する。

    呼び出し元（`check_codex`）が `_codex_required` の `needs_openai_auth` を見て、Codex を
    使っている構成が全て Ollama backing（`codex_model_provider == "ollama"`）なら、この関数自体を
    呼ばない（OpenAI/Azure の認証情報を持たない Codex(Ollama) 専用の利用者に、無関係な認証確認を
    要求しない・Ollama 側の疎通は `llm_ollama` 系の項目が別途担う）。`sys_s` が `None`（接続先が
    未確定・system_settings 読み取り不能）の場合も呼ばない（`check_codex` が事前に SKIP へ倒す）。

    決定木は `POST /settings/test`（`sherpa/routers/system.py::settings_test`）の Codex 分岐、
    および実際にプロバイダを組み立てる `sherpa/providers/__init__.py::_select_provider` の Codex
    分岐と同じ（重複実装しない・実行時契約と食い違わせない）:
      - 接続先種別（`llm.openai_endpoint_kind`）が openai（既定）なら `codex login status`
        （auth.json の有無・有効性）で確認する。
      - それ以外（Azure/custom）は `sherpa.providers._codex_openai_compat_block_reason`
        （サンドボックス・キー・base URL・デプロイ名の形式確認）で判定する。実際に1回だけ
        最小リクエストする実接続は課金の可能性があるため `PROBE_CLOUD` ゲートに従う。
    """
    cid, label = "codex_auth", "Codex 認証・設定の整合"
    try:
        from sherpa import llm
        kind = llm.openai_endpoint_kind(sys_s)
    except ValueError:
        return base.CheckResult(cid, label, "ng" if required else "skip",
                            "接続先の設定が不正です（管理画面で確認してください）")
    if kind != "openai":
        return _check_codex_azure_compat(sys_s, rows, required, probe_cloud)

    from sherpa import health
    failure_status = "ng" if required else "skip"
    try:
        health._ai_check_codex({}, sys_s)
    except Exception as e:
        detail = (str(e) if required else
                  f"未ログインの可能性があります（現在の構成では Codex を使わないため問題ありません{note}）: {e}")
        return base.CheckResult(cid, label, failure_status, detail)
    return base.CheckResult(cid, label, "ok", "ログイン済み、または鍵で接続できます")


def check_codex(sys_s: dict | None, rows: list[dict] | None, required: bool, needs_openai_auth: bool,
                 note: str, probe_cloud: bool, *, indeterminate: bool = False) -> list[base.CheckResult]:
    """CLI 存在・バージョン・認証/設定の整合（実行はドライラン級＝`codex --version`／
    `codex login status`／設定形式確認のみ・重い `codex exec` は起動しない）。

    `required`（`_codex_required` 参照）が偽の間、CLI 未導入／バージョン取得失敗は失敗ではなく
    `skip`（任意構成のため）。`needs_openai_auth` が偽（Codex を使う構成が全て Ollama backing）
    の間は、OpenAI/Azure 側の認証確認（`codex_auth`）自体を行わず `skip` にする
    （Codex(Ollama) 利用者に OpenAI の認証情報を要求しない）。

    `sys_s` は呼び出し元（`run_all`）が `_openai_endpoint_status()` で確定した**実効**
    `system_settings`（接続先が未確定／不正なら `None`）を渡す契約＝`check_selected_provider_key`／
    `check_cloud_llm_probes` と同じゲート。接続先が確定できない間に生の（未反映・未確定の）
    `sys_s` で `kind` を判定すると、Azure/custom 環境変数が妥当なのに反映されず「既定 openai」
    と誤判定したり、逆に接続先が不正な構成のまま Azure/custom 分岐（`_check_codex_azure_compat`）
    が `PROBE_CLOUD=1` で実送信してしまう。`sys_s is None` の間はこの実送信の可能性がある分岐へ
    一切進まず `codex_auth` を SKIP にする（送信ゼロ）。

    `indeterminate`（`run_all` が `_agent_resolution_indeterminate()` で判定して渡す）が真なら、
    `required`／`needs_openai_auth`（`_codex_required` が fail-closed で `True` に丸めた値）を
    使った通常判定へは進まず、3項目すべてを固定文言の NG にする。`required=True` のまま通常
    判定へ進むと、CLI が実際に導入・ログイン済みの環境ではたまたま `ok` になってしまい、
    「実効頭脳を判定できず本来は codex が必要かどうか自体が不明」という根本原因が握り潰される
    （`_agent_resolution_indeterminate` docstring 参照）。
    """
    if indeterminate:
        return [base.CheckResult("codex_cli", "Codex CLI 導入", "ng", consumption._AGENT_RESOLUTION_FAILED_DETAIL),
                base.CheckResult("codex_version", "Codex CLI バージョン", "ng", consumption._AGENT_RESOLUTION_FAILED_DETAIL),
                base.CheckResult("codex_auth", "Codex 認証・設定の整合", "ng", consumption._AGENT_RESOLUTION_FAILED_DETAIL)]
    out: list[base.CheckResult] = []

    found = bool(shutil.which("codex"))
    if not found:
        status = "ng" if required else "skip"
        detail = ("codex コマンドが見つかりません（PATH を確認してください）" if required else
                  f"codex コマンドが見つかりません（現在の構成では Codex を使わないため問題ありません{note}）")
        out.append(base.CheckResult("codex_cli", "Codex CLI 導入", status, detail))
        out.append(base.CheckResult("codex_version", "Codex CLI バージョン", "skip", "CLI が無いため確認できません"))
        out.append(base.CheckResult("codex_auth", "Codex 認証・設定の整合", "skip", "CLI が無いため確認できません"))
        return out
    out.append(base.CheckResult("codex_cli", "Codex CLI 導入", "ok", "codex コマンドが見つかりました"))

    failure_status = "ng" if required else "skip"
    optional_note = "" if required else f"（現在の構成では Codex を使わないため問題ありません{note}）"
    try:
        r = subprocess.run(["codex", "--version"], capture_output=True, text=True, timeout=base._CODEX_TIMEOUT)
        text = (r.stdout or r.stderr or "").strip()
        if r.returncode == 0 and text:
            out.append(base.CheckResult("codex_version", "Codex CLI バージョン", "ok", text))
        else:
            out.append(base.CheckResult("codex_version", "Codex CLI バージョン", failure_status,
                                    (text or "バージョンを取得できませんでした") + optional_note))
    except Exception as e:
        out.append(base.CheckResult("codex_version", "Codex CLI バージョン", failure_status,
                                f"{type(e).__name__}{optional_note}"))

    if not needs_openai_auth:
        out.append(base.CheckResult("codex_auth", "Codex 認証・設定の整合", "skip",
                                "Codex は Ollama 構成でのみ使われています（OpenAI/Azure 側の認証は"
                                "不要・Ollama 側の疎通は「ローカルLLM」の項目を確認してください）"))
    elif sys_s is None:
        out.append(base.CheckResult("codex_auth", "Codex 認証・設定の整合", "skip",
                                "接続先設定が確認できないため確認できません"
                                "（「接続先設定」の項目を確認してください）"))
    else:
        out.append(_check_codex_auth(sys_s, rows, required, note, probe_cloud))
    return out


_CODEX_SANDBOX_TIMEOUT = 60.0
# 実データ・DB・ネットワーク・AI に一切触れない固定の中身（`codex sandbox -P sherpa-authoring` の
# 中で動かすだけ）。rg の有無はサンドボックス**内側**（`_codex_clean_env` が足す Codex 同梱 rg の
# PATH を含む）で確認する——`&&` で繋ぐと rg 欠落時に SANDBOX_OK 自体が出せず「サンドボックスが
# 動かない」という誤診断になるため、両方を無条件に確認して別々の行へ出す。
# 資料フォルダ（一時の kb・引数 $1）へ書けないこと（読み取り専用）も同じ中で確かめる——原本と
# 変換済みテキストを書き換えられないのはサンドボックスの read 指定が保証する契約のため。
_CODEX_SANDBOX_PROBE_SCRIPT = (
    "echo SANDBOX_OK; "
    "if command -v rg >/dev/null 2>&1; then echo RG_OK; else echo RG_MISSING; fi; "
    "if ( : > \"$1/.sherpa-write-probe\" ) 2>/dev/null; then echo KB_WRITABLE; else echo KB_READONLY; fi"
)


def _first_line_or(text: object, fallback: str) -> str:
    """標準エラー等の1行目（200文字まで）。空・非文字列なら `fallback`。"""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    if isinstance(text, str) and text.strip():
        return text.strip().splitlines()[0][:200]
    return fallback


def check_codex_sandbox(codex_required: bool) -> base.CheckResult:
    """Codex の permission profile サンドボックス（bubblewrap・`sherpa-authoring`）が実際に
    コマンドを実行できるかを、AI・DB・ネットワークに一切触れず確認する。

    `codex sandbox -P sherpa-authoring -C <run> -- /bin/sh -c '...'` は、Sherpa のターンと**同じ
    permission profile** の中でコマンドを1つ実行するだけの経路（`codex exec` は呼ばない＝課金なし）。
    実機（閉域・Ubuntu 24.04）で「サンドボックス内のコマンドが何か月も全部失敗していたのに誰も
    気付かなかった」事故（Ubuntu 23.10 以降の AppArmor ユーザー名前空間制限で bwrap が
    `RTM_NEWADDR`／`uid_map` で落ちる・Codex 導入先が permission profile の外で `execvp` が失敗する・
    rg 欠落で検索が grep へ縮退する）を、導入直後のセットアップ検査として先回りで検出する。
    config の書き方・env の組み立ては `sandbox.py` の `_write_codex_authoring_config`／
    `_codex_clean_env`（実際のターンが使うのと同じ関数）をそのまま呼ぶ——判定ロジックを
    再実装しない。`system_settings={}` を渡す（接続先種別を問わない汎用チェックのため既定
    "openai" 扱いで十分）。除外の規則とプロキシの例外は、呼んだ先が
    `store.get_system_settings()`（スキーマ初期化を伴う）から読む。

    `codex_required`（呼び出し元 `run_all` が `_codex_required()` で判定済みの値）が偽、または
    codex CLI 自体が無いなら、実行せず `skip` にする。Codex を使う構成でサンドボックス機構そのものが
    無効（`SHERPA_CODEX_SANDBOX=0`・緊急時専用の逃げ道）なら `ng`（本番はこの設定で起動を拒否する＝
    `api._warn_codex_sandbox_disabled`）。
    """
    cid, label = "codex_sandbox", "Codex のサンドボックス"
    if not codex_required:
        return base.CheckResult(cid, label, "skip", "現在の構成では Codex を使わないため確認できません")
    if not shutil.which("codex"):
        return base.CheckResult(cid, label, "skip",
                            "codex コマンドが見つからないため確認できません"
                            "（「Codex CLI 導入」の項目を確認してください）")
    from sherpa.providers.codex import sandbox as codex_sandbox
    if not codex_sandbox._codex_sandbox_enabled():
        return base.CheckResult(cid, label, "ng",
                            "SHERPA_CODEX_SANDBOX が無効です（緊急時専用の逃げ道・Codex の読み取りの"
                            "封じ込めが外れます）。本番（make serve）はこの設定で起動を拒否します。"
                            "未設定に戻してください")

    try:
        with tempfile.TemporaryDirectory(prefix="sherpa-doctor-sandbox-") as tmp:
            tmp_path = Path(tmp)
            kb, home, run = tmp_path / "kb", tmp_path / "home", tmp_path / "run"
            kb.mkdir()
            home.mkdir()
            run.mkdir()
            codex_sandbox._write_codex_authoring_config(
                home, [str(kb)], "medium", False, "doctor-check", None,
                direct_read_roots=[str(kb)], system_settings={}, link_auth=False)
            sandbox_env = codex_sandbox._codex_clean_env(home, run)
            r = subprocess.run(
                ["codex", "sandbox", "-P", "sherpa-authoring", "-C", str(run), "--",
                 "/bin/sh", "-c", _CODEX_SANDBOX_PROBE_SCRIPT, "sh", str(kb)],
                env=sandbox_env, capture_output=True, text=True, timeout=_CODEX_SANDBOX_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        detail = _first_line_or(e.stderr, "タイムアウトしました")
        return base.CheckResult(cid, label, "ng", f"サンドボックスでコマンドを実行できませんでした: {detail}")
    except Exception as e:
        return base.CheckResult(cid, label, "ng",
                            f"サンドボックスでコマンドを実行できませんでした: {type(e).__name__}")

    out, err = r.stdout or "", r.stderr or ""
    combined = out + "\n" + err
    if r.returncode == 0 and "SANDBOX_OK" in out:
        if "KB_READONLY" not in out:
            return base.CheckResult(cid, label, "ng",
                                "サンドボックスの中から資料フォルダに書き込めてしまいます"
                                "（原本と変換済みテキストが読み取り専用になっていません）")
        if "RG_OK" in out:
            return base.CheckResult(cid, label, "ok", "サンドボックスでコマンドを実行できました（rg あり）")
        # `_codex_clean_env` は Codex 同梱の rg も PATH へ足す（0.14.4）——それでも見つからないのは
        # システムにも Codex 同梱にも rg が無い場合だけ。検索は動く（grep 縮退）ので ng だが致命ではない。
        return base.CheckResult(cid, label, "ng",
                            "rg が見つかりません（Codex 同梱の rg も見つかりません）。"
                            "検索は grep で代わりにしますが遅くなります")
    if "RTM_NEWADDR" in combined or "uid_map" in combined:
        return base.CheckResult(cid, label, "ng",
                            "Ubuntu のユーザー名前空間の制限（AppArmor）でサンドボックスを"
                            "起動できません。sudo bash scripts/setup-codex-sandbox.sh apply で直せます")
    if "execvp" in combined:
        return base.CheckResult(cid, label, "ng",
                            "サンドボックスの中から Codex 本体が見えません"
                            f"（導入先: {codex_sandbox._codex_install_root()}）")
    return base.CheckResult(cid, label, "ng",
                        f"サンドボックスでコマンドを実行できませんでした: {_first_line_or(err, '(詳細不明)')}")


def check_mcp_http(codex_required: bool) -> base.CheckResult:
    """Codex に渡す道具のサーバー（HTTP の窓口・127.0.0.1）が応答するか。Codex を使わない構成
    （`codex_required`＝`sherpa.codex_usage.codex_backends` で判定済み）は `skip`。応答しない・そのポートを窓口でないものが
    使っているときは `ng` にし、起こし方を添える（動いていない間は Codex の回答が失敗する）。"""
    cid, label = "mcp_http", "道具のサーバー（Codex の調べもの）"
    from sherpa.health import MCP_HTTP_HINT
    from sherpa.mcp_http import endpoint
    if not codex_required:
        return base.CheckResult(cid, label, "skip", "現在の構成では Codex を使わないため確認できません")
    port = endpoint.port_from_env()
    state = endpoint.probe(port)
    if state == endpoint.WINDOW:
        return base.CheckResult(cid, label, "ok", f"応答しています（127.0.0.1:{port}）")
    if state == endpoint.OTHER:
        return base.CheckResult(cid, label, "ng", f"そのポート（127.0.0.1:{port}）を道具のサーバーでない別のものが使っています。"
                                                  f"そのプログラムを止めるか、SHERPA_MCP_HTTP_PORT を変えてください")
    return base.CheckResult(cid, label, "ng", f"応答しません（127.0.0.1:{port}）。{MCP_HTTP_HINT}")


def check_answer_worker() -> base.CheckResult:
    """チャットの回答を実行する回答のワーカー（別のプロセス）の心拍が同じ版で新しいか（`sherpa.health._ping_answer_worker`）。
    無ければ `ng` にし、起こし方を添える（動いていない間はチャットの回答を受け付けない）。"""
    cid, label = "answer_worker", "回答のワーカー（チャットの回答）"
    from sherpa import health
    out = health._check_one(*next(c for c in health.COMPONENTS if c[0] == cid))
    if out["ok"]:
        return base.CheckResult(cid, label, "ok", "動いています（同じ版の心拍があります）")
    return base.CheckResult(cid, label, "ng", f"{out['detail']}。{out['hint']}")
