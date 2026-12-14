"""Scraper for Prozis — one product page at a time, through the browser.

Prozis sits behind Cloudflare, which turns away anything that is not a real
browser (HTTP 429), robots.txt and the sitemap included. robots.txt itself
allows the product pages — it only blocks checkout, account, search and a few
AJAX endpoints — so a headless browser (browser.py) reads them fine. Unlike the
other scrapers, this one cannot use the plain HTTP client at all: it opens the
browser with seed_robots=True, which reads robots.txt through the browser and
hands the rules to the client.

Prozis is mostly supplements, so instead of rendering the whole product sitemap
and throwing the supplements away, this scraper collects only the clothing URLs
from the vestuário category listings: each listing page embeds its products as
JSON (escaped "url" fields), fetched raw through the browser (no render), and
then renders those product pages. If a listing cannot be read (robots, a layout
change) it falls back to the full product sitemap — the category filter
(include_categories: ["Vestuário"] in config.yaml), read from each page's
schema.org breadcrumb, keeps the clothing either way. The page states name, price, currency, availability
and a "was" price (a StrikethroughPrice) in JSON-LD. One page is one colour of a
product, and the JSON-LD carries a single offer, so each page becomes one
variant; per-size stock is not in the public data.
"""

from __future__ import annotations

import gzip
import html
import json
import logging
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from ..browser import PageGoneError, PoliteBrowser, RenderedPage
from ..classify import infer_gender
from ..http import BlockedError, FetchError, PoliteClient
from ..models import FetchResult, ScrapedImage, ScrapedProduct, ScrapedVariant
from ..money import to_cents

log = logging.getLogger(__name__)

PRODUCT_SITEMAP = "/sitemap_products.gz"
# The clothing categories (their breadcrumb starts "Vestuário"). Each lists its
# products under "/<category>/list" or, for some, the bare "/<category>" path;
# the crawler tries "/list" first and falls back to the bare path.
CLOTHING_CATEGORIES = ("vestuario-feminino", "vestuario-masculino")
MAX_LIST_PAGES = 80                           # safety cap (48 products a page)
IN_STOCK = {"InStock", "LimitedAvailability", "OnlineOnly", "PreOrder", "BackOrder"}

_LD_JSON = re.compile(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I)
_LOC = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.S | re.I)
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_CDATA_OPEN = re.compile(r"^\s*(?:/\*\s*)?<!\[CDATA\[(?:\s*\*/)?")
_CDATA_CLOSE = re.compile(r"(?:/\*\s*)?\]\]>(?:\s*\*/)?\s*$")
_HOME = {"home", "início", "inicio", "homepage"}


class PageSource(Protocol):
    def load(self, url: str) -> RenderedPage: ...
    def fetch(self, url: str) -> bytes: ...


BrowserFactory = Callable[..., AbstractContextManager[PageSource]]


