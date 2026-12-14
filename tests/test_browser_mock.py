"""The real Playwright code against a local imitation of the Products page.

The mock has the controls the recorded steps use -- Date range with Today /
Yesterday and Apply, "Results per page", Export (downloads the visible page
only), and the next-page arrow -- so the whole page loop runs in Chromium
without Amazon.  Skipped when Chromium is not installed.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from app.browser import BrowserSession
from app.exceptions import DateMismatchError, NotCumulativeExportError
from app.periods import ResolvedPeriod
from app.products_csv import combine_exports
from app.products_page import ProductsPage

from .conftest import HEADER

PRODUCTS = 437  # 3 pages of 200

MOCK_PAGE = """<!doctype html><html><body>
<div role="tablist"><button role="tab" aria-selected="true">Advertised products</button></div>
<div>Filter <span>Clicks: greater than 0</span></div>
<button id="range">Date range: Oct 1, 2026</button>
<div id="picker" hidden>
  <ul role="listbox"><li role="option">Today</li><li role="option">Yesterday</li></ul>
  <button id="apply">Apply</button>
</div>
<button id="export">Export</button>
<div role="grid"><div id="rows"></div></div>
<button id="perpage">Results per page: 25</button>
<ul id="sizes" role="listbox" hidden>
  <li role="option">25</li><li role="option">50</li><li role="option">100</li><li role="option">200</li>
