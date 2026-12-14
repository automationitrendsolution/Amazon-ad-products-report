"""Amazon Ads Campaign Manager -> Products page automation.

For one date preset (Today or Yesterday) this module:

1. opens ``cm/products?entityId=...`` in the persistent, signed-in session
   and makes sure the **Advertised products** tab is showing;
2. checks the required filter (``REQUIRED_FILTER_TEXT``, e.g.
   ``Clicks: greater than 0``) is applied;
3. opens **Date range**, clicks the preset, applies it, and checks that the
   button now shows the expected date;
4. sets **Results per page** to 200;
5. clicks **Export**, then the next-page arrow (>), then Export again ...
   until the "x-y of N results" label reaches N.

Each export is captured through the browser's download event, so a file is
only accepted once Chromium reports it complete.

Security boundaries are those of :mod:`app.auth`: the configured credentials
may be filled in, but CAPTCHA, OTP and MFA prompts stop the run for a person.

Every locator lives in ``config/selectors.json`` as an ordered candidate list.
When a run fails naming a key, put the working selector at the top of that list.
"""

from __future__ import annotations

import base64
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Download, Locator, Page, Response
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from .auth import sign_in
from .browser import BrowserSession, safe_url
from .config import Settings
from .downloader import DownloadResult, target_filename, validate_download
from .exceptions import (
    AdFlowError,
    AuthenticationError,
    CSVValidationError,
    DateMismatchError,
    DownloadError,
    NavigationError,
    NotCumulativeExportError,
    PageSetupError,
)
from .logging_config import get_logger
from .periods import ResolvedPeriod
from .products_csv import read_export
from .selectors import candidates, find_first, is_present

logger = get_logger("products-page")

#: Request types worth logging / inspecting after Export (not images, fonts, css).
_API_RESOURCE_TYPES = frozenset({"xhr", "fetch", "document", "other"})
#: How many Amazon API calls after the click the failure log keeps (the first ones).
_TRAFFIC_KEPT = 30
#: Host of the Campaign Manager page and its API (a9g-api-gateway).
_AMAZON_ADS_HOST = "advertising.amazon.com"
#: Shortest wait for an Export's file, whatever DOWNLOAD_TIMEOUT_MS says.  Seen
#: live 2026-12-14: Export builds the file in the browser from the page's API
#: (no notice, button unchanged) and 565-643 rows took longer than 120 s.
MIN_EXPORT_TIMEOUT_S = 300.0
#: Extra wait per exported row on top of a fixed 60 s.
EXPORT_SECONDS_PER_ROW = 0.5


def export_timeout_s(configured_ms: int, rows: int | None) -> float:
    """How long to wait for one Export: the larger of the setting, the floor and the size estimate."""
    estimate = 60.0 + EXPORT_SECONDS_PER_ROW * (rows or 0)
    return max(configured_ms / 1000, MIN_EXPORT_TIMEOUT_S, estimate)
