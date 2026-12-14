"""A polite headless browser (Playwright + Chromium), for stores whose product
data only appears after the page's JavaScript runs.

It follows the same rules as http.PoliteClient, through the client itself:
same user agent, robots.txt, pause between pages, and stop list (a site that
answers 401/403/429 gets nothing more this run). On top of that it only lets
the page talk to the hosts it is given, and never downloads images, fonts,
media or stylesheets: only the HTML, the scripts and the data calls.

Playwright is imported only when a browser is opened, so the rest of the
project (and the tests) do not need it installed.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from .http import BlockedError, FetchError, PoliteClient

log = logging.getLogger(__name__)

SKIPPED_RESOURCES = {"image", "media", "font", "stylesheet"}
# After a data call answers 404, wait this long for a late success (a retry, or
# the real product's call arriving after a related product's 404) before
# concluding the product is not sold in this market.
NOT_FOUND_GRACE_SECONDS = 2.0
INSTALL_HINT = ("Playwright is needed for this store: "
                ".venv\\Scripts\\python -m pip install playwright, then "
                ".venv\\Scripts\\python -m playwright install chromium")


class PageGoneError(FetchError):
    """The page answered 404/410: the product no longer exists."""


class ProductNotFoundError(FetchError):
    """A data call answered 404/410: the product is not sold in this market.

    The page itself loaded (HTTP 200), but the call its JavaScript makes for
    the product's prices and sizes answered "not found". The store serves the
    page in every market but only the data for the markets it sells to.
    """


@dataclass(frozen=True)
class RenderedPage:
    url: str                                   # final URL, after redirects
    html: str                                  # the page after its scripts ran
    captured: list[Any] = field(default_factory=list)   # JSON bodies of the data calls asked for


class PoliteBrowser:
    """Use as a context manager: `with PoliteBrowser(client, hosts) as b: b.render(...)`."""

    def __init__(self, client: PoliteClient, allowed_hosts: Iterable[str],
                 headless: bool = True, seed_robots: bool = False) -> None:
        self.client = client
        self.allowed_hosts = frozenset(allowed_hosts)
        self.headless = headless
        # When the plain client is blocked even from robots.txt (e.g. a WAF that
        # 429s anything that is not a browser): read each host's robots.txt
        # through the browser and hand the rules to the client, instead of
        # letting the client fetch them (which would fail and disallow the site).
        self.seed_robots = seed_robots
        self.timeout_ms = client.settings.timeout_seconds * 1000
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None
        self._seeding = False
        self._responses: list[Any] = []
        self._capture: re.Pattern[str] | None = None

    def __enter__(self) -> PoliteBrowser:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise FetchError(INSTALL_HINT) from exc
        # Read every host's robots.txt now, through the client, so the checks
        # made while a page loads never have to fetch anything. When the client
        # is blocked from robots.txt, this is done through the browser below.
        if not self.seed_robots:
            for host in sorted(self.allowed_hosts):
                self.client.allowed(f"https://{host}/")
        self._playwright = sync_playwright().start()
        try:
            self._browser = self._playwright.chromium.launch(headless=self.headless)
        except Exception as exc:
            self._playwright.stop()
            raise FetchError(f"could not start Chromium ({exc}). {INSTALL_HINT}") from exc
        self._context = self._browser.new_context(
            user_agent=self.client.settings.user_agent,
            locale="pt-PT",
            extra_http_headers={"Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8"},
        )
        self._context.route("**/*", self._route)
        self._page = self._context.new_page()
        self._page.set_default_timeout(self.timeout_ms)
        self._page.on("response", self._on_response)
        if self.seed_robots:
            self._seed_robots()
        return self

    def __exit__(self, *exc_info: object) -> None:
        try:
            if self._browser is not None:
                self._browser.close()
        finally:
            if self._playwright is not None:
                self._playwright.stop()
            self._browser = self._playwright = self._page = self._context = None

    def render(self, url: str, capture: re.Pattern[str]) -> RenderedPage:
        """Load `url` and wait until a data call whose path matches `capture` has answered.

        Returns the page as it stands then, plus the JSON of every matching call.
        """
        if self._page is None:
            raise RuntimeError("PoliteBrowser used outside its 'with' block")
        from playwright.sync_api import Error as PlaywrightError

        host = self.client.check(url)          # stopped site or robots.txt: BlockedError
        self.client.wait_turn(host)
        self._responses = []
        self._capture = capture
        try:
            response = self._page.goto(url, wait_until="domcontentloaded")
            self.client.mark_request(host)
            if response is None:
                raise FetchError(f"{url}: no response")
            self._check_status(host, url, response.status)
            captured = self._collect(url, PlaywrightError)
            return RenderedPage(url=self._page.url, html=self._page.content(), captured=captured)
        except PlaywrightError as exc:
            self.client.mark_request(host)
            raise FetchError(f"{url}: browser error: {str(exc).splitlines()[0]}") from exc
        finally:
            self._capture = None

    def load(self, url: str) -> RenderedPage:
        """Load `url` and return it once its DOM is in place, waiting for no data call.

        For stores whose product data is already in the HTML the server sends:
        the browser is used only to get past a bot check that turns a plain HTTP
        client away (e.g. a Cloudflare 429), and to run whatever the page needs
        to render. No data call is captured, so `captured` comes back empty.
        """
        if self._page is None:
            raise RuntimeError("PoliteBrowser used outside its 'with' block")
        from playwright.sync_api import Error as PlaywrightError

        host = self.client.check(url)          # stopped site or robots.txt: BlockedError
        self.client.wait_turn(host)
        self._responses = []
        self._capture = None
        try:
            response = self._page.goto(url, wait_until="domcontentloaded")
            self.client.mark_request(host)
            if response is None:
                raise FetchError(f"{url}: no response")
            self._check_status(host, url, response.status)
            return RenderedPage(url=self._page.url, html=self._page.content(), captured=[])
        except PlaywrightError as exc:
            self.client.mark_request(host)
            raise FetchError(f"{url}: browser error: {str(exc).splitlines()[0]}") from exc

    def fetch(self, url: str) -> bytes:
        """Fetch a URL's raw bytes through the browser context.

        The request carries the context's cookies, so a WAF that turned the
        plain client away (e.g. a Cloudflare 429) lets it through once a page
        has been loaded. For things that are not pages, such as a gzipped
        sitemap. Robots.txt and the pause/stop list are honoured through the
        client, exactly as a page load is.
        """
        if self._context is None:
            raise RuntimeError("PoliteBrowser used outside its 'with' block")
        from playwright.sync_api import Error as PlaywrightError

        host = self.client.check(url)          # stopped site or robots.txt: BlockedError
        self.client.wait_turn(host)
        try:
            response = self._context.request.get(url, timeout=self.timeout_ms)
        except PlaywrightError as exc:
            self.client.mark_request(host)
            raise FetchError(f"{url}: browser fetch error: {str(exc).splitlines()[0]}") from exc
        self.client.mark_request(host)
        self._check_status(host, url, response.status)
        return response.body()

    # -- internals --------------------------------------------------------

    def _seed_robots(self) -> None:
        """Read each allowed host's robots.txt through the browser and hand the
        rules to the client. This also warms the context's cookies for every
        host, so a later `fetch` or page load passes the bot check."""
        for host in sorted(self.allowed_hosts):
            origin = f"https://{host}"
            robots_url = f"{origin}/robots.txt"
            self._seeding = True
            try:
                response = self._page.goto(robots_url, wait_until="domcontentloaded")
            except Exception as exc:
                raise FetchError(f"{robots_url}: could not read robots.txt through the browser "
                                 f"({str(exc).splitlines()[0]})") from exc
            finally:
                self._seeding = False
            if response is None:
                raise FetchError(f"{robots_url}: no response")
            status = response.status
            if status in (401, 403):
                raise self.client.refuse(host, f"{robots_url} answered {status}: access refused")
            text = response.text() if status < 400 else ""   # 4xx: no robots.txt → allow all
            self.client.seed_robots(origin, text)

    def _route(self, route: Any) -> None:
        request = route.request
        parts = urlsplit(request.url)
        if (parts.scheme != "https" or parts.netloc not in self.allowed_hosts
                or request.resource_type in SKIPPED_RESOURCES):
            route.abort()
            return
        # While seeding we are fetching robots.txt itself (exempt from robots,
        # and the rules are not known yet): let allowed-host requests through
        # without a client check, which would otherwise try to fetch robots.txt.
        if not self._seeding:
            try:
                self.client.check(request.url)
            except BlockedError:
                route.abort()
                return
        route.continue_()

    def _on_response(self, response: Any) -> None:
        if self._capture is not None and self._capture.search(urlsplit(response.url).path):
            self._responses.append(response)

    def _check_status(self, host: str, url: str, status: int) -> None:
        if status in (401, 403):
            raise self.client.refuse(host, f"{url} answered {status}: access refused")
        if status == 429:
            raise self.client.refuse(host, f"{url} answered HTTP 429: rate limited")
        if status in (404, 410):
            raise PageGoneError(f"{url} answered HTTP {status}")
        if status >= 400:
            raise FetchError(f"{url} answered HTTP {status}")

    def _collect(self, url: str, playwright_error: type[Exception]) -> list[Any]:
        """Wait until at least one matching data call has answered; return their JSON.

        A late answer to the previous page may land here with its body already
        thrown away by the browser: it is skipped (the caller picks the answer
        that belongs to this page anyway).
        """
        deadline = time.monotonic() + self.timeout_ms / 1000
        bodies: list[Any] = []
        read = 0
        not_found_deadline: float | None = None
        while True:
            while read < len(self._responses):
                response = self._responses[read]
                read += 1
                if response.status in (401, 403, 429):
                    api_host = urlsplit(response.url).netloc
                    raise self.client.refuse(api_host, f"{response.url} answered {response.status}: access refused")
                if response.status in (404, 410):
                    # The product's own data call said "not found": the store does not
                    # sell it in this market. Allow a short grace for a late success
                    # (a retry), then give up without waiting out the whole timeout.
                    if not_found_deadline is None:
                        not_found_deadline = time.monotonic() + NOT_FOUND_GRACE_SECONDS
                    continue
                if not response.ok:
                    continue
                try:
                    text = response.text()
                except playwright_error:
                    continue
                bodies.append(self._json(text, response.url, url))
            if bodies:
                return bodies
            now = time.monotonic()
            if not_found_deadline is not None and now > not_found_deadline:
                raise ProductNotFoundError(f"{url}: the product's data call answered 404 (not sold in this market)")
            if now > deadline:
                raise FetchError(f"{url}: the page never loaded its product data")
            self._page.wait_for_timeout(200)     # lets Playwright deliver events meanwhile

    @staticmethod
    def _json(text: str, call_url: str, url: str) -> Any:
        try:
            # Decimal, never float: prices must stay exact.
            return json.loads(text, parse_float=Decimal)
        except ValueError as exc:
            raise FetchError(f"{url}: data call {call_url} did not return JSON") from exc
