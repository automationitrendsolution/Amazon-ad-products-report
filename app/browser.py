"""Playwright browser lifecycle.

Uses a *persistent* Chromium context so that a human-completed sign-in --
including whatever CAPTCHA, OTP or MFA Amazon asks for -- is stored once and
reused on later headless runs.  It never automates those challenges; it
only reuses a session a person established.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import TracebackType

from playwright.sync_api import (
    BrowserContext,
    Page,
    Playwright,
    sync_playwright,
)

from urllib.parse import urlsplit

from .config import Settings
from .exceptions import NavigationError
from .logging_config import get_logger
from .timeutils import now_utc

logger = get_logger("browser")

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")

#: Runs in every page before Amazon's own code.
#:
#: 1. Hides the File System Access API (showSaveFilePicker & co.).  Seen live
#:    2026-12-14: for a large table Export fetched every row and then produced
#:    nothing -- no download, no notice, no error.  A save dialog cannot open
#:    in headless Chromium, so code that prefers it stalls; without it, web
#:    apps fall back to an ordinary <a download> that Playwright captures.
#: 2. Keeps a reference to every file-like Blob handed to URL.createObjectURL,
#:    so a file the page built but never managed to download can still be read
#:    back and saved (ProductsPage.export_current_page).
EXPORT_HELPER_SCRIPT = r"""
(() => {
  for (const name of ["showSaveFilePicker", "showOpenFilePicker", "showDirectoryPicker"]) {
    try { delete window[name]; } catch (e) {}
    try { delete Window.prototype[name]; } catch (e) {}
    try {
      if (name in window) Object.defineProperty(window, name, {value: undefined, configurable: true, writable: true});
    } catch (e) {}
  }
  try {
    if (window.__adflowBlobs) return;
    const FILE_TYPES = /^$|csv|text\/plain|tab-separated|octet-stream|spreadsheet|excel/i;
    const original = URL.createObjectURL.bind(URL);
    window.__adflowBlobs = [];
    window.__adflowBlobSeq = 0;
    URL.createObjectURL = function (obj) {
      const url = original(obj);
      try {
        if (obj instanceof Blob && obj.size >= 16 && FILE_TYPES.test(obj.type || "")) {
          window.__adflowBlobs.push({seq: ++window.__adflowBlobSeq, blob: obj, type: obj.type, size: obj.size});
          if (window.__adflowBlobs.length > 20) window.__adflowBlobs.shift();
        }
      } catch (e) {}
      return url;
    };
  } catch (e) {}
})();
"""


def safe_url(url: str) -> str:
    """Scheme, host and path only.

    Amazon's sign-in redirect carries an ``ssoResponse`` token in the query
    string; logging the raw URL would write a live credential to disk.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparseable url>"
    if not parts.scheme and not parts.netloc:
        return url.split("?", 1)[0]
    trimmed = f"{parts.scheme}://{parts.netloc}{parts.path}"
    return f"{trimmed}?<query redacted>" if parts.query else trimmed