</ul>
<span id="footer"></span>
<button aria-label="Next page" id="next">&gt;</button>
<script>
const TOTAL = __TOTAL__, HEADER = __HEADER__;
let size = 25, first = 1, chosen = null, label = "Oct 1, 2026";
const LABELS = {Today: "Oct 29, 2026", Yesterday: "__YESTERDAY__"};
function render() {
  const last = Math.min(first + size - 1, TOTAL);
  document.getElementById("footer").textContent = `${first}-${last} of ${TOTAL} results`;
  document.getElementById("range").textContent = `Date range: ${label}`;
  document.getElementById("perpage").textContent = `Results per page: ${size}`;
  document.getElementById("next").disabled = last >= TOTAL;
}
function line(i) {
  return `"Product ${i}",Delivering,Product,Eligible,"$${i}.50",9.71%,"1,${String(i).padStart(3, "0")}",${i},"$1.00",1,0,"$0.00"`;
}
document.getElementById("range").onclick = () => document.getElementById("picker").hidden = false;
document.querySelectorAll("#picker li").forEach(li => li.onclick = () => chosen = li.textContent);
document.getElementById("apply").onclick = () => {
  label = LABELS[chosen]; first = 1; document.getElementById("picker").hidden = true; render();
};
document.getElementById("perpage").onclick = () => document.getElementById("sizes").hidden = false;
document.querySelectorAll("#sizes li").forEach(li => li.onclick = () => {
  document.getElementById("sizes").hidden = true;
  setTimeout(() => { size = Number(li.textContent); first = 1; render(); }, 300);
});
document.getElementById("next").onclick = () => setTimeout(() => { first += size; render(); }, 300);
document.getElementById("export").onclick = () => {
  const rows = [HEADER];
  for (let i = __CUMULATIVE__ ? 1 : first; i <= Math.min(first + size - 1, TOTAL); i++) rows.push(line(i));
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([rows.join("\\n") + "\\n"], {type: "text/csv"}));
  a.download = "Products_Oct_29_2026.csv";
  document.body.appendChild(a); a.click(); a.remove();
};
render();
</script></body></html>"""


def mock_page(yesterday_label: str = "Oct 28, 2026", *, cumulative: bool = False) -> str:
    """``cumulative``: Export downloads rows 1 to the end of the current page, as the live site does."""
    return (
        MOCK_PAGE.replace("__CUMULATIVE__", "true" if cumulative else "false")
        .replace("__TOTAL__", str(PRODUCTS))
        .replace("__HEADER__", json.dumps(HEADER))
        .replace("__YESTERDAY__", yesterday_label)
    )


@pytest.fixture
def products_page(settings):
    try:
        session = BrowserSession(settings, headless=True)
        session.start()
    except Exception as exc:  # pragma: no cover - environment specific
        pytest.skip(f"Chromium not available: {exc}")
    products = ProductsPage(session, settings)
    products.export_gap_s = 0
    try:
        yield products
    finally:
        session.close()


def test_exports_every_page_of_yesterday(products_page):
    products_page.page.set_content(mock_page())
    products_page.page_by_page = True
    yesterday = ResolvedPeriod("yesterday", date(2026, 10, 28))

    products_page.check_required_filter()
    products_page.select_period(yesterday)
    products_page.set_results_per_page(200)
    paged = products_page.export_all(yesterday)

    assert paged.total == PRODUCTS
    assert len(paged.files) == 3
    export = combine_exports(paged.paths, expected_total=paged.total)
    assert export.row_count == PRODUCTS
    assert export.frame["Products"].iloc[[0, 200, -1]].tolist() == ["Product 1", "Product 201", "Product 437"]


def test_cumulative_export_is_taken_once_from_the_last_page(products_page, settings):
    products_page.page.set_content(mock_page(cumulative=True))
    yesterday = ResolvedPeriod("yesterday", date(2026, 10, 28))

    products_page.select_period(yesterday)
    products_page.set_results_per_page(200)
    paged = products_page.export_all(yesterday)

    assert len(paged.files) == 1 and "p03" in paged.files[0].path.name
    assert [f.name for f in settings.download_dir.glob("*.csv")] == [paged.files[0].path.name]  # one Export only
    export = combine_exports(paged.paths, expected_total=paged.total)
    assert export.row_count == PRODUCTS


def test_cumulative_export_page_by_page_keeps_the_export_that_holds_every_row(products_page, settings):
    products_page.page.set_content(mock_page(cumulative=True))
    products_page.page_by_page = True
    yesterday = ResolvedPeriod("yesterday", date(2026, 10, 28))

    products_page.select_period(yesterday)
    products_page.set_results_per_page(200)
    paged = products_page.export_all(yesterday)

    assert len(paged.files) == 1 and "p03" in paged.files[0].path.name
    assert [f.name for f in settings.download_dir.glob("*.csv")] == [paged.files[0].path.name]  # partials removed


def test_last_page_export_missing_rows_asks_for_page_by_page(products_page, settings):
    products_page.page.set_content(mock_page())  # Export holds the visible page only
    yesterday = ResolvedPeriod("yesterday", date(2026, 10, 28))

    products_page.select_period(yesterday)
    products_page.set_results_per_page(200)
    with pytest.raises(NotCumulativeExportError):
        products_page.export_all(yesterday)
    assert not list(settings.download_dir.glob("*.csv"))


def test_wrong_date_on_the_page_stops_before_export(products_page):
    products_page.page.set_content(mock_page(yesterday_label="Oct 27, 2026"))
    with pytest.raises(DateMismatchError):
        products_page.select_period(ResolvedPeriod("yesterday", date(2026, 10, 28)))


FILTER_BAR = """<!doctype html><html><body>
<div id="bar">
  <div id="v:filterTag-clicks"><button>Clicks: greater than 0</button><button>remove</button></div>
  <div id="v:filterTag-orders"><button>Orders: equals 0</button><button>remove</button></div>
</div>
<script>
document.querySelectorAll("[id*=':filterTag-'] button:last-child").forEach(b =>
  b.onclick = () => setTimeout(() => b.parentElement.remove(), 300));
</script></body></html>"""


def test_extra_filter_is_removed_and_the_required_one_kept(products_page):
    products_page.page.set_content(FILTER_BAR)
    products_page.check_required_filter()
    tags = products_page.page.locator("[id*=':filterTag-']")
    assert tags.count() == 1 and tags.first.get_attribute("id") == "v:filterTag-clicks"


SWITCH_ACCOUNTS = """<!doctype html><html><body>
<div id="switcher">
  <h1>Switch accounts</h1>
  <a href="#" id="other"><div>Someone</div><div>other@example.com</div></a>
  <a href="#" id="mine"><div>Ads</div><div>ads@example.com</div></a>
  <a href="#">Add account</a>
</div>
<form id="password-step" hidden>
  <input type="password" id="ap_password" name="password">
  <input type="submit" id="signInSubmit" value="Sign in">
