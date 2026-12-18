"""全体設定の値の検証（不正な値は 422）。"""
from __future__ import annotations

from fastapi import HTTPException

from sherpa import chat_examples, depth_profile, model_catalog
from sherpa.providers.codex import sandbox as codex_sandbox


def _validate_arms_enabled(value):
    """`arms_enabled` の検証。None/空リストは None（未設定＝既定へ）。list は既知アーム名のみ許可し、重複を畳んで返す。未知名・型不正は 422。"""
    if value is None:
        return None
    if not isinstance(value, list):
        raise HTTPException(422, "arms_enabled はアーム名の配列で指定してください")
    from sherpa.ingest import arms as ingest_arms
    known = set(ingest_arms.known_arm_names())
    names = []
    for n in value:
        if not isinstance(n, str):
            raise HTTPException(422, "arms_enabled の各要素はアーム名（文字列）で指定してください")
        name = n.strip()
        if not name:
            continue
        if name not in known:
            raise HTTPException(422, f"未知のアーム名です: {name}（既知: {', '.join(sorted(known))}）")
        names.append(name)
    return list(dict.fromkeys(names)) or None  # 重複除去・空は未設定扱い（既定へ）。


def _validate_legacy_backend(value):
    """`legacy_backend` の検証。None は未設定（既定へ）。許可は none|libreoffice|office_com（`legacy_convert.settings.KNOWN_BACKENDS`）で、未知値は 422。`none` は明示的な選択として生値のまま保存する。office_com はワーカー不達でも保存でき、実効は変換不可へ倒れる。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(422, "legacy_backend は文字列で指定してください")
    name = value.strip()
    if not name:
        return None
    from sherpa.ingest.arms.legacy_convert import settings, soffice
    if name not in settings.KNOWN_BACKENDS:
        raise HTTPException(
            422, f"未対応の変換バックエンドです: {name}"
                 f"（利用可能: {', '.join(sorted(settings.KNOWN_BACKENDS))}）")
    if name == "libreoffice" and not soffice.soffice_available():
        raise HTTPException(422, "LibreOffice が入っていません（入れ方: sudo apt-get install -y libreoffice）")
    return name


def _validate_rag_llm_render(value):
    """`rag_llm_render` の検証。None は未設定（既定 off）。許可は on|off のみ（大文字小文字は無視）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(422, "rag_llm_render は文字列で指定してください")
    name = value.strip().lower()
    if not name:
        return None
    if name not in ("on", "off"):
        raise HTTPException(422, "rag_llm_render は on または off で指定してください")
    return name


def _validate_vlm(value):
    """`vlm` の検証。None/空 dict は None（未設定＝既定へ）。
    受理キーは `provider`（"ollama"|"openai"）・`model`（非空文字列）・`cloud_allowed`（bool）のみで、型不正・未知 provider・未知キーは 422。`cloud_allowed` の既定は false（未指定なら保存しない）。provider=openai の保存自体は許可するが、cloud_allowed=false のままなら実効は無効（画像を送らない）。
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise HTTPException(422, "vlm はオブジェクト（provider/model/cloud_allowed）で指定してください")
    from sherpa.ingest.arms import vision_arm
    known_keys = {"provider", "model", "cloud_allowed"}
    unknown = set(value) - known_keys
    if unknown:
        raise HTTPException(422, f"vlm の未知のキーです: {', '.join(sorted(unknown))}"
                                 f"（利用可能: {', '.join(sorted(known_keys))}）")
    out: dict = {}
    if "provider" in value and value["provider"] is not None:
        prov = value["provider"]
        if not isinstance(prov, str) or prov not in vision_arm._KNOWN_PROVIDERS:
            raise HTTPException(422, f"vlm.provider は {', '.join(vision_arm._KNOWN_PROVIDERS)} "
                                     "のいずれかで指定してください")
        out["provider"] = prov
    if "model" in value and value["model"] is not None:
        model = value["model"]
        if not isinstance(model, str) or not model.strip():
            raise HTTPException(422, "vlm.model は空でない文字列で指定してください")
        out["model"] = model.strip()
    if "cloud_allowed" in value and value["cloud_allowed"] is not None:
        if not isinstance(value["cloud_allowed"], bool):
            raise HTTPException(422, "vlm.cloud_allowed は true/false で指定してください")
        out["cloud_allowed"] = value["cloud_allowed"]
    return out or None  # 空 dict は未設定扱い（既定へ）。


def _validate_ollama_allowlist(value):
    """`ollama_allowlist` の検証。None/空リストは None（未設定＝loopback と中央の既定接続先だけ許可・`llm.assert_ollama_url_allowed`）。
    各エントリは scheme・空白を含まない `host[:port]` の文字列のみ許可し、`llm._canonical_host_port` で `host:port` に正規化して保存する（読取側の比較を文字列一致で済ませ、表記ゆれで迂回できないようにする）。不正な形式・解釈不能なホストは 422。
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise HTTPException(422, "ollama_allowlist は host:port の配列で指定してください")
    from sherpa import llm
    out = []
    for entry in value:
        if not isinstance(entry, str):
            raise HTTPException(422, "ollama_allowlist の各要素は host:port（文字列）で指定してください")
        e = entry.strip()
        # userinfo（@）・path（/）・query（?）・fragment（#）を拒否する（`_canonical_host_port` は hostname だけ取り出すため `127.0.0.1@evil:11434` が `evil:11434` に丸まる誤登録を防ぐ）。
        if not e or "://" in e or any(c.isspace() for c in e) or any(c in e for c in "@/?#"):
            raise HTTPException(422, f"不正な接続先です: {entry!r}（scheme/userinfo/path/空白を含まない host:port 形式で指定してください）")
        hp = llm._canonical_host_port(f"http://{e}")
        if hp is None:
            raise HTTPException(422, f"不正な接続先です: {entry!r}（host:port 形式で指定してください）")
        out.append(llm.format_host_port(hp[0], hp[1]))  # IPv6 は角括弧付き（読取側の再パースと round-trip する）。
    return list(dict.fromkeys(out)) or None  # 重複除去・空は未設定扱い（loopback のみ許可へ）。


