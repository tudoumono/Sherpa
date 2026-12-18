"""質問から回答までの測定（`answer_eval.py`）の前と後の確かめ: 資料の木と許可リスト（資料の一覧）の完全な一致・
集計と記録（Codex の会話の記録・道具の呼び出しの記録・turn_metrics）の突き合わせ・測定の条件の記録。
DB・プロセスには触れない（読むのはファイルと渡された値だけ）。
守ること: 結果（JSON・表）に資料名・問いの文・環境変数の値を書かない（件数・ハッシュ・道具の名前・変数の名前だけ）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path

CODE_TOOLS = frozenset({"exec"})
SHELL_TOOLS = frozenset({"exec_command", "shell", "local_shell"})
_TOOL_PREFIXES = ("mcp__sherpa__", "sherpa__", "sherpa.")
ALLOW_HEADER = ("rel", "bytes", "sha256")
ENV_HASH_CHARS = 12
RUN_SPECIFIC_ENV = frozenset({"SHERPA_PG_DSN", "CODEX_HOME", "SHERPA_USERS_DIR", "SHERPA_KB_DIR", "SHERPA_DERIVED_DIR",
                              "SHERPA_OBSERVATION_DIR", "RUN_DIR", "SHERPA_MCP_HTTP_PORT", "SHERPA_INGEST_CHILD_DIR",
                              "TMPDIR"})
VOLATILE_ENV = frozenset({"_", "PWD", "OLDPWD", "SHLVL", "TERM_SESSION_ID", "ITERM_SESSION_ID", "SECURITYSESSIONID",
                          "WINDOWID", "TMUX_PANE", "COLUMNS", "LINES", "__CF_USER_TEXT_ENCODING"})
UNKNOWN = "照合不能"
NO_OUTPUT_CAP = "なし"   # 出力の上限を差し込まない構成（中継を使わない）
CONDITIONS_FORMAT = 3
EMBED_METHODS = ("none", "system")
EMBED_PROVIDERS = ("ollama", "openai")


class CorpusError(ValueError):
    """許可リストを読めない。"""


# ---------------------------------------------------------------------------
# 資料の木と許可リスト
# ---------------------------------------------------------------------------

def corpus_listing(root: Path) -> tuple[list[tuple[str, int, str]], list[str]]:
    """資料の木の全ファイルの (相対パス, 大きさ, sha256) と、一覧にできなかった理由（シンボリックリンク・普通のファイルで
    ないもの・読めない所）。理由が 1 つでもあれば、その木は確かめられていない。"""
    problems: list[str] = []
    if root.is_symlink() or not root.is_dir():
        return [], [f"資料の木が普通のフォルダとしてありません: {root}"]

    def rel(p) -> str:
        return Path(p).relative_to(root).as_posix() if str(p).startswith(str(root)) else str(p)
    rows = []
    for d, dirs, files in os.walk(root, onerror=lambda e: problems.append(f"読めない所: {rel(e.filename)}")):
        for name in sorted(dirs):
            if (Path(d) / name).is_symlink():
                problems.append(f"シンボリックリンク: {rel(Path(d) / name)}")
        dirs[:] = sorted(x for x in dirs if not (Path(d) / x).is_symlink())
        for name in sorted(files):
            p = Path(d) / name
            try:
                mode = p.lstat().st_mode
                if stat.S_ISLNK(mode):
                    problems.append(f"シンボリックリンク: {rel(p)}")
                    continue
                if not stat.S_ISREG(mode):
                    problems.append(f"普通のファイルでないもの: {rel(p)}")
                    continue
                data = p.read_bytes()
            except OSError as e:
                problems.append(f"読めない所: {rel(p)}（{type(e).__name__}）")
                continue
            rows.append((rel(p), len(data), hashlib.sha256(data).hexdigest()))
    return sorted(rows), problems


def read_allowlist(path: Path) -> list[tuple[str, int, str]]:
    """許可リスト（見出しに rel・bytes・sha256 を持つ TSV。生成器の files.tsv も同じ形で読める）。"""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise CorpusError(f"許可リストを読めません: {path}（{type(e).__name__}）") from e
    head = lines[0].split("\t") if lines else []
    if not all(h in head for h in ALLOW_HEADER):
        raise CorpusError(f"許可リストの見出しに rel・bytes・sha256 がありません: {path}")
    at = [head.index(h) for h in ALLOW_HEADER]
    rows = []
    for ln in lines[1:]:
        if not ln.strip():
            continue
        cols = ln.split("\t")
        try:
            rows.append((cols[at[0]], int(cols[at[1]]), cols[at[2]]))
        except (IndexError, ValueError) as e:
            raise CorpusError(f"許可リストの行を読めません: {path}") from e
    if len({r[0] for r in rows}) != len(rows):
        raise CorpusError(f"許可リストに同じ相対パスが 2 行あります: {path}")
    return sorted(rows)


def write_allowlist(rows: list[tuple[str, int, str]], path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write("\t".join(ALLOW_HEADER) + "\n")
        f.writelines(f"{r}\t{n}\t{h}\n" for r, n, h in sorted(rows))


def verify_tree(root: Path, allow: list[tuple[str, int, str]]) -> tuple[list[tuple[str, int, str]], list[str]]:
    """資料の木が許可リストと完全に一致するか。(木の一覧, 止める理由)。余分・不足・大きさや中身の違いは全部止める理由。"""
    rows, problems = corpus_listing(root)
    have, want = {r[0]: r for r in rows}, {r[0]: r for r in allow}
    problems += [f"許可リストに無いファイル: {r}" for r in sorted(set(have) - set(want))]
    problems += [f"許可リストにあって無いファイル: {r}" for r in sorted(set(want) - set(have))]
    problems += [f"許可リストと中身が違うファイル: {r}" for r in sorted(set(have) & set(want)) if have[r] != want[r]]
    return rows, problems


def corpus_summary(rows: list[tuple[str, int, str]]) -> dict:
    """件数・合計の大きさ・拡張子ごとの件数・全体のハッシュ（取り込みの `corpus_digest` と同じ数え方）。資料名は入れない。"""
    kinds: dict = {}
    for rel, _size, _sha in rows:
        ext = Path(rel).suffix.lower() or "(なし)"
        kinds[ext] = kinds.get(ext, 0) + 1
    digest = hashlib.sha256("\n".join(f"{rel}\t{sha}" for rel, _s, sha in sorted(rows)).encode("utf-8")).hexdigest()
    return {"files": len(rows), "bytes": sum(r[1] for r in rows), "digest": digest, "kinds": dict(sorted(kinds.items()))}


def check_corpus(root: Path, allow_path: Path | None, ingested_digest: str | None = None) -> dict:
    """測定の前の資料の確かめ: 登録した資料フォルダが許可リストと完全に一致し、取り込んだときのハッシュとも同じか。
    `problems`（止める理由・端末にだけ出す）と、結果に書く要約（資料名なし）を返す。許可リストが無ければ止める。"""
    empty = {"summary": None, "allowlist": None, "digest_match": None}
    if allow_path is None or not allow_path.is_file():
        return {**empty, "problems": [f"許可リスト（資料の一覧）がありません: {allow_path}"]}
    try:
        allow = read_allowlist(allow_path)
    except CorpusError as e:
        return {**empty, "problems": [str(e)]}
    rows, problems = verify_tree(root, allow)
    summary = corpus_summary(rows)
    match = None if not ingested_digest else summary["digest"] == ingested_digest
    if match is None:
        problems.append("取り込んだときの資料のハッシュの記録がありません（照合不能）")
    elif not match:
        problems.append(f"取り込んだときの資料と今の資料が違います（取り込み {ingested_digest[:16]}・今 {summary['digest'][:16]}）")
    return {"summary": summary, "allowlist": {"files": len(allow), "digest": corpus_summary(allow)["digest"]},
            "digest_match": match, "problems": problems}


def questions_digest(questions: list[dict]) -> str:
    """流す問い（並びどおり）の中身のハッシュ。"""
    raw = "\n".join(json.dumps(q, ensure_ascii=False, sort_keys=True) for q in questions)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 測定の条件（記録する値と比べる条件はここだけで作る）
# ---------------------------------------------------------------------------

def env_record(env: dict, places: dict, explicit=()) -> dict:
    """子へ実際に渡した全部の環境変数の、名前と値のハッシュ（sha256 の先頭）。守ること: 値そのものは書かない。
    この回だけの置き場と実行ごとに変わる値は印に替え、置き場のパス（`places` のパス→印）は印に替えてからハッシュにする。
    `explicit`（`--env` で明示した名前）は印にも置き換えにもせず、渡した値をそのままハッシュにする。"""
    out = {}
    for k in sorted(env):
        if k in RUN_SPECIFIC_ENV and k not in explicit:
            out[k] = "(この回の置き場)"
        elif k in VOLATILE_ENV and k not in explicit:
            out[k] = "(実行ごとに変わる)"
        else:
            v = str(env[k])
            for path, label in sorted(places.items(), key=lambda kv: -len(kv[0])) if k not in explicit else ():
                if path:
                    v = re.sub(re.escape(path) + r"(?=[/:;,]|$)", lambda _m, lb=label: lb, v)
            out[k] = "sha256:" + hashlib.sha256(v.encode("utf-8")).hexdigest()[:ENV_HASH_CHARS]
    return out


_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_ENV_HASH = re.compile(rf"^sha256:[0-9a-f]{{{ENV_HASH_CHARS}}}$")
ENV_MARKS = ("(この回の置き場)", "(実行ごとに変わる)")


def _is_text(v) -> bool:
    return isinstance(v, str) and bool(v) and v == v.strip()


def _is_int(v, low: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= low


def _is_texts(v) -> bool:
    return isinstance(v, list) and bool(v) and all(_is_text(x) for x in v) and len(set(v)) == len(v)


FIELD_CHECKS = {
    "format": lambda v: v == CONDITIONS_FORMAT,
    "commit": lambda v: isinstance(v, str) and bool(_HEX40.match(v)),
    "dirty": lambda v: _is_int(v, 0),
    "branch": _is_text, "codex": lambda v: _is_text(v) and bool(re.match(r"codex-cli \S", v)),
    "construct": _is_text, "model": _is_text,
    "depths": _is_texts, "scopes": _is_texts,
    "narrow_top": lambda v: isinstance(v, bool),
    "repeats": lambda v: _is_int(v, 1),
    "turn_limit": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0,
    "output_cap": lambda v: v == NO_OUTPUT_CAP or _is_int(v, 1),
    "questions.file": _is_text,
    "questions.file_sha256": lambda v: isinstance(v, str) and bool(_HEX64.match(v)),
    "questions.digest": lambda v: isinstance(v, str) and bool(_HEX64.match(v)),
    "questions.ids": _is_texts,
    "corpus.files": lambda v: _is_int(v, 0),
    "corpus.digest": lambda v: isinstance(v, str) and bool(_HEX64.match(v)),
    "corpus.checked": lambda v: v is True,
    "ocr": lambda v: isinstance(v, bool),
    "ingest_commit": lambda v: isinstance(v, str) and bool(_HEX40.match(v)),
}
CONDITION_FIELDS = (*FIELD_CHECKS, "embed")


def known(field: str, value):
    """明示的に既知と分かる値だけを返し、それ以外（空・失敗・形の不正・未知の項目）は None。
    環境変数（`env.*`・`env_added.*`）はハッシュの形か印だけ、埋め込みは `embed_condition` の形だけを既知とする。"""
    top = field.split(".")[0]
    if top in ("env", "env_added"):
        return value if isinstance(value, str) and (_ENV_HASH.match(value) or value in ENV_MARKS) else None
    if field == "embed":
        return embed_condition(value) if embed_text(value)[1] else None
    check = FIELD_CHECKS.get(field)
    return value if check is not None and check(value) else None


def embed_condition(embed: dict | None) -> dict | None:
    """埋め込みの条件（方式・接続先の種類・モデル・次元）。明示の none だけを「なし」とし、形の不正な値は None（照合不能）。"""
    if not isinstance(embed, dict):
        return None
    method = embed.get("method") if embed.get("method") in EMBED_METHODS else None
    if method == "none":
        return {"method": "none"}
    dim = embed.get("dim")
    return {"method": method, "provider": embed.get("provider") if embed.get("provider") in EMBED_PROVIDERS else None,
            "model": embed.get("model") if _is_text(embed.get("model")) else None,
            "dim": dim if _is_int(dim, 1) else None}


def embed_text(embed: dict | None) -> tuple[str, bool]:
    """埋め込みの条件の表示と、比べられるか（方式が既知で、system なら接続先の種類・モデル・次元がそろっているか）。"""
    e = embed_condition(embed)
    if e is None:
        return "記録なし", False
    if e["method"] == "none":
        return "なし（BM25 だけ）", True
    parts = [e["method"], e["provider"], e["model"], e["dim"]]
    return "・".join("記録なし" if x is None else str(x) for x in parts) + " 次元", all(x is not None for x in parts)


def conditions(*, commit, dirty, branch, codex, construct, model, depths, scopes, narrow_top, repeats, turn_limit, output_cap,
               questions_file: Path, questions: list[dict], corpus: dict | None, state: dict, embed: dict, env: dict,
               env_added: dict, places: dict) -> dict:
    """結果に書く測定の条件（meta の文も比べの道具もこれを読む）。
    守ること: どの値も `known` を通し、明示的に既知と分かる値だけを残す（それ以外は None・比べの道具は None を照合不能にする）。"""
    rec = env_record(env, places, explicit=set(env_added))
    corpus = corpus or {}
    raw = {"format": CONDITIONS_FORMAT, "commit": commit, "dirty": dirty, "branch": branch, "codex": codex,
           "construct": construct, "model": model, "depths": list(depths or []), "scopes": list(scopes or []),
           "narrow_top": narrow_top, "repeats": repeats, "turn_limit": turn_limit, "output_cap": output_cap,
           "questions.file": questions_file.name, "questions.file_sha256": hashlib.sha256(questions_file.read_bytes()).hexdigest(),
           "questions.digest": questions_digest(questions), "questions.ids": [q.get("id") for q in questions],
           "corpus.files": corpus.get("files"), "corpus.digest": corpus.get("digest"), "corpus.checked": True if corpus else None,
           "ocr": state.get("ocr"), "ingest_commit": state.get("commit")}
    out: dict = {}
    for field, v in raw.items():
        top, _, sub = field.partition(".")
        if sub:
            out.setdefault(top, {})[sub] = known(field, v)
        else:
            out[field] = known(field, v)
    out["embed"] = embed_condition(embed)
    out["env"] = rec
    out["env_added"] = {k: known(f"env_added.{k}", rec.get(k)) for k in sorted(env_added)}
    return out


def _m(v, n: int = 0) -> str:
    """meta の文の値（None は照合不能・`n` があれば先頭 n 文字）。"""
    if v is None:
        return UNKNOWN
    if isinstance(v, list):
        return ",".join(map(str, v))
    return str(v)[:n] if n else str(v)


def meta(cond: dict, corpus: dict, state: dict) -> dict:
    """結果の meta（人が読む文）。値は `conditions` と資料の確かめから作り、分からない値は照合不能と書く。"""
    s = corpus.get("summary") if isinstance(corpus.get("summary"), dict) else None
    match = {True: "一致", False: "違う"}.get(corpus.get("digest_match"), UNKNOWN)
    q, c = cond["questions"], cond["corpus"]
    emb, _known = embed_text(cond["embed"])
    return {"枝のコミット": f"{_m(cond['branch'])} {_m(cond['commit'], 9)}",
            "対象のコミット": f"{_m(cond['commit'])}・未コミットの変更 {_m(cond['dirty'])} 件",
            "Codex CLI": _m(cond["codex"]),
            "回答の構成": f"{_m(cond['construct'])}・モデル {_m(cond['model'])}"
                       + ("・接続先は引数の Ollama" if cond["construct"] == "codex_ollama" else ""),
            "深さ": _m(cond["depths"]), "範囲": _m(cond["scopes"]), "回数": _m(cond["repeats"]),
            "1 ターンの上限": f"{_m(cond['turn_limit'])} 秒（SHERPA_CODEX_WALL_CLOCK_LIMIT_S）",
            "問い": f"{_m(q['file'])}（sha256 {_m(q['file_sha256'], 16)}）・{len(q['ids']) if q['ids'] else UNKNOWN} 問",
            "資料": f"{_m(c['files'])} 件・digest {_m(c['digest'], 16)}・埋め込み {_m(state.get('embed'))}・"
                  f"OCR {({True: 'あり', False: 'なし'}).get(cond['ocr'], UNKNOWN)}",
            "埋め込みの条件": emb,
            "取り込み": f"DB {_m(state.get('db'))}・コミット {_m(state.get('commit'), 9)}・終了コード {_m(state.get('ingest_rc'))}",
            "資料の確かめ": (f"{s['files']} 件・{s['bytes']:,} バイト・sha256 {s['digest'][:16]}・許可リストと一致" if s else UNKNOWN)
                          + f"・取り込みとの比べ {match}",
            "子へ足した環境変数（名前と値のハッシュ）": "・".join(f"{k}({_m(v)})" for k, v in cond["env_added"].items()) or "なし"}


# ---------------------------------------------------------------------------
# 集計と記録の突き合わせ
# ---------------------------------------------------------------------------

def _find(obj, key: str, depth: int = 0):
    if depth > 6:
        return None
    if isinstance(obj, dict):
        if obj.get(key):
            return obj[key]
        for v in obj.values():
            got = _find(v, key, depth + 1)
            if got:
                return got
    return None


def _norm(name: str) -> str:
    for pre in _TOOL_PREFIXES:
        if name.startswith(pre):
            return name[len(pre):]
    return name


def _call_of(rec: dict) -> tuple[str | None, str | None, bool]:
    """記録の 1 行が道具の呼び出しなら (名前, call_id, Sherpa の窓口のものか)。違えば (None, None, False)。"""
    pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
    pt, kind = pl.get("type"), rec.get("type")
    cid = pl.get("call_id") if isinstance(pl.get("call_id"), str) and pl.get("call_id") else None
    if kind == "response_item" and pt in ("function_call", "custom_tool_call") and isinstance(pl.get("name"), str):
        ns = str(pl.get("namespace") or "")
        return pl["name"], cid, ns == "mcp__sherpa" or pl["name"].startswith("mcp__sherpa__")
    if kind == "response_item" and pt == "tool_search_call":
        return "tool_search", cid, False
    if kind == "response_item" and pt == "web_search_call":
        return "web_search", cid, False
    if kind == "event_msg" and pt == "mcp_tool_call_end":
        inv = pl.get("invocation") if isinstance(pl.get("invocation"), dict) else {}
        return str(inv.get("tool") or "mcp"), cid, inv.get("server") == "sherpa"
    item = pl.get("item") if kind == "event_msg" and pt == "item_completed" else None
    if isinstance(item, dict) and item.get("type") == "McpToolCall":
        iid = item.get("id") if isinstance(item.get("id"), str) and item.get("id") else None
        return str(item.get("tool") or "mcp"), iid, item.get("server") == "sherpa"
    return None, None, False


def recount(conv_dir: Path) -> dict:
    """会話の記録（sessions/**/*.jsonl）を、集計の部品を使わずに 1 行ずつ数え直す。
    同じ call_id の呼び出しは記録の形（呼び出し・完了・item_completed）がいくつあっても 1 件。`exec` はコードの実行。"""
    out = {"files": 0, "bad_lines": 0, "tools": 0, "shell": 0, "code": 0, "sherpa": {},
           "rounds_parent": 0, "rounds_all": 0, "input_parent": 0, "input_all": 0}
    for p in sorted(conv_dir.glob("sessions/**/*.jsonl")):
        lines = p.read_bytes().decode("utf-8", errors="replace").splitlines()
        try:
            meta = json.loads(lines[0]) if lines else {}
        except ValueError:
            meta = {}
        if not isinstance(meta, dict) or meta.get("type") != "session_meta":
            out["bad_lines"] += 1
            continue
        out["files"] += 1
        mp = meta.get("payload") if isinstance(meta.get("payload"), dict) else {}
        child = mp.get("thread_source") == "subagent" or bool(_find(mp, "parent_thread_id"))
        calls: dict = {}
        loose: list = []
        for raw in lines[1:]:
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                out["bad_lines"] += 1
                continue
            if not isinstance(rec, dict):
                continue
            pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if rec.get("type") == "event_msg" and pl.get("type") == "token_count":
                n = ((pl.get("info") or {}).get("last_token_usage") or {}).get("input_tokens") \
                    if isinstance(pl.get("info"), dict) else None
                if isinstance(n, int):
                    out["rounds_all"] += 1
                    out["input_all"] += n
                    if not child:
                        out["rounds_parent"] += 1
                        out["input_parent"] += n
                continue
            name, cid, sherpa = _call_of(rec)
            if name is None:
                continue
            if cid is None:
                loose.append([name, sherpa])
            elif cid in calls:
                calls[cid][1] = calls[cid][1] or sherpa
            else:
                calls[cid] = [name, sherpa]
        for name, sherpa in [*calls.values(), *loose]:
            name = _norm(name)
            if name in CODE_TOOLS:
                out["code"] += 1
            elif name in SHELL_TOOLS:
                out["shell"] += 1
            else:
                out["tools"] += 1
                if sherpa:
                    out["sherpa"][name] = out["sherpa"].get(name, 0) + 1
    out["sherpa"] = dict(sorted(out["sherpa"].items()))
    return out


def reconcile(turn: dict, conv_dir: Path) -> dict:
    """1 ターンの集計（道具・シェル・コードの実行・往復・入力トークン）を、記録から数え直した値と突き合わせる。
    記録＝会話の記録（数え直し）・道具の呼び出しの記録（窓口が書く codex.log）・turn_metrics（Sherpa の記録）。"""
    rec = recount(conv_dir) if conv_dir.is_dir() else None
    bad: list[dict] = []
    checks = 0

    def same(item: str, agg, got, source: str) -> None:
        nonlocal checks
        checks += 1
        if agg is None or got is None:
            bad.append({"item": item, "aggregate": agg, "record": got, "source": source, "kind": UNKNOWN})
        elif agg != got:
            bad.append({"item": item, "aggregate": agg, "record": got, "source": source, "kind": "不一致"})

    if rec is None or not rec["files"]:
        return {"ok": False, "checks": 1, "record": rec,
                "mismatches": [{"item": "会話の記録", "aggregate": turn.get("tool_total"), "record": None,
                                "source": "会話の記録が見つからない", "kind": UNKNOWN}]}
    tl, m = turn.get("timeline") or {}, turn.get("metrics")
    shell, code = (turn.get("shell") or {}).get("calls"), (turn.get("code") or {}).get("calls")
    same("道具（シェル・コードの実行を除く）", turn.get("tool_total"), rec["tools"], "会話の記録")
    same("シェル", shell, rec["shell"], "会話の記録")
    same("コードの実行", code, rec["code"], "会話の記録")
    same("往復（本体）", tl.get("rounds"), rec["rounds_parent"], "会話の記録")
    same("再送の入力トークン（本体）", tl.get("input_tokens_resent"), rec["input_parent"], "会話の記録")
    if rec["bad_lines"]:
        same("読めない行", 0, rec["bad_lines"], "会話の記録")
    tool_log = turn.get("tool_log")
    if not isinstance(tool_log, dict) or tool_log.get("missing") or not isinstance(tool_log.get("by_tool"), dict):
        same("道具の呼び出しの記録", "記録あり", None, "codex.log（読めない）")
    else:
        log, tools = tool_log["by_tool"], turn.get("tools") or {}
        for name in sorted(set(log) | set(rec["sherpa"])):
            same(f"道具 {name}", (tools.get(name) or {}).get("calls", 0), (log.get(name) or {}).get("calls", 0),
                 "道具の呼び出しの記録")
    if not isinstance(m, dict):
        same("turn_metrics", "記録あり", None, "turn_metrics（行が無い）")
    else:
        for item, key, got in (("道具とシェル（全員）", "tool_calls_total", rec["tools"] + rec["shell"]),
                               ("往復（全員）", "api_rounds_total", rec["rounds_all"]),
                               ("入力トークン（全員）", "input_tokens", rec["input_all"])):
            same(item, got, m.get(key), "turn_metrics")
    return {"ok": not bad, "checks": checks, "mismatches": bad,
            "record": {k: v for k, v in rec.items() if k != "files"} | {"rollout_files": rec["files"]}}


# ---------------------------------------------------------------------------
# 表
# ---------------------------------------------------------------------------

def render_md(result: dict) -> list[str]:
    """資料の確かめと、集計と記録の突き合わせの節（資料名・問いの文は入れない）。"""
    out = []
    corpus = result.get("corpus") or {}
    s = corpus.get("summary") or {}
    if s:
        kinds = "・".join(f"{k} {v}" for k, v in s.get("kinds", {}).items())
        match = {True: "一致", False: "違う", None: f"取り込みの記録なし（{UNKNOWN}）"}[corpus.get("digest_match")]
        allow = corpus.get("allowlist") or {}
        out += ["", "### 資料の確かめ（測定の前）", "",
                f"- 登録した資料フォルダ: {s['files']} 件・{s['bytes']:,} バイト・全体の sha256 {s['digest']}",
                f"- 拡張子ごと: {kinds or '-'}",
                f"- 許可リスト: {allow.get('files')} 件・sha256 {str(allow.get('digest'))[:16]}（余分・不足・違いが 1 つでもあれば測定を始めない）",
                f"- 取り込んだときの資料との比べ: {match}"]
    turns = [t for t in result.get("turns") or [] if t.get("reconcile")]
    if turns:
        bad = [t for t in turns if not t["reconcile"]["ok"]]
        out += ["", "### 集計と記録の突き合わせ（測定の後）", ""]
        if not bad:
            out.append(f"- {len(turns)} ターンすべてで、集計と記録（会話の記録・道具の呼び出しの記録・turn_metrics）が一致")
        else:
            out += [f"- **集計と記録の不一致・照合不能**: {len(bad)} / {len(turns)} ターン", "",
                    "| 問い | 範囲 | 深さ | 回 | 項目 | 集計 | 記録 | 記録の出どころ | 判定 |",
                    "|---|---|---|---:|---|---:|---:|---|---|"]
            for t in bad:
                for mm in t["reconcile"]["mismatches"]:
                    out.append(f"| {t['qid']} | {t['scope']} | {t['depth']} | {t['repeat']} | {mm['item']} | "
                               f"{'-' if mm['aggregate'] is None else mm['aggregate']} | "
                               f"{'記録なし' if mm['record'] is None else mm['record']} | {mm['source']} | "
                               f"{mm.get('kind', '不一致')} |")
    return out


def mismatch_problems(turns: list[dict]) -> list[str]:
    """突き合わせが合わなかったターンの、結果の problems に足す行。"""
    return [f"{t['qid']} {t['scope']} {t['depth']} #{t['repeat']}: 集計と記録の不一致・照合不能（"
            + "・".join(f"{m['item']} {m['aggregate']}≠{m['record']}" for m in t["reconcile"]["mismatches"]) + "）"
            for t in turns if t.get("reconcile") and not t["reconcile"]["ok"]]
