"""送り先の印（質問・Codex のセッションを、どこへ送ったか）を作り、読む。
設計: docs/design/chat.md「接続先をまたぐ会話」

印: `ollama`／`azure`／`openai`／`onprem:<印>`（社内の OpenAI 互換）／`custom:<印>`（外部の OpenAI 互換）／`unsent`（送らずに止めた質問）。
`<印>` はキーの向け先の印（`keys.openai_key_target`）の頭 12 文字。決められない互換は `custom:unknown`。
守ること: 分からない印は外部として扱い、前のやり取りを添えない・前のセッションを続けない。
"""
from __future__ import annotations

OLLAMA, AZURE, OPENAI, UNSENT = "ollama", "azure", "openai", "unsent"
_ONPREM, _CUSTOM = "onprem:", "custom:"
CUSTOM_UNKNOWN = _CUSTOM + "unknown"
_STAMP_LEN = 12
# 前の版の回答に残る接続先の種類（`activity.settings.config`）のうち、送り先を確かめられるもの。`custom` は社内か外部か・同じサーバーかを確かめられない。
_LEGACY_CONFIRMED = frozenset({OLLAMA, AZURE, OPENAI})


def _openai_side(system_settings: dict | None) -> str:
    """Codex を OpenAI 互換の接続先へ向けるときの印。"""
    from . import agent_constructs, keys, llm
    try:
        kind = llm.openai_endpoint_kind(system_settings)
    except ValueError:
        return CUSTOM_UNKNOWN
    if kind == OPENAI:
        return OPENAI
    if kind == AZURE:
        return AZURE
    try:
        locality = agent_constructs.is_local("openai", system_settings=system_settings)
        stamp = keys.openai_key_target(system_settings or {})
    except ValueError:
        return CUSTOM_UNKNOWN
    if not stamp:
        return CUSTOM_UNKNOWN
    return (_ONPREM if locality == "on_prem" else _CUSTOM) + stamp[:_STAMP_LEN]


def current(settings: dict | None, system_settings: dict | None) -> str | None:
    """この設定で回答の頭脳が送る先の印。頭脳が Codex にならない（送らずに止まる）なら None。"""
    from . import agent_constructs, keys
    try:
        agent = agent_constructs.effective_agent(settings, system_settings=system_settings, strict=True)
    except (agent_constructs.InvalidAgentConfigError, keys.InvalidCloudProviderConfigError):
        return None
    if agent != "codex":
        return None
    try:
        provider = agent_constructs.codex_model_provider(settings, system_settings=system_settings)
    except agent_constructs.InvalidCodexModelProviderError:
        return None
    return OLLAMA if provider == "ollama" else _openai_side(system_settings)


def of_provider(provider) -> str | None:
    """組み立て済みの頭脳が実際に送る先の印。Codex の頭脳でなければ None。"""
    from .providers.codex.provider import CodexProvider
    if not isinstance(provider, CodexProvider):
        return None
    if provider._ollama_base_url is not None:
        return OLLAMA
    return _openai_side(provider._system_settings)


def is_internal(target: str | None) -> bool:
    """社内（Ollama・社内の OpenAI 互換）か。分からない印は社内でない。"""
    return target == OLLAMA or (bool(target) and target.startswith(_ONPREM) and len(target) > len(_ONPREM))


def confirmable(target: str | None) -> bool:
    """同じ送り先かを確かめられる印か（送らなかった質問・決められない互換は確かめられない）。"""
    return bool(target) and target not in (UNSENT, CUSTOM_UNKNOWN) and target not in (_ONPREM, _CUSTOM)


def from_legacy(answered_by: str | None) -> str | None:
    """前の版の回答に残る接続先の種類から、確かめられる送り先の印。`custom` と記録の無いものは None。"""
    return answered_by if answered_by in _LEGACY_CONFIRMED else None


def of_question(sent_to: str | None, answered_by: str | None) -> str | None:
    """質問の送り先。質問の印、無ければ直後の回答に残る種類（前の版）。確かめられなければ None。"""
    if sent_to:
        return sent_to if confirmable(sent_to) else None
    return from_legacy(answered_by)
