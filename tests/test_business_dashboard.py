"""The business dashboard (GET /dashboard.json): parsing the Google Sheet's
rows as the Sheets API returns them, joining them to Seller Central stock
counts, and the plain-English mismatch flags. No network: the sheet rows
and Amazon rows are built here."""
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import business_dashboard as bd
from app import google_sheet as gs
from app.main import app
from tests.conftest import AUTH_HEADERS

HEADER = ["Ref", "Date bought", "Supplier", "Brand", "Product", "ASIN", "SKU", "Units bought", "Unit cost",
          "Shipping in", "Prep & other", "Total cost", "Cost per unit", "Status", "Units sold", "Units left",
          "Stock value", "Avg sale price", "Gross sales", "Amazon fees", "Net received", "Cost of units sold",
          "Profit", "Margin", "ROI", "Date sold out", "Days to clear", "Notes"]


def _row(ref, product, asin, status, bought, sold, left, cpu, *, profit=None, sku="", gross=None, cogs=None):
    r = [""] * len(HEADER)
    vals = {"Ref": ref, "Date bought": "01/11/2026", "Supplier": "Argos", "Brand": "LEGO", "Product": product,
            "ASIN": asin, "SKU": sku, "Units bought": bought, "Cost per unit": cpu, "Status": status,
            "Units sold": sold, "Units left": left, "Stock value": left * cpu, "Total cost": bought * cpu,
            "Profit": profit, "Gross sales": gross, "Cost of units sold": cogs}
    for k, v in vals.items():
        r[HEADER.index(k)] = "" if v is None else v
    return r


def _sheet_rows():
    return [
        ["§"], ["One row per buy. Fill the white cells..."], HEADER,
        _row("BC-001", "LEGO 71495", "b0dwdtsfls", "At Amazon", 4, 1, 3, 12.5, profit=6.0, gross=30.0, cogs=12.5,
             sku="LEGO-71495-FBA"),
        _row("BC-002", "Bop It Extreme", "B09JDMZ8X4", "Ordered", 2, 0, 2, 17.88),
        _row("BC-003", "Aico Ei3018", "B07T98V6YW", "Sold out", 1, 1, 0, 25.92, profit=13.0, gross=52.99, cogs=25.92),
        _row("BC-004", "Ghost stock", "B000GHOST1", "At Amazon", 2, 0, 2, 10.0),
        [""] * 5,                                   # blank formula row, skipped
        ["BC-999", "", "", "", ""],                 # ref but no product, skipped
    ]


def _inv(asin, sku, fulfillable=0, inbound=0, reserved=0):
    return {"asin": asin, "sku": sku, "name": f"Amazon {asin}", "fulfillable": fulfillable, "inbound": inbound,
            "reserved": reserved, "unfulfillable": 0, "researching": 0, "total": fulfillable + inbound + reserved}


def test_num_parses_sheet_values():
    assert gs.num(12) == 12.0
    assert gs.num("£1,234.50") == 1234.5
    assert gs.num("-£4.20") == -4.2
    assert gs.num("37.5%") == pytest.approx(0.375)
    assert gs.num("") is None and gs.num("Sold out") is None and gs.num(None) is None
    assert gs.num(True) is None


def test_parse_stock_finds_header_and_skips_empty_rows():
    buys = gs.parse_stock(_sheet_rows())
    assert [b.ref for b in buys] == ["BC-001", "BC-002", "BC-003", "BC-004"]
    first = buys[0]
    assert first.asin == "B0DWDTSFLS"          # upper-cased
    assert first.units_left == 3 and first.cost_per_unit == 12.5 and first.sku == "LEGO-71495-FBA"


def test_parse_stock_without_header_raises():
    with pytest.raises(gs.SheetError):
        gs.parse_stock([["no", "header", "here"]])


