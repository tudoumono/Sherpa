"""外部への送信に変わる経路の判定。旧の 3 つの系統と今の版の「実際の送り先」の規則を写し、比べて当たるかを決める。
守ること: 規則は tests/fixtures/upgrade_routes/golden.json（旧の実際の関数の答え）と全部の組み合わせで一致させる。
          決められない事実（None）は取り得る値を全部試し、どれか 1 つでも外部への送信に変われば「当たる」。
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, replace

EXTERNAL, OLLAMA, NONE = "external", "ollama", "none"

# 系統の名前 → 写した版。系統の見分けは「個人ファイルだけの質問を Codex で答える作りがあるか」だけで行う。
LINEAGES = ("v0198", "v0198b", "oct")
FAMILY_LINEAGES = {"v0198": ("v0198", "v0198b"), "oct": ("oct",)}
NEW = "new"

_PROVIDERS = ("ollama", "openai")
_VALUES = ("", "ollama", "openai", "bad")
_AGENTS = ("", "simple", "codex", "bad")


@dataclass(frozen=True)
class System:
    """送り先を決める全体の事実。None は「決められない」。"""
    cli: bool | None
    auth_json: bool | None
    key: str | None              # "none" / "real" / "invalid_endpoint"
    research: str | None = ""    # 簡易回答に使う AI の保存値（"" / ollama / openai / それ以外は不正）
    default: str | None = ""     # 全体の既定の接続先の保存値
    sandbox: bool | None = True


@dataclass(frozen=True)
class Answer:
    """1 つの質問の送り先と、個人ファイルの中身を送るか。"""
    chat: str
    personal: str
    personal_content: bool


def norm(value) -> str:
    """保存値を "" / ollama / openai / simple / codex / bad に畳む。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        return "bad"
    v = value.strip().lower()
    return v if v in ("", "ollama", "openai", "simple", "codex") else "bad"


def _auth(s: System, lineage: str) -> bool:
    return s.key in ("real", "invalid_endpoint") or bool(s.auth_json)


def _codex_provider(own: str, s: System, lineage: str) -> str | None:
    """Codex の接続先の実効値。不正な値なら None。"""
    if own not in ("",) + _PROVIDERS:
        return None
    if own:
        return own
    if lineage in ("v0198", "v0198b"):
        return "openai"
    if s.default not in ("",) + _PROVIDERS:
        return None
    if s.default:
        return s.default
    return "openai" if _auth(s, lineage) else "ollama"


def _codex_dest(own: str, s: System, lineage: str) -> str:
    if not s.cli:
        return NONE
    provider = _codex_provider(own, s, lineage)
    if provider is None:
        return NONE
    if provider == "ollama":
        return OLLAMA if s.sandbox else NONE
    return NONE if lineage == NEW and s.key == "invalid_endpoint" else EXTERNAL


def _simple_dest(s: System) -> str:
    """旧の簡易回答の送り先（旧は接続先の種別の不正な値を本家とみなす）。"""
    research = norm(s.research)
    if research in ("", "ollama"):
        return OLLAMA
    if research == "openai":
        return EXTERNAL if s.key in ("real", "invalid_endpoint") else NONE
    return NONE


def _agent(agent: str, s: System, lineage: str) -> str:
    """実効の頭脳（不正な値は "bad" のまま）。"""
    if agent:
        return agent
    if lineage == NEW:
        return "codex"
    if lineage == "oct":
        return "codex" if s.cli else "simple"
    return "codex" if s.cli and _auth(s, lineage) else "simple"


def _chat(agent: str, own: str, s: System, lineage: str) -> str:
    a = _agent(agent, s, lineage)
    if a == "codex":
        return _codex_dest(own, s, lineage)
    if a == "simple" and lineage != NEW:
        return _simple_dest(s)
    return NONE


