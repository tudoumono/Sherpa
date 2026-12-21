"""つながりの確認のうち、調べものの道具のサーバー（HTTP の窓口）そのものへの直接の呼び出し。モデルを通さない。
本物のターンと同じ道を通す: 常に動く窓口へ鍵をつけて、JSON-RPC で `initialize` → `tools/list` → `tools/call` を送る。
埋め込みの行だけは、窓口のプロセスから埋め込みの接続先へ届くかを意味の検索（`es_search` の `vector`）で確かめる（OpenAI に送るときは有料）。
成否は応答の形（`error`・`isError`・縮退の理由）だけで決め、道具の結果の本文・資料の名前は結果にも記録にも出さない（出すのは道具の名前・件数・エラーの種類だけ）。
台帳の道具と質問の道具は呼ばない。台帳・呼び出しの記録・読取の記録の置き場は渡さない＝何も書かない。
設計: docs/design/operations.md「システム状態とつながりの確認」
"""
from __future__ import annotations

import http.client
import json
import re
import time
from pathlib import Path

from . import connectivity, mcp_context, scope_sel
from .connectivity_base import _Incomplete, _Ng, _Skip, classify, endpoint_of, host_of, resolve_embed

TOTAL_TIMEOUT_S = 90.0
CALL_TIMEOUT_S = 20.0
_DOCUMENT_TIMEOUT_S = 60.0
_DOCUMENT_TOOLS = {"doc_outline", "read_doc", "file_head", "name_lookup", "graph_neighbors",
                   "graph_resolve", "graph_impact", "pdf_pages"}
_START_TIMEOUT_S = 20.0
_GRAPH_START_TRIES = 10
_EMBED_QUERY = "接続の確認"

# 道具のまとまりごとの行（id・表示名）。上から順に流す。守ること: 埋め込みの行は最後に置く。
ROWS = (
    ("tools_list", "道具の一覧を取れるか"),
    ("tools_docs", "資料の一覧と検索（道具）"),
    ("tools_read", "資料を読む（道具）"),
    ("tools_es", "全文検索（道具）"),
    ("tools_graph", "つながりの検索（道具）"),
    ("tools_office", "Office・PDF を読む（道具）"),
    ("tools_embed", "埋め込み（道具の意味での検索）"),
)
BASE_TOOLS = ("list_docs", "folder_tree", "name_lookup", "ripgrep_search", "glob_search",
              "doc_outline", "read_doc", "read_around", "file_head")
_OFFICE_BY_SUFFIX = {
    ".xlsx": "xlsx_sheets", ".xlsm": "xlsx_sheets", ".xls": "xlsx_sheets",
    ".docx": "docx_paragraphs", ".doc": "docx_paragraphs",
    ".pptx": "pptx_slides", ".ppt": "pptx_slides",
    ".pdf": "pdf_pages",
}
_ERROR_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{2,39}$")


