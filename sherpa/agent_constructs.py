"""チャットで選べる「実行構成」（どのオーケストレータで、どのモデルを使うか）の単一の真実源。
設計: docs/design/chat.md「2つの頭脳と、頭脳の選び方」

標準の構成は 3 つ:
    simple        簡易。資料を数回検索して手早く答える（使う AI は管理者設定の `research_default_provider`）
    codex_openai  Codex CLI が段取りとツール実行を行い、実行モデルが OpenAI
    codex_ollama  同上で実行モデルが Ollama

`codex` / `simple` 以外の保存値（`openai`/`ollama`/`gemini`/`bedrock`/`heuristic` など）はチャットで選べない（`_select_provider` が選び直しを案内する）。
Codex 構成だけが `codex_model_provider` を持ち、Codex CLI の接続先モデルを決める（未選択は管理者の既定→自動）。
"""
from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Any

_log = logging.getLogger("sherpa")

# 標準の構成。`id` は UI/API の識別子、`agent`/`codex_model_provider` は保存される設定値。
# `answer_flow` は回答の進め方（"single"＝Codex を 1 回動かして答える／"staged"＝Sherpa が段を回す）。
CONSTRUCTS: tuple[dict[str, Any], ...] = (
    {"id": "codex_openai", "agent": "codex", "codex_model_provider": "openai", "answer_flow": "single",
     "label": "Codex 調査（OpenAI）", "hint": "Codex が自分で資料を探して調べる・モデルは OpenAI"},
    {"id": "codex_ollama", "agent": "codex", "codex_model_provider": "ollama", "answer_flow": "staged",
     "label": "Codex 調査（Ollama）", "hint": "Codex が自分で資料を探して調べる・モデルは Ollama"},
    {"id": "simple", "agent": "simple", "codex_model_provider": None, "answer_flow": "single",
     "label": "簡易（検索して答える）", "hint": "資料を数回検索して手早く答える・網羅性が要る質問は Codex 調査へ"},
)

# 標準構成が使う頭脳（env に関わらず常に有効）。
STANDARD_AGENTS = frozenset({"codex", "simple"})

# Codex 構成が接続できるモデル提供元。
CODEX_MODEL_PROVIDERS = frozenset({"openai", "ollama"})

DEFAULT_AGENT = "codex"

# 検証用の一時の切り替え（検証後に外す）: 値が "1" のときだけ Codex(OpenAI) 構成も段を回す。
STAGED_ANSWER_OPENAI_ENV = "SHERPA_STAGED_ANSWER_OPENAI"


def answer_flow_for(codex_model_provider: str | None) -> str:
    """Codex 構成の回答の進め方（"single"／"staged"）。該当する構成が無ければ "single"。
    設計: docs/design/codex.md「1ターンの流れ」
    """
    name = (codex_model_provider or "").strip().lower()
    if name == "openai" and os.environ.get(STAGED_ANSWER_OPENAI_ENV) == "1":
        return "staged"
    for c in CONSTRUCTS:
        if c["agent"] == "codex" and c["codex_model_provider"] == name:
            return c["answer_flow"]
    return "single"


# `.env.example` のプレースホルダ値。無編集コピーを「キーあり」と誤認させない（`scripts/run-common.sh` の判定と揃える）。
_PLACEHOLDER_API_KEY_VALUES = frozenset({"sk-REPLACE_ME", "REPLACE_ME"})


def is_real_api_key(value: str | None) -> bool:
    """`.env.example` のプレースホルダ・空白のみ・文字列でない値を「キー未設定」として扱う（fail-closed）。"""
    if not isinstance(value, str):
        return False
    v = value.strip()
    return bool(v) and v not in _PLACEHOLDER_API_KEY_VALUES


def _codex_auth_available(system_settings: dict | None = None) -> bool:
    """Codex CLI が使える認証を持っているか。
    解決済みの OpenAI キー（`keys.resolve_api_key` 経由）または `~/.codex/auth.json` の存在（`CODEX_HOME` を尊重）。中身の検証はしない。
    `system_settings` を渡すとキー解決に使う（省略時は自分で読む）。
    """
    from sherpa import keys
    if is_real_api_key(keys.resolve_api_key("openai", None, system_settings=system_settings)):
        return True
    codex_home = Path(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))
    return (codex_home / "auth.json").exists()


