from __future__ import annotations

import json
import re
from mock_api import WORLD_STATUS_RESP, install_api_mocks
from playwright.sync_api import expect

RUNNING_PROGRESS = {"stage": "es_index", "stage_label": "検索できるように登録中",
                    "done": 42, "total": 100, "updated_at": "2026-09-04T00:00:00+00:00"}
BUSY_ACTIONS = {name: {"allowed": False, "reason": "取り込み中のため、この操作はできません。終わってからお試しください"}
                for name in ("recount", "refresh", "rag_regenerate_rules", "delete", "reconvert")}
ACCEPTED = "受け付けました。状況は取り込み状況でご確認ください。"
_PREVIEW_URL = re.compile(r"/ingest/preview(\?|$)")   # 一覧の応答。`/ingest/preview/graph`（関係を確認）は含めない
SCAN_PDF = "4期/02_設計/01_基本設計/スキャン図面.pdf"
BASIC_DESIGN = "4期/02_設計/01_基本設計"
SOURCE_DIR = "4期/03_開発/01_ソース"


def _fulfill(route, body, status=200):
    route.fulfill(status=status, content_type="application/json", body=json.dumps(body))


def _route_json(page, pattern, body, status=200):
    page.route(pattern, lambda route: _fulfill(route, body, status))


def _open(page, web_base_url, status=None, preview=None, graph=None, **mock_kw):
    """ingest.html を開く。status／preview／graph を渡すと /worlds/w1/status・/ingest/preview・/ingest/preview/graph の応答を差し替える。"""
    records = install_api_mocks(page, **mock_kw)
    if status is not None:
        _route_json(page, "**/worlds/w1/status", {**WORLD_STATUS_RESP, **status})
    if preview is not None:
        _route_json(page, _PREVIEW_URL, preview)
    if graph is not None:
        _route_json(page, "**/ingest/preview/graph**", graph)
    page.goto(f"{web_base_url}/ingest.html")
    return records


def _doc(name, **kw):
    return {"name": name, "path": name, "doctype": None, "branch": None, "analyzer": None,
            "state": "ready", "label": "使えます", "reason": None,
            "folder": "", "top_scope": "", "phase": "", "category": "", **kw}


def _open_tab(page, name):
    page.locator(f"#tabbtn-{name}").click()
    expect(page.locator(f"#tab-{name}")).to_be_visible()


def _open_folder(page, path):
    """一覧で最上位から `path` までのフォルダを順に開く（一覧は選んだフォルダの直下だけを出す）。"""
    page.locator('#tree [data-folder=""]').click()
    parts = path.split("/")
    for i in range(1, len(parts) + 1):
        page.locator(f'#rows button[data-open-folder="{"/".join(parts[:i])}"]').click()


def _pick_project_a(page):
    page.locator("#pickbtn").click()
    page.locator("#pbody [data-cd='/mnt/c']").click()
    page.locator("#pbody [data-cd='/mnt/c/ProjectA']").click()
    page.locator("#pchoose").click()
