"""Scraper for MyProtein (THG platform), e.g. https://www.myprotein.pt.

1. The product sitemap (listed in robots.txt) gives every product page URL;
   only the paths in `include_paths` are kept (clothing and accessories, not
   supplements).
2. Each product page carries schema.org data (JSON-LD), the block stores
   publish for search engines: every size of one colour with its SKU, price,
   "was" price, currency and stock. Each colour is a page of its own.

One request per product page, so a full catalogue takes a couple of hours
at the polite pace set in config.yaml.
"""

from __future__ import annotations

import html
import json
import logging
import re
import zlib
from collections.abc import Iterable
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

from ..classify import infer_gender
from ..http import BlockedError, FetchError, PoliteClient
from ..models import FetchResult, ScrapedImage, ScrapedProduct, ScrapedVariant
from ..money import to_cents

log = logging.getLogger(__name__)

SITEMAP_INDEX_PATH = "/sitemapindex-product.xml.gz"
MAX_SITEMAP_BYTES = 50 * 1024 * 1024      # a decompressed sitemap above this is refused
IN_STOCK = {"InStock", "LimitedAvailability", "OnlineOnly"}

_LD_JSON = re.compile(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I)
_LOC = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.S)
_SKU_URL = re.compile(r"/p/(\d+)/?$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")


class MyProteinScraper:
    def __init__(
        self,
        source: str,
        base_url: str,
        currency: str,
        include_paths: Iterable[str],
        max_products: int = 5000,
        max_failure_ratio: float = 0.05,
    ) -> None:
        self.source = source
        self.base_url = base_url.rstrip("/")
        self.host = urlsplit(self.base_url).netloc
        self.currency = currency
        self.include_paths = tuple(include_paths)   # never empty: config.py requires it
        self.max_products = max_products
        self.max_failure_ratio = max_failure_ratio

    # -- collection -------------------------------------------------------

    def fetch(self, client: PoliteClient) -> FetchResult:
        urls = self.product_urls(client)
        if not urls:
            raise FetchError(f"{self.source}: the sitemap lists no product in {', '.join(self.include_paths)}")
        if len(urls) > self.max_products:
            raise FetchError(f"{self.source}: sitemap lists {len(urls)} products, above max_products "
                             f"({self.max_products}); check include_paths")
        log.info("%s: %d product pages to read", self.source, len(urls))

        crawl = _Crawl()
        for number, url in enumerate(urls, start=1):
            self._visit(client, url, crawl)
            if number % 100 == 0:
                log.info("%s: %d/%d pages read", self.source, number, len(urls))
            if crawl.failures >= 25 and crawl.failures * 2 > crawl.attempted:
                raise FetchError(f"{self.source}: {crawl.failures} of the first {crawl.attempted} pages "
                                 "failed; the site has probably changed")

        # Colours linked from a page but missing from the sitemap (rare): one visit each.
        for sku in sorted(crawl.linked - crawl.seen_skus):
            if sku not in crawl.seen_skus:     # an earlier visit in this loop may have covered it
                self._visit(client, f"{self.base_url}/p/{sku}/", crawl, followed=True)

        allowed = max(10, int(crawl.attempted * self.max_failure_ratio))
        if crawl.failures > allowed:
            raise FetchError(f"{self.source}: {crawl.failures} of {crawl.attempted} product pages failed "
                             f"(more than {allowed}); nothing saved")
        wrong = sorted({v.currency for p in crawl.result.products for v in p.variants} - {self.currency})
        if wrong:
            raise FetchError(f"{self.source}: pages state prices in {', '.join(wrong)}, "
                             f"config says {self.currency}; nothing saved")
        return crawl.result

    def product_urls(self, client: PoliteClient) -> list[str]:
        """Product page URLs from the sitemap index, in scope, without duplicates."""
        index = _locs(_read_xml(client, self.base_url + SITEMAP_INDEX_PATH))
        if not index:
            raise FetchError(f"{self.source}: product sitemap index lists no sitemaps")
        urls: dict[str, None] = {}
        for sitemap in index:
            if urlsplit(sitemap).netloc != self.host:
                continue          # only this store's own sitemaps
            for url in _locs(_read_xml(client, sitemap)):
                parts = urlsplit(url)
                if parts.scheme == "https" and parts.netloc == self.host and self._in_scope(parts.path):
                    urls[url] = None
        return list(urls)

    def _in_scope(self, path: str) -> bool:
        return any(path.startswith(prefix) for prefix in self.include_paths)

    def _visit(self, client: PoliteClient, url: str, crawl: _Crawl, followed: bool = False) -> None:
        if not client.allowed(url):
            crawl.result.skipped.append(f"{url}: robots.txt disallows it")
            return
        crawl.attempted += 1
        try:
            page, final_url = client.get_text(url)
        except BlockedError:
            raise                 # the site refused us: stop this store, save nothing
        except FetchError as exc:
            crawl.fail(f"{url}: {exc}")
            return
        if followed and not self._in_scope(urlsplit(final_url).path):
            crawl.result.skipped.append(f"{url}: leads to {final_url}, outside include_paths")
            return
        try:
            product, linked = parse_page(page, final_url, self.source)
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            crawl.fail(f"{url}: {exc}")
            return
        crawl.linked.update(linked)
        crawl.seen_skus.update(v.external_id for v in product.variants)
        if product.external_id in crawl.seen_products:
            return
        crawl.seen_products.add(product.external_id)
        crawl.result.products.append(product)


