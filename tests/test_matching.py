from app.matching.amazon_url import extract_asin
from app.matching.jsonld import extract_ean
from app.sources import argos   # noqa: F401 — import registers the Argos RETAILER_EXTRACTORS override


def test_extract_asin_from_real_confirmed_redirect_url():
    # Captured live 2026-07-19 from a hotukdeals -> amazon.co.uk redirect.
    url = "https://www.amazon.co.uk/dp/B000WIQLG2?smid=A3P5ROKL5A1OLE&tag=pepperugc03-21&ascsubtag=ppr-uk-3008030905"
    assert extract_asin(url) == "B000WIQLG2"


def test_extract_asin_non_amazon_host_returns_none():
    assert extract_asin("https://www.very.co.uk/some-product/123.prd") is None


def test_extract_asin_gp_product_path():
    assert extract_asin("https://www.amazon.co.uk/gp/product/B01N5IB20Q/") == "B01N5IB20Q"


def test_extract_ean_from_ld_json_product():
    html = """
    <html><head>
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"Product","name":"Widget",
     "gtin13":"5060378730712",
     "offers":{"@type":"Offer","price":"19.99","priceCurrency":"GBP"}}
    </script>
    </head><body></body></html>
    """
    assert extract_ean("https://www.example-retailer.co.uk/p/widget", html) == "5060378730712"


def test_extract_ean_from_ld_json_graph_array():
    html = """
    <script type="application/ld+json">
    {"@context":"https://schema.org","@graph":[
        {"@type":"BreadcrumbList"},
        {"@type":"Product","name":"Widget","gtin":"01234565"}
    ]}
    </script>
    """
    assert extract_ean("https://www.example-retailer.co.uk/p/widget", html) == "01234565"


def test_extract_ean_from_microdata_fallback():
    html = """
    <div itemscope itemtype="https://schema.org/Product">
      <span itemprop="gtin13" content="5012345678900"></span>
    </div>
    """
    assert extract_ean("https://www.example-retailer.co.uk/p/widget", html) == "5012345678900"


def test_extract_ean_returns_none_when_absent():
    html = "<html><body><p>No structured data here.</p></body></html>"
    assert extract_ean("https://www.example-retailer.co.uk/p/widget", html) is None


def test_extract_ean_dispatches_to_argos_override():
    # Argos has no structured gtin field — the EAN is free text inside the
    # Product JSON-LD's description (see app/sources/argos.py). The generic
    # extractor alone would find nothing here; this proves RETAILER_EXTRACTORS
    # is actually wired up for www.argos.co.uk, not just unit-testable in
    # isolation.
    html = """
    <script type="application/ld+json">
    {"@context":"https://schema.org","@graph":[
        {"@type":"Product","name":"Widget","description":"Some blurb. EAN: 196388561070. More text."}
    ]}
    </script>
    """
    assert extract_ean("https://www.argos.co.uk/product/1234567", html) == "196388561070"


# --- Shopify variant links (5 Dec 2026: Warrior Whey 500g at £17.99 matched the 1kg barcode) ---

_SHOPIFY_PAGE = """
<html><head><script src="https://cdn.shopify.com/s/files/theme.js"></script>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Product","name":"Warrior Whey Protein (Clearance)",
 "gtin13":"5060756341364","offers":[{"@type":"Offer","price":"29.99","priceCurrency":"GBP"}]}
</script></head><body></body></html>
"""
_SHOPIFY_PRODUCT = {"variants": [
    {"id": 111, "title": "Salted Caramel / 1kg", "barcode": "5060756341364", "price": 2999},
    {"id": 222, "title": "Salted Caramel / 500g", "barcode": "5060756346888", "price": 1799},
    {"id": 333, "title": "Coconut / 500g", "barcode": "", "price": 1799},
]}
_SHOP_URL = "https://bodybuildingwarehouse.co.uk/products/warrior-whey-protein-clearance"


def _fake_shopify(monkeypatch, product=_SHOPIFY_PRODUCT):
    from app.matching import jsonld
    seen = []

    def fake_fetch(js_url):
        seen.append(js_url)
        return product
    monkeypatch.setattr(jsonld, "_fetch_shopify_product", fake_fetch)
    return seen


def test_shopify_variant_link_uses_that_variants_barcode(monkeypatch):
    seen = _fake_shopify(monkeypatch)
    url = _SHOP_URL + "?variant=222&source=aw&utm_medium=Affiliates"
    assert extract_ean(url, _SHOPIFY_PAGE) == "5060756346888"
    assert seen == [_SHOP_URL + ".js"]


def test_shopify_variant_without_barcode_gives_none_not_the_first_variants(monkeypatch):
    _fake_shopify(monkeypatch)
    assert extract_ean(_SHOP_URL + "?variant=333", _SHOPIFY_PAGE) is None


def test_shopify_page_price_follows_the_linked_variant(monkeypatch):
    from app.matching.jsonld import extract_price_pence
    _fake_shopify(monkeypatch)
    assert extract_price_pence(_SHOPIFY_PAGE, _SHOP_URL + "?variant=222") == 1799
    assert extract_price_pence(_SHOPIFY_PAGE) == 2999   # no URL: the page's JSON-LD, as before


def test_shopify_link_without_variant_keeps_the_page_barcode(monkeypatch):
    seen = _fake_shopify(monkeypatch)
    assert extract_ean(_SHOP_URL, _SHOPIFY_PAGE) == "5060756341364"
    assert seen == []


def test_shopify_product_json_unreadable_falls_back_to_page(monkeypatch):
    _fake_shopify(monkeypatch, product=None)
    assert extract_ean(_SHOP_URL + "?variant=222", _SHOPIFY_PAGE) == "5060756341364"


def test_non_shopify_page_with_variant_param_makes_no_request(monkeypatch):
    seen = _fake_shopify(monkeypatch)
    html = _SHOPIFY_PAGE.replace("cdn.shopify.com", "cdn.example.com")
    assert extract_ean("https://www.example-retailer.co.uk/products/widget?variant=222", html) == "5060756341364"
    assert seen == []