def _validate_webhook_allowlist(value):
    """`webhook_allowlist` の検証。`_validate_ollama_allowlist` と同形式（各エントリは host:port のみ・scheme/userinfo/path/空白は拒否）。None/空リストは None（未設定＝全拒否。loopback も例外にしない）。"""
    if value is None:
        return None
    if not isinstance(value, list):
        raise HTTPException(422, "webhook_allowlist は host:port の配列で指定してください")
    from sherpa import llm
    out = []
    for entry in value:
        if not isinstance(entry, str):
            raise HTTPException(422, "webhook_allowlist の各要素は host:port（文字列）で指定してください")
        e = entry.strip()
        if not e or "://" in e or any(c.isspace() for c in e) or any(c in e for c in "@/?#"):
            raise HTTPException(422, f"不正な接続先です: {entry!r}（scheme/userinfo/path/空白を含まない host:port 形式で指定してください）")
        hp = llm._canonical_host_port(f"http://{e}")
        if hp is None:
            raise HTTPException(422, f"不正な接続先です: {entry!r}（host:port 形式で指定してください）")
        out.append(llm.format_host_port(hp[0], hp[1]))
    return list(dict.fromkeys(out)) or None


def _validate_cloud_provider(value):
    """`cloud_provider` の検証。None は未設定（既定 openai へ）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(422, "cloud_provider は文字列で指定してください")
    v = value.strip().lower()
    if not v:
        return None
    from sherpa import keys
    if v in keys.RETIRED_CLOUD_PROVIDERS:
        raise HTTPException(422, f"cloud_provider の {v} は利用できなくなりました"
                                 f"（{'/'.join(keys.CLOUD_PROVIDERS)} を指定してください）")
    if v not in keys.CLOUD_PROVIDERS:
        raise HTTPException(422, f"cloud_provider は {'/'.join(keys.CLOUD_PROVIDERS)} のいずれかで指定してください")
    return v


def _validate_secret_key(value, field_label: str):
    """openai の中央 API キーの検証。None は未設定のまま・空文字は明示クリア（未設定へ戻す）。
    改行・制御文字を含む値は 422（保存されると送信時にヘッダ値エラーの例外メッセージへキー値が混入して漏洩しうる）。検査は `strip()` 前の生値に対して行い、前後だけに制御文字がある値や制御文字だけの値も 422 にする（クリアは利用者が明示的に空文字を送ったときだけ）。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(422, f"{field_label} は文字列で指定してください")
    if value and any(ord(c) < 0x20 or ord(c) == 0x7f for c in value):
        raise HTTPException(422, f"{field_label} に改行・制御文字を含めることはできません")
    v = value.strip()
    return v or None