</form>
<script>
const form = document.getElementById('password-step');
document.getElementById('mine').onclick = (e) => {
  e.preventDefault();
  document.getElementById('switcher').remove();
  form.hidden = false;
};
form.onsubmit = (e) => {
  e.preventDefault();
  document.body.dataset.signedIn = document.getElementById('ap_password').value;
};
</script></body></html>"""


def test_switch_accounts_page_picks_the_configured_account(products_page, settings, monkeypatch):
    from dataclasses import replace

    from app.auth import sign_in_interactive

    creds = replace(settings, amazon_email="ads@example.com", amazon_password="new-password")
    products_page.page.set_content(SWITCH_ACCOUNTS)
    sign_in_interactive(products_page.session, creds, prompt=lambda _: "", announce=lambda _: None)
    assert products_page.page.locator("body").get_attribute("data-signed-in") == "new-password"


def test_small_table_without_a_footer_is_exported_from_its_only_page(products_page):
    # Amazon hides "Results per page" and "x-y of N results" when every row fits on one page.
    small = mock_page().replace("const TOTAL = 437", "const TOTAL = 8").replace(
        "<body>", "<body><style>#perpage, #footer, #next { display: none; }</style>"
    )
    products_page.page.set_content(small)
    yesterday = ResolvedPeriod("yesterday", date(2026, 10, 28))

    products_page.select_period(yesterday)
    products_page.set_results_per_page(200)
    paged = products_page.export_all(yesterday)

    assert paged.total == 8 and len(paged.files) == 1
    assert combine_exports(paged.paths, expected_total=paged.total).row_count == 8


def _small_page(export_js: str) -> str:
    """The 8-row table (no footer) with Export replaced by ``export_js``."""
    page = mock_page().replace("const TOTAL = 437", "const TOTAL = 8").replace(
        "<body>", "<body><style>#perpage, #footer, #next { display: none; }</style>"
    )
    start = page.index('document.getElementById("export").onclick')
    end = page.index("render();\n</script>")
    return page[:start] + f'document.getElementById("export").onclick = () => {{ {export_js} }};\n' + page[end:]


def test_export_fetched_over_the_network_without_a_download_is_still_captured(products_page):
    # The page fetches the CSV but its own download trigger never fires.
    body = "\n".join([HEADER] + [
        f'"Product {i}",Delivering,Product,Eligible,"$1.50",9.71%,"1,000",{i},"$1.00",1,0,"$0.00"' for i in range(1, 9)
    ]) + "\n"
    products_page.page.route(
        "https://ads.example/export*",
        lambda route: route.fulfill(
            status=200,
            body=body,
            headers={
                "content-type": "text/csv",
                "content-disposition": 'attachment; filename="Products_Dec_13_2026.csv"',
                "access-control-allow-origin": "*",
            },
        ),
    )
    products_page.page.set_content(_small_page('fetch("https://ads.example/export?id=1");'))
    yesterday = ResolvedPeriod("yesterday", date(2026, 10, 28))

    products_page.select_period(yesterday)
    paged = products_page.export_all(yesterday)

    assert len(paged.files) == 1 and paged.files[0].suggested_filename == "Products_Dec_13_2026.csv"
    assert combine_exports(paged.paths, expected_total=paged.total).row_count == 8


def test_export_without_a_file_logs_what_the_page_shows(products_page, settings, caplog, monkeypatch):
    import dataclasses
    import logging

    from app.exceptions import DownloadError

    monkeypatch.setattr("app.products_page.MIN_EXPORT_TIMEOUT_S", 0)
    monkeypatch.setattr("app.products_page.EXPORT_SECONDS_PER_ROW", 0)
    monkeypatch.setattr("app.products_page.export_timeout_s", lambda configured, rows: configured / 1000)
    products_page.settings = dataclasses.replace(settings, download_timeout_ms=12_000)
    products_page.page.set_content(_small_page(
        'const t = document.createElement("div"); t.setAttribute("role", "status");'
        't.textContent = "Your export is being prepared. Check Downloads."; document.body.appendChild(t);'
    ))
    yesterday = ResolvedPeriod("yesterday", date(2026, 10, 28))
    products_page.select_period(yesterday)

    with caplog.at_level(logging.INFO, logger="products-report"), pytest.raises(DownloadError):
        products_page.export_all(yesterday)
    assert "Your export is being prepared" in caplog.text


def test_export_busy_with_amazon_api_calls_is_not_clicked_twice(products_page):
    # Seen live 2026-12-14: Export pulls rows from the page's API for minutes with
    # no visible sign; a second click would start it over.
    products_page.reclick_after_s = 2
    products_page.page.route(
        "https://advertising.amazon.com/a9g-api-gateway/**",
        lambda route: route.fulfill(status=200, body="{}", headers={"access-control-allow-origin": "*"}),
    )
    rows = json.dumps(HEADER) + ' + "\\n" + ' + " + ".join(
        f'"\\"Product {i}\\",Delivering,Product,Eligible,\\"$1.50\\",9.71%,\\"1,000\\",{i},\\"$1.00\\",1,0,\\"$0.00\\"\\n"'
        for i in range(1, 9)
    )
    products_page.page.set_content(_small_page(
        "window.clicks = (window.clicks || 0) + 1;"
        'fetch("https://advertising.amazon.com/a9g-api-gateway/cm/api/performance/asins/v1", {method: "POST"});'
        "setTimeout(() => {"
        "  if (window.clicks !== 1) return;"
        f"  const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob([{rows}]));"
        "  a.download = 'Products.csv'; document.body.appendChild(a); a.click();"
        "}, 5000);"
    ))
    yesterday = ResolvedPeriod("yesterday", date(2026, 10, 28))
    products_page.select_period(yesterday)

    paged = products_page.export_all(yesterday)

    assert products_page.page.evaluate("window.clicks") == 1
    assert combine_exports(paged.paths, expected_total=paged.total).row_count == 8


def test_export_wait_grows_with_rows_and_ignores_a_short_setting():
    from app.products_page import export_timeout_s

    assert export_timeout_s(120_000, None) == 300  # the server's old 120 s is raised to the floor
    assert export_timeout_s(120_000, 642) == 60 + 0.5 * 642
    assert export_timeout_s(900_000, 642) == 900


_BUILD_CSV = (
    'const rows = [HEADER]; for (let i = 1; i <= 8; i++) rows.push(line(i));'
    'const blob = new Blob([rows.join("\\n") + "\\n"], {type: "text/csv"});'
)


def _open(products_page, html: str) -> None:
    """Load ``html`` by navigation, so the browser's init script runs as it does on Amazon."""
    products_page.page.route(
        "https://ads.test/products", lambda route: route.fulfill(status=200, body=html, content_type="text/html")
    )
    products_page.page.goto("https://ads.test/products")