def test_parse_table_monthly_and_expenses():
    monthly = gs.parse_table([
        ["BRIGHTSIDE COMMERCE LTD  ·  Monthly cash"], ["note"],
        ["Month", "Buys", "Units bought", "Spent on stock", "Expenses", "Amazon payout received", "Net cash"],
        ["October 2026", 305, 305, 4580.76, 409.18, 132.28, -4857.66],
        ["November 2026", 280, 280, "£6,154.30", 211.07, "", -4393.81],
        [], ["after the gap is ignored"],
    ], "Month")
    assert [m["month"] for m in monthly] == ["October 2026", "November 2026"]
    assert monthly[1]["spent_on_stock"] == 6154.30
    assert monthly[1]["amazon_payout_received"] == ""

    expenses = gs.parse_table([
        ["Expenses"], ["Date", "Category", "Description", "Supplier", "Amount"],
        ["07/08/2026", "Equipment", "Label printer", "Tiktok", 59.79],
    ], "Date")
    assert expenses == [{"date": "07/08/2026", "category": "Equipment", "description": "Label printer",
                         "supplier": "Tiktok", "amount": 59.79}]


def _combined(**over):
    args = dict(
        buys=gs.parse_stock(_sheet_rows()),
        monthly=[], expenses=[{"amount": 20.0}],
        inventory=[_inv("B0DWDTSFLS", "LEGO-71495-FBA", fulfillable=3), _inv("B0EXTRA001", "X-1", fulfillable=5)],
        listings=[{"sku": "LEGO-71495-FBA", "asin": "B0DWDTSFLS", "title": "LEGO 71495", "status": ["BUYABLE"],
                   "condition": "new_new", "created": "", "price": 27.99, "channel": "FBA", "fbm_quantity": None,
                   "issues": []},
                  {"sku": "VOLVO", "asin": "1785214438", "title": "Volvo manual", "status": ["DISCOVERABLE"],
                   "condition": "new_new", "created": "", "price": 25.0, "channel": "FBA", "fbm_quantity": None,
                   "issues": [{"severity": "ERROR", "message": "Bad Is Used By Who"},
                              {"severity": "WARNING", "message": "US listing"}]}],
        orders=[{"date": "2026-12-01", "status": "Shipped", "channel": "FBA", "items": 2, "total": 50.0},
                {"date": "2026-12-01", "status": "Canceled", "channel": "FBA", "items": 1, "total": 0.0},
                {"date": "2026-11-30", "status": "Unshipped", "channel": "FBM", "items": 1, "total": 26.99}],
        today=date(2026, 12, 2),
    )
    args.update(over)
    return bd.combine(**args)


def test_sheet_kpis_and_buy_list():
    sheet = _combined()["sheet"]
    k = sheet["kpis"]
    assert k["units_in_stock"] == 7               # 3 + 2 + 2; the sold-out row has none left
    assert k["stock_value"] == pytest.approx(3 * 12.5 + 2 * 17.88 + 2 * 10.0)
    assert k["profit"] == 19.0 and k["expenses"] == 20.0 and k["net_profit"] == -1.0
    assert [b["ref"] for b in sheet["buy_list"]] == ["BC-001", "BC-002", "BC-004"]
    statuses = [s["status"] for s in sheet["by_status"]]
    assert statuses.index("Ordered") < statuses.index("At Amazon") < statuses.index("Sold out")


def test_stock_rows_join_and_flags():
    rows = {r["asin"]: r for r in _combined()["stock"]}
    lego = rows["B0DWDTSFLS"]
    assert lego["sheet_at_amazon"] == 3 and lego["fulfillable"] == 3 and lego["flag"] is None
    assert lego["price"] == 27.99 and lego["channel"] == "FBA"
    assert "Amazon shows none" in rows["B000GHOST1"]["flag"]
    assert "the sheet doesn't" in rows["B0EXTRA001"]["flag"]
    assert rows["B09JDMZ8X4"]["sheet_on_way"] == 2 and rows["B09JDMZ8X4"]["flag"] is None
    assert rows["B09JDMZ8X4"]["todo"] == "Not listed on Amazon yet"   # ordered, no listing
    assert lego["todo"] is None
    # Flagged rows sort first.
    stock = _combined()["stock"]
    assert all(r["flag"] for r in stock[:2])


def test_amazon_section_lists_only_error_problems():
    amazon = _combined()["amazon"]
    assert amazon["fulfillable"] == 8 and amazon["listings"] == 2 and amazon["listings_buyable"] == 1
    assert [p["sku"] for p in amazon["listing_problems"]] == ["VOLVO"]
    assert [i["severity"] for i in amazon["listing_problems"][0]["issues"]] == ["ERROR"]


