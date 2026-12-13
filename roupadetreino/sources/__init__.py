"""Scrapers, one per store platform, and the registry that builds them from config."""

from __future__ import annotations

from typing import Protocol

from ..classify import ProductFilter
from ..config import ConfigError, SourceConfig
from ..http import PoliteClient
from ..models import FetchResult
from .myprotein import MyProteinScraper
from .shopify import ShopifyScraper


class Scraper(Protocol):
    source: str

    def fetch(self, client: PoliteClient) -> FetchResult:
        """Return the store's whole catalogue, normalized. Never touches the database."""
        ...


def build_scrapers(sources: tuple[SourceConfig, ...]) -> list[Scraper]:
    scrapers: list[Scraper] = []
    for cfg in sources:
        if not cfg.enabled:
            continue
        if cfg.type == "shopify":
            scrapers.append(ShopifyScraper(
                source=cfg.name,
                base_url=cfg.options["base_url"],
                currency=cfg.options["currency"],
                market_path=cfg.options.get("market_path"),
            ))
        elif cfg.type == "myprotein":
            scrapers.append(MyProteinScraper(
                source=cfg.name,
                base_url=cfg.options["base_url"],
                currency=cfg.options["currency"],
                include_paths=cfg.options.get("include_paths", ()),
            ))
        else:
            raise ConfigError(
                f"source '{cfg.name}': scraper type '{cfg.type}' is not implemented yet; "
                "set enabled: false"
            )
    return scrapers


def build_filters(sources: tuple[SourceConfig, ...]) -> dict[str, ProductFilter]:
    return {
        cfg.name: ProductFilter(
            include_categories=tuple(cfg.options.get("include_categories", ())),
            exclude_categories=tuple(cfg.options.get("exclude_categories", ())),
            skip_zero_price=bool(cfg.options.get("skip_zero_price", True)),
        )
        for cfg in sources
    }
