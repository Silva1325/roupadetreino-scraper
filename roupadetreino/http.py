"""A deliberately polite HTTP client.

- one request at a time, with a minimum pause (plus random jitter) per site;
- honours robots.txt, including Crawl-delay;
- retries 5xx and network errors with exponential backoff;
- 429 ("too many requests"): waits once as asked (Retry-After), and if the
  site still answers 429, stops that site for the rest of the run;
- stops immediately on 401/403 instead of insisting (insisting is what gets
  an IP blocked for longer); a stopped site gets no more requests this run;
- certificate verification is always on.

One client is used by one thread. To scrape several stores at once, give each
its own client with fork(): forks share only the cancel switch, so Ctrl+C
(cancel()) stops all of them at their next request or pause.
"""

from __future__ import annotations

import email.utils
import logging
import dataclasses
import random
import threading
import time
from collections.abc import Callable
from datetime import UTC
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

import requests

from .config import HttpSettings
from .robots import RobotsRules

log = logging.getLogger(__name__)

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class FetchError(Exception):
    """A request failed and should not be retried further."""


class BlockedError(FetchError):
    """The site refused access (401/403 or robots.txt). Stop that source."""


class GoneError(FetchError):
    """The page answered 404/410: it no longer exists (e.g. a stale sitemap entry).

    A FetchError, so scrapers that do not care count it as an ordinary failure;
    sitemap-based scrapers can catch it on its own and treat it as "gone"
    instead, so a removed product does not count against the failure budget.
    """


class CancelledError(FetchError):
    """The run was cancelled (e.g. Ctrl+C) while this client was working."""


