from __future__ import annotations

import json
import re

# fulfill の戻り値 None と未処理を区別する。
UNHANDLED = object()


def _post_json(request) -> dict:
    raw = getattr(request, "post_data", None)
    if callable(raw):
        raw = raw()
    if not raw:
        return {}
    return json.loads(raw)


def _json(route, payload, status=200, headers=None):
    route.fulfill(status=status, content_type="application/json",
                  headers=headers, body=json.dumps(payload, ensure_ascii=False))


def _sse(route, events):
    body = "".join(f"data: {json.dumps(evt, ensure_ascii=False)}\n\n" for evt in events)
    route.fulfill(status=200, headers={"Content-Type": "text/event-stream",
                                       "Cache-Control": "no-cache"}, body=body)


def _multipart_filename(request) -> str:
    raw = getattr(request, "post_data", None)
    if callable(raw):
        raw = raw()
    if not raw:
        return "uploaded.txt"
    m = re.search(r'filename="([^"]+)"', raw)
    return m.group(1) if m else "uploaded.txt"
