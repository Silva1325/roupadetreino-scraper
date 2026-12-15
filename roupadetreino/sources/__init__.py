"""Scrapers, one per store platform, and the registry that builds them from config."""

from __future__ import annotations

from typing import Protocol

from ..classify import ProductFilter
from ..collect import ProductEmit
from ..config import ConfigError, SourceConfig
from ..http import PoliteClient
from ..models import FetchResult
from .gasp import GaspScraper
from .gymshark import GymsharkScraper
from .myprotein import MyProteinScraper
from .prozis import ProzisScraper
from .shopify import ShopifyScraper
from .shopify_pages import ShopifyPagesScraper


class Scraper(Protocol):
    source: str

    def fetch(self, client: PoliteClient, emit: ProductEmit | None = None) -> FetchResult:
        """Collect the store's catalogue, normalized. Never touches the database.

        If `emit` is given, each product is handed to it the moment it is scraped,
        so the run is saved as it goes; otherwise every product comes back in the
        result. A store that does not finish keeps whatever it already emitted."""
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
        elif cfg.type == "shopify_pages":
            scrapers.append(ShopifyPagesScraper(
                source=cfg.name,
                base_url=cfg.options["base_url"],
                currency=cfg.options["currency"],
            ))
        elif cfg.type == "myprotein":
            scrapers.append(MyProteinScraper(
                source=cfg.name,
                base_url=cfg.options["base_url"],
                currency=cfg.options["currency"],
                include_paths=cfg.options.get("include_paths", ()),
            ))
        elif cfg.type == "gasp":
            scrapers.append(GaspScraper(
                source=cfg.name,
                base_url=cfg.options["base_url"],
                currency=cfg.options["currency"],
                api_host=cfg.options["api_host"],
                include_paths=cfg.options.get("include_paths") or ("/p/",),
                gender_by_category=tuple(cfg.options.get("gender_by_category", {}).items()),
            ))
        elif cfg.type == "gymshark":
            scrapers.append(GymsharkScraper(
                source=cfg.name,
                base_url=cfg.options["base_url"],
                currency=cfg.options["currency"],
            ))
        elif cfg.type == "prozis":
            scrapers.append(ProzisScraper(
                source=cfg.name,
                base_url=cfg.options["base_url"],
                currency=cfg.options["currency"],
            ))
        else:
            raise ConfigError(
                f"source '{cfg.name}': scraper type '{cfg.type}' is not implemented yet; "
                "set enabled: false"
            )
    return scrapers


def build_paces(sources: tuple[SourceConfig, ...]) -> dict[str, dict[str, float]]:
    """Each store's own pause between requests, where config sets one."""
    keys = ("min_delay_seconds", "jitter_seconds")
    paces = {cfg.name: {k: float(cfg.options[k]) for k in keys if k in cfg.options} for cfg in sources}
    return {name: pace for name, pace in paces.items() if pace}


def build_filters(sources: tuple[SourceConfig, ...]) -> dict[str, ProductFilter]:
    return {
        cfg.name: ProductFilter(
            include_categories=tuple(cfg.options.get("include_categories", ())),
            exclude_categories=tuple(cfg.options.get("exclude_categories", ())),
            skip_zero_price=bool(cfg.options.get("skip_zero_price", True)),
        )
        for cfg in sources
    }