def test_orders_exclude_cancelled_and_fill_every_day():
    orders = _combined()["orders"]
    assert orders["orders"] == 2 and orders["cancelled"] == 1 and orders["revenue"] == 76.99
    assert orders["to_ship"] == 1 and orders["fbm"] == 1
    assert len(orders["per_day"]) == 30 and orders["per_day"][-1] == {
        "date": "2026-12-02", "orders": 0, "items": 0, "revenue": 0.0}
    assert orders["per_day"][-2]["orders"] == 1 and orders["per_day"][-2]["revenue"] == 50.0


def test_missing_sources_are_left_out_not_zeroed():
    out = _combined(buys=None, monthly=None, expenses=None, orders=None)
    assert "sheet" not in out and "orders" not in out
    assert "amazon" in out and out["stock"]          # Amazon-only stock rows still show
    assert all(r["flag"] is None for r in out["stock"])  # nothing to compare against, so no mismatch flags
    out = bd.combine(buys=None, monthly=None, expenses=None, inventory=None, listings=None, orders=None)
    assert out == {}


def test_endpoint_requires_auth_and_reports_sources(monkeypatch):
    client = TestClient(app)
    assert client.get("/dashboard.json").status_code == 401

    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_JSON", raising=False)
    from app import seller_central as sc
    monkeypatch.setattr(sc, "fba_inventory", lambda: sc.Page([_inv("B0DWDTSFLS", "S", fulfillable=1)]))
    monkeypatch.setattr(sc, "listings", lambda: sc.Page([]))

    def boom():
        raise sc.SellerCentralError("Orders request failed")
    monkeypatch.setattr(sc, "recent_orders", boom)
    bd._cache.clear()

    # No sheet linked (config.yaml dashboard.sheet_id empty): Seller Central only, no sheet source at all.
    monkeypatch.setattr(bd, "get_config", lambda: {"dashboard": {"sheet_id": ""}})
    resp = client.get("/dashboard.json", headers=AUTH_HEADERS)
    assert resp.status_code == 200
    data = resp.json()
    assert "sheet" not in data["sources"] and "sheet" not in data
    assert data["sources"]["inventory"] == {"ok": True, "rows": 1, "partial": False}
    assert data["sources"]["orders"]["ok"] is False
    assert data["amazon"]["fulfillable"] == 1 and "orders" not in data

    # A sheet linked but no service-account key: reported, rest still works.
    bd._cache.clear()
    monkeypatch.setattr(bd, "get_config", lambda: {"dashboard": {"sheet_id": "abc"}})
    data = client.get("/dashboard.json", headers=AUTH_HEADERS).json()
    assert data["sources"]["sheet"]["ok"] is False and "GOOGLE_SERVICE_ACCOUNT_JSON" in data["sources"]["sheet"]["error"]
    assert data["amazon"]["fulfillable"] == 1
    bd._cache.clear()


def _listing(sku, *, errors=(), status=("BUYABLE", "DISCOVERABLE"), updated="2026-12-03T10:34:56Z"):
    return {"sku": sku, "asin": "B0" + sku, "title": f"Item {sku}", "status": list(status), "condition": "new_new",
            "created": "", "last_updated": updated, "price": 10.0, "channel": "FBA", "fbm_quantity": None,
            "issues": [{"severity": "ERROR", "message": m} for m in errors]}


def test_listing_problems_show_buyable_and_put_unbuyable_first():
    out = _combined(listings=[_listing("A", errors=["minor"]), _listing("B", errors=["blocks"], status=["DISCOVERABLE"])])
    probs = out["amazon"]["listing_problems"]
    assert [p["sku"] for p in probs] == ["B", "A"]
    assert probs[0]["buyable"] is False and probs[1]["buyable"] is True
    assert probs[0]["last_updated"] == "2026-12-03T10:34:56Z"


def _stub_amazon(monkeypatch, listings_rows):
    from app import seller_central as sc
    calls = {"inventory": 0, "listings": 0, "orders": 0}

    def inv():
        calls["inventory"] += 1
        return sc.Page([])

    def lis():
        calls["listings"] += 1
        return sc.Page(list(listings_rows()))

    def orders():
        calls["orders"] += 1
        return sc.Page([])
    monkeypatch.setattr(sc, "fba_inventory", inv)
    monkeypatch.setattr(sc, "listings", lis)
    monkeypatch.setattr(sc, "recent_orders", orders)
    monkeypatch.setattr(bd, "get_config", lambda: {"dashboard": {"sheet_id": ""}})
    bd._cache.clear()
    return calls


