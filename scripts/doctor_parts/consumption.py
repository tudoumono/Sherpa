"""環境の診断のうち、接続先の設定の妥当性と、どのプロバイダ・頭脳・用途が実際に使われるかの判定。"""
from __future__ import annotations

import os

from . import base


_OPENAI_ENDPOINT_CID = "openai_endpoint"
_OPENAI_ENDPOINT_LABEL = "接続先設定（openai_endpoint_kind／openai_base_url）の妥当性"


def _openai_endpoint_status(sys_s: dict | None) -> dict:
    """接続先設定（`openai_endpoint_kind`／`openai_base_url`）の判定結果と、以後の OpenAI 系
    チェックが使うべき**実効** `system_settings` を1回でまとめて返す
    （`{"status": "ok"/"ng"/"skip", "detail": str, "effective_sys_s": dict | None}`）。

    `sys_s` に起動時シードのマーカー（`openai_endpoint_seed_version`）がまだ無い（`NO_MARKER`）
    場合、`sys_s` 自体は接続先関連キーを一切持たない（＝`openai_endpoint_kind()` は既定 "openai"
    へフォールバックする）。しかし env に妥当な起動時シード候補（`OPENAI_BASE_URL` 等）が既に
    存在するなら、実際にアプリを起動した瞬間にその候補が system_settings へ取り込まれ、以後の
    リクエストは Azure/custom 接続先を使う（`sherpa/api.py::_seed_openai_endpoint_from_env` 参照）。
    doctor がこの取り込みを反映しないまま生の `sys_s`（既定 "openai" のまま）で実キーを使って
    プローブすると、Azure 専用に発行されたキーが `api.openai.com` へ誤って `Authorization: Bearer`
    付きで送られてしまう。ここで env 候補を検証し、妥当なら「`sys_s`（DB の既存値）優先・欠損
    しているキーだけ候補で補完」した**コピー**を `effective_sys_s` として返す（`sys_s` 自体は
    書き換えない・本番のシードが既存行を上書きしない契約と一致させる＝下記参照）ことで、以後の
    チェックが「一度起動すればこうなる」設定を使って判定できるようにする。

    `status` が `"ng"`（`DB_ENDPOINT_INVALID`／env 候補が不正で確定できない）のときは
    `effective_sys_s` を `None` にする＝呼び出し元（`run_all`）はこれをそのまま
    `check_selected_provider_key`／`check_cloud_llm_probes` へ渡すことで、既存の「`sys_s is None`
    なら送信ゼロで全 SKIP」という契約にそのまま乗せられる（接続先が確定できない状態で、どの
    キーをどこへ送ってよいか判定できないため、送信を伴う確認は一律停止する）。
    """
    if sys_s is None:
        return {"status": "skip",
                "detail": "system_settings を読み取れないため確認できません"
                          "（「system_settings 読み取り」の項目を確認してください）",
                "effective_sys_s": None}
    from ..checks import check_production_openai_probe as _probe_mod
    lines = _probe_mod.probe(lambda: sys_s)
    status0 = lines[0]
    if status0 == "MARKER_FOUND":
        return {"status": "ok", "detail": f"妥当です（接続先種別: {lines[1]}）", "effective_sys_s": sys_s}
    if status0 == "DB_ENDPOINT_INVALID":
        return {"status": "ng",
                "detail": "接続先の設定が不正です（管理画面の「接続先」欄を確認してください）",
                "effective_sys_s": None}
    if status0 == "NO_MARKER":
        # 初回シード前（system_settings に接続先マーカーが無い）状態でも、次回起動時に取り込まれる
        # env 候補（OPENAI_BASE_URL 等）自体が不正なら、それを見逃さず検出する（Azure/custom の
        # base_url 欠落・危険な URL・未知 kind 等）。
        from sherpa import llm
        try:
            candidate = llm.openai_endpoint_seed_candidate()
        except ValueError as e:
            return {"status": "ng",
                    "detail": f"初回起動前です。次回起動時に取り込まれる環境変数の接続先候補が不正です: {e}",
                    "effective_sys_s": None}
        # 本番のシード（`store.seed_system_settings_once`）は行単位の `WHERE NOT EXISTS`＝
        # 「そのキーの行が既に system_settings に存在するか」だけで判定し、既存の行は絶対に
        # 上書きしない（`sys_s` は該当キーの行が無ければそもそも辞書にキー自体を持たない＝
        # `_fetch_system_settings_readonly` は `{key: value for row in rows}` なので、行の有無と
        # dict のキー有無が一致する）。したがって合成は「DB（`sys_s`）優先・欠損しているキーだけ
        # env 候補で補完」（`dict.setdefault`）でなければならない＝逆（env 優先）だと、admin が
        # 既に保存した値を env が上書きしたかのような、本番では起こらない実効値を作ってしまう。
        effective = dict(sys_s)
        for k, v in candidate.items():
            effective.setdefault(k, v)
        # 合成後の kind/base URL が矛盾しないか、初回シード済み（`MARKER_FOUND`）の判定と
        # **同じ検証**へ通す（`validate_endpoint_settings` 参照）。候補単体の検証（`openai_endpoint_
        # seed_candidate()` 内部）は候補の4キー同士のクロス検証だけで、`sys_s` に既存の行がある
        # 場合の組合せ（例: DB に kind=azure の行だけがあり base_url の行が無い状態へ、
        # base_url を含まない候補を補完しても直らない）までは見ていない。
        if _probe_mod.validate_endpoint_settings(effective) is None:
            return {"status": "ng",
                    "detail": "初回起動前です。既存の system_settings と環境変数の接続先候補を"
                              "合成した結果が不正です（管理画面の「接続先」欄・環境変数の両方を確認してください）",
                    "effective_sys_s": None}
        return {"status": "ok",
                "detail": "初回起動前です（次回起動時に環境変数から自動設定されます・環境変数の候補も妥当です）",
                "effective_sys_s": effective}
    return {"status": "skip", "detail": "確認できません", "effective_sys_s": None}