class _Down(Exception):
    """道具のサーバーが使えなくなった（起動できない・応答が無い・途中で終わった）。以降の行は確かめきれない。"""

    def __init__(self, reason: str, stage: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.stage = stage


class _HttpServer:
    """窓口 1 つへの JSON-RPC（streamable HTTP・鍵つき）。閉じるときに鍵を閉じて無効にする。"""

    def __init__(self, env: dict, uid: str):
        from .providers.codex import mcp_http_turn
        try:
            self._turn = mcp_http_turn.open_key(env, user_id=uid, world=env.get("SHERPA_MCP_WORLD", ""),
                                                ttl_sec=TOTAL_TIMEOUT_S + 600.0)
        except mcp_http_turn.McpHttpUnreachable as exc:
            if exc.__cause__ is not None:
                raise _Down("MCP には接続できましたが、確認用の鍵を発行できません", "鍵の発行") from exc
            raise _Down("道具のサーバーが動いていないか、MCP の応答を確認できません", "接続確認") from exc
        self._id = 0
        self._session: str | None = None
        self._version: str | None = None

    def _post(self, msg: dict, timeout_s: float, want_id: int | None) -> dict | None:
        """1 件送る。`want_id` があれば同じ id の応答（JSON か SSE の data 行）を返す。"""
        from .mcp_http import endpoint
        headers = {"Authorization": f"Bearer {self._turn.key}", "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        if self._version:
            headers["Mcp-Protocol-Version"] = self._version
        conn = http.client.HTTPConnection(endpoint.HOST, self._turn.port, timeout=timeout_s)
        try:
            conn.request("POST", endpoint.MCP_PATH, body=json.dumps(msg).encode("utf-8"), headers=headers)
            resp = conn.getresponse()
            self._session = resp.getheader("mcp-session-id") or self._session
            if want_id is None:
                if not 200 <= resp.status < 300:
                    raise _Down(f"初期化の通知が拒否されました（HTTP {resp.status}）")
                resp.read()
                return None
            if resp.status != 200:
                raise _Down(f"窓口が断った（{resp.status}）")
            if "text/event-stream" not in (resp.getheader("content-type") or ""):
                return json.loads(resp.read())
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("data:"):
                    data = json.loads(line[5:])
                    if isinstance(data, dict) and data.get("id") == want_id:
                        return data
            raise _Down("応答が無い（途中で終わった）")
        except TimeoutError:
            raise _Down(f"応答待ちで時間切れ（上限 {timeout_s:.1f} 秒）")
        except (OSError, http.client.HTTPException):
            raise _Down("道具のサーバーとの通信に失敗")
        except ValueError:
            raise _Down("応答を読めない")
        finally:
            conn.close()

    def rpc(self, method: str, params: dict, timeout_s: float) -> dict:
        self._id += 1
        resp = self._post({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}, timeout_s, self._id)
        if not isinstance(resp, dict) or resp.get("id") != self._id:
            raise _Down("MCP の応答を要求と照合できません")
        if method == "initialize" and isinstance(resp.get("result"), dict):
            self._version = resp["result"].get("protocolVersion")
        return resp

    def notify(self, method: str) -> None:
        self._post({"jsonrpc": "2.0", "method": method}, CALL_TIMEOUT_S, None)

    def close(self) -> None:
        from .providers.codex import mcp_http_turn
        mcp_http_turn.close_key(self._turn)


class _Call:
    """道具 1 回の結果。`ok` は応答の形だけで決める。`body` は次の呼び出しの材料にだけ使い、どこにも出さない。"""

    def __init__(self, ok: bool, kind: str | None, body):
        self.ok, self.kind, self.body = ok, kind, body

    @property
    def not_found(self) -> bool:
        from .graph_tools import START_NOT_FOUND_ERROR
        return not self.ok and self.kind == START_NOT_FOUND_ERROR


def _kind_of(body) -> str:
    err = body.get("error") if isinstance(body, dict) else None
    code = body.get("error_code") if isinstance(body, dict) else None
    for v in (code, err):
        if isinstance(v, str) and _ERROR_KIND_RE.match(v):
            return v
    return "other"


class _Session:
    """1 回の確認で共有する、道具のサーバーと、道具の一覧・資料の一覧などの材料。期限（全体の上限）を持つ。"""

    def __init__(self, server: _HttpServer, deadline: float):
        self.server, self.deadline = server, deadline
        self.host = host_of
        self.tools: set[str] = set()
        self.docs: list[dict] = []
        self.docs_error: str | None = None
        self.more_docs = False

    def call(self, name: str, args: dict) -> _Call:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _Down(f"{name} の開始前に確認全体の上限時間に到達", "全体の制限時間")
        limit = _DOCUMENT_TIMEOUT_S if name in _DOCUMENT_TOOLS else CALL_TIMEOUT_S
        try:
            resp = self.server.rpc("tools/call", {"name": name, "arguments": args}, min(limit, remaining))
        except _Down as exc:
            raise _Down(f"{name} で{exc.reason}", name) from exc
        if "error" in resp:
            code = resp["error"].get("code") if isinstance(resp["error"], dict) else None
            return _Call(False, f"rpc_{code}" if isinstance(code, int) else "rpc_error", None)
        result = resp.get("result")
        if not isinstance(result, dict):
            return _Call(False, "bad_shape", None)
        body = None
        try:
            body = json.loads(result["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            pass
        failed = bool(result.get("isError")) or (isinstance(body, dict) and bool(body.get("error")))
        return _Call(not failed, _kind_of(body) if failed else None, body)


def _fail(calls: list[tuple[str, _Call]]) -> None:
    """失敗した道具があれば、名前とエラーの種類だけを理由にして `_Ng` を投げる。"""
    bad = [f"{n}（{c.kind}）" for n, c in calls if not c.ok]
    if bad:
        raise _Ng("道具がエラーを返した: " + "・".join(bad))


def _row_list(s: _Session, paid: bool) -> dict:
    resp = s.server.rpc("tools/list", {}, min(CALL_TIMEOUT_S, max(0.1, s.deadline - time.monotonic())))
    tools = (resp.get("result") or {}).get("tools") if isinstance(resp.get("result"), dict) else None
    if "error" in resp or not isinstance(tools, list):
        raise _Ng("道具の一覧を読めない")
    s.tools = {t["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)}
    missing = [n for n in BASE_TOOLS if n not in s.tools]
    if missing:
        raise _Ng("土台の道具が一覧に無い: " + "・".join(missing))
    return {"note": f"{len(s.tools)}本"}


def _list_docs(s: _Session) -> _Call:
    listed = s.call("list_docs", {"limit": 50})
    if listed.ok and isinstance(listed.body, dict) and isinstance(listed.body.get("docs"), list):
        s.more_docs = bool(listed.body.get("truncated") or listed.body.get("next_offset"))
        s.docs = [d for d in listed.body["docs"] if isinstance(d, dict) and isinstance(d.get("rel_path"), str)]
    else:
        if listed.ok:
            listed = _Call(False, "bad_shape", None)
        s.docs_error = f"資料の一覧を取得できません（list_docs・{listed.kind}）"
    return listed


def _row_docs(s: _Session, paid: bool) -> dict:
    calls = [("list_docs", _list_docs(s)),
             ("folder_tree", s.call("folder_tree", {"depth": 1})),
             ("ripgrep_search", s.call("ripgrep_search", {"query": "確認"}))]
    _fail(calls)
    return {"note": "list_docs・folder_tree・ripgrep_search"}


def _row_read(s: _Session, paid: bool) -> dict:
    if not s.docs:
        raise _Skip("資料が無いため流していない")
    doc = min(s.docs, key=lambda d: (d.get("state") != "ready",
                                     Path(d["rel_path"]).suffix.lower() in _OFFICE_BY_SUFFIX))
    did = doc["rel_path"]
    calls = [("doc_outline", s.call("doc_outline", {"doc_id": did})),
             ("read_doc", s.call("read_doc", {"doc_id": did, "start_line": 1}))]
    if Path(did).suffix.lower() not in _OFFICE_BY_SUFFIX:
        calls.append(("file_head", s.call("file_head", {"doc_id": did, "max_bytes": 200})))
    _fail(calls)
    return {"note": "・".join(n for n, _c in calls)}


def _row_es(s: _Session, paid: bool) -> dict:
    if "es_search" not in s.tools:
        raise _Skip("全文検索の索引が無いため流していない")
    _fail([("es_search", s.call("es_search", {"query": "確認", "mode": "keyword"}))])
    return {"note": "es_search"}


# 意味の検索の縮退の理由 → 行の結果。ここに無い理由（ES が使えない など）は全文検索の行が受け持つ。
_EMBED_NG = {"query_embed_failed": "道具のサーバーから埋め込みの接続先に届かない",
             "embedding_cloud_unavailable": "埋め込みの設定を解決できない（選んだ接続先のキー・接続先・モデルを確認）"}
_EMBED_SKIP = {"embedding_not_configured": "埋め込みは使っていない",
               "vector_feature_mismatch": "索引の埋め込みが今の設定と違う（作り直し待ち）ため流していない"}


def _embed_for_check(env: dict):
    from . import store
    try:
        sys_s = store.get_system_settings(connect_timeout=2, statement_timeout_ms=2000)
        ec = resolve_embed(sys_s, probe=False).cfg
        env[mcp_context.CHECK_EMBED_ENV] = mcp_context.check_embed_id(ec)
        return ec
    except (_Skip, _Ng) as exc:
        return exc
    except Exception:
        return _Incomplete("埋め込みの設定を読めませんでした")


def _row_embed(s: _Session, paid: bool) -> dict:
    """道具側から質問の埋め込みを作る意味の検索を 1 回呼ぶ。"""
    if "es_search" not in s.tools:
        raise _Skip("全文検索の索引が無いため流していない")
    ec = s.embed
    if isinstance(ec, Exception):
        raise ec
    provider = ec.get("provider")
    host = s.host(ec.get("url")) if provider == "ollama" else None
    if provider == "openai" and s.host is endpoint_of:
        from . import llm
        host = endpoint_of(llm.openai_base_url(ec.get("system_settings", {})))
    note = f"{provider} / {ec.get('model')}"
    if provider == "openai" and not paid:
        raise _Skip("有料のため流していない", paid=True, host=host)
    got = s.call("es_search", {"query": _EMBED_QUERY, "mode": "vector"})
    if got.kind == "embedding_target_changed":
        raise _Incomplete("確認中に埋め込みの接続先またはモデルが変わりました。再確認してください。")
    if got.kind == "paid_embedding_blocked":
        raise _Skip("道具のサーバーでは有料の設定のため流していない", paid=True)
    _fail([("es_search", got)])
    reason = got.body.get("degrade_reason") if isinstance(got.body, dict) else None
    if reason in _EMBED_NG:
        raise _Ng(_EMBED_NG[reason], host=host, paid=provider == "openai")
    if reason in _EMBED_SKIP:
        raise _Skip(_EMBED_SKIP[reason], host=host)
    if reason:
        raise _Incomplete(f"確かめきれなかった（意味の検索が使えない: {reason}）")
    return {"note": note, "host": host, "paid": provider == "openai"}


def _graph_start(s: _Session) -> str | None:
    """起点にする名前。資料の名前（拡張子なし）を `name_lookup` で引き、台帳に実在した名前だけを使う。ソース・テキストの資料から先に試す。
    名前の検索が同じとみなす名前（`name_rows.normalize_name`）は 1 回だけ試す。
    """
    from .ingest import name_rows
    stems: dict[str, str] = {}
    for d in sorted(s.docs, key=lambda d: Path(d["rel_path"]).suffix.lower() in _OFFICE_BY_SUFFIX):
        stem = Path(d["rel_path"]).stem
        stems.setdefault(name_rows.normalize_name(stem), stem)
    for stem in list(stems.values())[:_GRAPH_START_TRIES]:
        got = s.call("name_lookup", {"name": stem})
        _fail([("name_lookup", got)])
        matches = got.body.get("matches") if got.ok and isinstance(got.body, dict) else None
        if isinstance(matches, list) and matches and isinstance(matches[0], dict):
            return stem
    return None


def _row_graph(s: _Session, paid: bool) -> dict:
    wanted = [n for n in ("graph_neighbors", "graph_resolve", "graph_impact") if n in s.tools]
    if not wanted:
        raise _Skip("つながりの検索の道具が一覧に無いため流していない")
    name = _graph_start(s)
    if name is None:
        if not s.docs:
            raise _Skip("確認に使える資料が一覧にないため、つながりの検索は未実施です。")
        raise _Skip(f"資料一覧の先頭50件から最大{_GRAPH_START_TRIES}種類のファイル名を調べましたが、"
                    "名前の台帳に一致がないため、つながりの検索は未実施です。")
    calls: list[tuple[str, _Call]] = []
    canonical = None
    if "graph_neighbors" in s.tools:
        calls.append(("graph_neighbors", s.call("graph_neighbors", {"name": name})))
    if "graph_resolve" in s.tools:
        got = s.call("graph_resolve", {"name": name, "limit": 1})
        calls.append(("graph_resolve", got))
        cands = got.body.get("candidates") if got.ok and isinstance(got.body, dict) else None
        if isinstance(cands, list) and cands and isinstance(cands[0], dict):
            canonical = cands[0].get("canonical_id")
    if "graph_impact" in s.tools and isinstance(canonical, str):
        args = {"canonical_id": canonical, "limit": 5, "depth": 1, "flow_depth": 0, "evidence_limit": 0}
        calls.append(("graph_impact", s.call("graph_impact", args)))
    _fail([(n, c) for n, c in calls if not c.not_found])  # 起点が見つからない応答は、道具が動いて答えた＝失敗にしない
    note = "・".join(n for n, _c in calls)
    not_run = [n for n in wanted if n not in {c for c, _ in calls}]
    return {"note": note + (f"（{'・'.join(not_run)} は起点の候補が無く流していない）" if not_run else "")}


def _row_office(s: _Session, paid: bool) -> dict:
    by_tool: dict[str, str] = {}
    for d in sorted(s.docs, key=lambda d: d.get("state") != "ready"):
        tool = _OFFICE_BY_SUFFIX.get(Path(d["rel_path"]).suffix.lower())
        if tool and tool in s.tools:
            by_tool.setdefault(tool, d["rel_path"])
    if s.more_docs and "pdf_pages" in s.tools and "pdf_pages" not in by_tool:
        pdf = s.call("list_docs", {"name_pattern": ".pdf", "state": "ready", "limit": 50})
        _fail([("list_docs", pdf)])
        if not isinstance(pdf.body, dict) or not isinstance(pdf.body.get("docs"), list):
            raise _Incomplete("PDF の候補を確認できません")
        for item in pdf.body["docs"]:
            path = item.get("rel_path") if isinstance(item, dict) else None
            if isinstance(path, str) and path.lower().endswith(".pdf"):
                by_tool["pdf_pages"] = path
                break
    if not by_tool:
        if not s.tools.intersection(_OFFICE_BY_SUFFIX.values()):
            raise _Skip("Office・PDF を読む道具が利用できません")
        raise _Skip("確認した候補に読み取り対象の Office・PDF がありません")
    calls = [(tool, s.call(tool, {"doc_id": did})) for tool, did in by_tool.items()]
    _fail(calls)
    return {"note": "・".join(n for n, _c in calls)}


_ROW_FNS = {"tools_list": _row_list, "tools_docs": _row_docs, "tools_read": _row_read,
            "tools_es": _row_es, "tools_embed": _row_embed, "tools_graph": _row_graph, "tools_office": _row_office}


def _server_env() -> dict:
    """本物のターンが窓口の鍵の文脈にするのと同じ env（`_mcp_env`）。台帳・質問を出さず（`plan`・質問の無効化）、
    呼び出しの記録・読取の記録・台帳の置き場は渡さない。
    """
    from .providers.codex.mcp import _mcp_env
    env = _mcp_env(connectivity._mcp_world(), scope_sel.ALL, True)
    env["SHERPA_MCP_TOOLSET"] = "plan"
    return env


def rows_incomplete(reason: str, ids=None) -> list[dict]:
    """道具のサーバーへの直接の確認の行（`ids` 省略は全部）を「確かめきれなかった」にした配列。"""
    out = []
    for cid, label in ROWS:
        if ids is None or cid in ids:
            r = connectivity._result(cid, label, False)
            r["reason"] = reason
            out.append(r)
    return out


def _run_row(cid: str, label: str, s: _Session, paid: bool) -> dict:
    """行 1 つを流して結果の行にする。道具のサーバーが使えなくなったら `_Down` をそのまま出す。"""
    r = connectivity._result(cid, label, False)
    t0 = time.monotonic()
    try:
        got = _ROW_FNS[cid](s, paid)
        r["status"] = "ok"
        for k in ("note", "host"):
            if got.get(k):
                r[k] = got[k]
        r["paid"] = bool(got.get("paid"))
    except _Skip as e:
        r.update(status="skipped", reason=e.reason, host=e.host, paid=bool(e.paid))
    except _Ng as e:
        r.update(status="ng", reason=e.reason, host=e.host, paid=bool(e.paid))
    except _Incomplete as e:
        r.update(status="incomplete", reason=str(e))
    except _Down:
        raise
    except Exception as e:
        r.update(status="ng", reason=classify(e))
    r["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    return r


def run_server_checks(include_paid: bool = False, *, total_timeout_s: float = TOTAL_TIMEOUT_S,
                      uid: str = "connectivity", ids: list[str] | None = None) -> list[dict]:
    """道具のサーバーにつないで行ごとに確認する。つなげない・途中で使えなくなった・上限時間を過ぎたときは、残りの行を「確かめきれなかった」にする。
    `include_paid` が偽なら、有料の送信（OpenAI の埋め込み）をする行は流さない。
    ① 窓口へ鍵をつけてつなぐ・`initialize` ② 行を上から順に流す ③ 鍵を閉じる。
    """
    wanted = {cid for cid, _ in ROWS} if ids is None else set(ids)
    steps = wanted | {"tools_list"}
    need_docs = wanted.intersection({"tools_graph", "tools_office", "tools_read"})
    active = None
    stage = "確認の準備"
    deadline = time.monotonic() + total_timeout_s
    out: list[dict] = []
    server = None
    try:
        env = _server_env()
        env[mcp_context.CHECK_PAID_ENV] = "1" if include_paid else "0"
        embed = _embed_for_check(env) if "tools_embed" in wanted else None
        stage = "接続確認"
        server = _HttpServer(env, uid)
        stage = "initialize"
        resp = server.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                         "clientInfo": {"name": "connectivity", "version": "0"}},
                          _START_TIMEOUT_S)
        if "error" in resp or not isinstance(resp.get("result"), dict):
            raise _Down("初期化に失敗した")
        stage = "notifications/initialized"
        server.notify("notifications/initialized")
        s = _Session(server, deadline)
        s.embed = embed
        if ids is not None:
            s.host = endpoint_of
        for cid, label in ROWS:
            if cid == "tools_docs" and need_docs and cid not in wanted:
                stage = "list_docs"
                _list_docs(s)
            if cid not in steps:
                continue
            if cid in need_docs and s.docs_error:
                out.append({**connectivity._result(cid, label, False), "failed_stage": "list_docs",
                            "reason": "未実行：" + s.docs_error})
                continue
            stage = "tools/list" if cid == "tools_list" else cid
            active = cid
            started = time.monotonic()
            row = _run_row(cid, label, s, include_paid)
            active = None
            if cid == "tools_list" and row["status"] != "ok":
                row["failed_stage"] = stage
            if cid in wanted:
                out.append(row)
            if cid == "tools_list" and row["status"] != "ok" and (not s.tools or cid not in wanted):
                raise _Down(row["reason"])
    except Exception as exc:
        reason = "確認処理でエラーが発生しました"
        if isinstance(exc, _Down):
            stage = exc.stage or stage
            reason = exc.reason
        done = {r["id"] for r in out}
        for row in rows_incomplete(reason, wanted - done):
            row["failed_stage"] = stage
            if row["id"] == active:
                row["elapsed_ms"] = int((time.monotonic() - started) * 1000)
            else:
                row["reason"] = f"未実行（{stage} で停止）：{reason}"
            out.append(row)
    finally:
        if server is not None:
            server.close()
    return out
