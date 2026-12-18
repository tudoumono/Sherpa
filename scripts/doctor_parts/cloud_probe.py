"""環境の診断のうち、クラウドの LLM（OpenAI）の最小の呼び出しと失敗の分類。"""
from __future__ import annotations

import socket
import urllib.error

from . import base, consumption


# ---------------------------------------------------------------------------
# 3. LLM 最小プローブ
# ---------------------------------------------------------------------------

_CLOUD_LLM_CHECKS = ("openai",)
_CLOUD_LLM_LABELS = {
    "openai": "OpenAI / Azure OpenAI 最小プローブ",
}


_LLM_PROBE_SYSTEM = "Return a JSON object only."
_LLM_PROBE_USER = 'Return {"ok":true}'


_PURPOSE_LABELS = {"chat": "チャット", "render": "検索用文書の整形", "embed": "埋め込み"}


def _openai_azure_deployment_reason(purpose: str, sys_s: dict) -> str | None:
    """OpenAI の接続先が既定(openai)以外（Azure/custom）のときに、`purpose` 用途のモデル
    （デプロイ名）が実際に登録されているかを**ネットワーク I/O なしで**静的に確認する。未登録
    なら理由文字列を、問題なければ（対象外の場合を含め）`None` を返す。

    "chat" 用途は `sherpa/providers/__init__.py::_select_provider` の `agent == "openai"` 分岐と
    **同じ判定条件**（`_eff_kind != "openai"` かつ解決モデルが空または組み込み既定
    `hardcoded_fallback` のまま）をここでミラーする。判定に使う値の解決自体
    （`llm.openai_endpoint_kind()`／`model_catalog.resolve_model()`／
    `model_catalog.hardcoded_fallback()`）は共有関数をそのまま呼ぶが、`_select_provider` 側には
    この判定条件だけを取り出して呼べる共有関数が無い（判定と `_UnwiredProvider` の組み立てが
    1つの分岐に混在している）ため、条件式そのものは意図的にここへ複製している＝実行時契約と
    食い違わせないよう、条件式を変えるときは両方を同時に直すこと。

    呼び出し元（`check_cloud_llm_probes`）が実際に渡す `purpose` は "chat"（`_agent_actually_used`
    で絞った狭義の直結消費のときのみ）と "embed"（`_embed_static_check` 経由・実プローブを持たない
    埋め込み用途の代替の静的検査）の2つに限る。"render" にはこの「デプロイ名が組み込み
    既定のままなら NG」という判定条件を裏付ける実行時ガードが本番に存在しない（`_select_provider`
    の `_UnwiredProvider` 分岐は "openai"（chat 直結）専用・render の呼び出し元
    （`ingest/llm_render.py`）は解決したモデル名をそのまま送るだけで、組み込み既定の
    ままかどうかを事前に検査して止める分岐を持たない）ため、この関数を render へは適用
    しない（実際の接続確認は実プローブ側に委ねる）。

    本番側は "chat" のこの構成を `_UnwiredProvider`（実行時に必ず失敗）へ倒すため、doctor はこれを
    **課金を伴う実プローブとは独立に**（`PROBE_CLOUD` の設定に関わらず）検出する必要がある
    （`_check_codex_azure_compat` が同様に PROBE_CLOUD 非依存で確認しているのと同じ位置付け・
    なお Codex(Azure/custom) 自身のデプロイ名確認は本関数の対象外＝`_check_codex_azure_compat`／
    `_codex_openai_compat_block_reason` が "codex" 用途で別途担当する）。

    接続先が既定(openai)ならこのガードの対象外（`None`）。`openai_endpoint_kind()` 自体が不正な
    値で失敗する場合も、別の既存チェック（`selected_provider_key` 等）が拾う前提でここでは
    `None` を返す。`model_catalog` 側の解決が壊れた設定（型不正な JSONB 値等）で例外を投げても
    `run_all()` 全体を巻き込まないよう、この関数の外へは伝播させず理由文字列（NG 扱い）へ変換する。
    """
    from sherpa import llm
    try:
        eff_kind = llm.openai_endpoint_kind(sys_s)
    except ValueError:
        return None
    if eff_kind == "openai":
        return None
    label = _PURPOSE_LABELS.get(purpose, purpose)
    try:
        from sherpa import model_catalog
        model = model_catalog.resolve_model("openai", purpose, None, system_settings=sys_s)
        fallback = model_catalog.hardcoded_fallback("openai", purpose)
    except Exception:
        return (f"OpenAI 接続先の{label}用モデル設定を確認できませんでした"
                "（管理画面の「使えるモデル」を確認してください）")
    if not model or model == fallback:
        return (f"管理画面の「使えるモデル」で OpenAI に接続先（Azure 等）の{label}用デプロイ名を"
                f"登録してください（{fallback} のままでは送信できません）")
    return None


