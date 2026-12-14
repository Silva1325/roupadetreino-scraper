"""Inspeção única (YoungLA + GASP) para decidir como corrigir os dois scrapers.

Correr na pasta do projeto:
    .venv\\Scripts\\python scripts\\inspecionar_lojas.py

Faz poucos pedidos, um de cada vez, com a pausa normal do config.yaml.
Grava tudo em inspecao/ (para fazer commit e push) e escreve um relatório
em inspecao/relatorio.txt. Este script é temporário: sai do projeto depois.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from roupadetreino.browser import PoliteBrowser  # noqa: E402
from roupadetreino.config import load_config  # noqa: E402
from roupadetreino.http import BlockedError, FetchError, PoliteClient  # noqa: E402
from roupadetreino.sources.gasp import API_PRODUCT, GaspScraper, _NEXT_DATA  # noqa: E402
from roupadetreino.sources.myprotein import read_sitemap  # noqa: E402

OUT = ROOT / "inspecao"
LINES: list[str] = []


def say(text: str = "") -> None:
    print(text, flush=True)
    LINES.append(text)


def source_options(config, name):
    for s in config.sources:
        if s.name == name:
            return s.options
    raise SystemExit(f"loja {name!r} não está no config.yaml")


def forked(client, options):
    return client.fork(options.get("min_delay_seconds"), options.get("jitter_seconds"))


# -- YoungLA ----------------------------------------------------------------

_LD = re.compile(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I)
_APP_JSON = re.compile(r"<script([^>]*type=[\"']application/json[\"'][^>]*)>(.*?)</script>", re.S | re.I)


def describe_ld(node, depth=0):
    """Resumo de um bloco JSON-LD: tipos, ofertas e campos de uma oferta."""
    if isinstance(node, list):
        for n in node:
            describe_ld(n, depth)
        return
    if not isinstance(node, dict):
        return
    if "@graph" in node:
        describe_ld(node["@graph"], depth)
        return
    kind = node.get("@type")
    pad = "    " * (depth + 1)
    say(f"{pad}@type={kind} name={str(node.get('name'))[:60]!r} sku={node.get('sku')!r}")
    if node.get("hasVariant"):
        say(f"{pad}hasVariant: {len(node['hasVariant'])} variantes")
        describe_ld(node["hasVariant"][:2], depth + 1)
    offers = node.get("offers")
    if offers is not None:
        offers = offers if isinstance(offers, list) else [offers]
        say(f"{pad}offers: {len(offers)}")
        for o in offers[:3]:
            if isinstance(o, dict):
                keys = {k: o.get(k) for k in ("@type", "price", "lowPrice", "priceCurrency",
                                              "availability", "sku", "url", "name")}
                say(f"{pad}  {keys}")
    for k in ("color", "size", "variesBy", "productGroupID", "gtin", "gtin13"):
        if k in node:
            say(f"{pad}{k}={str(node[k])[:80]!r}")


def describe_html(html: str) -> int:
    """Mostra o que a página traz; devolve um 'peso' (quantas variantes parece ter)."""
    say(f"  tamanho: {len(html)} caracteres")
    blocks = _LD.findall(html)
    say(f"  blocos JSON-LD: {len(blocks)}")
    for raw in blocks:
        try:
            describe_ld(json.loads(raw))
        except ValueError as exc:
            say(f"    (JSON-LD inválido: {exc})")
    weight = 0
    for attrs, body in _APP_JSON.findall(html):
        if '"variants"' in body or '"available"' in body:
            say(f"  <script{attrs.strip()[:120]}> tem 'variants'/'available' ({len(body)} caracteres)")
            try:
                data = json.loads(body)
            except ValueError:
                continue
            variants = data.get("variants") if isinstance(data, dict) else None
            if not variants and isinstance(data, dict) and isinstance(data.get("product"), dict):
                variants = data["product"].get("variants")
            if isinstance(variants, list) and variants:
                weight = max(weight, len(variants))
                v = variants[0]
                say(f"    {len(variants)} variantes; 1.ª: " + json.dumps(
                    {k: v.get(k) for k in ("id", "sku", "title", "option1", "option2", "option3",
                                           "price", "compare_at_price", "available")},
                    default=str))
    for label, pattern in (("Shopify.currency", r"Shopify\.currency\s*=\s*(\{[^}]*\})"),
                           ("Shopify.country", r"Shopify\.country\s*=\s*\"([^\"]*)\""),
                           ("ShopifyAnalytics meta", r"var meta = (\{\"product\".{0,200})"),
                           ("og:price:currency", r"og:price:currency\"\s*content=\"([^\"]*)\"")):
        m = re.search(pattern, html)
        say(f"  {label}: {m.group(1)[:200] if m else '(não encontrado)'}")
    return max(weight, html.count('"sku"'))


def youngla(config, client):
    say("=== YoungLA ===")
    opts = source_options(config, "youngla")
    base = opts["base_url"].rstrip("/")
    c = forked(client, opts)
    index = read_sitemap(c, base + "/sitemap.xml")
    product_maps = [u for u in index if "sitemap_products" in u]
    say(f"sitemap.xml: {len(index)} entradas, {len(product_maps)} de produtos")
    products: list[str] = []
    for u in product_maps:
        locs = [l for l in read_sitemap(c, u) if "/products/" in urlsplit(l).path]
        say(f"  {u}: {len(locs)} produtos")
        products.extend(locs)
    say(f"total de páginas de produto: {len(products)}")
    (OUT / "youngla_produtos.txt").write_text("\n".join(products), encoding="utf-8")
    if not products:
        return

    best = None
    for n, url in enumerate(products[:3], start=1):
        say(f"\n-- produto {n}: {url}")
        try:
            html, final = c.get_text(url)
        except (FetchError, BlockedError) as exc:
            say(f"  ERRO: {exc}")
            continue
        if final != url:
            say(f"  redirecionou para {final}")
        (OUT / f"youngla_produto_{n}.html").write_text(html, encoding="utf-8")
        weight = describe_html(html)
        if best is None or weight > best[0]:
            best = (weight, url, html)
    if best:
        fixture = ROOT / "tests" / "fixtures" / "youngla_product.html"
        fixture.write_text(best[2], encoding="utf-8")
        say(f"\nfixture gravado: tests/fixtures/youngla_product.html ({best[1]})")

        # Os endpoints JSON por produto: só para saber se respondem (o último a ser testado,
        # porque um 429 para a loja até ao fim desta inspeção).
        for suffix in (".js", ".json"):
            try:
                r = c.get(best[1] + suffix)
                say(f"  {suffix}: HTTP {r.status_code}, {len(r.content)} bytes")
                (OUT / f"youngla_produto{suffix}").write_bytes(r.content)
            except (FetchError, BlockedError) as exc:
                say(f"  {suffix}: {exc}")


# -- GASP -------------------------------------------------------------------

GASP_PAGES = ("/p/whiskey-glass-105oz", "/p/better-bodies-standard-xmas-tee")


def gasp(config, client):
    say("\n=== GASP ===")
    opts = source_options(config, "gasp")
    c = forked(client, opts)
    scraper = GaspScraper("gasp", opts["base_url"], opts["currency"], opts["api_host"])
    base = scraper.base_url
    urls = [base + p for p in GASP_PAGES]
    try:
        all_urls = scraper.product_urls(c)
        say(f"sitemap: {len(all_urls)} páginas de produto")
        missing = [u for u in urls if u not in all_urls]
        if missing:
            say(f"  (não estão no sitemap de hoje: {missing})")
        if all_urls:
            urls.append(all_urls[0])           # uma página normal, para comparar
    except (FetchError, BlockedError) as exc:
        say(f"sitemap: ERRO {exc}")

    with PoliteBrowser(c, frozenset({scraper.host, scraper.api_host})) as browser:
        calls: list = []

        def on_response(response):
            if urlsplit(response.url).netloc == scraper.api_host:
                calls.append(response)

        browser._page.on("response", on_response)
        for n, url in enumerate(urls, start=1):
            say(f"\n-- página {n}: {url}")
            calls.clear()
            try:
                page = browser.render(url, API_PRODUCT)
                say(f"  carregou; {len(page.captured)} resposta(s) da API de produto")
            except BlockedError:
                raise
            except FetchError as exc:
                say(f"  ERRO: {exc}")
            html = browser._page.content()
            (OUT / f"gasp_pagina_{n}.html").write_text(html, encoding="utf-8")
            say(f"  chamadas à API ({scraper.api_host}):")
            bodies = []
            for r in calls:
                try:
                    text = r.text()
                except Exception:  # noqa: BLE001 - só diagnóstico
                    text = ""
                say(f"    {r.request.method} {urlsplit(r.url).path} -> {r.status} ({len(text)} bytes)")
                bodies.append({"url": r.url, "status": r.status, "body": text[:200_000]})
            (OUT / f"gasp_pagina_{n}_api.json").write_text(
                json.dumps(bodies, ensure_ascii=False, indent=1), encoding="utf-8")
            m = _NEXT_DATA.search(html)
            if not m:
                say("  sem __NEXT_DATA__")
                continue
            data = json.loads(m.group(1))
            (OUT / f"gasp_pagina_{n}_next_data.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            product = data.get("props", {}).get("pageProps", {}).get("product")
            if not isinstance(product, dict):
                say("  __NEXT_DATA__ sem product")
                continue
            interesting = {k: product.get(k) for k in product
                           if any(w in k.lower() for w in ("price", "avail", "stock", "market",
                                                           "pricelist", "sale", "show", "hidden",
                                                           "product", "name"))}
            say("  __NEXT_DATA__ product: " + json.dumps(interesting, default=str)[:1500])
            items = product.get("items") or []
            say(f"  items: {len(items)}; 1.º: " + json.dumps(items[:1], default=str)[:400])


def main() -> None:
    OUT.mkdir(exist_ok=True)
    config = load_config(ROOT / "config.yaml")
    client = PoliteClient(config.http)
    for step in (youngla, gasp):
        try:
            step(config, client)
        except Exception as exc:  # noqa: BLE001 - continuar para a outra loja
            say(f"ERRO em {step.__name__}: {type(exc).__name__}: {exc}")
    (OUT / "relatorio.txt").write_text("\n".join(LINES), encoding="utf-8")
    print(f"\nRelatório em {OUT / 'relatorio.txt'}")


if __name__ == "__main__":
    main()