class PoliteClient:
    def __init__(
        self,
        settings: HttpSettings,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        jitter: Callable[[float, float], float] = random.uniform,
        wall_clock: Callable[[], float] = time.time,
        cancelled: threading.Event | None = None,
    ) -> None:
        self.settings = settings
        self._cancelled = cancelled or threading.Event()
        self.session = session or requests.Session()
        self.session.headers.update({
            "User-Agent": settings.user_agent,
            "Accept": "application/json, text/html;q=0.9, */*;q=0.5",
            "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
        })
        self._sleep = sleep
        self._clock = clock
        self._jitter = jitter
        self._wall_clock = wall_clock
        self._last_request: dict[str, float] = {}
        self._robots: dict[str, RobotsRules] = {}
        self._crawl_delay: dict[str, float] = {}   # host -> seconds asked by robots.txt
        self._stopped: dict[str, str] = {}         # host -> why it gets no more requests this run

    # -- public API -------------------------------------------------------

    def fork(self, min_delay_seconds: float | None = None,
             jitter_seconds: float | None = None) -> PoliteClient:
        """A new client for another thread: same settings (or a store's own pause),
        own session and state, shared cancel switch."""
        pace = {k: v for k, v in (("min_delay_seconds", min_delay_seconds),
                                  ("jitter_seconds", jitter_seconds)) if v is not None}
        settings = dataclasses.replace(self.settings, **pace) if pace else self.settings
        return PoliteClient(settings, sleep=self._sleep, clock=self._clock, jitter=self._jitter,
                            wall_clock=self._wall_clock, cancelled=self._cancelled)

    def cancel(self) -> None:
        """Make this client and its forks refuse any further request."""
        self._cancelled.set()

    def _check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise CancelledError("run cancelled")

    def get(self, url: str, params: dict[str, Any] | None = None) -> requests.Response:
        self.check(url)
        return self._get_with_retries(url, params)

    # Hooks for the headless browser (browser.py), so a page it loads follows
    # the same rules as a plain request: same robots.txt, pace and stop list.

    def check(self, url: str) -> str:
        """Raise BlockedError if `url` may not be requested now; return its host."""
        self._check_cancelled()
        host = urlsplit(url).netloc
        if host in self._stopped:
            raise BlockedError(f"{host}: no more requests this run ({self._stopped[host]})")
        if self.settings.respect_robots_txt and not self.allowed(url):
            raise BlockedError(f"robots.txt disallows {url}")
        crawl_delay = self._crawl_delay.get(host, 0.0)
        if crawl_delay > self.settings.max_backoff_seconds:
            raise self._stop(host, f"robots.txt asks for {crawl_delay:.0f}s between requests, above the limit")
        return host

    def wait_turn(self, host: str) -> None:
        """Wait the pause this site is owed since the last request to it."""
        self._wait_turn(host)

    def mark_request(self, host: str) -> None:
        """Record that a request to `host` was just made (starts its pause)."""
        self._last_request[host] = self._clock()

    def refuse(self, host: str, reason: str) -> BlockedError:
        """Stop `host` for the rest of the run; returns the error to raise."""
        return self._stop(host, reason)

    def seed_robots(self, origin: str, text: str) -> None:
        """Record robots.txt rules for an origin from text read elsewhere.

        For a site whose bot protection turns this client away even from
        robots.txt (so `_load_robots` would give up and disallow everything):
        the caller reads robots.txt through the headless browser and hands the
        text here. After this, `allowed`/`check` use these rules for the origin
        and never fetch robots.txt themselves.
        """
        rules = RobotsRules.parse(text)
        self._robots[origin] = rules
        delay = rules.crawl_delay(self.settings.user_agent)
        if delay:
            self._crawl_delay[urlsplit(origin).netloc] = delay

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        response = self.get(url, params)
        try:
            # Decimal, never float: prices must stay exact.
            return response.json(parse_float=Decimal)
        except ValueError as exc:
            raise FetchError(f"response from {url} is not valid JSON") from exc

    def get_text(self, url: str, params: dict[str, Any] | None = None) -> tuple[str, str]:
        """The page as text, and its final URL (after redirects).

        Decoded with the charset the server declares, or UTF-8 when it declares
        none: requests would otherwise guess ISO-8859-1 and garble accents.
        """
        response = self.get(url, params)
        declared = "charset=" in response.headers.get("Content-Type", "").lower()
        encoding = response.encoding if declared and response.encoding else "utf-8"
        try:
            return response.content.decode(encoding, errors="replace"), response.url
        except LookupError as exc:
            raise FetchError(f"{url}: unknown charset {encoding!r}") from exc

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        parser = self._robots.get(origin)
        if parser is None:
            parser = self._load_robots(origin)
            self._robots[origin] = parser
        return parser.can_fetch(self.settings.user_agent, url)

    # -- internals --------------------------------------------------------

    def _load_robots(self, origin: str) -> RobotsRules:
        robots_url = f"{origin}/robots.txt"
        try:
            response = self._get_with_retries(robots_url, None, raise_for_status=False)
        except FetchError as exc:
            # Refused (401/403) or unreadable robots.txt: be conservative and stop.
            log.warning("could not read %s (%s); treating site as disallowed", robots_url, exc)
            return RobotsRules(disallow_all=True)
        if 400 <= response.status_code < 500:
            return RobotsRules(allow_all=True)     # no robots.txt: everything allowed
        parser = RobotsRules.parse(response.content.decode("utf-8", errors="replace"))
        delay = parser.crawl_delay(self.settings.user_agent)
        if delay:
            self._crawl_delay[urlsplit(origin).netloc] = delay
        return parser

    def _wait_turn(self, host: str) -> None:
        last = self._last_request.get(host)
        if last is None:
            return
        base = max(self.settings.min_delay_seconds, self._crawl_delay.get(host, 0.0))
        delay = base + self._jitter(0.0, self.settings.jitter_seconds)
        elapsed = self._clock() - last
        if elapsed < delay:
            self._sleep(delay - elapsed)
        self._check_cancelled()

    def _get_with_retries(
        self,
        url: str,
        params: dict[str, Any] | None,
        raise_for_status: bool = True,
    ) -> requests.Response:
        host = urlsplit(url).netloc
        attempts = self.settings.max_retries + 1
        rate_limited = False
        for attempt in range(attempts):
            self._wait_turn(host)
            try:
                response = self.session.get(url, params=params, timeout=self.settings.timeout_seconds)
            except requests.RequestException as exc:
                self._last_request[host] = self._clock()
                if attempt + 1 >= attempts:
                    raise FetchError(f"network error for {url}: {exc}") from exc
                self._backoff(attempt, None, url, f"network error: {exc}")
                continue
            self._last_request[host] = self._clock()

            status = response.status_code
            if status < 400:
                return response
            if status in (401, 403):
                raise self._stop(host, f"{url} answered {status}: access refused")
            if status == 429:
                # Insisting on a site that says "too many requests" only makes it worse:
                # wait once as asked, then give up on that site for this run.
                if rate_limited or attempt + 1 >= attempts:
                    raise self._stop(host, f"{url} answered HTTP 429 again after waiting: rate limited")
                rate_limited = True
                try:
                    self._backoff(attempt, response.headers.get("Retry-After"), url, "HTTP 429")
                except FetchError as exc:
                    raise self._stop(host, str(exc)) from None
                continue
            if status in RETRYABLE_STATUS and attempt + 1 < attempts:
                self._backoff(attempt, response.headers.get("Retry-After"), url, f"HTTP {status}")
                continue
            if not raise_for_status and status < 500:
                return response
            if status in (404, 410):
                raise GoneError(f"{url} answered HTTP {status}")
            raise FetchError(f"{url} answered HTTP {status}")
        raise FetchError(f"giving up on {url}")  # pragma: no cover (loop always returns/raises)

    def _stop(self, host: str, reason: str) -> BlockedError:
        """Send no more requests to this host for the rest of the run."""
        self._stopped[host] = reason
        return BlockedError(f"{reason}; stopping this site for this run")

    def _retry_after_seconds(self, value: str) -> float | None:
        """Retry-After is either a number of seconds or an HTTP date."""
        try:
            return float(value)
        except ValueError:
            pass
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, when.timestamp() - self._wall_clock())

    def _backoff(self, attempt: int, retry_after: str | None, url: str, reason: str) -> None:
        wait = self.settings.backoff_base_seconds * (2 ** attempt)
        asked = self._retry_after_seconds(retry_after) if retry_after is not None else None
        if asked is not None and asked > wait:
            wait = asked
        if wait > self.settings.max_backoff_seconds:
            raise FetchError(f"{url}: asked to wait {wait:.0f}s ({reason}), above the limit; stopping")
        log.info("%s on %s; waiting %.0fs before retrying", reason, url, wait)
        self._sleep(wait)
        self._check_cancelled()