def _as_key_str(value: object) -> str | None:
    """`system_settings`／`user_settings` の JSONB から読んだキー値を、`agent_constructs.
    is_real_api_key()` へ渡す前に**文字列以外を無効値として弾く**共通の正規化。

    JSONB 列は型を保証しないため、キー欄に数値・真偽値・オブジェクト・配列等の非文字列値が
    入っていることがありうる（破損した system_settings・直接の DB 編集・移行時の型変換ミス等）。
    `is_real_api_key()` は `value.strip()` を呼ぶ契約（`(value or "").strip()`）のため、非文字列の
    truthy な値（`42`／`{"a": 1}`／`[1]` 等）を渡すと `AttributeError` を送出し、呼び出し元を
    経由して `run_all()` 全体を未捕捉の traceback で中断させうる。ここで非文字列を一律 `None`
    （＝「無効キー」）へ丸めることで、後続の `is_real_api_key(None)` は安全に `False` を返す
    （「キーが読めない・型がおかしい」を「未設定」と同じ扱いにする＝fail-closed）。
    """
    return value if isinstance(value, str) else None


def _personal_key_holder_count(provider: str, sys_s: dict | None, rows: list[dict] | None) -> int:
    """A6: 中央キーが無くても、`personal_api_keys_allowed` が真で有効な利用者の誰かが
    `provider` の個人キーを保存済みなら、その人数分は動く。個人キーの値そのものは一切読まない
    （`_read_active_user_configs_readonly` が SQL 側で真偽値へ畳んだ列だけを見る＝本番の truthy
    判定と同じ生値判定で、プレースホルダ・空白のみの値も「あり」に数える・除外はしない）。

    `keys.resolve_api_key(provider, ...)` は A7 ゲートを持ち、`provider` が現在の `cloud_provider`
    （システム選択）と一致しない限り常に `None` を返す。ここでも同じゲートを適用して、解決できない
    キーを「その人数分は動く」と誤って数えない。
    """
    from sherpa import keys
    if sys_s is None or rows is None or not keys.personal_keys_usable(sys_s):
        return 0
    if keys.selected_cloud_provider(sys_s) != provider:
        return 0
    field = f"has_{provider}_key"
    return sum(1 for row in rows if row.get(field))