def _auto_default_agent(system_settings: dict | None = None) -> str:
    """個人設定が未選択のときに、この環境で使える頭脳を選ぶ。
    Codex CLI が PATH にあり使える → codex、無ければ simple。接続先は `codex_model_provider()` が決める。
    """
    from sherpa import required_tools
    if shutil.which("codex") and not required_tools.codex_cli_missing():
        return "codex"
    return "simple"


class InvalidAgentConfigError(ValueError):
    """保存済み `agent` の値が不正なとき、`effective_agent(strict=True)` が送出する。"""


def default_agent(system_settings: dict | None = None) -> str:
    """個人設定が未選択のときに使う頭脳。この環境で使える頭脳を自動選択する（`_auto_default_agent`）。`enabled_agents()` に含まれる頭脳を返す。
    `system_settings` は `_auto_default_agent()` へ渡す。
    """
    value = _auto_default_agent(system_settings)
    return value if value in enabled_agents() else DEFAULT_AGENT


def enabled_agents() -> frozenset[str]:
    """現在の環境で選べる頭脳（標準 2）。"""
    return STANDARD_AGENTS


# 実行時に遮断する頭脳（チャットで閉じている外部 AI）。
_RUNTIME_BLOCKABLE = frozenset({"gemini", "bedrock"})


def runtime_blocked(agent: str | None) -> bool:
    """この環境では実行させない頭脳か。"""
    name = (agent or "").lower()
    return name in _RUNTIME_BLOCKABLE


def effective_agent(settings: dict | None, *, system_settings: dict | None = None,
                    strict: bool = False) -> str:
    """実行（`_select_provider`）と表示（`construct_id`）が共通で経由する実効の頭脳。
    保存済み `agent` の値はそのまま返す（読み替えない）。
    `system_settings` を渡すと agent 未設定時の既定選択に使う。
    `strict=True` は保存済み `agent`／`cloud_provider` の非空の不正値で例外
    （`InvalidAgentConfigError`／`keys.InvalidCloudProviderConfigError`）を送出する。実行の入口だけが使い、表示/監査は既定 False。
    """
    from sherpa import store
    s = settings or {}
    raw = s.get("agent")
    # 文字列以外の非 None（設定破損）は truthiness 判定の前に拒否する。
    if raw is not None and not isinstance(raw, str):
        if strict:
            raise InvalidAgentConfigError(
                f"agent の値が不正です（{raw!r}）。"
                f"選べる値: {', '.join(sorted(STANDARD_AGENTS))}。"
                "設定画面で選び直してください。")
        raw = ""
    raw_agent = str(raw or "").strip().lower()
    if not raw_agent:
        sys_s = system_settings if system_settings is not None else store.get_system_settings()
        return default_agent(sys_s)
    else:
        # 既知の頭脳名なら有効化していないだけの正当な経路としてそのまま返す。既知でない非空の値は strict 時だけ例外にする。
        if strict and raw_agent not in STANDARD_AGENTS:
            raise InvalidAgentConfigError(
                f"agent の値が不正です（{raw_agent!r}）。"
                f"選べる値: {', '.join(sorted(STANDARD_AGENTS))}。"
                "設定画面で選び直してください。")
        return raw_agent


def available_constructs(system_settings: dict | None = None) -> list[dict[str, Any]]:
    """画面に出す実行構成の一覧（標準 3）。
    保存済みの構成が一覧から消えても `construct_id()` は値を返す。`system_settings` は署名互換のため受け取る（未使用）。
    """
    from sherpa import required_tools
    codex_ready = not required_tools.codex_cli_missing()  # codex 本体が無ければ選ばせない
    out = [dict(c) for c in CONSTRUCTS if not (c["agent"] == "codex" and not codex_ready)]
    return out


def construct_id(settings: dict | None, *, system_settings: dict | None = None) -> str:
    """保存済み設定から現在の構成 id を求める（該当が無ければ agent 名のまま）。`effective_agent()` 経由で実行と表示を一致させる。
    `system_settings` は `effective_agent()` へ渡す。
    """
    s = settings or {}
    agent = effective_agent(s, system_settings=system_settings)
    if agent == "codex":
        # 実行時と同じ `codex_model_provider()` を通す。非空の不正値は一覧に無い id を返し、実行時の失敗と表示を揃える。
        try:
            provider = codex_model_provider(s, system_settings=system_settings)
        except InvalidCodexModelProviderError:
            return "codex_invalid"
        return f"codex_{provider}"
    for c in CONSTRUCTS:
        if c["agent"] == agent:
            return c["id"]
    return agent


