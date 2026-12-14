from pathlib import Path

import pytest

from roupadetreino.config import ConfigError, load_config
from roupadetreino.sources import build_filters, build_scrapers

ROOT = Path(__file__).parent.parent


def test_project_config_is_valid():
    config = load_config(ROOT / "config.yaml")
    assert config.timezone == "Europe/Lisbon"
    assert config.database_path.is_absolute()
    scrapers = build_scrapers(config.sources)
    assert {s.source for s in scrapers} == {"aloyoga", "youngla", "myprotein", "gasp", "gymshark", "prozis"}
    gymshark = next(s for s in scrapers if s.source == "gymshark")
    assert gymshark.currency == "EUR" and gymshark.base_url == "https://eu.gymshark.com"
    alo = build_filters(config.sources)["aloyoga"]
    assert "Internal" in alo.exclude_categories and alo.skip_zero_price
    alo_scraper = next(s for s in scrapers if s.source == "aloyoga")
    assert alo_scraper.currency == "EUR"
    assert alo_scraper.store_url == "https://www.aloyoga.com/en-pt"
    mp = next(s for s in scrapers if s.source == "myprotein")
    assert "/p/sports-clothing/" in mp.include_paths
    assert not any("nutrition" in path for path in mp.include_paths)
    gasp = next(s for s in scrapers if s.source == "gasp")
    assert gasp.api_host == "sfgroup.centra.com" and gasp.include_paths == ("/p/",)
    assert ("Apparel", "men") in gasp.gender_rules
    youngla = next(s for s in scrapers if s.source == "youngla")
    assert type(youngla).__name__ == "ShopifyPagesScraper"
    assert youngla.currency == "EUR" and youngla.base_url == "https://eu.youngla.com"
    prozis = next(s for s in scrapers if s.source == "prozis")
    assert type(prozis).__name__ == "ProzisScraper"
    assert prozis.host == "www.prozis.com"
    assert prozis.sitemap_url == "https://prozis.com/pt/pt/sitemap_products.gz"
    assert "Vestuário" in build_filters(config.sources)["prozis"].include_categories
    assert config.reports_dir.name == "reports" and config.reports_dir.is_absolute()


def test_reports_dir_defaults_when_absent(tmp_path):
    config = load_config(write(tmp_path, cfg()))     # BASE sets no reports_dir
    assert config.reports_dir == (tmp_path / "data" / "reports")


def test_shopify_pages_type_is_accepted_and_built(tmp_path):
    config = load_config(write(tmp_path, cfg(type="shopify_pages")))
    (scraper,) = build_scrapers(config.sources)
    assert type(scraper).__name__ == "ShopifyPagesScraper"
    assert scraper.base_url == "https://shop.example.com" and scraper.currency == "EUR"


@pytest.mark.parametrize("market_path", ["en-pt", "/en-pt/", "/en pt", 351])
def test_market_path_must_look_like_a_country_store(tmp_path, market_path):
    text = cfg().replace("currency: EUR}", f'currency: EUR, market_path: "{market_path}"}}')
    with pytest.raises(ConfigError, match="market_path"):
        load_config(write(tmp_path, text))


def test_category_lists_must_be_lists_of_names(tmp_path):
    text = cfg() + "    \n"
    text = text.replace("currency: EUR}", "currency: EUR, exclude_categories: Beauty}")
    with pytest.raises(ConfigError, match="exclude_categories"):
        load_config(write(tmp_path, text))


def write(tmp_path, text):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


BASE = """
timezone: Europe/Lisbon
database_path: data/x.db
snapshots_dir: data/snap
http: {{user_agent: test, min_delay_seconds: {delay}}}
anchoring: {{enabled: false}}
backup: {{enabled: false, directory: b, public_key_file: k, keep: 3}}
sources:
  shop: {{type: {type}, enabled: true, base_url: "{url}", currency: {currency}}}
"""


def cfg(delay=5, type="shopify", url="https://shop.example.com", currency="EUR"):
    return BASE.format(delay=delay, type=type, url=url, currency=currency)


def test_politeness_floor(tmp_path):
    with pytest.raises(ConfigError, match="politeness"):
        load_config(write(tmp_path, cfg(delay=0.2)))


@pytest.mark.parametrize("kwargs, message", [
    ({"url": "http://shop.example.com"}, "https://"),
    ({"currency": "euro"}, "currency"),
])
def test_invalid_sources(tmp_path, kwargs, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, cfg(**kwargs)))


def test_unimplemented_scraper_type_must_be_disabled(tmp_path):
    config = load_config(write(tmp_path, cfg(type="decathlon")))
    with pytest.raises(ConfigError, match="not implemented"):
        build_scrapers(config.sources)


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_enabled_must_be_true_or_false(tmp_path):
    with pytest.raises(ConfigError, match="enabled"):
        load_config(write(tmp_path, cfg().replace("enabled: true", 'enabled: "false"')))


def test_myprotein_needs_include_paths(tmp_path):
    with pytest.raises(ConfigError, match="include_paths is required"):
        load_config(write(tmp_path, cfg(type="myprotein")))


@pytest.mark.parametrize("paths", ["/p/sports-clothing/", '["p/sports-clothing/"]', "[1]"])
def test_include_paths_must_be_a_list_of_paths(tmp_path, paths):
    text = cfg(type="myprotein").replace("currency: EUR}", f"currency: EUR, include_paths: {paths}}}")
    with pytest.raises(ConfigError, match="include_paths must be"):
        load_config(write(tmp_path, text))


def test_gasp_needs_an_api_host(tmp_path):
    with pytest.raises(ConfigError, match="api_host is required"):
        load_config(write(tmp_path, cfg(type="gasp")))
    text = cfg(type="gasp").replace("currency: EUR}", 'currency: EUR, api_host: "https://x.com/api"}')
    with pytest.raises(ConfigError, match="api_host is required"):
        load_config(write(tmp_path, text))


@pytest.mark.parametrize("rules", ["{Apparel: male}", "[Apparel]", '{"": men}'])
def test_gender_by_category_must_map_names_to_a_gender(tmp_path, rules):
    text = cfg().replace("currency: EUR}", f"currency: EUR, gender_by_category: {rules}}}")
    with pytest.raises(ConfigError, match="gender_by_category"):
        load_config(write(tmp_path, text))


def test_a_store_can_have_its_own_pause(tmp_path):
    from roupadetreino.sources import build_paces
    text = cfg().replace("currency: EUR}", "currency: EUR, min_delay_seconds: 2, jitter_seconds: 1}")
    config = load_config(write(tmp_path, text))
    assert build_paces(config.sources) == {"shop": {"min_delay_seconds": 2.0, "jitter_seconds": 1.0}}
    assert build_paces(load_config(write(tmp_path, cfg())).sources) == {}


@pytest.mark.parametrize("extra, message", [
    ("min_delay_seconds: 0.5", "politeness"),
    ("min_delay_seconds: fast", "number of seconds"),
    ("jitter_seconds: -1", "jitter_seconds"),
])
def test_a_store_pause_keeps_the_politeness_floor(tmp_path, extra, message):
    text = cfg().replace("currency: EUR}", f"currency: EUR, {extra}}}")
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, text))