def _embed_static_check(provider: str, sys_s: dict) -> str | None:
    """embed 用途を**ネットワーク I/O なしで**静的に確認する。埋め込みは失敗してもベクトル検索が
    BM25 のみへ縮退するだけで会話自体は継続できる（モジュール冒頭の docstring・
    `hardcoded_fallback` 周辺の既存スコープ判断と同じ理由）ため、実接続の確認は行わない。

    (1) `model_catalog.resolve_model(provider, "embed", ...)` が例外を投げない・空文字列を
    返さないことを確認する（`system_settings` が壊れている・カタログの型が不正等を検出する）。
    (2) `provider == "openai"` かつ接続先が Azure/custom のときは、`_openai_azure_deployment_reason`
    （"chat" と同じ判定条件）で埋め込み用デプロイ名の登録有無も確認する。

    問題なければ（対象外の場合を含め）`None` を返す。呼び出し元（`check_cloud_llm_probes`）は、
    "embed" が `_consumed_llm_purposes` に含まれているときだけこの関数を呼ぶ。
    """
    try:
        from sherpa import model_catalog
        model = model_catalog.resolve_model(provider, "embed", None, system_settings=sys_s)
    except Exception:
        return "埋め込み用モデル設定を確認できませんでした（管理画面の「使えるモデル」を確認してください）"
    if not model:
        return "埋め込み用モデルが設定されていません（管理画面の「使えるモデル」を確認してください）"
    if provider != "openai":
        return None
    return _openai_azure_deployment_reason("embed", sys_s)


class _MissingApiKeyError(RuntimeError):
    """`_run_raw_llm_probe` が有効な実キーを解決できず、**何も送信せずに**打ち切ったことを示す
    合成例外（ネットワーク I/O は一切発生していない）。中央キー未設定のまま `Authorization:
    Bearer None` のような壊れたリクエストを実際に送ってしまうことを防ぐ送信前ガード。"""


# 例外クラス→固定ラベルの許可リスト（`type(e).__name__` をそのまま使わない＝クラス名は
# Python の識別子として自由に書けるため、動的生成されたクラスであれば理論上任意の文字列を
# 運びうる。ここに列挙した既知クラスだけを固定文字列へ写像し、それ以外は一律 "UnknownError"）。
_KNOWN_EXC_TYPE_LABELS: tuple[tuple[type, str], ...] = (
    (_MissingApiKeyError, "MissingApiKey"),
    (urllib.error.HTTPError, "HTTPError"),
    (socket.gaierror, "DNSError"),
    (TimeoutError, "TimeoutError"),
    (ConnectionRefusedError, "ConnectionRefusedError"),
    (ConnectionError, "ConnectionError"),
    (OSError, "OSError"),
    (RuntimeError, "RuntimeError"),
    (ValueError, "ValueError"),
)


def _exc_type_label(e: BaseException) -> str:
    """`e` の型を固定の許可リスト（`_KNOWN_EXC_TYPE_LABELS`）へ照合し、対応する固定ラベル文字列を
    返す（許可リスト外は一律 `"UnknownError"`）。"""
    for cls, label in _KNOWN_EXC_TYPE_LABELS:
        try:
            if isinstance(e, cls):
                return label
        except Exception:
            continue
    return "UnknownError"