def _validate_central_ollama_url(value, key: str = "ollama_url"):
    """中央既定の Ollama 接続先（`ollama_embed_url` も同じ形式）の検証。空文字/None は未設定（`ollama_url` は既定 localhost へ・`ollama_embed_url` は中央の接続先へ）。
    admin が決めた接続先なので許可一覧への登録は要らない（`llm._allowlisted_hosts` が中央の接続先を含める）。形式は `http(s)://host:port` だけを受け付ける（userinfo・path・query は 422）。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(422, f"{key} は文字列で指定してください")
    v = value.strip()
    if not v:
        return None
    from sherpa import llm
    if llm._canonical_host_port(v) is None:
        raise HTTPException(422, "Ollama の接続先は http://ホスト名:ポート の形で入力してください"
                                 "（例: http://192.168.0.10:11434）")
    return v


def _validate_depth_base_codex_reasoning(value):
    """`depth_base_codex_reasoning` の検証。None は未設定（コードの既定）。既知の語彙（`sherpa.depth_profile.CODEX_REASONING_LEVELS`）以外は 422。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(422, "depth_base_codex_reasoning は文字列で指定してください")
    v = value.strip().lower()
    if v not in depth_profile.CODEX_REASONING_LEVELS:
        options = "/".join(depth_profile.CODEX_REASONING_LEVELS)
        raise HTTPException(422, f"depth_base_codex_reasoning は {options} のいずれかで指定してください")
    return v


def _validate_codex_mode(value):
    """`codex_mode` の検証。None は未設定（既定 "standard"）。閉じた語彙（`codex_sandbox.CODEX_MODES`）以外は 422（空文字も未設定扱いにしない）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(422, "codex_mode は文字列で指定してください")
    v = value.strip().lower()
    if v not in codex_sandbox.CODEX_MODES:
        options = "/".join(codex_sandbox.CODEX_MODES)
        raise HTTPException(422, f"codex_mode は {options} のいずれかで指定してください")
    return v


def _validate_openai_endpoint_kind(value):
    """`openai_endpoint_kind`（接続先の種別）の検証。None は未設定（推定へフォールバック・`llm.openai_endpoint_kind()`）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(422, "openai_endpoint_kind は文字列で指定してください")
    v = value.strip().lower()
    if not v:
        return None
    if v not in ("openai", "azure", "custom"):
        raise HTTPException(422, "openai_endpoint_kind は openai/azure/custom のいずれかで指定してください")
    return v


def _validate_openai_base_url(value):
    """`openai_base_url`（接続先 URL）の検証。None/空文字は未設定（既定 OpenAI 本家へ）。妥当性は `llm.assert_openai_base_url_allowed` に委ねる。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(422, "openai_base_url は文字列で指定してください")
    from sherpa import llm
    try:
        v = llm.normalize_openai_base_url(value)
        if not v:
            return None
        llm.assert_openai_base_url_allowed(v)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return v


def _validate_openai_auth_header(value):
    """`openai_auth_header` の検証。None/空文字は未設定（既定 bearer へ）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(422, "openai_auth_header は文字列で指定してください")
    v = value.strip().lower()
    if not v:
        return None
    if v not in ("bearer", "api-key"):
        raise HTTPException(422, "openai_auth_header は bearer/api-key のいずれかで指定してください")
    return v


def _validate_openai_api_version(value):
    """`openai_api_version` の検証。None/空文字は未設定（未使用へ）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(422, "openai_api_version は文字列で指定してください")
    return value.strip() or None


def _validate_model_catalog(value):
    """`model_catalog` の検証。形・意味の検証本体は `sherpa.model_catalog.validate_catalog`（`ValueError`）で、ここでは 422 へ変換する。"""
    try:
        return model_catalog.validate_catalog(value)
    except ValueError as e:
        raise HTTPException(422, str(e))


def _validate_chat_examples(value):
    """`chat_examples`（チャット画面のクイック入力例）の検証。検証本体は `sherpa.chat_examples.validate`（`ValueError`）で、ここでは 422 へ変換する。"""
    try:
        return chat_examples.validate(value)
    except ValueError as e:
        raise HTTPException(422, str(e))


def _validate_codex_session_retention_days(value):
    """`codex_session_retention_days` の検証。None は未設定（既定 30 日・`effective_codex_session_retention_days`）。0 以上の整数のみ許可（0＝無制限）。負値・非整数は 422。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(422, "codex_session_retention_days は0以上の整数で指定してください")
    if value < 0:
        raise HTTPException(422, "codex_session_retention_days は0以上の整数で指定してください（0=無制限）")
    return value