def _central_auth_available(provider: str, sys_s: dict) -> bool:
    """中央（システム既定）の認証情報だけで `provider` が実際に動くか。

    プレースホルダ値（`sk-REPLACE_ME` 等）は `is_real_api_key()` で弾く。中央キーは JSONB 由来で
    型を保証しないため、渡す前に `_as_key_str()` で非文字列を弾く（`is_real_api_key()` は
    `.strip()` を呼ぶ契約＝非文字列だと `AttributeError`）。
    """
    from sherpa import agent_constructs, keys
    central_key = keys.resolve_api_key(provider, None, system_settings=sys_s)
    return agent_constructs.is_real_api_key(_as_key_str(central_key))


_INDETERMINATE = object()   # `effective_agent()` 等が例外を投げ、値そのものを判定できなかったことを表す番人


def _chat_or_codex_consumes(selected: str, sys_s: dict, rows: list[dict] | None) -> bool:
    """chat／Codex 経由（`agent_constructs.effective_agent()`）で `selected` が実際に消費されるか
    （第2経路＝`sherpa.llm.select_provider()` 系は含まない・狭義）。`_cloud_provider_consumed`／
    `_consumed_llm_purposes` の "chat" 判定の共有実装。

    `ollama_only`／`codex_ollama` のみで構成された環境では、触っていない既定値（`openai`）の
    キー欄が空でも実害が無い。判定は実行時契約（`sherpa/providers/__init__.py::get_provider`／
    `_select_provider`）と一致させる:
      - システム既定（未設定利用者が使う経路）・有効な利用者いずれかの実効頭脳が `selected` と
        一致する。
      - `selected == "openai"` かつ、**その同じスコープ**（システム既定／該当利用者）の実効頭脳が
        実際に `"codex"` で、かつ Codex の接続先が Azure/custom（`codex_model_provider` が
        `ollama` でない）＝この構成は `resolve_api_key("openai", ...)` を必ず使う
        （`sherpa.providers._codex_openai_compat_block_reason` 参照）。実効頭脳が `codex` で
        ないのに `codex_model_provider` の残存値**だけ**で消費扱いにしない（実際には使われていない
        過去の設定の残骸を誤検出しない）。
      - `effective_agent()` が閉じた頭脳（gemini/bedrock）を返しても、`agent_constructs.
        runtime_blocked()` が真なら実行時は `_UnwiredProvider`（選び直しの案内）で止まり、キーは一切参照
        されない（`sherpa/providers/__init__.py::_select_provider` 参照）。この構成は「保存されて
        いるが無効」であって「selected を消費している」わけではない（無効な理由は
        `_disabled_agent_configs` が別途 NG として報告する）。

    読み取り不能（`rows is None`）・`effective_agent()` の例外（設定解決不能）は、いずれも
    「判定不能」を「消費していない（一致しない）」へ丸めず fail-closed（消費している扱い）にする
    （`_INDETERMINATE` 番人を経由し、`_actually_routes_to` が一律 `True` を返す一箇所に集約する＝
    例外を握り潰して「一致しない」扱いにする経路を残さない）。
    """
    from sherpa import agent_constructs, llm

    def _codex_consumes_openai(eff: str | None, cmp: str) -> bool:
        if eff != "codex" or cmp == "ollama":
            return False
        try:
            return llm.openai_endpoint_kind(sys_s) != "openai"
        except ValueError:
            return True   # 接続先の設定自体が壊れている＝安全側で「消費している」扱い

    def _actually_routes_to(eff) -> bool:
        if eff is _INDETERMINATE:
            return True   # 判定不能＝安全側で「消費している」扱い
        if eff != selected:
            return False
        try:
            return not agent_constructs.runtime_blocked(eff)
        except Exception:
            return True   # 判定できなければ安全側で「消費している」扱い

    try:
        default_eff = agent_constructs.effective_agent(None, system_settings=sys_s)
    except Exception:
        default_eff = _INDETERMINATE
    if _actually_routes_to(default_eff):
        return True
    if (selected == "openai" and default_eff is not _INDETERMINATE
            and _codex_consumes_openai(default_eff, agent_constructs.codex_model_provider(None, system_settings=sys_s))):
        return True
    if rows is None:
        return True
    for row in rows:
        settings = {"agent": row.get("agent"), "codex_model_provider": row.get("codex_model_provider")}
        try:
            eff = agent_constructs.effective_agent(settings, system_settings=sys_s)
        except Exception:
            eff = _INDETERMINATE
        if _actually_routes_to(eff):
            return True
        if (selected == "openai" and eff is not _INDETERMINATE
                and _codex_consumes_openai(eff, agent_constructs.codex_model_provider(settings, system_settings=sys_s))):
            return True
    return False