_FILE_CONTENT_TYPES = ("text/csv", "application/csv", "text/comma-separated-values", "text/tab-separated-values")
_FILE_EXTENSIONS = (".csv", ".csv.gz", ".tsv")
_DISPOSITION_NAME = re.compile(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", re.IGNORECASE)


def _looks_like_export_file(url: str, headers: dict[str, str]) -> bool:
    """Whether a network response is the export file itself."""
    disposition = headers.get("content-disposition", "").lower()
    content_type = headers.get("content-type", "").lower()
    path = url.split("?", 1)[0].lower()
    if "attachment" in disposition:
        return True
    if any(kind in content_type for kind in _FILE_CONTENT_TYPES):
        return True
    return "octet-stream" in content_type and path.endswith(_FILE_EXTENSIONS)


def _filename_from(url: str, headers: dict[str, str]) -> str:
    match = _DISPOSITION_NAME.search(headers.get("content-disposition", ""))
    if match:
        return match.group(1).strip()
    return url.split("?", 1)[0].rsplit("/", 1)[-1] or "Products.csv"


# ---------------------------------------------------------------------------
# page text -- pure logic, unit-tested without a browser
# ---------------------------------------------------------------------------

#: The table footer: "1-200 of 463 results".
_RANGE = re.compile(r"(\d[\d,]*)\s*[-–]\s*(\d[\d,]*)\s+of\s+(\d[\d,]*)\s+results?", re.IGNORECASE)
_NO_RESULTS = re.compile(r"\b0\s+results?\b", re.IGNORECASE)
#: "Results per page: 25".
_PER_PAGE = re.compile(r"results per page:?\s*(\d+)", re.IGNORECASE)
#: "Oct 28, 2026" on the Date range button (also "Sept 3, 2026").
_LABEL_DATE = re.compile(r"\b([A-Z][a-z]{2})[a-z]*\.?\s+(\d{1,2}),\s*(\d{4})\b")


@dataclass(frozen=True)
class PageRange:
    """The rows the table is showing: ``first``-``last`` of ``total``."""

    first: int
    last: int
    total: int

    @property
    def size(self) -> int:
        return self.last - self.first + 1 if self.total else 0

    @property
    def is_last(self) -> bool:
        return self.last >= self.total


def parse_range(text: str) -> PageRange | None:
    """``"1-200 of 463 results"`` -> PageRange(1, 200, 463); None if absent."""
    match = _RANGE.search(text)
    if match:
        first, last, total = (int(g.replace(",", "")) for g in match.groups())
        return PageRange(first, last, total)
    if _NO_RESULTS.search(text):
        return PageRange(0, 0, 0)
    return None


def parse_per_page(text: str) -> int | None:
    match = _PER_PAGE.search(text)
    return int(match.group(1)) if match else None


def dates_in_label(text: str) -> list[date]:
    found = []
    for month, day, year in _LABEL_DATE.findall(text):
        try:
            found.append(datetime.strptime(f"{month} {day} {year}", "%b %d %Y").date())
        except ValueError:
            continue
    return found


def check_date_label(label: str, expected: date) -> bool:
    """Whether the Date range button confirms ``expected``.

    Returns False when the label holds no readable date (nothing to compare).

    Raises:
        DateMismatchError: The label shows any other date.
    """
    shown = dates_in_label(label)
    if not shown:
        return False
    if set(shown) != {expected}:
        raise DateMismatchError(
            f"The Date range shows {label!r}, expected {expected:%b} {expected.day}, {expected.year}. "
            "Nothing was exported."
        )
    return True


def _normalise(text: str) -> str:
    return " ".join(text.split()).lower()


@dataclass
class PagedExport:
    """The files one run exported, in page order, and the page's result count."""

    files: list[DownloadResult] = field(default_factory=list)
    total: int = 0

    @property
    def paths(self) -> list[Path]:
        return [f.path for f in self.files]


# ---------------------------------------------------------------------------
# the page
# ---------------------------------------------------------------------------


class ProductsPage:
    """Operations against Campaign Manager's Products page."""

    #: Minimum seconds between two Export clicks.  Seen live 2026-10-30: an
    #: Export clicked 3 s after the previous one never produced a file, while
    #: one clicked 11 s after did.
    export_gap_s: float = 10.0
    #: Seconds after the click before Export may be clicked a second time (only
    #: if the first click set off no Amazon API call).
    reclick_after_s: float = 60.0

    def __init__(self, session: BrowserSession, settings: Settings, *, page_by_page: bool = False) -> None:
        self.session = session
        self.settings = settings
        #: Export every page instead of only the last one (the fallback when
        #: Export turns out not to be cumulative).
        self.page_by_page = page_by_page
        self._last_export_at: float | None = None

    @property
    def page(self) -> Page:
        return self.session.page

    # -- navigation and authentication --------------------------------------

    def open(self) -> None:
        """Load the Products page, signing in once if the session lapsed."""
        self._goto()
        if self.is_showing_sign_in():
            if not self.settings.can_auto_login:
                self.session.capture_failure("sign-in-required")
                raise AuthenticationError(
                    "Amazon session is missing or expired (sign-in page shown), and "
                    "automatic sign-in is not configured. Set AMAZON_EMAIL and "
                    "AMAZON_PASSWORD, or re-authenticate with: python run.py login"
                )
            sign_in(self.session, self.settings)
            self._goto()
        self.assert_authenticated()
        self.wait_until_loaded()
        self.show_advertised_products()
        self.check_required_filter()
        logger.info("Products page loaded")

    def _navigate(self, action: Callable[[], object], what: str) -> None:
        """Run a goto, following Amazon's own client-side redirect.

        The console rewrites its URL as it boots, which Playwright reports as
        the navigation being "interrupted by another navigation".  That is the
        page arriving, not failing: wait for the redirected page instead.
        """
        try:
            action()
        except PlaywrightTimeoutError as exc:
            raise NavigationError(f"Timed out {what}: {exc}") from exc
        except PlaywrightError as exc:
            if "interrupted by another navigation" not in str(exc):
                raise NavigationError(f"Failed {what}: {exc}") from exc
            logger.info("Amazon redirected while %s; following it to %s", what, safe_url(self.page.url))
            try:
                self.page.wait_for_load_state("domcontentloaded", timeout=self.settings.browser_timeout_ms)
            except PlaywrightTimeoutError as wait_exc:
                raise NavigationError(f"Timed out after a redirect while {what}") from wait_exc

    def _goto(self) -> None:
        logger.info("Opening the Products page for %s", self.settings.amazon_entity_id)
        self._navigate(
            lambda: self.page.goto(self.settings.products_url, wait_until="domcontentloaded"),
            "loading the Products page",
        )

    def is_on_products_page(self) -> bool:
        return "/cm/products" in self.page.url.split("?", 1)[0]

    def is_showing_sign_in(self) -> bool:
        url = self.page.url.lower().split("?", 1)[0]
        if any(marker in url for marker in ("/ap/signin", "/ap/mfa", "/ap/cvf")):
            return True
        return is_present(self.page, "sign_in_marker", timeout_ms=1_500)

    def assert_authenticated(self) -> None:
        """Stop if Amazon shows sign-in or a CAPTCHA/OTP/MFA challenge."""
        if is_present(self.page, "security_challenge_marker", timeout_ms=1_500):
            self.session.capture_failure("security-challenge")
            raise AuthenticationError(
                "Amazon presented a security challenge (CAPTCHA/OTP/MFA). It is not "
                "answered automatically. Complete it once with 'python run.py login'."
            )
        if self.is_showing_sign_in():
            self.session.capture_failure("sign-in-required")
            raise AuthenticationError(
                "Amazon is still showing the sign-in page. Re-authenticate with: "
                "python run.py login"
            )

    def assert_no_page_error(self) -> None:
        """Stop on Amazon's own error panel ("Sorry, something went wrong").

        Transient: the retry reloads the page in a fresh browser.
        """
        if is_present(self.page, "page_error_marker", timeout_ms=500):
            self.session.capture_failure("amazon-page-error")
            raise NavigationError(
                "Amazon showed 'Sorry, something went wrong' instead of the Products page. "
                "If this persists, check in a normal browser that this login can open it "
                "and that AMAZON_ENTITY_ID is the right advertiser account."
            )

    def wait_until_loaded(self) -> None:
        deadline = time.monotonic() + self.settings.browser_timeout_ms / 1000
        marker = None
        while marker is None and time.monotonic() < deadline:
            self.assert_no_page_error()
            # Every candidate is checked on every pass (no per-candidate wait),
            # so a fallback is reached even when the first one never matches.
            for selector in candidates("products_loaded_marker"):
                try:
                    locator = self.page.locator(selector).first
                    if locator.is_visible():
                        marker = locator
                        break
                except Exception:
                    continue
            if marker is None:
                self.page.wait_for_timeout(500)
        if marker is None:
            self.session.capture_failure("products-page-not-loaded")
            raise NavigationError(
                f"The Products page did not render within {self.settings.browser_timeout_ms} ms "
                f"at {safe_url(self.page.url)} (config/selectors.json 'products_loaded_marker')."
            )
        self._wait_for_idle()

    def _wait_for_idle(self) -> None:
        budget = min(self.settings.browser_timeout_ms, 15_000)
        for selector in candidates("loading_indicator"):
            try:
                self.page.locator(selector).first.wait_for(state="hidden", timeout=budget)
            except Exception:
                continue
        try:
            self.page.wait_for_load_state("networkidle", timeout=min(budget, 10_000))
        except PlaywrightTimeoutError:
            logger.debug("networkidle not reached; continuing")

    def _wait_until(self, condition: Callable[[], bool], what: str, label: str) -> None:
        """Poll ``condition`` until true, else capture the page and fail (transient)."""
        deadline = time.monotonic() + self.settings.browser_timeout_ms / 1000
        while time.monotonic() < deadline:
            try:
                if condition():
                    return
            except AdFlowError:
                raise
            except Exception:  # the table is re-rendering; look again
                pass
            self.page.wait_for_timeout(500)
        self.session.capture_failure(label)
        raise NavigationError(f"Timed out waiting for {what} ({self.settings.browser_timeout_ms} ms)")

    def _require(self, name: str, *, timeout_ms: int = 10_000, values: dict[str, str] | None = None) -> Locator:
        control = find_first(self.page, name, timeout_ms=timeout_ms, values=values)
        if control is None:
            self.session.capture_failure(f"{name.replace('_', '-')}-missing")
            raise NavigationError(
                f"Could not find '{name}' on the Products page (config/selectors.json '{name}'). "
                "See the screenshot in data/screenshots/."
            )
        return control

    def _body_text(self) -> str:
        try:
            return self.page.inner_text("body", timeout=5_000)
        except Exception:
            return ""

    # -- page setup -----------------------------------------------------------

    def show_advertised_products(self) -> None:
        """Select the Advertised products tab (not "All sold products")."""
        tab = find_first(self.page, "advertised_products_tab", timeout_ms=3_000)
        if tab is None:
            logger.debug("No Advertised products tab found; assuming the page opened on it")
            return
        if (tab.get_attribute("aria-selected") or "").lower() == "true":
            return
        tab.click()
        self._wait_for_idle()
        logger.info("Switched to the Advertised products tab")

    def check_required_filter(self) -> None:
        """REQUIRED_FILTER_TEXT (e.g. "Clicks: greater than 0") must be the only filter.

        Amazon remembers filters per login, so one added by hand in the UI
        stays.  Seen live 2026-10-30: an extra "Orders: equals 0" narrowed the
        export to zero-sales products.  Any other filter chip is removed here;
        without the required one the export would hold a different set of
        products than Power BI has always been loaded with.
        """
        expected = self.settings.required_filter_text
        if not expected:
            return
        self._remove_other_filters(_normalise(expected))
        if _normalise(expected) not in _normalise(self._body_text()):
            self.session.capture_failure("required-filter-missing")
            raise PageSetupError(
                f"The Products page does not show the filter {expected!r}. Add it once in a normal "
                "browser (Filter by -> ...); Amazon remembers it. Or change REQUIRED_FILTER_TEXT."
            )
        logger.info("Filter applied on the page: %s", expected)

    def _filter_tags(self) -> list[tuple[Locator, str]]:
        """Visible filter chips and their normalised text ("clicks: greater than 0 remove")."""
        for selector in candidates("filter_tag"):
            found = self.page.locator(selector)
            tags = []
            for i in range(found.count()):
                tag = found.nth(i)
                try:
                    if tag.is_visible():
                        tags.append((tag, _normalise(tag.inner_text(timeout=2_000))))
                except Exception:  # re-rendering; the next look sees it
                    continue
            if tags:
                return tags
        return []

    def _remove_other_filters(self, wanted: str) -> None:
        for _ in range(10):
            extra = [(tag, text) for tag, text in self._filter_tags() if wanted not in text]
            if not extra:
                return
            tag, text = extra[0]
            label = text.removesuffix(" remove")
            remove = next(
                (tag.locator(s).first for s in candidates("filter_tag_remove") if tag.locator(s).count()), None
            )
            if remove is None:
                self.session.capture_failure("filter-remove-missing")
                raise PageSetupError(
                    f"The page has the extra filter {label!r} and it could not be removed "
                    "(config/selectors.json 'filter_tag_remove'). Remove it once in a normal browser."
                )
            logger.warning("Removing the extra filter %r; only %r is wanted", label, wanted)
            remove.click()
            self._wait_until(
                lambda: all(t != text for _, t in self._filter_tags()),
                f"the filter {label!r} to go away",
                "filter-not-removed",
            )
            self._wait_for_idle()
        raise PageSetupError("Gave up removing extra filters after 10 attempts")

    def date_range_label(self) -> str:
        button = find_first(self.page, "date_range_button", timeout_ms=5_000)
        if button is None:
            return ""
        try:
            return " ".join(button.inner_text(timeout=2_000).split())
        except Exception:
            return ""

    def select_period(self, period: ResolvedPeriod) -> None:
        """Date range -> Today / Yesterday -> Apply, then confirm the date shown.

        Raises:
            DateMismatchError: The button shows another date afterwards.
        """
        self._require("date_range_button").click()
        preset = find_first(self.page, "date_preset", timeout_ms=10_000, values={"label": period.preset_label})
        if preset is None:
            self.page.keyboard.press("Escape")
            self.session.capture_failure("date-preset-missing")
            raise NavigationError(
                f"The Date range picker has no '{period.preset_label}' option "
                "(config/selectors.json 'date_preset')."
            )
        preset.click()
        apply = find_first(self.page, "date_apply_button", timeout_ms=3_000)
        if apply is not None:
            # Seen on the server (2026-11-06): the picker applied the preset and
            # closed by itself, and waiting on the vanished Apply button took the
            # full browser timeout.  The date shown is checked below either way.
            try:
                if apply.is_enabled(timeout=3_000):
                    apply.click(timeout=5_000)
            except PlaywrightError:
                logger.info("Apply button went away after choosing %s; the picker applied it", period.preset_label)
        self.page.wait_for_timeout(1_000)
        self._wait_for_idle()

        label = self.date_range_label()
        if check_date_label(label, period.report_date):
            logger.info("Date range set to %s: %r", period.preset_label, label)
        else:
            logger.warning(
                "Date range set to %s, but the button text %r shows no date to confirm %s",
                period.preset_label,
                label,
                period.report_date,
            )

    def pagination(self) -> PageRange | None:
        """The table footer, e.g. "1-200 of 463 results"."""
        return parse_range(self._body_text())

    def set_results_per_page(self, size: int) -> None:
        button = find_first(self.page, "results_per_page_button", timeout_ms=10_000)
        if button is None and self.pagination() is None:
            # Seen live 2026-11-12 (Today, 8 products): when every result fits
            # on one page Amazon hides the whole footer, this control included.
            logger.info("No table footer: every result is on one page, so there is no 'Results per page'")
            return
        if button is None:
            button = self._require("results_per_page_button")
        try:
            current = parse_per_page(button.inner_text(timeout=2_000))
        except Exception:
            current = None
        if current == size:
            logger.info("Results per page is already %d", size)
            return
        button.click()
        option = find_first(self.page, "results_per_page_option", timeout_ms=5_000, values={"n": str(size)})
        if option is None:
            self.page.keyboard.press("Escape")
            self.session.capture_failure("results-per-page-option-missing")
            raise NavigationError(
                f"'Results per page' offers no {size} option (config/selectors.json 'results_per_page_option')."
            )
        option.click()

        def shows_page_size() -> bool:
            shown = self.pagination()
            return shown is not None and (shown.total == 0 or shown.size == min(size, shown.total - shown.first + 1))

        self._wait_until(shows_page_size, f"the table to show {size} rows per page", "results-per-page-not-applied")
        self._wait_for_idle()
        logger.info("Results per page set to %d (was %s)", size, current or "unknown")

    # -- export -----------------------------------------------------------------

    def export_all(self, period: ResolvedPeriod) -> PagedExport:
        """Export every row: once from the last page, or page by page.

        Amazon's Export is cumulative: on page k it downloads rows 1 to the end
        of page k (seen live 2026-10-30: page 2 of 289 exported all 289).  So
        the table is paged to the end and exported once -- one Export instead
        of one per page, which the server kept failing on (2026-11-12: page 2's
        Export never produced a file).  If that export misses rows, Export is
        no longer cumulative and NotCumulativeExportError asks for a retry with
        ``page_by_page``.

        Page by page: as soon as one export holds every result, it alone is the
        export and the partial ones before it are discarded.
        """
        shown = self.pagination()
        if shown is None:
            if find_first(self.page, "results_per_page_button", timeout_ms=2_000) is None:
                return self._export_single_page(period)
            self.session.capture_failure("pagination-label-missing")
            raise NavigationError("Could not read the 'x-y of N results' label under the Products table")
        result = PagedExport(total=shown.total)
        if shown.total == 0:
            logger.warning("The Products page shows 0 results for %s", period.preset_label)
            return result
        if shown.first != 1:
            raise NavigationError(f"The table starts at row {shown.first}, expected 1 after changing the date")

        if not self.page_by_page:
            return self._export_from_last_page(period, shown, result)

        for number in range(1, self.settings.max_pages + 1):
            logger.info("Page %d: exporting rows %d-%d of %d", number, shown.first, shown.last, shown.total)
            exported = self.export_current_page(period, number, expected_rows=shown.last)
            result.files.append(exported)
            rows = len(read_export(exported.path))
            if rows >= shown.total:
                for partial in result.files[:-1]:
                    partial.path.unlink(missing_ok=True)
                result.files = [exported]
                logger.info("Page %d export holds all %d rows; using it alone", number, rows)
                break
            if shown.is_last:
                break
            shown = self.next_page(shown)
        else:
            raise NavigationError(
                f"Stopped after MAX_PAGES={self.settings.max_pages} pages without reaching the last one"
            )
        logger.info("Exported %d page(s) for %s (%d results)", len(result.files), period.report_date, result.total)
        return result

    def _export_single_page(self, period: ResolvedPeriod) -> PagedExport:
        """No footer at all: every result is on this one page, so its export is all of them.

        There is no "of N results" to check against, so the export's own row
        count is the total.  No rows means nothing is loaded and the date's
        existing rows are kept.
        """
        exported = self.export_current_page(period, 1)
        rows = len(read_export(exported.path))
        logger.info("No table footer: exported all %d result(s) for %s from the only page", rows, period.report_date)
        if rows == 0:
            exported.path.unlink(missing_ok=True)
            return PagedExport(total=0)
        return PagedExport(files=[exported], total=rows)

    def _export_from_last_page(self, period: ResolvedPeriod, shown: PageRange, result: PagedExport) -> PagedExport:
        number = 1
        while not shown.is_last:
            if number >= self.settings.max_pages:
                raise NavigationError(
                    f"Stopped after MAX_PAGES={self.settings.max_pages} pages without reaching the last one"
                )
            shown = self.next_page(shown)
            number += 1
        logger.info("Page %d (last): exporting rows 1-%d of %d", number, shown.last, shown.total)
        exported = self.export_current_page(period, number, expected_rows=shown.total)
        rows = len(read_export(exported.path))
        if rows < shown.total:
            exported.path.unlink(missing_ok=True)
            raise NotCumulativeExportError(
                f"The export from the last page holds {rows} of {shown.total} rows; Export is not "
                "cumulative any more, so the next attempt exports page by page."
            )
        result.files = [exported]
        logger.info("Exported all %d results for %s from page %d", rows, period.report_date, number)
        return result

    def next_page(self, current: PageRange) -> PageRange:
        button = self._require("next_page_button", timeout_ms=5_000)
        if not button.is_enabled() or (button.get_attribute("aria-disabled") or "").lower() == "true":
            self.session.capture_failure("next-page-disabled")
            raise NavigationError(f"The next-page button is disabled at rows {current.first}-{current.last}")
        button.click()
        expected_first = current.last + 1

        def moved() -> bool:
            shown = self.pagination()
            return shown is not None and shown.first == expected_first

        self._wait_until(moved, f"the table to show rows from {expected_first}", "next-page-not-loaded")
        self._wait_for_idle()
        shown = self.pagination()
        assert shown is not None
        return shown

    def export_current_page(
        self, period: ResolvedPeriod, number: int, *, expected_rows: int | None = None
    ) -> DownloadResult:
        """Click Export once and save the file it produces.

        Export may download at once, open a small menu (e.g. CSV), or open a
        dialog with its own button; each is tried in turn while waiting.

        Seen live 2026-12-14: for a large table Export shows nothing and leaves
        the button as it was while the page pulls every row from Amazon's API
        and builds the file, which takes minutes.  Clicking Export again then
        starts it over, so a second click happens only when the first one
        set off no API call at all.  The wait grows with ``expected_rows``.
        """
        control = self._require("export_button")
        if self._last_export_at is not None:
            pause = self.export_gap_s - (time.monotonic() - self._last_export_at)
            if pause > 0:
                logger.info("Waiting %.0f s before the next Export", pause)
                self.page.wait_for_timeout(pause * 1000)
        self._wait_until(
            lambda: control.is_enabled() and (control.get_attribute("aria-disabled") or "").lower() != "true",
            "the Export button to be enabled",
            "export-disabled",
        )
        captured: list[Download] = []
        popups: list[Page] = []
        #: Responses that carry the file itself (CSV / attachment), in case the
        #: page fetches the export but its own download trigger never fires.
        file_responses: list[Response] = []
        #: Amazon API calls made after the click (path only, with seconds since
        #: the click), for the progress and failure logs.
        traffic: list[str] = []
        api_calls = [0]
        clicked_at = [time.monotonic()]
        #: Browser console errors, uncaught exceptions and failed requests after the click.
        page_errors: list[str] = []

        def note_error(text: str) -> None:
            text = " ".join(str(text).split())[:300]
            if text and text not in page_errors and len(page_errors) < 20:
                page_errors.append(f"+{time.monotonic() - clicked_at[0]:5.1f}s {text}")

        def on_console(message) -> None:
            try:
                if message.type == "error":
                    note_error(f"console error: {message.text}")
            except Exception:
                pass

        def on_page_error(error) -> None:
            note_error(f"uncaught: {error}")

        def on_request_failed(request) -> None:
            try:
                note_error(f"request failed: {request.method} {safe_url(request.url)} ({request.failure})")
            except Exception:
                pass

        def on_download(download: Download) -> None:
            captured.append(download)

        def on_page(page: Page) -> None:
            popups.append(page)
            page.on("download", on_download)

        def on_response(response: Response) -> None:
            # Only cached properties here: no round trips inside an event handler.
            try:
                if response.request.resource_type not in _API_RESOURCE_TYPES:
                    return
                if urlsplit(response.url).hostname == _AMAZON_ADS_HOST:
                    api_calls[0] += 1
                    if len(traffic) < _TRAFFIC_KEPT:
                        offset = time.monotonic() - clicked_at[0]
                        traffic.append(
                            f"+{offset:5.1f}s {response.request.method} {safe_url(response.url)} -> {response.status}"
                        )
                if response.ok and _looks_like_export_file(response.url, response.headers):
                    file_responses.append(response)
            except Exception:  # never let diagnostics break the export
                pass

        context = self.session.context
        blobs_before = self._blob_seq()
        self.page.on("download", on_download)
        self.page.on("console", on_console)
        self.page.on("pageerror", on_page_error)
        self.page.on("requestfailed", on_request_failed)
        context.on("page", on_page)
        context.on("response", on_response)
        timeout_s = export_timeout_s(self.settings.download_timeout_ms, expected_rows)
        label = f"{period.period}-p{number:02d}"
        from_memory: DownloadResult | None = None
        logger.info(
            "Clicking Export on page %d; waiting up to %.0f s for the file%s",
            number,
            timeout_s,
            f" ({expected_rows} rows)" if expected_rows else "",
        )
        try:
            control.click()
            started = clicked_at[0] = time.monotonic()
            deadline = started + timeout_s
            menu_tried = confirm_tried = reclicked = noticed = False
            next_progress = 60.0
            next_blob_check = 2.0
            blobs: list[dict] = []
            blob_seen_at: float | None = None
            tried_blobs: set[int] = set()
            popup_seen_at: float | None = None
            file_seen_at: float | None = None
            while not captured and time.monotonic() < deadline:
                self.page.wait_for_timeout(250)
                elapsed = time.monotonic() - started
                if not menu_tried and elapsed > 2:
                    menu_tried = True
                    item = find_first(self.page, "export_menu_item", timeout_ms=1_500)
                    if item is not None and not captured:
                        logger.info("Export opened a menu; choosing %r", " ".join(item.inner_text().split()))
                        item.click()
                if not confirm_tried and elapsed > 5:
                    confirm_tried = True
                    confirm = find_first(self.page, "export_confirm_button", timeout_ms=1_500)
                    if confirm is not None and not captured:
                        logger.info("Export opened a dialog; confirming it")
                        confirm.click()
                if not noticed and elapsed > 10:
                    noticed = True
                    shown = self._export_notices()
                    if shown:
                        logger.info("After Export on page %d the page shows: %s", number, shown)
                if not reclicked and not popups and not file_responses and elapsed > self.reclick_after_s:
                    reclicked = True
                    if api_calls[0] or self._export_is_busy(control):
                        # The page is working on it; a second click would start over.
                        logger.info(
                            "Export on page %d is still being prepared (%d Amazon API call(s) since the click); "
                            "waiting, no second click",
                            number,
                            api_calls[0],
                        )
                    else:
                        logger.warning(
                            "Export on page %d set off nothing in %.0f s; clicking Export again",
                            number,
                            self.reclick_after_s,
                        )
                        control.click()
                if elapsed > next_progress:
                    next_progress += 60.0
                    logger.info(
                        "Still waiting for the Export file on page %d: %.0f of %.0f s, %d Amazon API call(s) so far",
                        number,
                        elapsed,
                        timeout_s,
                        api_calls[0],
                    )
                if elapsed > next_blob_check and not blobs:
                    next_blob_check = elapsed + 2.0
                    blobs = self._new_blobs(blobs_before)
                    if blobs:
                        blob_seen_at = time.monotonic()
                        logger.info(
                            "Export on page %d: the page built %d file(s) in memory (%s); waiting for its download",
                            number,
                            len(blobs),
                            ", ".join(f"{b.get('size')} bytes {b.get('type') or 'untyped'}" for b in blobs),
                        )
                if blob_seen_at is not None and time.monotonic() - blob_seen_at > 8:
                    # The page made a file but did not download it: read it back.
                    from_memory = self._first_usable_blob(blobs, tried_blobs, label, number)
                    if from_memory is not None:
                        break
                    blobs, blob_seen_at = [], None
                    blobs_before = max([blobs_before, *tried_blobs])
                if file_responses and file_seen_at is None:
                    file_seen_at = time.monotonic()
                if file_seen_at is not None and time.monotonic() - file_seen_at > 10:
                    break  # the file came over the network but no download followed
                if popups and popup_seen_at is None:
                    popup_seen_at = time.monotonic()
                if popup_seen_at is not None and time.monotonic() - popup_seen_at > 15:
                    break  # a tab opened and nothing downloaded from it
        finally:
            for event, handler in (
                ("download", on_download),
                ("console", on_console),
                ("pageerror", on_page_error),
                ("requestfailed", on_request_failed),
            ):
                self.page.remove_listener(event, handler)
            context.remove_listener("page", on_page)
            context.remove_listener("response", on_response)

        self._last_export_at = time.monotonic()
        if captured:
            return self._save_download(captured[0], label)
        if from_memory is None:
            from_memory = self._first_usable_blob(self._new_blobs(blobs_before), tried_blobs, label, number)
        if from_memory is not None:
            return from_memory
        if file_responses:
            return self._save_response(file_responses[-1], label)
        if popups:
            return self._fetch_popup(popups[0], label)

        # Nothing arrived: log what the page says, so the next fix is not a guess.
        logger.error("Export on page %d: button now %s", number, self._describe_control(control))
        shown = self._export_notices()
        logger.error("Export on page %d: visible notices/menus: %s", number, shown or "none")
        if traffic:
            logger.error(
                "Export on page %d: %d Amazon API call(s) after the click; the first %d:\n  %s",
                number,
                api_calls[0],
                len(traffic),
                "\n  ".join(traffic),
            )
        else:
            logger.error("Export on page %d: the page made no Amazon API call after the click", number)
        if page_errors:
            logger.error(
                "Export on page %d: browser errors after the click:\n  %s", number, "\n  ".join(page_errors)
            )
        else:
            logger.error("Export on page %d: no browser console error after the click", number)
        self.session.capture_failure("export-timeout")
        raise DownloadError(
            f"Clicked Export on page {number}, but no file arrived within {timeout_s * 1000:.0f} ms "
            "(config/selectors.json 'export_button' / 'export_menu_item'; see the notices logged above)."
        )

    def _export_is_busy(self, control: Locator) -> bool:
        """Whether the Export button says it is still working (disabled, busy, spinner)."""
        try:
            if not control.is_enabled():
                return True
            for attribute in ("aria-disabled", "aria-busy"):
                if (control.get_attribute(attribute) or "").lower() == "true":
                    return True
            text = " ".join(control.inner_text(timeout=1_000).split()).lower()
            if text and text != "export":
                return True  # e.g. "Exporting..." / "Preparing"
            return control.locator("[data-testid='storm-ui-icon-spinner'], [role='progressbar']").count() > 0
        except Exception:
            return False

    def _describe_control(self, control: Locator) -> str:
        try:
            text = " ".join(control.inner_text(timeout=1_000).split())
            enabled = control.is_enabled()
            busy = control.get_attribute("aria-busy") or "-"
            disabled = control.get_attribute("aria-disabled") or "-"
            return f"{text!r} (enabled={enabled}, aria-disabled={disabled}, aria-busy={busy})"
        except Exception as exc:
            return f"unreadable ({type(exc).__name__})"

    def _export_notices(self) -> str:
        """Text of visible alerts, toasts, dialogs and menus (short, de-duplicated).

        Only these UI messages are logged -- never the page body, which holds
        account data.
        """
        seen: list[str] = []
        for selector in candidates("export_notice"):
            try:
                found = self.page.locator(selector)
                for index in range(min(found.count(), 5)):
                    element = found.nth(index)
                    if not element.is_visible():
                        continue
                    text = " ".join(element.inner_text(timeout=1_000).split())[:200]
                    if text and text not in seen:
                        seen.append(text)
            except Exception:
                continue
            if len(seen) >= 6:
                break
        return " | ".join(repr(t) for t in seen)

    def _blob_seq(self) -> int:
        """How many file-like Blobs the page has made so far (see browser.EXPORT_HELPER_SCRIPT)."""
        try:
            return int(self.page.evaluate("() => window.__adflowBlobSeq || 0"))
        except Exception:
            return 0

    def _new_blobs(self, after: int) -> list[dict]:
        """Blobs made since sequence number ``after``: ``{seq, type, size}``, oldest first."""
        try:
            found = self.page.evaluate(
                "after => (window.__adflowBlobs || []).filter(b => b.seq > after)"
                ".map(b => ({seq: b.seq, type: b.type, size: b.size}))",
                after,
            )
        except Exception:
            return []
        return list(found or [])

    def _first_usable_blob(
        self, blobs: list[dict], tried: set[int], label: str, number: int
    ) -> DownloadResult | None:
        """Save the newest in-memory file that is a valid export; skip ones already tried."""
        for blob in reversed(blobs):
            if blob["seq"] in tried:
                continue
            tried.add(blob["seq"])
            try:
                return self._save_blob(blob, label)
            except (DownloadError, CSVValidationError) as exc:
                logger.warning("Export on page %d: an in-memory file is not the export: %s", number, exc)
        return None

    def _save_blob(self, blob: dict, label: str) -> DownloadResult:
        """Save a file the page built in memory (a Blob) but never downloaded."""
        try:
            encoded = self.page.evaluate(
                """async seq => {
                    const entry = (window.__adflowBlobs || []).find(b => b.seq === seq);
                    if (!entry) return null;
                    const bytes = new Uint8Array(await entry.blob.arrayBuffer());
                    let text = "";
                    for (let i = 0; i < bytes.length; i += 0x8000) {
                        text += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
                    }
                    return btoa(text);
                }""",
                blob["seq"],
            )
        except Exception as exc:
            raise DownloadError(f"Could not read the in-memory export: {exc}") from exc
        if not encoded:
            raise DownloadError("The in-memory export is gone")
        target = self.settings.download_dir / target_filename("Products.csv", label)
        target.write_bytes(base64.b64decode(encoded))
        try:
            size = validate_download(target)
        except CSVValidationError:
            target.unlink(missing_ok=True)
            raise
        logger.info("Export captured from the file the page built in memory: %s", target)
        return DownloadResult(path=target, size_bytes=size, suggested_filename="Products.csv")

    def _save_response(self, response: Response, label: str) -> DownloadResult:
        """Save an export the page fetched over the network but never downloaded."""
        try:
            body = response.body()
        except Exception as exc:
            raise DownloadError(f"Could not read the export response body: {exc}") from exc
        name = _filename_from(response.url, response.headers)
        target = self.settings.download_dir / target_filename(name, label)
        target.write_bytes(body)
        logger.info("Export captured from the network response %s: %s", safe_url(response.url), target)
        size = validate_download(target)
        return DownloadResult(path=target, size_bytes=size, suggested_filename=name)

    def _save_download(self, download: Download, label: str) -> DownloadResult:
        failure = download.failure()
        if failure:
            self.session.capture_failure("download-failed")
            raise DownloadError(f"Download failed: {failure}")
        suggested = download.suggested_filename or "Products.csv"
        target = self.settings.download_dir / target_filename(suggested, label)
        try:
            download.save_as(str(target))
        except Exception as exc:
            raise DownloadError(f"Could not save download to {target}: {exc}") from exc
        logger.info("Export captured: %s (suggested name %s)", target, suggested)
        size = validate_download(target)
        return DownloadResult(path=target, size_bytes=size, suggested_filename=suggested)

    def _fetch_popup(self, popup: Page, label: str) -> DownloadResult:
        try:
            popup.wait_for_load_state("domcontentloaded", timeout=15_000)
            url = popup.url
            response = self.session.context.request.get(url, timeout=self.settings.download_timeout_ms)
        except Exception as exc:
            raise DownloadError(f"Could not fetch the export from the opened tab: {exc}") from exc
        finally:
            try:
                popup.close()
            except Exception:
                pass
        if not response.ok:
            raise DownloadError(f"Export link returned HTTP {response.status}")
        name = safe_url(url).rsplit("/", 1)[-1].split("?", 1)[0] or "Products.csv"
        target = self.settings.download_dir / target_filename(name, label)
        target.write_bytes(response.body())
        logger.info("Export fetched from opened tab: %s", target)
        size = validate_download(target)
        return DownloadResult(path=target, size_bytes=size, suggested_filename=name)