class BrowserSession:
    """Owns the Playwright driver, the persistent context and the page.

    Always use it as a context manager -- ``__exit__`` closes the context and
    stops the driver even when the body raised, so a failed run never leaks a
    Chromium process on the server.
    """

    def __init__(self, settings: Settings, *, headless: bool | None = None) -> None:
        self.settings = settings
        self.headless = settings.headless if headless is None else headless
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self) -> BrowserSession:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc is not None:
            self.capture_failure("unhandled-error")
        self.close()

    def start(self) -> None:
        self.settings.session_dir.mkdir(parents=True, exist_ok=True)
        self.settings.download_dir.mkdir(parents=True, exist_ok=True)
        # Any client-side "today" in the Amazon UI follows the browser clock,
        # so Chromium runs in the advertiser account's timezone -- the same
        # calendar Amazon builds the report in -- never the host's.
        timezone_id = self.settings.amazon_account_timezone.key
        logger.info(
            "Launching Chromium (headless=%s, timezone=%s, session_dir=%s)",
            self.headless,
            timezone_id,
            self.settings.session_dir,
        )
        self._playwright = sync_playwright().start()
        # The full Chromium (channel "chromium") behaves like the browser a
        # person uses; Playwright's default headless shell is a cut-down build.
        channel = self.settings.browser_channel if self.headless else ""
        try:
            try:
                self._context = self._launch(timezone_id, channel)
            except Exception as exc:
                if not channel:
                    raise
                logger.warning(
                    "Could not start Chromium channel %r (%s); falling back to the headless shell. "
                    "Run 'uv run playwright install chromium' to install the full browser.",
                    channel,
                    str(exc).splitlines()[0] if str(exc) else type(exc).__name__,
                )
                channel = ""
                self._context = self._launch(timezone_id, channel)
        except Exception as exc:  # pragma: no cover - launch failures are env-specific
            self.close()
            raise NavigationError(f"Failed to launch Chromium: {exc}") from exc
        logger.info("Browser: %s", f"channel {channel!r}" if channel else "headless shell / default build")

        self._context.set_default_timeout(self.settings.browser_timeout_ms)
        self._context.set_default_navigation_timeout(self.settings.browser_timeout_ms)
        self._context.add_init_script(EXPORT_HELPER_SCRIPT)
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        logger.info("Chromium ready")

    def _launch(self, timezone_id: str, channel: str) -> BrowserContext:
        assert self._playwright is not None
        options = {"channel": channel} if channel else {}
        return self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.settings.session_dir),
            headless=self.headless,
            accept_downloads=True,
            downloads_path=str(self.settings.download_dir),
            args=list(self.settings.browser_args),
            slow_mo=self.settings.slow_mo_ms or 0,
            user_agent=self.settings.user_agent,
            viewport={
                "width": self.settings.viewport_width,
                "height": self.settings.viewport_height,
            },
            locale="en-US",
            timezone_id=timezone_id,
            **options,
        )

    def close(self) -> None:
        """Close the context and stop the driver.  Never raises."""
        if self._context is not None:
            try:
                self._context.close()
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("Error closing browser context: %s", exc)
            finally:
                self._context = None
                self._page = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("Error stopping Playwright: %s", exc)
            finally:
                self._playwright = None
        logger.debug("Browser resources released")

    # -- accessors ---------------------------------------------------------

    @property
    def page(self) -> Page:
        if self._page is None:
            raise NavigationError("Browser session is not started")
        return self._page

    @property
    def context(self) -> BrowserContext:
        if self._context is None:
            raise NavigationError("Browser session is not started")
        return self._context

    @property
    def is_started(self) -> bool:
        return self._context is not None

    # -- diagnostics -------------------------------------------------------

    def screenshot(self, label: str) -> Path | None:
        """Save a full-page screenshot.  Returns the path, or None on failure."""
        if self._page is None:
            return None
        stamp = now_utc().strftime("%Y%m%dT%H%M%SZ")
        safe = _SAFE_NAME.sub("-", label).strip("-") or "screenshot"
        path = self.settings.screenshot_dir / f"{stamp}_{safe}.png"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._page.screenshot(path=str(path), full_page=True)
            logger.info("Saved screenshot %s", path)
            return path
        except Exception as exc:  # pragma: no cover - best effort
            logger.warning("Could not capture screenshot %s: %s", label, exc)
            return None

    def capture_failure(self, label: str) -> dict[str, str]:
        """Collect a screenshot, the current URL and the page title.

        The URL is stripped of its query string and page *content* is never
        dumped: Amazon carries SSO responses and session tokens in both.
        """
        details: dict[str, str] = {}
        if self._page is None:
            return details
        try:
            details["url"] = safe_url(self._page.url)
            details["title"] = self._page.title()
        except Exception as exc:  # pragma: no cover - page may be dead
            logger.debug("Could not read page metadata: %s", exc)
        shot = self.screenshot(label)
        if shot is not None:
            details["screenshot"] = str(shot)
        if details:
            logger.error("Browser failure context (%s): %s", label, details)
        return details