_AGENT_RESOLUTION_FAILED_DETAIL = "設定の解決に失敗しました（利用者設定から実効頭脳を判定できません）"


def _agent_resolution_indeterminate(sys_s: dict, rows: list[dict] | None) -> bool:
    """`agent_constructs.effective_agent()` がシステム既定または有効な利用者いずれかで例外を
    投げるか（＝以後の「実効頭脳が何を指すか」に依存する判定全般が根本的に信頼できない状態か）。

    `_chat_or_codex_consumes`／`_agent_actually_used`／`_codex_required` は、この種の例外を
    fail-closed な**真偽値**（「消費している」／「必須」）へ丸めるだけで、判定不能だったこと
    自体を独立した NG として利用者に示さない。真偽値だけを見ると、その真偽値がたまたま
    「消費されている」「必須」側に転んでも、後続の判定（認証情報の有無・CLI の有無等）が
    たまたま問題なしに見えて `ok`／`skip` になり得る＝設定解決そのものが壊れているという根本
    原因が握り潰され、無関係な別の検査（例: Ollama の要否判定・そちらは `_resolve_ollama_usages`
    が独自に `type_error` で NG にする）にだけ症状が現れて誤帰属する。

    呼び出し元（`check_selected_provider_key`／`check_cloud_llm_probes`／`check_codex` 系）は、
    通常の判定へ進む**前**にこの関数を呼び、真なら自身の検査項目を固定文言
    （`_AGENT_RESOLUTION_FAILED_DETAIL`）の NG として報告する。`_chat_or_codex_consumes` 等の
    fail-closed な真偽値そのものは変更しない（この関数が見逃した場合の二重の安全網として残す）。

    `rows is None` はここでは対象外（`user_settings_read` 項目が別途 NG を報告する契約・この
    関数は `effective_agent()` 自体が例外を投げるかどうかだけを見る）。
    """
    from sherpa import agent_constructs
    try:
        agent_constructs.effective_agent(None, system_settings=sys_s)
    except Exception:
        return True
    if rows is None:
        return False
    for row in rows:
        settings = {"agent": row.get("agent"), "codex_model_provider": row.get("codex_model_provider")}
        try:
            agent_constructs.effective_agent(settings, system_settings=sys_s)
        except Exception:
            return True
    return False


