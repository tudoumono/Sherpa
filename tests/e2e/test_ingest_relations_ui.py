from mock_api import PREVIEW, install_api_mocks
from playwright.sync_api import expect


def test_follow_relation_and_return_to_source(page, web_base_url):
    install_api_mocks(page)
    src, dst = ("source.md", "target.md")
    docs = [{**PREVIEW["documents"][0], "name": name, "folder": ""} for name in (src, dst)]
    edge = {"src_path": src, "dst_path": dst, "src": src, "dst": dst, "type": "DOCUMENTS"}
    page.route("**/ingest/preview?*", lambda r: r.fulfill(json={**PREVIEW, "documents": docs}))
    page.route("**/ingest/preview/graph**", lambda r: r.fulfill(json={"relations": [edge]}))
    page.goto(f"{web_base_url}/ingest.html")
    page.locator('[data-relation="source.md"]').click()
    page.locator('[data-follow="target.md"]').click()
    expect(page.locator("#rel-output h3").first).to_contain_text(dst)
    page.locator("#rel-back").click()
    expect(page.locator("#rel-output h3").first).to_contain_text(src)
    expect(page.locator("#rel-back")).to_be_disabled()