def test_listings_recheck_skips_orders_and_is_rate_limited(monkeypatch):
    rows = [[_listing("A", errors=["bad value"])]]
    calls = _stub_amazon(monkeypatch, lambda: rows[0])
    first = bd.get_dashboard()
    assert len(first["amazon"]["listing_problems"]) == 1

    rows[0] = [_listing("A")]                          # fixed on Amazon's side
    assert len(bd.get_dashboard(refresh="listings")["amazon"]["listing_problems"]) == 1   # under 15s: cached
    bd._cache["state"]["listings_at"] -= bd.LISTINGS_MIN_REFRESH_SECONDS
    again = bd.get_dashboard(refresh="listings")
    assert again["amazon"]["listing_problems"] == []
    assert calls == {"inventory": 2, "listings": 2, "orders": 1}   # orders not re-read
    bd._cache.clear()


def test_recheck_one_listing_updates_the_cached_dashboard(monkeypatch):
    from app import seller_central as sc
    _stub_amazon(monkeypatch, lambda: [_listing("A", errors=["bad"]), _listing("B", errors=["also bad"])])
    bd.get_dashboard()
    monkeypatch.setattr(sc, "listing_item", lambda sku: _listing(sku))
    out = bd.recheck_listing("A")
    assert out["recheck"]["fixed"] is True and out["recheck"]["sku"] == "A"
    assert [p["sku"] for p in out["amazon"]["listing_problems"]] == ["B"]

    monkeypatch.setattr(sc, "listing_item", lambda sku: _listing(sku, errors=["still bad"], status=["DISCOVERABLE"]))
    out = bd.recheck_listing("B")
    assert out["recheck"]["fixed"] is False and out["recheck"]["errors"] == ["still bad"]
    assert out["amazon"]["listing_problems"][0]["checked_at"] == out["recheck"]["checked_at"]
    bd._cache.clear()


def test_listing_item_reads_one_sku(monkeypatch):
    from app import seller_central as sc, spapi_client
    seen = {}
    monkeypatch.setattr(sc, "_ids", lambda: ("SELLER", "MKT"))

    def fake_get(path, params):
        seen["path"], seen["params"] = path, params
        return {"sku": "HAYNES/1", "summaries": [{"asin": "1785214438", "itemName": "Volvo", "status": ["DISCOVERABLE"],
                                                  "lastUpdatedDate": "2026-12-03T10:34:56Z"}],
                "issues": [{"severity": "ERROR", "message": "Is Used By Who"}]}
    monkeypatch.setattr(spapi_client, "_get", fake_get)
    row = sc.listing_item("HAYNES/1")
    assert seen["path"].endswith("/items/SELLER/HAYNES%2F1")
    assert row["last_updated"] == "2026-12-03T10:34:56Z" and row["issues"][0]["message"] == "Is Used By Who"
    monkeypatch.setattr(spapi_client, "_get", lambda path, params: None)
    with pytest.raises(sc.SellerCentralError):
        sc.listing_item("X")


def test_recheck_endpoint(monkeypatch):
    from app import seller_central as sc
    client = TestClient(app)
    assert client.post("/dashboard/recheck-listing", json={"sku": "A"}).status_code == 401
    _stub_amazon(monkeypatch, lambda: [_listing("A", errors=["bad"])])
    monkeypatch.setattr(sc, "listing_item", lambda sku: _listing(sku))
    resp = client.post("/dashboard/recheck-listing", headers=AUTH_HEADERS, json={"sku": "A"})
    assert resp.status_code == 200 and resp.json()["recheck"]["fixed"] is True

    def down(sku):
        raise sc.SellerCentralError("Couldn't get that listing from Amazon")
    monkeypatch.setattr(sc, "listing_item", down)
    resp = client.post("/dashboard/recheck-listing", headers=AUTH_HEADERS, json={"sku": "A"})
    assert resp.status_code == 502 and "Couldn't get" in resp.json()["detail"]
    assert client.get("/dashboard.json?refresh=listings", headers=AUTH_HEADERS).status_code == 200
    bd._cache.clear()