def _safe_http_status(candidate: object) -> int | None:
    """`candidate` が**厳密に** `int` 型（`bool` 等のサブクラス／文字列／`None` は除外）かつ
    HTTP ステータスとして妥当な範囲（100〜599）のときだけその値を返す。属性 getter が例外を
    投げる可能性にも備え、呼び出し側は本関数を必ず try で包む。"""
    if type(candidate) is int and 100 <= candidate <= 599:
        return candidate
    return None


def _classify_llm_probe_failure(e: BaseException) -> str:
    """LLM 最小プローブの失敗を、自由文（例外メッセージ・HTTP 応答本文）を一切含まない安全な
    短い分類へ丸める（fail-closed）。

    ここでは例外の**文字列表現には一切触れず**、型（`_exc_type_label`・固定の許可リストへの
    写像のみ）と構造化属性（HTTP ステータスコード等・`_safe_http_status` で厳密な `int` 型と
    妥当な範囲のみ受理）だけを見て分類する。分類ラベル自体も許可リスト（timeout／dns／auth／
    http_4xx／http_5xx／http_other／connection_refused／error）に限定する。

    属性アクセス（`.code`／`.status_code` 等）は動的なオブジェクト（`property` の getter が
    任意の例外を投げうる）に対して行うため、関数全体を try で包み、分類処理自体が失敗した場合は
    個々の分類を諦めて固定文字列 `"error"` を返す（`e` について一切の情報を信用できない状況でも
    確実に安全な値を返す）。
    """
    try:
        if isinstance(e, _MissingApiKeyError):
            return f"auth（{_exc_type_label(e)}）"
        status: int | None = None
        for c in (e, getattr(e, "__cause__", None), getattr(e, "__context__", None)):
            if c is None:
                continue
            if isinstance(c, urllib.error.HTTPError):
                status = _safe_http_status(c.code)
            else:
                status = _safe_http_status(getattr(c, "status_code", None))
            if status is not None:
                break
        if status is not None:
            if status in (401, 403):
                label = "auth"
            elif 400 <= status < 500:
                label = "http_4xx"
            elif 500 <= status < 600:
                label = "http_5xx"
            else:
                label = "http_other"
            return f"{label} status={status}（{_exc_type_label(e)}）"
        for c in (e, getattr(e, "__cause__", None), getattr(e, "__context__", None), getattr(e, "reason", None)):
            if c is None:
                continue
            if isinstance(c, (TimeoutError, socket.timeout)):
                return f"timeout（{_exc_type_label(e)}）"
            if isinstance(c, socket.gaierror):
                return f"dns（{_exc_type_label(e)}）"
            if isinstance(c, ConnectionRefusedError):
                return f"connection_refused（{_exc_type_label(e)}）"
        return f"error（{_exc_type_label(e)}）"
    except Exception:
        return "error"


_RETIRED_CLOUD_DETAIL = "保存されているクラウドの選択は廃止されました。管理画面で選び直してください"