def _second_path_purposes(provider: str) -> tuple[str, ...]:
    """`provider` が openai のとき、chat／Codex とは独立した「第2の消費経路」
    （`sherpa.llm.select_provider()`／`resolve_auto_provider()` を共有実装として使う自動解決）が
    実際に対応する用途一覧。

    embed（`sherpa/embeddings.py::cfg`）・render
    （`sherpa/ingest/llm_render.py` 経由の `graph_extract.available(usage="render")`・rag.md の LLM 成形）
    が対象。

    `SHERPA_DISABLE_EMBED`（`sherpa/embeddings.py::cfg` が最初に見るキルスイッチ）が設定されている
    環境では、embed は provider に関わらず実際には一切自動解決されない＝ここで対象から除く
    （設定されていても "render" は引き続き対象＝キルスイッチは embed 専用）。
    """
    if provider != "openai":
        return ()
    if os.environ.get("SHERPA_DISABLE_EMBED"):
        return ("render",)
    return ("render", "embed")


def _second_path_truthy(provider: str, sys_s: dict, rows: list[dict] | None) -> bool:
    """第2経路（render／embed）が `provider` を実際に選ぶか（`sherpa.llm.
    resolve_auto_provider()` と同じ truthy 判定・`is_real_api_key()` ではない）。

    本番はプレースホルダ・空白等の truthy な非文字列値でも実際に送信を試みる（`resolve_auto_
    provider` は `bool(...)` しか見ない）ため、ここを `is_real_api_key()`（認証有効性）で判定すると
    「送信は試みるが認証が無効」な構成を doctor だけが見逃す（消費判定と認証有効性の判定は別物＝
    認証が無効なら NG にするのは呼び出し側（`_central_auth_available`／`_run_raw_llm_probe` の
    送信前ガード）の責務）。

    中央キーが無くても、A6（個人 API キー許可）が有効で A7 選択が `provider` と一致するなら、
    第2経路の呼び出し元のうち利用者の設定を受け取るもの（`embeddings.cfg(settings)` 等）は、
    その利用者の個人キーで `resolve_api_key()` が解決しうる（値は doctor が読まないため
    `has_{provider}_key` の真偽列だけを見る）。消費を見逃さないよう、中央キーが無くても有効な利用者の誰かが個人キーを
    保存済みなら、その利用者の操作では実際に消費される扱いにする（`_personal_key_holder_count` と
    同じ A6／A7 ゲートを適用するが、`rows is None`（読み取り不能）時は「0人」ではなく fail-closed
    （消費している扱い）にする点が異なる＝あちらは「中央検査を SKIP に緩和してよいか」の判定、
    こちらは「そもそも消費されているか」の判定で、不明時に倒す向きが逆になる）。
    """
    from sherpa import keys
    if keys.resolve_api_key(provider, None, system_settings=sys_s):
        return True
    if provider == "openai" and keys.central_key_on_invalid_endpoint(sys_s):
        return True
    if not keys.personal_keys_usable(sys_s) or keys.selected_cloud_provider(sys_s) != provider:
        return False
    if rows is None:
        return True
    field = f"has_{provider}_key"
    return any(row.get(field) for row in rows)


def _consumed_llm_purposes(provider: str, sys_s: dict, rows: list[dict] | None) -> list[str]:
    """`provider` が現在の構成で実際に消費されている用途一覧（"chat"／"render"／
    "embed"）。空リストなら一切消費されていない（`check_selected_provider_key`／
    `check_cloud_llm_probes` の SKIP 判定にそのまま使う）。

    "chat" は `_chat_or_codex_consumes`（chat／Codex 経由・fail-closed）で判定する。第2経路
    （render／embed）は `_second_path_truthy`（中央キー truthy＋A6 個人キーの両方を見る）
    で判定する。
    """
    purposes: list[str] = []
    if _chat_or_codex_consumes(provider, sys_s, rows):
        purposes.append("chat")
    if provider == "openai" and _second_path_truthy(provider, sys_s, rows):
        purposes.extend(_second_path_purposes(provider))
    return purposes


