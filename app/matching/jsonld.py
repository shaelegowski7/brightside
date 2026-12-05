"""Generic JSON-LD / microdata GTIN extraction from a resolved retailer
page. Per-retailer overrides register into RETAILER_EXTRACTORS (Phase 2
seam — e.g. an Argos-specific parser); empty for Phase 1. The generic
extractor covers standards-compliant retailers per the spec ("Most large UK
retailers embed this — Google Shopping requirement")."""
import json
import re
from functools import lru_cache
from typing import Callable
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

_GTIN_KEYS = ("gtin13", "gtin", "gtin12", "gtin8", "gtin14", "ean")
_VALID_GTIN_RE = re.compile(r"^\d{8}$|^\d{12,14}$")   # EAN-8, UPC-12, EAN-13, GTIN-14


def _clean_gtin(value) -> str | None:
    if not isinstance(value, (str, int)):
        return None
    digits = re.sub(r"\D", "", str(value))
    return digits if _VALID_GTIN_RE.match(digits) else None


def _search_ld_json_node(node) -> str | None:
    if isinstance(node, dict):
        for key in _GTIN_KEYS:
            if key in node:
                gtin = _clean_gtin(node[key])
                if gtin:
                    return gtin
        for value in node.values():   # Product may nest under "offers", "@graph", etc.
            found = _search_ld_json_node(value)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _search_ld_json_node(item)
            if found:
                return found
    return None


def _extract_from_ld_json(soup: BeautifulSoup) -> str | None:
    for tag in soup.find_all("script", type="application/ld+json"):
        if not tag.string:
            continue
        try:
            data = json.loads(tag.string)
        except (json.JSONDecodeError, TypeError):
            continue
        found = _search_ld_json_node(data)
        if found:
            return found
    return None


def _extract_from_microdata(soup: BeautifulSoup) -> str | None:
    for key in _GTIN_KEYS:
        tag = soup.find(attrs={"itemprop": key})
        if tag:
            gtin = _clean_gtin(tag.get("content") or tag.get_text(strip=True))
            if gtin:
                return gtin
    return None


RETAILER_EXTRACTORS: dict[str, Callable[[str], "str | None"]] = {}

# Shopify shops: one product page holds every size/flavour, the JSON-LD's first
# gtin is the first variant's, and a deal links one variant with ?variant=ID.
# On 5 Dec 2026 a Bodybuilding Warehouse deal for Warrior Whey 500g at £17.99
# matched the 1kg barcode (and the 1kg £29.99 page price) and showed as a buy.
# The shop's public /products/<handle>.js lists each variant's id, barcode and
# price in pence, so the linked variant's own barcode and price are used.
_SHOPIFY_PRODUCT_PATH = re.compile(r"^(.*?/products/[^/?#]+)")
_SHOPIFY_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


@lru_cache(maxsize=256)
def _fetch_shopify_product(js_url: str) -> dict | None:
    try:
        resp = requests.get(js_url, timeout=15, headers={"User-Agent": _SHOPIFY_UA, "Accept": "application/json"})
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data if isinstance(data, dict) and isinstance(data.get("variants"), list) else None
    except (requests.RequestException, ValueError):
        return None


def shopify_variant(url: str, html: str) -> dict | None:
    """The Shopify variant a deal URL points at (?variant=ID), or None when the
    page isn't a Shopify product, the URL names no variant, or the shop's
    product JSON can't be read."""
    if not url or "shopify" not in (html or "").lower():
        return None
    parsed = urlparse(url)
    variant_id = (parse_qs(parsed.query).get("variant") or [None])[0]
    m = _SHOPIFY_PRODUCT_PATH.match(parsed.path)
    if not variant_id or not m:
        return None
    product = _fetch_shopify_product(f"{parsed.scheme or 'https'}://{parsed.netloc}{m.group(1)}.js")
    if not product:
        return None
    return next((v for v in product["variants"] if str(v.get("id")) == str(variant_id)), None)


def extract_ean(url: str, html: str) -> str | None:
    host = urlparse(url).netloc.split(":")[0].lower()
    override = RETAILER_EXTRACTORS.get(host)
    if override:
        result = override(html)
        if result:
            return result

    variant = shopify_variant(url, html)
    if variant is not None:
        # The linked variant's own barcode, or nothing: the page's first gtin
        # belongs to a different size and is exactly the mismatch to avoid.
        return _clean_gtin(variant.get("barcode"))

    soup = BeautifulSoup(html, "html.parser")
    return _extract_from_ld_json(soup) or _extract_from_microdata(soup)


def _price_from_offers(offers) -> str | None:
    if isinstance(offers, dict):
        if "price" in offers:
            return offers["price"]
        spec = offers.get("priceSpecification")
        if isinstance(spec, dict) and "price" in spec:
            return spec["price"]
        return None
    if isinstance(offers, list):
        for item in offers:
            found = _price_from_offers(item)
            if found is not None:
                return found
    return None


def _search_ld_json_node_for_price(node) -> str | None:
    if isinstance(node, dict):
        if "offers" in node:
            found = _price_from_offers(node["offers"])
            if found is not None:
                return found
        for value in node.values():
            found = _search_ld_json_node_for_price(value)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _search_ld_json_node_for_price(item)
            if found is not None:
                return found
    return None


def _clean_price_pence(value) -> int | None:
    if value is None:
        return None
    try:
        return round(float(str(value).replace(",", "")) * 100)
    except (TypeError, ValueError):
        return None


def extract_price_pence(html: str, url: str | None = None) -> int | None:
    """Reads the retailer page's own listed price from Product JSON-LD's
    `offers.price` (or `offers.priceSpecification.price`) — used as a
    sanity check against the scraped/regex-parsed buy price (see
    pipeline.py's price-sanity reject) to catch parse mis-fires like a
    stray spec number being read as the price. With the deal's `url`, a
    Shopify variant link gives that variant's price instead of the first
    variant's (see shopify_variant)."""
    variant = shopify_variant(url, html) if url else None
    if variant is not None and isinstance(variant.get("price"), int):
        return variant["price"]   # /products/<handle>.js prices are already in pence
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all("script", type="application/ld+json"):
        if not tag.string:
            continue
        try:
            data = json.loads(tag.string)
        except (json.JSONDecodeError, TypeError):
            continue
        pence = _clean_price_pence(_search_ld_json_node_for_price(data))
        if pence is not None:
            return pence
    return None