def _run_raw_llm_probe(provider: str, sys_s: dict, *, purpose: str = "chat") -> BaseException | None:
    """`provider`（openai）へ最小リクエストを1回投げる。成功なら `None`、失敗なら
    **生の例外オブジェクト**を返す（文字列化しない＝呼び出し元は `_classify_llm_probe_failure` で
    型・構造化属性だけを見て分類する）。

    `graph_extract.complete_json()` を`_probe`／`_safe_detail` を経由せず**直接**呼ぶ（`_probe` は
    失敗時に理由を自由文へ変換してから返す設計のため、そちらを経由すると生の例外が手に入らない）。
    `complete_json` 自体は `graph_extract._probe` が内部で使っているのと
    同じ本番関数＝挙動の重複実装ではない（cfg の組み立てだけをここで行う）。

    `purpose`（`model_catalog.resolve_model` の用途区分）: `check_cloud_llm_probes` は "chat"
    （既定）、`_check_codex_azure_compat` は Codex 用のデプロイ名解決が必要なため "codex" を渡す
    （`model_catalog.codex_model("openai", ...)` と同じ値・元の `_probe` 呼び出しの
    挙動を維持する）。

    キー解決・モデル解決・cfg 組み立て・実際の送信のすべてを**1つの `try` で包む**（準備処理が
    `try` の外側にあると、壊れた `system_settings`／`model_catalog` 等で例外が本関数の外まで
    伝播し、`run_all()` 全体を未捕捉の traceback で中断させる＝1項目の不具合が全体を巻き込む）。
    キー解決の結果が `agent_constructs.is_real_api_key()` を満たさない（未設定・プレースホルダ）
    場合は、`complete_json` を一切呼ばず（＝ネットワーク送信ゼロで）`_MissingApiKeyError` を返す
    （送信前ガード。ガード無しだと `Authorization: Bearer None` のような壊れたリクエストを
    実際に上流へ送ってしまう）。
    """
    try:
        from sherpa import agent_constructs, keys, model_catalog
        from sherpa.ingest.graph_extract import complete_json
        # strict: 廃止済みの cloud_provider 保存値では送信先を黙って OpenAI へ切り替えず例外にする。
        key = keys.resolve_api_key(provider, None, system_settings=sys_s, strict=True)
        if not agent_constructs.is_real_api_key(consumption._as_key_str(key)):
            return _MissingApiKeyError("no real API key resolved; probe not sent")
        if purpose == "codex":
            model = model_catalog.codex_model("openai", sys_s)
        else:
            model = model_catalog.resolve_model(provider, purpose, None, system_settings=sys_s)
        cfg = {"provider": provider, "key": key, "model": model}
        if provider == "openai":
            cfg["openai_endpoint_override"] = sys_s   # Azure/custom 接続先も対象にする（`graph_extract._probe` と同じ）
        complete_json(_LLM_PROBE_SYSTEM, _LLM_PROBE_USER, cfg, timeout=base._CODEX_TIMEOUT)
        return None
    except Exception as e:
        return e


def _cloud_probe_early_result(provider: str, cid: str, label: str, selected: str | None,
                              sys_s: dict | None, rows: list[dict] | None) -> base.CheckResult | None:
    """用途を数える前に打ち切る結果（設定が読めない・廃止したクラウド・選択外・判定不能）。打ち切らないなら `None`。

    `sys_s` が `None`（system_settings 読み取り不能、または呼び出し元が接続先設定（`openai_
    endpoint_kind`／`openai_base_url`）を検証できなかったため意図的に渡された `None`）の場合は
    無条件で全プロバイダを SKIP にする（送信ゼロ）＝`_openai_endpoint_status` の判定が確定するまで
    実際のキー・接続先を使った送信を一切行わない。

    選択中プロバイダについて `_agent_resolution_indeterminate()` が真（`effective_agent()` が
    例外を投げる＝実効頭脳が判定不能）なら、通常判定（`_consumed_llm_purposes` 等）へは進まず
    本項目自身を固定文言の NG にする（`check_selected_provider_key` と同じ理由・fail-closed な
    真偽値だけに頼ると判定不能だったこと自体が握り潰される）。
    """
    from sherpa import keys
    if sys_s is None:
        return base.CheckResult(cid, label, "skip",
                                "system_settings を読み取れないため確認できません")
    if keys.retired_cloud_provider(sys_s) is not None:
        return base.CheckResult(cid, label, "ng", _RETIRED_CLOUD_DETAIL)   # 何も送信しない
    if selected != provider:
        return base.CheckResult(cid, label, "skip", "選択中のクラウドプロバイダではありません（cloud_provider）")
    if consumption._agent_resolution_indeterminate(sys_s, rows):
        return base.CheckResult(cid, label, "ng", consumption._AGENT_RESOLUTION_FAILED_DETAIL)
    return None


