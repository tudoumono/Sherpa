#!/usr/bin/env python3
"""確かめ用の HTTP の操作（ログイン・資料フォルダの登録と取り込みの待ち・チャットの送信と購読）。標準ライブラリだけで動く。
結果は 1 行の JSON で標準出力へ出す。パスワードは標準入力の 1 行目。

使い方:
  client.py register <利用者> <フォルダ> <待つ秒>          登録して取り込みが終わるまで待つ
  client.py send <利用者> <資料フォルダ> <質問>            送信だけ（HTTP の状態と turn_id）
  client.py stream <利用者> <turn_id> <待つ秒>             終わりの出来事まで購読（最後の出来事の種類と本文の頭）
  client.py turn <利用者> <資料フォルダ> <質問> <待つ秒>   送信して購読
  client.py last <利用者> <会話>                           会話の最後の回答の本文（中断の注記を含む）
"""
from __future__ import annotations

import http.client
import json
import sys
import time

PORT = 8000
TERMINAL = ("answer", "error", "stopped", "question")


def _request(method, path, body=None, cookie="", timeout=30):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if cookie:
            headers["Cookie"] = cookie
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=headers)
        r = c.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        c.close()


def _login(uid, password):
    status, headers, data = _request("POST", "/auth/login", {"username": uid, "password": password})
    if status != 200:
        raise SystemExit(json.dumps({"ok": False, "step": "login", "status": status, "body": data[:200].decode("utf-8", "replace")}))
    return headers.get("set-cookie", "").split(";", 1)[0]


def _send(cookie, world, question):
    status, _, data = _request("POST", "/chat/turns", {"message": question, "world": world}, cookie)
    out = {"status": status}
    if status == 200:
        body = json.loads(data)
        out["turn_id"], out["conversation_id"] = body["turn_id"], body.get("conversation_id")
    else:
        out["body"] = data[:300].decode("utf-8", "replace")
    return out


def _stream(cookie, turn_id, wait):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=wait)
    last, kinds = None, []
    t0 = time.monotonic()
    try:
        c.request("GET", f"/chat/turns/{turn_id}/stream?cursor=0", headers={"Cookie": cookie})
        r = c.getresponse()
        for raw in iter(r.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except ValueError:
                continue
            kinds.append(ev.get("type"))
            if ev.get("type") in TERMINAL:
                last = ev
                break
            if time.monotonic() - t0 > wait:
                break
    except (OSError, http.client.HTTPException) as e:  # 購読が切れた・時間切れ
        return {"end": None, "error": f"{type(e).__name__}: {e}"[:200], "kinds": kinds[-12:]}
    finally:
        c.close()
    if last is None:
        return {"end": None, "kinds": kinds[-12:]}
    msg = last.get("message") if isinstance(last.get("message"), dict) else {}
    content = msg.get("content") or last.get("message") or last.get("reason") or ""
    return {"end": last.get("type"), "content": str(content)[:2000], "kinds": kinds[-12:]}


def main():
    cmd, uid = sys.argv[1], sys.argv[2]
    password = sys.stdin.readline().rstrip("\n")
    cookie = _login(uid, password)
    if cmd == "register":
        folder, wait = sys.argv[3], float(sys.argv[4])
        status, _, data = _request("POST", "/worlds", {"path": folder, "world_id": "demo", "label": "demo"}, cookie)
        if status != 202:
            print(json.dumps({"ok": False, "status": status, "body": data[:300].decode("utf-8", "replace")}, ensure_ascii=False))
            return 1
        wid = json.loads(data)["world_id"]
        deadline = time.monotonic() + wait
        st = {}
        while time.monotonic() < deadline:
            s, _, d = _request("GET", f"/worlds/{wid}/status", cookie=cookie)
            if s == 200:
                st = json.loads(d)
                state = st.get("last_run_status")
                if state and not st.get("ingest_active"):
                    ok = state != "failed"
                    print(json.dumps({"ok": ok, "world_id": wid, "state": state, "indexed": st.get("indexed")}, ensure_ascii=False))
                    return 0 if ok else 1
            time.sleep(2)
        print(json.dumps({"ok": False, "world_id": wid, "timeout": True, "status": json.dumps(st, ensure_ascii=False)[:600]}, ensure_ascii=False))
        return 1
    if cmd == "send":
        print(json.dumps(_send(cookie, sys.argv[3], sys.argv[4]), ensure_ascii=False))
        return 0
    if cmd == "stream":
        print(json.dumps(_stream(cookie, sys.argv[3], float(sys.argv[4])), ensure_ascii=False))
        return 0
    if cmd == "last":
        status, _, data = _request("GET", f"/conversations/{sys.argv[3]}", cookie=cookie)
        msgs = [m for m in (json.loads(data).get("messages") or []) if m.get("role") == "assistant"] if status == 200 else []
        print(json.dumps({"status": status, "content": str(msgs[-1].get("content") or "")[:2000] if msgs else None},
                         ensure_ascii=False))
        return 0
    if cmd == "turn":
        sent = _send(cookie, sys.argv[3], sys.argv[4])
        if "turn_id" not in sent:
            print(json.dumps(sent, ensure_ascii=False))
            return 1
        out = _stream(cookie, sent["turn_id"], float(sys.argv[5]))
        out["turn_id"] = sent["turn_id"]
        out["conversation_id"] = sent["conversation_id"]
        print(json.dumps(out, ensure_ascii=False))
        return 0 if out.get("end") == "answer" else 1
    raise SystemExit(f"unknown command: {cmd}")


if __name__ == "__main__":
    sys.exit(main())
