"""管理画面で、登録資料とは別の一時フォルダを MCP から確認する。"""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import uuid

from . import connectivity_office, connectivity_tools as tools
from .check_steps import step

LABELS = {"sample_read": "MCP で架空資料の一覧・見出し・本文を照合",
          "sample_graph": "MCP で架空のグラフの影響先を照合"}


def write_sample(root: Path) -> tuple[str, str, str]:
    title, text = "発送の手順", "出荷日の翌日に通知します。"
    name = "sample.md"
    (root / name).write_text(f"# {title}\n{text}\n", encoding="utf-8")
    return name, title, text


def _read(session, root):
    name, title, text = write_sample(root)
    listing = tools._list_docs(session)
    tools._fail([("list_docs", listing)])
    if session.list_stage["status"] == "incomplete" or session.more_docs:
        raise tools._Incomplete("資料一覧を最後まで取得できませんでした。")
    if [d["rel_path"] for d in session.docs + session.added_docs] != [name]:
        raise tools._Ng("資料一覧が見本と一致しません。")
    calls = tools._calls(session, connectivity_office.read_requests(None, name))
    tools._fail(calls)
    outline, body = (c.body for _, c in calls)
    if not any(isinstance(h, dict) and h.get("title") == title for h in outline["headings"]):
        raise tools._Ng("見本の見出しが一致しません。")
    if text not in body["text"]:
        raise tools._Ng("見本の本文が一致しません。")


def run(cid, uid):
    started = time.monotonic()
    world = "mcpcheck" + uuid.uuid4().hex
    stages = []
    label = LABELS[cid]
    status = "ng"
    try:
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            env = tools._server_env(world)
            env["SHERPA_MCP_WORLD_ROOT"] = str(root)
            with closing(tools._HttpServer(env, uid)) as server:
                tools._initialize(server)
                session = tools._Session(server, started + tools.TOTAL_TIMEOUT_S)
                tools._row_list(session, False)
                stages = session.stages
                if cid == "sample_read":
                    _read(session, root)
                else:
                    from . import mcp_sample_graph
                    if "graph_impact" not in session.tools:
                        raise tools._Ng("MCP の一覧に graph_impact がありません。")
                    mcp_sample_graph.check(session, world)
        status, reason = "ok", "見本と一致しました。"
    except (tools._Down, tools._Ng) as exc:
        reason = exc.reason
    except tools._Incomplete as exc:
        status, reason = "incomplete", str(exc)
    except Exception:
        reason = "見本を確認できません。接続と処理の記録を確認してください。"
    stages.append(step(label, status, reason))
    return {"id": cid, "status": status, "reason": reason, "stages": stages,
            "elapsed_ms": int((time.monotonic() - started) * 1000)}