def _cloud_probe_purposes(provider: str, sys_s: dict, rows: list[dict] | None) -> tuple[list[str], bool, list[str]]:
    """消費されている用途・chat を直接消費しているか・実プローブする用途の組を返す。

    openai は chat とは独立の第2消費経路（render／embed・
    `_second_path_purposes` 参照）を持つため、実際に消費されている用途**ごと**に検査する。
    "chat" 用途は `_agent_actually_used("openai", ...)`（狭義＝実効頭脳が直接 openai であること）
    で対象を絞り、静的なデプロイ名検査・実プローブの両方に**同じ**絞り込みを適用する
    （Codex(Azure/custom) が間接的に openai の認証情報を使う構成（`_chat_or_codex_consumes` が
    "chat" を広義に含める理由の1つ）は Codex 自身の別チェック（`_check_codex_azure_compat`）の
    対象であり、ここで二重に検査・二重に実送信しない）。
    """
    purposes = consumption._consumed_llm_purposes(provider, sys_s, rows)
    openai_chat_direct = (provider == "openai" and "chat" in purposes
                          and consumption._agent_actually_used("openai", sys_s, rows))
    # 実プローブ（ネットワーク送信）の対象用途。"chat" は狭義（直接消費）のときだけ含める
    # （静的検査と同じ絞り込み・docstring 参照）。"embed" は実プローブを持たない（常に除外）。
    probe_purposes = [p for p in purposes if p not in ("chat", "embed")]
    if openai_chat_direct:
        probe_purposes.append("chat")
    return purposes, openai_chat_direct, probe_purposes


def _cloud_static_ng_reason(provider: str, sys_s: dict, purposes: list[str], openai_chat_direct: bool) -> str | None:
    """ネットワーク I/O を伴わない静的検査の NG 理由（問題なければ `None`）。

    "render" は静的なデプロイ名
    検査の対象外（`_openai_azure_deployment_reason` docstring 参照・実行時ガードが存在しない）
    だが、実プローブは通常どおり行う。
    """
    static_ng_reason = None
    if "embed" in purposes:
        static_ng_reason = _embed_static_check(provider, sys_s)
    if static_ng_reason is None and provider == "openai" and openai_chat_direct:
        static_ng_reason = _openai_azure_deployment_reason("chat", sys_s)
    return static_ng_reason