class ProzisScraper:
    def __init__(
        self,
        source: str,
        base_url: str,
        currency: str,
        max_products: int = 6000,
        max_failure_ratio: float = 0.05,
        categories: tuple[str, ...] = CLOTHING_CATEGORIES,
        min_clothing: int = 50,
        browser_factory: BrowserFactory = PoliteBrowser,
    ) -> None:
        self.source = source
        self.base_url = base_url.rstrip("/")
        parts = urlsplit(self.base_url)
        self.host = parts.netloc                                  # www.prozis.com
        self.country_path = parts.path.rstrip("/")                # e.g. /pt/pt
        apex = parts.netloc[4:] if parts.netloc.startswith("www.") else parts.netloc
        self.sitemap_url = f"https://{apex}{self.country_path}{PRODUCT_SITEMAP}"
        self.hosts = frozenset({self.host, apex})
        self.currency = currency
        self.max_products = max_products
        self.max_failure_ratio = max_failure_ratio
        self.categories = tuple(categories)
        self.min_clothing = min_clothing     # below this, the crawl is treated as broken
        self._list_re = re.compile(re.escape(self.country_path) + r"/prozis/[a-z0-9-]+", re.I)
        self.browser_factory = browser_factory

    # -- collection -------------------------------------------------------

    def fetch(self, client: PoliteClient) -> FetchResult:
        result = FetchResult()
        seen: set[str] = set()
        attempted = failures = 0

        def fail(note: str) -> None:
            nonlocal failures
            failures += 1
            result.skipped.append(note)
            log.warning("%s: skipped %s", self.source, note)

        with self.browser_factory(client, self.hosts, seed_robots=True) as browser:
            urls = self.product_urls(browser, client)
            if not urls:
                raise FetchError(f"{self.source}: found no product page to render")
            if len(urls) > self.max_products:
                raise FetchError(f"{self.source}: found {len(urls)} products, above "
                                 f"max_products ({self.max_products})")
            log.info("%s: %d product pages to render", self.source, len(urls))

            for number, url in enumerate(urls, start=1):
                if not client.allowed(url):
                    result.skipped.append(f"{url}: robots.txt disallows it")
                    continue
                attempted += 1
                try:
                    page = browser.load(url)
                    product = parse_page(page.html, page.url, self.source)
                except BlockedError:
                    raise                 # the site refused us: stop this store, save nothing
                except PageGoneError as exc:
                    result.skipped.append(f"{url}: gone ({exc})")   # stale listing entry, not a failure
                    attempted -= 1
                except (FetchError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
                    fail(f"{url}: {exc}")
                else:
                    if product.external_id not in seen:
                        seen.add(product.external_id)
                        result.products.append(product)
                if number % 100 == 0:
                    log.info("%s: %d/%d pages rendered", self.source, number, len(urls))
                if failures >= 25 and failures * 2 > attempted:
                    raise FetchError(f"{self.source}: {failures} of the first {attempted} pages failed; "
                                     "the site has probably changed")

        allowed = max(10, int(attempted * self.max_failure_ratio))
        if failures > allowed:
            raise FetchError(f"{self.source}: {failures} of {attempted} product pages failed "
                             f"(more than {allowed}); nothing saved")
        wrong = sorted({v.currency for p in result.products for v in p.variants} - {self.currency})
        if wrong:
            raise FetchError(f"{self.source}: pages state prices in {', '.join(wrong)}, "
                             f"config says {self.currency}; nothing saved")
        return result

    def product_urls(self, browser: PageSource, client: PoliteClient) -> list[str]:
        """Clothing product URLs, from the vestuário category listings.

        Each category lists its products under "/<category>/list" or the bare
        "/<category>" path; both embed the products as JSON. If the listings give
        too few URLs (robots, a layout change) we fall back to the full product
        sitemap, and the category filter keeps the clothing either way.
        """
        found: dict[str, None] = {}
        for category in self.categories:
            base = f"https://{self.host}{self.country_path}/{category}"
            for template in (f"{base}/list", base):   # women list at /list, men at the bare path
                if self._crawl_listing(browser, client, template, found):
                    break
        if len(found) >= self.min_clothing:
            return list(found)
        log.warning("%s: the clothing listings gave only %d URLs; falling back to the sitemap",
                    self.source, len(found))
        return self._sitemap_urls(browser)

    def _crawl_listing(self, browser: PageSource, client: PoliteClient,
                       template: str, found: dict[str, None]) -> bool:
        """Page through one listing, adding its product URLs to `found`.

        Returns whether it found any (so the caller can try the next template).
        """
        added = False
        for page in range(1, MAX_LIST_PAGES + 1):
            url = f"{template}?page={page}"
            if not client.allowed(url):
                break                      # robots disallows the listing: caller falls back
            try:
                raw = browser.fetch(url)
            except PageGoneError:
                break                      # e.g. "/list" is a 404 for this category
            new = False
            for product_url in self._listing_urls(raw):
                if product_url not in found:
                    found[product_url] = None
                    new = added = True
            if not new:
                break                      # past the last page (empty) or all repeats
        return added

    def _listing_urls(self, raw: bytes) -> list[str]:
        """Product URLs embedded in a listing page's JSON (slashes are escaped there)."""
        text = raw.decode("utf-8", "replace").replace("\\/", "/")
        return [f"https://{self.host}{path}" for path in dict.fromkeys(self._list_re.findall(text))]

    def _sitemap_urls(self, browser: PageSource) -> list[str]:
        """Fallback: every product URL from the gzipped product sitemap."""
        raw = browser.fetch(self.sitemap_url)
        try:
            xml = gzip.decompress(raw).decode("utf-8", "replace")
        except (OSError, EOFError):
            xml = raw.decode("utf-8", "replace")      # served already decompressed
        prefix = self.country_path + "/"
        urls: dict[str, None] = {}
        for raw_loc in _LOC.findall(xml):
            loc = html.unescape(raw_loc.strip())
            parts = urlsplit(loc)
            if parts.scheme == "https" and parts.netloc == self.host and parts.path.startswith(prefix):
                urls[_clean(loc)] = None
        return list(urls)


# -- one page ---------------------------------------------------------------

def parse_page(page: str, page_url: str, source: str) -> ScrapedProduct:
    """The product on one page, from its schema.org JSON-LD (product + breadcrumb)."""
    nodes = _ld_nodes(page)
    product = next((n for n in nodes if _is_type(n, "Product")), None)
    if product is None:
        raise ValueError("no schema.org product data on the page")
    name = _text(product.get("name"))
    if not name:
        raise ValueError("product has no name")
    external_id = (_text(product.get("sku")) or _text(product.get("mpn"))
                   or _text(product.get("productID")) or _slug(page_url))
    if not external_id:
        raise ValueError("product has no ID")

    offer = _primary_offer(product.get("offers"))
    if offer is None:
        raise ValueError(f"product {external_id} has no offer")
    currency = _text(offer.get("priceCurrency"))
    if not _CURRENCY.match(currency):
        raise ValueError(f"product {external_id}: no valid currency")
    amount = offer.get("price")
    if amount is None:
        raise ValueError(f"product {external_id}: offer has no price")
    price = to_cents(amount)
    compare_at = _strikethrough(offer, price)
    availability = _text(offer.get("availability")).rsplit("/", 1)[-1]

    breadcrumb = next((n for n in nodes if _is_type(n, "BreadcrumbList")), None)
    category = _category(breadcrumb) or None
    variant = ScrapedVariant(
        external_id=external_id,
        price_cents=price,
        currency=currency,
        in_stock=availability in IN_STOCK,
        size=None,
        colour=_text(product.get("color")) or None,
        compare_at_cents=compare_at,
    )
    return ScrapedProduct(
        source=source,
        external_id=external_id,
        name=name,
        url=_clean(page_url),
        category=category,
        variants=(variant,),
        images=tuple(_images(product.get("image"))),
        gender=infer_gender(category, (), name),
    )


def _primary_offer(offers: Any) -> dict[str, Any] | None:
    """The offer that carries the price (an Offer, or the first inside an AggregateOffer)."""
    for offer in (offers if isinstance(offers, list) else [offers]):
        if not isinstance(offer, dict):
            continue
        if isinstance(offer.get("offers"), (list, dict)):       # AggregateOffer wraps the real offers
            inner = _primary_offer(offer["offers"])
            if inner is not None:
                return inner
        if offer.get("price") is not None:
            return offer
    return None


def _strikethrough(offer: dict[str, Any], price: int) -> int | None:
    """The "was" price, in cents, from the offer's priceSpecification, if above the price now."""
    specs = offer.get("priceSpecification")
    best: int | None = None
    for spec in (specs if isinstance(specs, list) else [specs]):
        if not isinstance(spec, dict) or spec.get("price") is None:
            continue
        try:
            cents = to_cents(spec["price"])
        except (ValueError, TypeError):
            continue
        if cents <= price:
            continue
        if "strikethrough" in _text(spec.get("priceType")).lower():
            return cents
        if best is None or cents > best:
            best = cents
    return best


def _category(breadcrumb: dict[str, Any] | None) -> str:
    """The breadcrumb trail as "A:B:C", dropping a leading Home and the product itself."""
    if not breadcrumb:
        return ""
    elements = breadcrumb.get("itemListElement")
    if not isinstance(elements, list):
        return ""

    def position(element: Any) -> int:
        pos = element.get("position") if isinstance(element, dict) else None
        return pos if isinstance(pos, int) else 0

    names: list[str] = []
    for element in sorted((e for e in elements if isinstance(e, dict)), key=position):
        item = element.get("item")
        name = _text(item.get("name")) if isinstance(item, dict) else ""
        name = name or _text(element.get("name"))
        if name:
            names.append(name)
    if names and names[0].lower() in _HOME:
        names = names[1:]
    if names:
        names = names[:-1]            # the last crumb is the product itself
    return ":".join(names)


def _images(value: Any) -> list[ScrapedImage]:
    out: list[ScrapedImage] = []
    seen: set[str] = set()
    for item in (value if isinstance(value, list) else [value]):
        src = item.get("url") if isinstance(item, dict) else item     # ImageObject or plain URL
        if not isinstance(src, str):
            continue
        if src.startswith("//"):
            src = "https:" + src
        if not src.startswith("https://"):
            continue
        parts = urlsplit(src)
        clean = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        if clean not in seen:
            seen.add(clean)
            out.append(ScrapedImage(url=clean, position=len(out) + 1))
    return out


# -- reading the JSON-LD ----------------------------------------------------

def _ld_nodes(page: str) -> list[dict[str, Any]]:
    """Every schema.org node on the page, @graph lists flattened.

    Prozis wraps each JSON-LD block in a /*<![CDATA[*/ ... /*]]>*/ comment,
    which is stripped before parsing.
    """
    nodes: list[dict[str, Any]] = []
    for block in _LD_JSON.findall(page):
        try:
            data = json.loads(_strip_cdata(block), parse_float=Decimal)
        except ValueError:
            continue                  # one broken block must not hide the others
        if isinstance(data, dict):
            graph = data.get("@graph")
            items = graph if isinstance(graph, list) else [data]
        elif isinstance(data, list):
            items = data
        else:
            items = []
        nodes.extend(item for item in items if isinstance(item, dict))
    return nodes


def _strip_cdata(block: str) -> str:
    return _CDATA_CLOSE.sub("", _CDATA_OPEN.sub("", block.strip())).strip()


def _is_type(node: dict[str, Any], wanted: str) -> bool:
    types = node.get("@type")
    return wanted in types if isinstance(types, list) else types == wanted


def _text(value: Any) -> str:
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(value).split())


def _slug(url: str) -> str:
    path = urlsplit(url).path.rstrip("/")
    return path.rsplit("/", 1)[-1] if "/" in path else ""


def _clean(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