def answer(lineage: str, s: System, agent, provider) -> Answer:
    """決まった事実の下で、ある利用者の質問の送り先（ふつうの質問と、個人ファイルだけの質問）。"""
    agent, own = norm(agent), norm(provider)
    chat = _chat(agent, own, s, lineage)
    if lineage == NEW:
        personal = chat if s.sandbox else NONE
        return Answer(chat, personal, personal != NONE)
    a = _agent(agent, s, lineage)
    if lineage == "oct" and a == "codex" and s.sandbox:
        return Answer(chat, chat, True)
    plain = _simple_dest(s) if a in ("codex", "simple") else chat
    return Answer(chat, plain, False)


def job(lineage: str, s: System, admin_provider) -> str:
    """外部連携の仕事の送り先。旧は admin の個人の接続先、今の版は全体の既定。"""
    own = "" if lineage == NEW else norm(admin_provider)
    if own in ("simple", "codex"):
        own = "bad"
    return _codex_dest(own, s, lineage)


def _expand(s: System) -> list[System]:
    """決められない事実を、取り得る値の全部に広げる。"""
    choices = {"cli": (True, False), "auth_json": (True, False),
               "key": ("none", "real", "invalid_endpoint"), "sandbox": (True, False),
               "research": _VALUES, "default": _VALUES}
    unknown = [k for k in choices if getattr(s, k) is None]
    return [replace(s, **dict(zip(unknown, vals))) for vals in itertools.product(*(choices[k] for k in unknown))]


def _lineages(family: str | None) -> tuple[str, ...]:
    return FAMILY_LINEAGES.get(family or "", LINEAGES)


def _possible(lineages, s: System, fn) -> set:
    return {fn(lin, x) for lin in lineages for x in _expand(s)}


def _turns_external(olds: set, news: set) -> bool:
    return EXTERNAL in news and any(o != EXTERNAL for o in olds)


def _pairs(agent, provider) -> list[tuple]:
    """利用者の保存値の組。None（記録に無い）は取り得る値を全部試す。"""
    return list(itertools.product(_AGENTS if agent is None else (agent,), _VALUES if provider is None else (provider,)))


_SAME = object()


def user_routes(family: str | None, old: System, new: System, agent, provider, *, new_agent=_SAME, new_provider=_SAME) -> set[str]:
    """ある利用者に当たる経路（simple・unselected・personal_only）。旧の値（`agent`・`provider`）が None なら決められない。
    新の値は `new_agent`・`new_provider`（省略すると旧と同じ）。
    簡易回答を選んだ人は「自動」へ戻した後の送り先で比べ、旧と 1 つでも違えば当たる（同じときだけ、戻すだけで済む）。"""
    na = agent if new_agent is _SAME else new_agent
    np_ = provider if new_provider is _SAME else new_provider
    kind = norm(agent if agent is not None else na)
    hits: set[str] = set()
    lins = _lineages(family)
    olds = {a for pa, pp in _pairs(agent, provider) for a in _possible(lins, old, lambda lin, x, pa=pa, pp=pp: answer(lin, x, pa, pp))}
    target = ("", "") if kind == "simple" else (na, np_)
    news = _possible((NEW,), new, lambda lin, x: answer(lin, x, *target))
    old_chat, new_chat = {o.chat for o in olds}, {n.chat for n in news}
    if kind == "simple" and len(old_chat | new_chat) > 1:
        hits.add("simple")
    elif kind == "" and _turns_external(old_chat, new_chat):
        hits.add("unselected")
    new_po = {n.personal for n in news}
    if EXTERNAL in new_po and any(o.personal != EXTERNAL or not o.personal_content for o in olds):
        hits.add("personal_only")
    return hits


def jobs_route(family: str | None, old: System, new: System, admin_provider) -> bool:
    """外部連携の仕事が外部への送信に変わるか。旧の admin の接続先が None（記録に無い）なら全部の値を試す。"""
    owns = _VALUES if admin_provider is None else (admin_provider,)
    olds = {j for p in owns for j in _possible(_lineages(family), old, lambda lin, x, p=p: job(lin, x, p))}
    news = _possible((NEW,), new, lambda lin, x: job(lin, x, ""))
    return _turns_external(olds, news)