def test_export_that_prefers_a_save_dialog_falls_back_to_a_download(products_page):
    # A save dialog cannot open in headless Chromium; with the API hidden the page uses <a download>.
    _open(products_page, _small_page(
        _BUILD_CSV
        + 'if (window.showSaveFilePicker) { window.showSaveFilePicker().then(() => {}); return; }'
        'const a = document.createElement("a"); a.href = URL.createObjectURL(blob);'
        'a.download = "Products.csv"; document.body.appendChild(a); a.click();'
    ))
    yesterday = ResolvedPeriod("yesterday", date(2026, 10, 28))
    products_page.select_period(yesterday)

    paged = products_page.export_all(yesterday)

    assert products_page.page.evaluate("typeof window.showSaveFilePicker") == "undefined"
    assert combine_exports(paged.paths, expected_total=paged.total).row_count == 8


def test_export_built_in_memory_but_never_downloaded_is_read_back(products_page):
    _open(products_page, _small_page(
        _BUILD_CSV
        + 'const junk = URL.createObjectURL(new Blob(["not an export, just some bytes"]));'
        'const url = URL.createObjectURL(blob); URL.revokeObjectURL(url);'
    ))
    yesterday = ResolvedPeriod("yesterday", date(2026, 10, 28))
    products_page.select_period(yesterday)

    paged = products_page.export_all(yesterday)

    assert len(paged.files) == 1
    assert combine_exports(paged.paths, expected_total=paged.total).row_count == 8
