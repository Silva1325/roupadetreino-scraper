"""Normalized data every scraper returns, whatever the store's platform."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ScrapedVariant:
    external_id: str           # the store's own ID for this size/colour
    price_cents: int
    currency: str              # ISO 4217, e.g. "EUR"
    in_stock: bool
    size: str | None = None
    colour: str | None = None
    compare_at_cents: int | None = None   # "was" price shown by the store, if any


@dataclass(frozen=True)
class ScrapedImage:
    url: str
    position: int | None = None
    colour: str | None = None  # images in clothing stores usually belong to a colour


@dataclass(frozen=True)
class ScrapedProduct:
    source: str
    external_id: str           # the store's own stable product ID
    name: str
    url: str
    category: str | None
    variants: tuple[ScrapedVariant, ...]
    images: tuple[ScrapedImage, ...] = ()
    gender: str = "unisex"     # 'women', 'men' or 'unisex' (see classify.infer_gender)


@dataclass
class FetchResult:
    """What one scraper returns: valid products plus a note for each one it skipped."""

    products: list[ScrapedProduct] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