def _cloud_provider_consumed(selected: str, sys_s: dict, rows: list[dict] | None) -> bool:
    """`selected`（`cloud_provider` の選択値）が現在の構成で何らかの用途に実際に消費されるか
    （`_consumed_llm_purposes` の非空判定・判定基準の詳細は同関数の docstring 参照）。"""
    return bool(_consumed_llm_purposes(selected, sys_s, rows))


def _needs_key_migration(provider, sys_s, rows):
    from sherpa import keys
    return provider == "openai" and any(
        keys.legacy_key_blocked({"legacy_openai_key": row.get("has_openai_key")}, sys_s) for row in rows or ())


def check_selected_provider_key(sys_s: dict | None, rows: list[dict] | None) -> base.CheckResult:
    """選択中クラウドプロバイダ（A7 排他選択）の認証情報があるか。

    認証情報が実際にあれば（現在の構成でそれが消費されるかに関わらず）常に `ok` にする＝
    有効な設定を「使っていないかもしれないから」という理由で隠さない。中央キーが無い場合は、
    まず A6（個人 API キー許可）を見る: `personal_api_keys_allowed` が真で、有効な利用者の誰かが
    個人キーを保存済みなら（値は読まない・読み取り専用 SELECT が真偽値へ畳んだ列だけを見る）、
    その人数分は実際に動く構成として `ok`（情報表示で人数のみ示す）。それも無い場合だけ
    `_cloud_provider_consumed` を見て、現在の構成で実際に消費されないなら（`ollama_only`／
    `codex_ollama` のみの構成で `cloud_provider` が既定値のまま放置されている等）`skip` に、
    消費されるなら `ng` にする。

    `_agent_resolution_indeterminate()` が真（`effective_agent()` が例外を投げる＝実効頭脳が
    判定不能）なら、上記の通常判定へは進まず本項目自身を固定文言の NG にする（`_cloud_provider_
    consumed` 内部の fail-closed な真偽値だけに頼ると、認証情報がたまたま実在する構成では
    `ok` になってしまい、判定不能だったこと自体が握り潰される）。
    """
    label = "選択中クラウドプロバイダの認証情報"
    cid = "selected_provider_key"
    if sys_s is None:
        return base.CheckResult(cid, label, "skip",
                            "system_settings を読み取れないため確認できません"
                            "（「system_settings 読み取り」の項目を確認してください）")
    if _agent_resolution_indeterminate(sys_s, rows):
        return base.CheckResult(cid, label, "ng", _AGENT_RESOLUTION_FAILED_DETAIL)
    from sherpa import keys
    selected = keys.selected_cloud_provider(sys_s)

    if _central_auth_available(selected, sys_s):
        return base.CheckResult(cid, label, "ok", f"選択中の {selected} は認証情報が確認できます")
    if selected == "openai" and keys.central_key_on_invalid_endpoint(sys_s):
        return base.CheckResult(cid, label, "ng", "接続先の設定が不正です（管理画面の「接続先」欄を確認してください）")

    if _needs_key_migration(selected, sys_s, rows):
        return base.CheckResult(cid, label, "ng", "中央キーは未設定です。旧個人キーは使えません。接続先の移行を確認してください。")
    # RV1（FBK-1・境界回帰#7・2026-09-01）: `cloud_provider` の生の保存値がある（＝admin が明示選択
    # 済み）なら、チャット/Codex の実効頭脳が Ollama 等で「今は」消費していなくても NG にする——
    # fail-loud（`llm.resolve_auto_provider`）の下では、render/embed（第2経路）は明示選択
    # 済みのクラウドを試みてキー不足で失敗するだけで Ollama へは倒れないため、`_cloud_provider_
    # consumed`（現在の実効消費のみを見る）だけでは「使われていません」という誤った skip になる。
    # 生の保存値が無い（既定値がそのまま残っているだけ）ときは、従来どおり実消費有無で判定する。
    if _cloud_provider_consumed(selected, sys_s, rows) or keys.cloud_provider_explicitly_selected(sys_s):
        return base.CheckResult(cid, label, "ng",
                            f"選択中のクラウドプロバイダ（{selected}）のキーが未設定です（管理画面で設定してください）")
    return base.CheckResult(cid, label, "skip",
                        f"選択中のクラウドプロバイダ（{selected}）は現在の構成では使われていません"
                        "（既定値が残っているだけの可能性があります）")


