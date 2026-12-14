"""Scraper for a Shopify store read one product page at a time.

Some Shopify stores answer the handy /products.json endpoint with 429 or 403
(YoungLA does: Cloudflare rate-limits it), and turn a plain HTTP client away
from the product pages too (eu.youngla.com answers them with 429). Yet every
product page is public and robots.txt says the product HTML is crawlable, so a
real browser loads them fine. This scraper reads the sitemap through the HTTP
client, then opens one page per product (each colour is a page of its own) in a
headless browser (browser.py) and takes the data the page already carries.

Each page embeds the store's own variants JSON (the theme's `var Variants`
array: every size/colour with its id, price, "was" price and in-stock flag),
and a schema.org block (JSON-LD) that states the product's name, category and
the currency. The variants give the per-size detail; the JSON-LD gives the
currency the page is priced in, which must match config or nothing is saved.
A store whose pages carry no `var Variants` array is read from the JSON-LD
offers instead (one offer per variant), without a "was" price.

One page per product, so a full catalogue takes a couple of hours at the polite
pace set in config.yaml.
"""

from __future__ import annotations

import html
import json
import logging
import re
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from ..browser import PageGoneError, PoliteBrowser, RenderedPage
from ..classify import infer_gender
from ..http import BlockedError, FetchError, PoliteClient
from ..models import FetchResult, ScrapedImage, ScrapedProduct, ScrapedVariant
from ..money import to_cents
from .myprotein import read_sitemap
from .shopify import COLOUR_OPTION_NAMES, SIZE_OPTION_NAMES

log = logging.getLogger(__name__)

SITEMAP_PATH = "/sitemap.xml"
PRODUCT_SITEMAP_PREFIX = "/sitemap_products"   # the default locale's product sitemap(s)
PRODUCT_PATH = "/products/"
IN_STOCK = {"InStock", "LimitedAvailability", "OnlineOnly", "PreOrder", "BackOrder"}

_LD_JSON = re.compile(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I)
_VARIANTS = re.compile(r"var\s+Variants\s*=\s*(\[)", re.I)
_OPTIONS = re.compile(r'"options"\s*:\s*(\[[^\[\]{}]*\])')
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_VARIANT_ID = re.compile(r"[?&]variant=(\d+)")


class PageLoader(Protocol):
    def load(self, url: str) -> RenderedPage: ...


BrowserFactory = Callable[[PoliteClient, frozenset[str]], AbstractContextManager[PageLoader]]


class ShopifyPagesScraper:
    def __init__(
        self,
        source: str,
        base_url: str,
        currency: str,
        max_products: int = 5000,
        max_failure_ratio: float = 0.05,
        browser_factory: BrowserFactory = PoliteBrowser,
    ) -> None:
        self.source = source
        self.base_url = base_url.rstrip("/")
        self.host = urlsplit(self.base_url).netloc
        self.currency = currency
        self.max_products = max_products
        self.max_failure_ratio = max_failure_ratio
        self.browser_factory = browser_factory

    # -- collection -------------------------------------------------------

    def fetch(self, client: PoliteClient) -> FetchResult:
        urls = self.product_urls(client)
        if not urls:
            raise FetchError(f"{self.source}: the sitemap lists no product page")
        if len(urls) > self.max_products:
            raise FetchError(f"{self.source}: sitemap lists {len(urls)} products, above max_products "
                             f"({self.max_products})")
        log.info("%s: %d product pages to render", self.source, len(urls))

        result = FetchResult()
        seen: set[str] = set()
        attempted = failures = 0

        def fail(note: str) -> None:
            nonlocal failures
            failures += 1
            result.skipped.append(note)
            log.warning("%s: skipped %s", self.source, note)

        with self.browser_factory(client, frozenset({self.host})) as browser:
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
                    result.skipped.append(f"{url}: gone ({exc})")   # stale sitemap entry, not a failure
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

    def product_urls(self, client: PoliteClient) -> list[str]:
        """Product page URLs from the sitemap, in scope, without duplicates.

        /sitemap.xml is an index. Only this store's own default-locale product
        sitemap(s) are followed (not /de/sitemap_products... nor the
        pages/collections ones); a product URL listed straight in the index is
        kept too. Locale copies such as /de/products/... are left out.
        """
        urls: dict[str, None] = {}
        child_sitemaps: list[str] = []
        for loc in read_sitemap(client, self.base_url + SITEMAP_PATH):
            parts = urlsplit(loc)
            if parts.scheme != "https" or parts.netloc != self.host:
                continue
            if parts.path.startswith(PRODUCT_PATH):
                urls[_clean(loc)] = None
            elif parts.path.startswith(PRODUCT_SITEMAP_PREFIX):
                child_sitemaps.append(loc)
        for sitemap in child_sitemaps:
            for loc in read_sitemap(client, sitemap):
                parts = urlsplit(loc)
                if parts.scheme == "https" and parts.netloc == self.host and parts.path.startswith(PRODUCT_PATH):
                    urls[_clean(loc)] = None
        return list(urls)


