"""eBay hunt and daily report rules added 17 Dec 2026, each pinned to the
real listing that prompted it."""
from datetime import date

import pytest

from tools import daily_scan as ds
from tools import ebay_hunt as eh

YUBI_5NFC = {"asin": "B07HBD71HL", "brand": "Yubico", "set": None, "ref": 5500,
             "title": "Yubico - YubiKey 5 NFC - Two Factor Authentication USB and NFC Security Key, Fits USB-A ports",
             "eans": ["5060408461426"]}


@pytest.fixture
def keyword_mode():
    eh.MODE["keyword"] = True
    yield
    eh.MODE["keyword"] = False


# --------------------------------------------------------------- name search

def test_name_query_takes_the_product_name_after_the_brand():
    assert eh.name_query(YUBI_5NFC) == ["yubico", "yubikey", "5", "nfc"]


def test_name_query_folds_accents_and_needs_two_words():
    assert eh.name_query({"brand": "Pokémon", "title": "Pokémon Trading Card Game Battle Academy Set"}) == \
        ["pokemon", "trading", "card", "game", "battle", "academy"]
    assert eh.name_query({"brand": "Acme", "title": "Acme Widget"}) is None
    assert eh.name_query({"brand": "", "title": "YubiKey 5 NFC"}) is None


@pytest.mark.parametrize("title, ok", [
    ("YubiKey 5 NFC Security Key Yubico", True),
    ("Yubico Yubikey 5c nfc", False),            # 5C is another key
    ("Yubico YubiKey 5 Nano", False),
])
def test_words_match_needs_every_word_as_itself(title, ok):
    assert eh._words_match(eh.name_query(YUBI_5NFC), title) is ok


def test_keyword_search_uses_model_code_else_name(keyword_mode):
    ninja = {"brand": "Ninja", "title": "Ninja Detect 1200W Power Blender Pro, Black TB201UK", "set": None}
    assert eh.search_params(ninja)["q"] == "Ninja TB201UK"
    assert eh.search_params(YUBI_5NFC)["q"] == "yubico yubikey 5 nfc"
    assert eh.search_params({"brand": "LEGO", "set": "76244", "title": "LEGO 76244 Marvel"}) is None


def test_name_hit_is_flagged_for_a_look(keyword_mode):
    item = {"title": "YubiKey 5 NFC Security Key Yubico", "price": {"value": "39.30"}, "legacyItemId": "237249661999",
            "shippingOptions": [{"shippingCost": {"value": "0.00"}}], "seller": {"username": "x", "feedbackScore": 35}}
    other = {**item, "title": "Yubico YubiKey 5C NFC", "legacyItemId": "1"}
    out = eh._acceptable(YUBI_5NFC, eh.search_params(YUBI_5NFC), [item, other])
    assert [o["item"] for o in out] == ["237249661999"]
    assert any(f.startswith("matched by name") for f in out[0]["flags"])


# --------------------------------------------------------------- variants

def _opt(gtin, key, price):
    return {"gtin": gtin, "price": {"value": price}, "shippingOptions": [{"shippingCost": {"value": "0.00"}}],
            "localizedAspects": [{"name": "YUBICO KEY", "value": key}, {"name": "Brand", "value": "Yubico"}]}


# a private seller's listing (117558472574), 17 Dec: £22.02 in search, the 5 NFC option £41.78
GROUP = [_opt("5060408465295", "YUBICO KEY USB A", "22.02"), _opt("5060408465301", "YUBICO KEY USB C", "24.10"),
         _opt("5060408461426", "YUBIKEY 5 NFC USB A", "41.78")]


def test_pick_variant_by_barcode():
    it, how = eh.pick_variant(YUBI_5NFC, GROUP)
    assert (it["price"]["value"], how) == ("41.78", "barcode")


def test_pick_variant_by_option_name_without_barcode():
    it, how = eh.pick_variant({**YUBI_5NFC, "eans": []}, GROUP)
    assert (it["price"]["value"], how) == ("41.78", "option name")