class InvalidCodexModelProviderError(ValueError):
    """`codex_model_provider` が非空の不正値のとき `codex_model_provider()` が送出する。"""


def _valid_codex_provider(raw: Any, key: str) -> str:
    """保存値を検証して小文字化して返す（空は ""）。文字列でない値・選べない値は `InvalidCodexModelProviderError`。"""
    # 文字列以外の非 None（設定破損）は truthiness 判定の前に拒否する。
    if raw is not None and not isinstance(raw, str):
        raise InvalidCodexModelProviderError(
            f"{key} の値が不正です（{raw!r}）。"
            f"選べる値: {', '.join(sorted(CODEX_MODEL_PROVIDERS))}。設定画面で選び直してください。")
    value = str(raw or "").strip().lower()
    if value and value not in CODEX_MODEL_PROVIDERS:
        raise InvalidCodexModelProviderError(
            f"{key} の値が不正です（{value!r}）。"
            f"選べる値: {', '.join(sorted(CODEX_MODEL_PROVIDERS))}。設定画面で選び直してください。")
    return value


def codex_model_provider(settings: dict | None, *, system_settings: dict | None = None) -> str:
    """Codex CLI が接続するモデル提供元の実効値。
    ① 利用者の `codex_model_provider`（非空）② 管理者の `codex_default_model_provider`（非空）
    ③ 自動（OpenAI の認証があれば openai、無ければ ollama）。
    非空の不正値は `InvalidCodexModelProviderError`（黙って倒さない）。
    設計: docs/design/chat.md「2つの頭脳と、頭脳の選び方」
    """
    from sherpa import store
    own = _valid_codex_provider((settings or {}).get("codex_model_provider"), "codex_model_provider")
    if own:
        return own
    sys_s = system_settings if system_settings is not None else store.get_system_settings()
    admin = _valid_codex_provider((sys_s or {}).get("codex_default_model_provider"),
                                  "codex_default_model_provider")
    if admin:
        return admin
    return "openai" if _codex_auth_available(sys_s) else "ollama"


def is_local(provider_id: str | None, *, codex_model_provider: str | None = None,
            system_settings: dict | None = None) -> str | None:
    """`provider_id` の配置区分を返す。画面の担当バッジの唯一の真実源（フロントは推測しない）。
    `"local"`（Ollama）／`"on_prem"`（LAN 内の OpenAI 互換）／`"cloud"`（OpenAI 本家・Azure・Gemini・Bedrock）／
    `"cloud_compat"`（外部の OpenAI 互換クラウド）。判定不能は `None`（決め打たない）。
    - `"ollama"` → local。`"gemini"`/`"bedrock"` → cloud。`"openai"` → `_openai_compat_locality`。
    - `"codex"` → `codex_model_provider` が `"ollama"` なら local、それ以外/省略は `_openai_compat_locality`。
    - 未知の値 → None。
    `system_settings` は `_openai_compat_locality` へ渡す。
    """
    name = (provider_id or "").strip().lower()
    if name == "ollama":
        return "local"
    if name == "openai":
        return _openai_compat_locality(system_settings)
    if name in ("gemini", "bedrock"):
        return "cloud"
    if name == "codex":
        if (codex_model_provider or "").strip().lower() == "ollama":
            return "local"
        return _openai_compat_locality(system_settings)
    return None


def _openai_compat_locality(system_settings: dict | None) -> str:
    """`openai_endpoint_kind() != "custom"`（本家/Azure）は `"cloud"`。`"custom"` は host が私有/ローカル範囲かで
    `"on_prem"`／`"cloud_compat"` に分ける（判定は `llm.endpoint_locality()`）。
    """
    from . import llm
    if llm.openai_endpoint_kind(system_settings) != "custom":
        return "cloud"
    locality = llm.endpoint_locality(llm.openai_base_url(system_settings))
    return locality if locality == "on_prem" else "cloud_compat"