def _disabled_agent_configs(sys_s: dict | None, rows: list[dict] | None) -> base.CheckResult:
    """保存された頭脳構成（システム既定／有効な利用者）が gemini/bedrock を指しているが、
    チャットで閉じていて無効（`agent_constructs.runtime_blocked()`
    が真）な件数を報告する。

    `_select_provider`（`sherpa/providers/__init__.py`）は（キー解決より先に）
    `effective_agent(strict=True)` の例外で `_UnwiredProvider` が止めるため、この構成は「キーが無くて動かない」のではなく
    「そもそも実行時に無効化されている」＝原因が異なる。キー消費の判定（`_cloud_provider_consumed`）
    からは除外した上で、ここで独立の NG として理由を明示する（実行時のエラー表示と一致させ、
    キーを設定しても解決しないことを利用者が誤解しないようにする）。
    """
    cid, label = "disabled_agent_configs", "無効化された頭脳構成（チャットで閉じた頭脳）"
    if sys_s is None or rows is None:
        return base.CheckResult(cid, label, "skip",
                            "system_settings／user_settings を読み取れないため確認できません")
    from sherpa import agent_constructs
    count = 0
    try:
        if agent_constructs.runtime_blocked(agent_constructs.effective_agent(None, system_settings=sys_s)):
            count += 1
    except Exception:
        pass
    for row in rows:
        settings = {"agent": row.get("agent"), "codex_model_provider": row.get("codex_model_provider")}
        try:
            eff = agent_constructs.effective_agent(settings, system_settings=sys_s)
        except Exception:
            continue
        if agent_constructs.runtime_blocked(eff):
            count += 1
    if count:
        return base.CheckResult(cid, label, "ng",
                    f"{count} 件の構成（システム既定または有効な利用者）が gemini/bedrock を"
                    "選んでいますが、現在の環境では無効です（チャットで閉じている）。"
                    "実行時はエラー表示になります（鍵の有無とは無関係）")
    return base.CheckResult(cid, label, "ok", "該当する構成はありません")


def _agent_actually_used(target_agent: str, sys_s: dict, rows: list[dict] | None) -> bool:
    """`target_agent`（`agent_constructs.effective_agent()` が返す値の1つ・"openai"／"codex"／
    "ollama"）が、システム既定または有効な利用者のいずれかで**実際に**
    実効頭脳として使われているか。`agent_constructs.runtime_blocked()` で無効化されている構成は
    「使われている」に数えない（`_select_provider` がキー解決より先に `_UnwiredProvider` で
    止めるため）。読み取り不能（`rows is None`）・判定不能な例外は fail-closed（使われている
    扱い）にする。

    `_cloud_provider_consumed`（A7 の `cloud_provider` 選択が消費されるか）とは別物: こちらは
    Codex が Azure 経由で同じ `resolve_api_key("openai", ...)` を間接的に使うケース（`codex_model_
    provider` 経由の消費）を「使われている」に含めない＝`effective_agent()` そのものが
    `target_agent` と一致する場合だけを見る（狭義の判定）。

    `effective_agent()` 自体が例外を投げた場合も、`_INDETERMINATE` 番人を経由して fail-closed
    （使われている扱い）にする（`_chat_or_codex_consumes` と同じ契約・例外を「一致しない」に
    丸めて見逃さない）。"""
    from sherpa import agent_constructs

    def _matches(eff) -> bool:
        if eff is _INDETERMINATE:
            return True   # 判定不能＝安全側で「使われている」扱い
        if eff != target_agent:
            return False
        try:
            return not agent_constructs.runtime_blocked(eff)
        except Exception:
            return True

    try:
        default_eff = agent_constructs.effective_agent(None, system_settings=sys_s)
    except Exception:
        default_eff = _INDETERMINATE
    if _matches(default_eff):
        return True
    if rows is None:
        return True
    for row in rows:
        settings = {"agent": row.get("agent"), "codex_model_provider": row.get("codex_model_provider")}
        try:
            eff = agent_constructs.effective_agent(settings, system_settings=sys_s)
        except Exception:
            eff = _INDETERMINATE
        if _matches(eff):
            return True
    return False


