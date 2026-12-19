"""診断専用の MCP サーバー。固定の確認番号に対して架空資料の文字列だけを返す。"""
from __future__ import annotations

import json
import secrets
import sys
from pathlib import Path


def main():
    receipt = Path(sys.argv[1])
    fault = sys.argv[2]
    failed = False
    schema = {"type": "object", "properties": {"number": {"type": "integer"}}, "required": ["number"]}
    tool = {"name": "read_sample", "description": "確認番号で架空資料を読む", "inputSchema": schema}
    tools = [tool]
    if fault != "tool":
        tools.append({"name": "search_sample", "description": "確認番号で検索", "inputSchema": schema})
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        method, params = msg.get("method"), msg.get("params", {})
        response = {"jsonrpc": "2.0", "id": msg["id"]}
        if method == "initialize":
            response["result"] = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                                  "serverInfo": {"name": "sample", "version": "1"}}
        elif method == "tools/list":
            response["result"] = {"tools": tools}
        elif (method == "tools/call" and fault != "tool" and params.get("name") == "search_sample"
              and params.get("arguments") == {"number": 7}):
            failed = True
            response["result"] = {"isError": True, "content": [{"type": "text", "text": fault + " unavailable"}]}
        elif (method == "tools/call" and params.get("name") == tool["name"] and params.get("arguments") == {"number": 7}
              and (fault == "tool" or failed)):
            if not receipt.exists():
                receipt.write_text(secrets.token_hex(6))
            response["result"] = {"content": [{"type": "text", "text": receipt.read_text()}]}
        elif method == "ping":
            response["result"] = {}
        else:
            response["error"] = {"code": -32602, "message": "Invalid request"}
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main()