def test_offer_row_leaves_out_our_offers_and_splits_fba_fbm():
    from app import seller_central as sc
    payload = {"ASIN": "b0x", "Summary": {
        "NumberOfOffers": [{"condition": "new", "fulfillmentChannel": "Amazon", "OfferCount": 3},
                           {"condition": "new", "fulfillmentChannel": "Merchant", "OfferCount": 2}],
        "BuyBoxPrices": [{"condition": "New", "ListingPrice": {"Amount": 20.0}, "Shipping": {"Amount": 0}}]},
        "Offers": [
            {"SellerId": "ME", "IsFulfilledByAmazon": True, "ListingPrice": {"Amount": 18.0}, "Shipping": {"Amount": 0},
             "IsBuyBoxWinner": True, "SubCondition": "new"},
            {"SellerId": "S1", "IsFulfilledByAmazon": True, "ListingPrice": {"Amount": 19.5}, "Shipping": {"Amount": 0}},
            {"SellerId": "S2", "IsFulfilledByAmazon": False, "ListingPrice": {"Amount": 15.0}, "Shipping": {"Amount": 2.99}},
            {"SellerId": "S3", "IsFulfilledByAmazon": False, "ListingPrice": {"Amount": 12.0}, "Shipping": {"Amount": 0},
             "SubCondition": "used"},
        ]}
    row = sc._offer_row(payload, "ME")
    assert row == {"asin": "B0X", "lowest_fba": 19.5, "lowest_fbm": 17.99, "fba_offers": 3, "fbm_offers": 2,
                   "buy_box": 20.0, "buy_box_ours": True}


def test_lowest_prices_batches_20_and_waits_between_calls(monkeypatch):
    from app import seller_central as sc, spapi_client
    monkeypatch.setattr(sc, "_ids", lambda: ("ME", "MKT"))
    sent, slept = [], []

    def fake_post(path, body):
        sent.append([r["uri"].split("/")[-2] for r in body["requests"]])
        return {"responses": [{"status": {"statusCode": 200}, "body": {"payload": {"ASIN": a, "Offers": []}}}
                              for a in sent[-1]]}
    monkeypatch.setattr(spapi_client, "_post", fake_post)
    page = sc.lowest_prices([f"B{n:09d}" for n in range(45)] + ["", None], sleep=slept.append)
    assert [len(b) for b in sent] == [20, 20, 5] and len(page.rows) == 45
    assert slept == [sc.PRICING_GAP_SECONDS] * 2


def test_get_prices_fetches_in_background_and_caches(monkeypatch):
    from app import seller_central as sc
    _stub_amazon(monkeypatch, lambda: [_listing("A")])
    calls = []
    monkeypatch.setattr(sc, "lowest_prices", lambda asins: calls.append(list(asins)) or sc.Page(
        [{"asin": a, "lowest_fba": 9.99, "lowest_fbm": None, "fba_offers": 1, "fbm_offers": 0,
          "buy_box": 9.99, "buy_box_ours": False} for a in asins]))
    monkeypatch.setattr(bd, "_start_price_fetch", bd._fetch_prices)       # run inline for the test
    bd._prices.update(rows={}, at=0.0, running=False, error=None, partial=False)

    first = bd.get_prices()
    assert first["updating"] is True and first["prices"] == {}            # reply comes before the fetch lands
    second = bd.get_prices()
    assert second["updating"] is False and second["prices"]["B0A"]["lowest_fba"] == 9.99
    assert calls == [["B0A"]]
    bd.get_prices(refresh=True)                                            # under 2 minutes old: not refetched
    assert len(calls) == 1
    bd._prices.update(rows={}, at=0.0, running=False, error=None, partial=False)
    bd._cache.clear()


def test_to_ship_counts_only_unshipped_fbm_orders():
    o = lambda status, channel: {"date": "2026-12-01", "status": status, "channel": channel, "items": 1, "total": 10.0}
    orders = _combined(orders=[
        o("Unshipped", "FBM"), o("PartiallyShipped", "FBM"),   # ours to post: counted
        o("Pending", "FBM"),                                     # payment not confirmed yet
        o("Shipped", "FBM"), o("Canceled", "FBM"),
        o("Unshipped", "FBA"), o("Pending", "FBA"),              # Amazon ships these
    ])["orders"]
    assert orders["to_ship"] == 2