_JOBS_UNREADABLE = object()  # 外部 API のジョブの受付状態を読み取れなかった印


def _codex_required(sys_s: dict | None, rows: list[dict] | None, job_settings=None) -> tuple[bool, bool, str]:
    """Codex CLI が現在の構成で**必須**かどうか、かつ OpenAI/Azure 側の認証確認
    （`codex login status`／`_codex_openai_compat_block_reason`）が必要かどうかを判定する。

    `agent`／`codex_model_provider` は per-user 設定（`user_settings`）であり、システム既定
    （未設定利用者が使う経路・`agent_constructs.effective_agent(None, ...)`）だけを見ると実際に
    構成済みの利用者を見落とす。ここではシステム既定に加えて、**有効な**（`users.status='active'`）
    利用者の保存設定を走査し、それぞれの実効頭脳が `codex` かどうかと、そのときの
    `codex_model_provider`（実効評価・`agent_constructs.codex_model_provider()`）を集める
    （個々の `user_id` は見ない・出さない＝件数のみ扱う）。

    戻り値 `(required, needs_openai_auth, note)`:
      - `required`: Codex を実効的に使っている構成（システム既定／有効な利用者）が1つでもあるか。
      - `needs_openai_auth`: そのうち `codex_model_provider` が `"ollama"` でないものが1つでも
        あるか。全て `"ollama"` 構成（Codex(Ollama) 利用者のみ）なら偽＝OpenAI/Azure 側の認証は
        誰も必要としていない（Ollama 側の疎通は `llm_ollama` 系の項目が別途担う・Codex(Ollama)
        利用者に OpenAI の認証情報を要求しない）。

    `job_settings` は外部 API の Codex ジョブ（頭脳は Codex に固定）が使える構成のときのジョブの設定
    （`sherpa.codex_usage.read_job_settings`・使えなければ None・読めなければ `_JOBS_UNREADABLE`）で、
    Codex を起こす入口の 1 つとして同じ `codex_usage.codex_backends` に渡す。

    読み取れない場合は fail-closed（両方とも必須扱い）にする。`effective_agent()` がシステム既定・
    利用者行いずれかで例外を投げた場合も同様に fail-closed にする（判定不能を「codex を使って
    いない」に丸めると、`needs_openai_auth` が偽になり `check_codex` が委譲先の認証確認
    （`_check_codex_auth`）自体を SKIP してしまう）。
    """
    from sherpa import codex_usage
    if sys_s is None or rows is None or job_settings is _JOBS_UNREADABLE:
        return True, True, "（構成を読み取れないため安全側で必須扱い）"
    try:
        backing_kinds = codex_usage.codex_backends(sys_s, rows, job_settings)
    except Exception:
        return True, True, "（設定解決が例外を投げたため安全側で必須扱い）"
    required = bool(backing_kinds)
    needs_openai_auth = bool(backing_kinds - {"ollama"})
    jobs = "・外部 API の Codex ジョブを受け付けられる" if job_settings is not None else ""
    return required, needs_openai_auth, f"（有効な利用者設定 {len(rows)} 件を確認{jobs}）"