class _Crawl:
    def __init__(self) -> None:
        self.result = FetchResult()
        self.seen_products: set[str] = set()
        self.seen_skus: set[str] = set()
        self.linked: set[str] = set()
        self.attempted = 0
        self.failures = 0

    def fail(self, note: str) -> None:
        self.failures += 1
        self.result.skipped.append(note)
        log.warning("skipped %s", note)


# -- sitemaps -------------------------------------------------------------

def read_sitemap(client: PoliteClient, url: str) -> list[str]:
    """Every <loc> in one sitemap (plain or gzipped), size-capped."""
    return _locs(_read_xml(client, url))


def _read_xml(client: PoliteClient, url: str) -> str:
    body = client.get(url).content
    if body[:2] == b"\x1f\x8b":
        body = _gunzip(body, url)
    if len(body) > MAX_SITEMAP_BYTES:
        raise FetchError(f"{url}: sitemap larger than {MAX_SITEMAP_BYTES} bytes")
    return body.decode("utf-8", errors="replace")


def _gunzip(data: bytes, url: str) -> bytes:
    """Decompress, refusing anything that grows past MAX_SITEMAP_BYTES (a "zip bomb")."""
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = inflater.decompress(data, MAX_SITEMAP_BYTES + 1)
    except zlib.error as exc:
        raise FetchError(f"{url}: not a valid gzip file") from exc
    if len(out) > MAX_SITEMAP_BYTES or inflater.unconsumed_tail:
        raise FetchError(f"{url}: sitemap larger than {MAX_SITEMAP_BYTES} bytes")
    return out


def _locs(xml: str) -> list[str]:
    return [html.unescape(loc) for loc in _LOC.findall(xml)]


# -- product pages --------------------------------------------------------

def parse_page(page: str, page_url: str, source: str) -> tuple[ScrapedProduct, set[str]]:
    """The product on one page, plus the SKUs of other colours it links to."""
    node = _product_node(page)
    if node is None:
        raise ValueError("no schema.org product data on the page")
    name = _text(node.get("name"))
    if not name:
        raise ValueError("product has no name")
    category = _text(node.get("category")) or None

    linked: set[str] = set()
    variants: list[ScrapedVariant] = []
    images: dict[str, ScrapedImage] = {}
    if node.get("@type") == "ProductGroup":
        external_id = _text(node.get("productGroupID"))
        entries = node.get("hasVariant") or []
    else:
        external_id = _text(node.get("sku"))
        entries = [node]
    if not external_id:
        raise ValueError("product has no ID")

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if "offers" not in entry:
            # Another colour: only a link such as https://www.myprotein.pt/p/14234225
            match = _SKU_URL.search(str(entry.get("url", "")))
            if match:
                linked.add(match.group(1))
            continue
        variant = _variant(entry)
        variants.append(variant)
        image = _image_url(entry.get("image"))
        if image and image not in images:
            images[image] = ScrapedImage(url=image, position=len(images) + 1, colour=variant.colour)
    if not variants:
        raise ValueError("product has no priced variants")
    main_image = _image_url(node.get("image"))
    if main_image and main_image not in images:
        images[main_image] = ScrapedImage(url=main_image, position=len(images) + 1)

    parts = urlsplit(page_url)
    return ScrapedProduct(
        source=source,
        external_id=external_id,
        name=name,
        url=urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")),
        category=category,
        variants=tuple(variants),
        images=tuple(images.values()),
        gender=infer_gender(category, (), name),
    ), linked


def _product_node(page: str) -> dict[str, Any] | None:
    for block in _LD_JSON.findall(page):
        try:
            data = json.loads(block, parse_float=Decimal)
        except ValueError:
            continue              # one broken block must not hide the product block
        items = data.get("@graph", [data]) if isinstance(data, dict) else data
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and item.get("@type") in ("ProductGroup", "Product"):
                return item
    return None


def _variant(entry: dict[str, Any]) -> ScrapedVariant:
    offers = entry["offers"]
    offer = offers[0] if isinstance(offers, list) else offers
    if not isinstance(offer, dict):
        raise ValueError("offer is not an object")
    sku = _text(entry.get("sku")) or _text(offer.get("sku"))
    if not sku:
        raise ValueError("variant has no SKU")
    currency = offer.get("priceCurrency")
    if not isinstance(currency, str) or not _CURRENCY.match(currency):
        raise ValueError(f"variant {sku}: no valid currency")
    price = to_cents(offer["price"])
    compare_at = None
    for spec in offer.get("priceSpecification") or []:
        if isinstance(spec, dict) and str(spec.get("priceType", "")).endswith("StrikethroughPrice"):
            if spec.get("priceCurrency", currency) != currency:
                raise ValueError(f"variant {sku}: 'was' price in another currency")
            compare_at = to_cents(spec["price"])
    if compare_at is not None and compare_at <= price:
        compare_at = None         # not a discount
    availability = str(offer.get("availability", "")).rsplit("/", 1)[-1]
    return ScrapedVariant(
        external_id=sku,
        price_cents=price,
        currency=currency,
        in_stock=availability in IN_STOCK,
        size=_text(entry.get("size")) or None,
        colour=_text(entry.get("color")) or None,
        compare_at_cents=compare_at,
    )


def _image_url(value: Any) -> str | None:
    """The plain image file URL.

    THG wraps images in a resizing service (main.thgimages.com?url=<file>&width=...);
    the file URL inside is stable, so that is what gets stored.
    """
    if isinstance(value, list):
        value = value[0] if value else None
    if not isinstance(value, str) or not value.startswith("https://"):
        return None
    inner = parse_qs(urlsplit(value).query).get("url")
    if inner and inner[0].startswith("https://"):
        return inner[0]
    return value


def _text(value: Any) -> str:
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(value).split())
