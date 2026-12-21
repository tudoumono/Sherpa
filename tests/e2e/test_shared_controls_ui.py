"""利用者画面と管理画面で標準操作のスタイルが分かれないことを確認する。"""
import pytest

from mock_api import install_api_mocks


@pytest.mark.slow
def test_shared_controls_across_pages(page, web_base_url):
    install_api_mocks(page)
    styles = {}
    for view, select, button in [
        ("audit", "#f-outcome", "#export-csv"),
        ("feedback", "#f-rating", "#export-csv"),
        ("chat", "#share-days", "#sharebtn"),
        ("admin-users", "#f-status", None),
    ]:
        page.goto(f"{web_base_url}/{view}.html")
        for kind, selector in [("select", select), ("action", button)]:
            if not selector:
                continue
            style = page.locator(selector).evaluate("""el => {
                const s = getComputedStyle(el);
                return [s.minHeight, s.borderRadius, s.borderColor, s.color, s.backgroundColor];
            }""")
            assert style[0] != "0px"
            assert style == styles.setdefault(kind, style), view