# -- one page ---------------------------------------------------------------

def parse_page(page: str, page_url: str, source: str) -> ScrapedProduct:
    """The product on one page, from its theme variants JSON and JSON-LD."""
    node = _product_node(page)
    if node is None:
        raise ValueError("no schema.org product data on the page")
    name = _text(node.get("name"))
    if not name:
        raise ValueError("product has no name")
    category = _text(node.get("category")) or None
    external_id = _text(node.get("productID")) or _text(node.get("sku"))
    if not external_id:
        raise ValueError("product has no ID")
    currency = _currency(node)

    theme = _theme_variants(page)
    if theme:
        variants, images = _from_theme(theme, _option_kinds(page), currency)
    else:
        variants, images = _from_jsonld(node, currency)
    if not variants:
        raise ValueError(f"product {external_id} has no variants")
    for url in _node_images(node.get("image")):
        if url not in {i.url for i in images}:
            images.append(ScrapedImage(url=url, position=len(images) + 1))

    parts = urlsplit(page_url)
    return ScrapedProduct(
        source=source,
        external_id=external_id,
        name=name,
        url=urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")),
        category=category,
        variants=tuple(variants),
        images=tuple(images),
        gender=infer_gender(category, (), name),
    )


def _from_theme(variants: list[Any], kinds: dict[int, str], currency: str
                ) -> tuple[list[ScrapedVariant], list[ScrapedImage]]:
    """Variants from the theme's `var Variants` array (prices are whole cents)."""
    out: list[ScrapedVariant] = []
    images: list[ScrapedImage] = []
    seen_ids: set[str] = set()
    seen_images: set[str] = set()
    for v in variants:
        if not isinstance(v, dict):
            continue
        vid = _text(v.get("id"))
        if not vid or vid in seen_ids:
            continue
        seen_ids.add(vid)
        price = _cents(v.get("price"), vid)
        compare_at = _cents(v.get("compare_at_price"), vid) if v.get("compare_at_price") not in (None, "", 0) else None
        size, colour = _size_colour(v, kinds)
        out.append(ScrapedVariant(
            external_id=vid,
            price_cents=price,
            currency=currency,
            in_stock=bool(v.get("available")),
            size=size,
            colour=colour,
            compare_at_cents=compare_at if compare_at is not None and compare_at > price else None,
        ))
        image = _image_src(v.get("featured_image"))
        if image and image not in seen_images:
            seen_images.add(image)
            images.append(ScrapedImage(url=image, position=len(images) + 1, colour=colour))
    return out, images