def _cloud_probe_verdict(provider: str, cid: str, label: str, sys_s: dict, rows: list[dict] | None,
                         probe_cloud: bool, purposes: list[str], probe_purposes: list[str]) -> base.CheckResult:
    """静的検査を通った後の判定と、実際の最小リクエストでの疎通確認。

    "embed" は実プローブを持たず（`_embed_static_check` による
    静的検査のみ）、静的検査に通れば `PROBE_CLOUD`／認証可否に関わらず `ok` にする（そもそも
    ネットワーク送信が発生しない用途のため、課金ゲートの対象にしない）。

    `selected`（A7 の `cloud_provider` 選択）が現在の構成で**実際に消費されていない**場合
    （`_consumed_llm_purposes` が空・例: 全員の実効頭脳が `ollama` で `cloud_provider` に
    `openai` が既定値のまま残っているだけ）は、`PROBE_CLOUD=1` でも実プローブを試みず SKIP に
    する（`check_selected_provider_key` と同じ判定・誰も使わない構成へ課金を伴う実送信をする
    実害を避ける）。

    中央キーが無くても、個人キーの利用が許可されておりかつ有効な利用者の
    誰かが個人キーを保存済みなら、中央の認証情報だけで実プローブすると誤って NG になる（個人キー
    の値は一切読まないため、doctor 自身がそのキーで接続することはできない＝実プローブ不能）。
    その場合は接続を試みず、`selected_provider_key` と同じ判定で SKIP に収束させる。

    中央認証が使えない（`_central_auth_available` が偽）と判定できたのに個人キー保有者も
    いない構成では、`_run_raw_llm_probe` は内部の送信前ガード（`is_real_api_key`）により実送信せず
    NG を返す。

    失敗理由は自由文（例外メッセージ）を一切出力しない＝fail-closed（`_classify_llm_probe_failure`
    参照）。
    """
    if purposes and all(p == "embed" for p in purposes):
        # 消費されている用途が "embed" だけ＝実プローブ（ネットワーク送信）は一切発生しない
        # （静的検査は既に上で通過済み）。課金ゲート（`PROBE_CLOUD`）の対象にもしない。
        return base.CheckResult(cid, label, "ok", "設定を静的に確認しました（実接続は行いません）")

    if not probe_cloud:
        return base.CheckResult(cid, label, "skip",
                                "課金される可能性があるため既定でスキップしました"
                                "（make doctor PROBE_CLOUD=1 で実行）")
    if not purposes:
        return base.CheckResult(cid, label, "skip",
                                f"選択中のクラウドプロバイダ（{provider}）は現在の構成では"
                                "使われていません（既定値が残っているだけの可能性があります）")
    if not consumption._central_auth_available(provider, sys_s):
        n = consumption._personal_key_holder_count(provider, sys_s, rows)
        if n:
            return base.CheckResult(cid, label, "skip",
                                    f"個人キー利用中の利用者が {n} 人います（値は確認しないため"
                                    "doctor からは実接続できません）・中央検査は対象外です")
    if not probe_purposes:
        # ここに到達する時点で purposes は非空（"not purposes" は上で弾き済み）だが、"chat" が
        # Codex 経由の間接消費だけで、この構成では実プローブ対象が無い（Codex 自身の接続確認は
        # `_check_codex_azure_compat` が別途担当・二重に送信しない）。
        return base.CheckResult(cid, label, "ok",
                                "この用途は Codex 経由でのみ間接的に消費されています"
                                "（実接続の確認は「Codex 認証・設定の整合」の項目を参照してください）")
    failure = None
    for p in probe_purposes:
        e = _run_raw_llm_probe(provider, sys_s, purpose=p)
        if e is not None:
            failure = e
            break
    if failure is not None:
        return base.CheckResult(cid, label, "ng", f"接続に失敗しました: {_classify_llm_probe_failure(failure)}")
    return base.CheckResult(cid, label, "ok", "最小リクエストで疎通確認できました")


def check_cloud_llm_probes(sys_s: dict | None, rows: list[dict] | None, probe_cloud: bool) -> list[base.CheckResult]:
    """選択中クラウドプロバイダについて、最小リクエストで実接続を確認する。

    ① 手前の打ち切り（`_cloud_probe_early_result`）② 用途の組（`_cloud_probe_purposes`）
    ③ 静的な検査（`_cloud_static_ng_reason`）④ 残りの判定と実際の問い合わせ（`_cloud_probe_verdict`）。
    """
    from sherpa import keys
    out = []
    selected = keys.selected_cloud_provider(sys_s) if sys_s is not None else None
    for provider in _CLOUD_LLM_CHECKS:
        cid, label = f"llm_{provider}", _CLOUD_LLM_LABELS[provider]
        early = _cloud_probe_early_result(provider, cid, label, selected, sys_s, rows)
        if early is not None:
            out.append(early)
            continue
        purposes, openai_chat_direct, probe_purposes = _cloud_probe_purposes(provider, sys_s, rows)
        static_ng_reason = _cloud_static_ng_reason(provider, sys_s, purposes, openai_chat_direct)
        if static_ng_reason is not None:
            # ネットワーク I/O を伴わない静的検査＝PROBE_CLOUD ゲート・「未使用」判定の手前で
            # 判定する（`_openai_azure_deployment_reason`／`_embed_static_check` docstring 参照）。
            out.append(base.CheckResult(cid, label, "ng", static_ng_reason))
            continue
        out.append(_cloud_probe_verdict(provider, cid, label, sys_s, rows, probe_cloud, purposes, probe_purposes))
    return out