def test_pick_variant_gives_up_when_options_cant_be_told_apart():
    c = {"brand": "Yubico", "title": "Yubico Security Key NFC - Black", "eans": []}
    it, how = eh.pick_variant(c, GROUP)
    assert it is None and "options" in how


# --------------------------------------------------------------- seller / season / floor

@pytest.mark.parametrize("fb, qty, risky", [(1, 10, True), (0, 1, True), (4, 1, False), (148, 2, False), (None, 5, False)])
def test_seller_risk(fb, qty, risky):
    assert bool(eh.seller_risk(fb, qty)) is risky


@pytest.mark.parametrize("title, day, stale", [
    ("LEGO Friends Advent Calendar 2025 for 6+ Year Old Girls", date(2026, 12, 17), True),
    ("LEGO Friends Advent Calendar", date(2026, 12, 17), True),
    ("LEGO City Advent Calendar 2026", date(2026, 10, 1), False),
    ("Wall Calendar 2027", date(2026, 12, 17), False),
    ("Beano Annual 2026", date(2026, 12, 17), True),
    ("LEGO Technic Racing Plane 42117", date(2026, 12, 17), False),
    # 17 Dec: "Adventures in the Spiderverse" read as an advent calendar
    ("LEGO 76244 Marvel Miles Morales vs. Morbius, Adventures in the Spiderverse", date(2026, 12, 17), False),
])
def test_stale_seasonal(title, day, stale):
    assert bool(eh.stale_seasonal(title, day)) is stale


def test_cheap_products_are_searched_now(monkeypatch):
    c = {"asin": "B0CHEAP", "brand": "Barry M", "title": "Barry M lip paint", "set": None, "ref": 650,
         "eans": ["5019301000000"]}
    assert eh.skip_reason(c, None, False) is None
    # an old fail on the £8 floor alone doesn't count any more
    assert eh.skip_reason(c, {"why": ["price 650"], "safe_max": 300, "roi": 0.1}, False) is None
    assert eh.skip_reason(c, {"why": ["demand 0/mo"]}, False) == "failed on Amazon in an earlier check"


# --------------------------------------------------------------- report

def _row(**kw):
    base = {"asin": "B0D8QP7NWR", "brand": "Ninja", "title": "Ninja Detect 1200W Power Blender Pro, Black TB201UK",
            "verdict": "BUY", "profit": 3974, "roi": 0.69, "monthly": 100, "safe_max": 8877, "window": False,
            "listing": {"total": 5791, "account": "INDIVIDUAL", "qty": 1, "returns": False},
            "ebay": [{"total": 5791, "item": "840059056244", "url": "u", "seller": "private_seller", "feedback": 4,
                      "flags": ["part? base unit"]}]}
    return {**base, **kw}


def test_flagged_buy_goes_to_check_first():
    f = ds._find(_row(), set())
    assert f["check"] == ["part? base unit"] and not f["left_out"]


def test_brand_name_flag_is_only_a_note():
    r = _row(ebay=[{**_row()["ebay"][0], "flags": ["no 'Mattel Games' in title"]}])
    f = ds._find(r, set())
    assert not f["check"] and "no 'Mattel Games' in title" in f["notes"]


@pytest.mark.parametrize("brand, title, account, out", [
    ("Aico", "Aico Detector, White, EI3018", "INDIVIDUAL", True),
    ("FireAngel", "FireAngel FA6813 Portable Carbon Monoxide Detector", "BUSINESS", True),
    ("Yves Saint Laurent", "YSL Y EDP 100ML", "INDIVIDUAL", True),
    ("Yves Saint Laurent", "YSL Y EDP 100ML", "BUSINESS", False),
    ("Yubico", "Yubico YubiKey 5Ci", "INDIVIDUAL", False),
])
def test_standing_rules(brand, title, account, out):
    assert bool(ds.left_out(brand, title, account)) is out


def test_business_perfume_needs_an_invoice_check():
    r = _row(brand="Yves Saint Laurent", title="YSL Y EDP 100ML",
             listing={**_row()["listing"], "account": "BUSINESS"},
             ebay=[{**_row()["ebay"][0], "flags": []}])
    assert ds._find(r, set())["check"] == ["perfume: ask for the invoice before buying"]