def _from_jsonld(node: dict[str, Any], currency: str
                 ) -> tuple[list[ScrapedVariant], list[ScrapedImage]]:
    """Variants from the JSON-LD offers (one offer per variant), no "was" price.

    Used for stores whose pages carry no theme `var Variants` array. The
    variant's size and colour come from the offer name, "Colour / Size".
    """
    offers = node.get("offers")
    offers = offers if isinstance(offers, list) else [offers]
    out: list[ScrapedVariant] = []
    seen_ids: set[str] = set()
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        sku = _text(offer.get("sku"))
        match = _VARIANT_ID.search(str(offer.get("url", "")))
        vid = match.group(1) if match else sku
        if not vid or vid in seen_ids:
            continue
        seen_ids.add(vid)
        offer_currency = offer.get("priceCurrency")
        if not isinstance(offer_currency, str) or not _CURRENCY.match(offer_currency):
            raise ValueError(f"offer {vid}: no valid currency")
        colour, _, size = _text(offer.get("name")).partition(" / ")
        availability = str(offer.get("availability", "")).rsplit("/", 1)[-1]
        out.append(ScrapedVariant(
            external_id=vid,
            price_cents=to_cents(offer["price"]),
            currency=offer_currency,
            in_stock=availability in IN_STOCK,
            size=size or None,
            colour=colour or None,
        ))
    return out, []


# -- reading the page -------------------------------------------------------

def _product_node(page: str) -> dict[str, Any] | None:
    for block in _LD_JSON.findall(page):
        try:
            data = json.loads(block, parse_float=Decimal)
        except ValueError:
            continue              # one broken block must not hide the product block
        items = data.get("@graph", [data]) if isinstance(data, dict) else data
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and item.get("@type") in ("Product", "ProductGroup"):
                return item
    return None


def _currency(node: dict[str, Any]) -> str:
    """The currency the page is priced in, from the JSON-LD offers."""
    offers = node.get("offers")
    for offer in offers if isinstance(offers, list) else [offers]:
        if isinstance(offer, dict):
            code = offer.get("priceCurrency")
            if isinstance(code, str) and _CURRENCY.match(code):
                return code
    raise ValueError("the page states no currency")


def _theme_variants(page: str) -> list[Any]:
    """The theme's `var Variants = [...]` array, or [] if the page has none."""
    match = _VARIANTS.search(page)
    if not match:
        return []
    text = _balanced(page, match.start(1), "[", "]")
    if text is None:
        return []
    try:
        data = json.loads(text, parse_float=Decimal)
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _option_kinds(page: str) -> dict[int, str]:
    """Which option position is the colour and which is the size.

    The product's own `"options":["Color","Size"]` list says the order; each
    name is matched against the known colour/size names (shopify.py). A list of
    option *values* ("Black", "XSmall") matches nothing and is skipped. If no
    named list is found, the Shopify-common order (colour, then size) is used.
    """
    for match in _OPTIONS.finditer(page):
        try:
            names = json.loads(match.group(1))
        except ValueError:
            continue
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            continue
        kinds: dict[int, str] = {}
        for position, raw in enumerate(names, start=1):
            low = raw.strip().lower()
            if low in SIZE_OPTION_NAMES:
                kinds[position] = "size"
            elif low in COLOUR_OPTION_NAMES:
                kinds[position] = "colour"
        if kinds:
            return kinds
    return {1: "colour", 2: "size"}


def _size_colour(variant: dict[str, Any], kinds: dict[int, str]) -> tuple[str | None, str | None]:
    size = colour = None
    for position in (1, 2, 3):
        value = variant.get(f"option{position}")
        kind = kinds.get(position)
        if value and kind == "size":
            size = str(value)
        elif value and kind == "colour":
            colour = str(value)
    return size, colour


def _node_images(value: Any) -> list[str]:
    urls = value if isinstance(value, list) else [value]
    return [u for u in urls if isinstance(u, str) and u.startswith("https://")]


def _image_src(value: Any) -> str | None:
    """A theme image URL, made absolute (Shopify writes them protocol-relative)."""
    src = value.get("src") if isinstance(value, dict) else value
    if not isinstance(src, str):
        return None
    if src.startswith("//"):
        src = "https:" + src
    if not src.startswith("https://"):
        return None
    parts = urlsplit(src)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _cents(value: Any, vid: str) -> int:
    """A theme price: whole cents as an integer (2800 means 28.00)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"variant {vid}: price {value!r} is not whole cents")
    return value


def _text(value: Any) -> str:
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(value).split())


def _balanced(text: str, start: int, open_ch: str, close_ch: str) -> str | None:
    """The balanced open_ch..close_ch run beginning at `start`, string-aware."""
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == open_ch:
            depth += 1
        elif char == close_ch:
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    return None


def _clean(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
