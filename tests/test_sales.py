"""The sales explorer's data (app/sales.py, GET /sales.json): parsing
Amazon's All Orders report, upserting lines, and the sync windows."""
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app import models, sales
from app.main import app
from tests.conftest import AUTH_HEADERS

COLS = ["amazon-order-id", "merchant-order-id", "purchase-date", "last-updated-date", "order-status",
        "fulfillment-channel", "sales-channel", "product-name", "sku", "asin", "item-status", "quantity", "currency",
        "item-price", "item-tax", "shipping-price", "item-promotion-discount", "ship-promotion-discount",
        "ship-city", "ship-postal-code", "is-business-order", "order-item-id"]


def _report(*rows: dict) -> str:
    lines = ["\t".join(COLS)]
    for r in rows:
        lines.append("\t".join(str(r.get(c, "")) for c in COLS))
    return "\n".join(lines) + "\n"


def _line(oid="203-1", item="71", status="Shipped", channel="Amazon", price="21.39", qty="1",
          when="2026-12-01T10:00:00+00:00", asin="B0LEGO0001", **extra):
    return {"amazon-order-id": oid, "purchase-date": when, "last-updated-date": when, "order-status": status,
            "fulfillment-channel": channel, "product-name": "LEGO Privet Drive", "sku": "LEGO-PD", "asin": asin,
            "item-status": status, "quantity": qty, "currency": "GBP", "item-price": price, "ship-city": "Leeds",
            "ship-postal-code": "LS1", "is-business-order": "false", "order-item-id": item, **extra}


def test_parse_report_keeps_sales_fields_and_drops_addresses():
    rows = sales.parse_report(_report(
        _line(),
        _line(oid="203-2", item="72", channel="Merchant", status="Pending", price="", qty="2",
              **{"item-promotion-discount": "-2.00", "ship-promotion-discount": "-0.50", "shipping-price": "3.99"}),
        {"amazon-order-id": "", "purchase-date": "2026-12-01T10:00:00+00:00"},      # no order id: skipped
    ))
    assert len(rows) == 2
    a, b = rows
    assert a["channel"] == "FBA" and a["item_price"] == 2139 and a["quantity"] == 1 and a["asin"] == "B0LEGO0001"
    assert b["channel"] == "FBM" and b["item_price"] is None and b["quantity"] == 2
    assert b["promo_discount"] == -250 and b["shipping_price"] == 399
    assert not any("city" in k or "postal" in k for k in a)


def test_upsert_updates_status_instead_of_duplicating(db_session):
    sales.upsert(db_session, sales.parse_report(_report(_line(status="Pending"))))
    sales.upsert(db_session, sales.parse_report(_report(_line(status="Shipped"))))
    rows = db_session.query(models.SalesItem).all()
    assert len(rows) == 1 and rows[0].order_status == "Shipped"


def test_first_sync_walks_back_until_two_empty_windows(db_session):
    now = datetime(2026, 12, 3, tzinfo=timezone.utc)
    asked = []

    def fetch(start, end):
        asked.append((start, end))
        n = len(asked)
        return _report(_line(oid=f"o{n}", item=f"i{n}", when=(end - timedelta(days=1)).isoformat())) if n <= 3 else _report()
    written = sales.sync(db_session, now=now, fetch=fetch)
    assert written == 3 and len(asked) == 5                       # 3 with sales, then 2 empty
    assert all((e - s) == timedelta(days=sales.WINDOW_DAYS) for s, e in asked)
    assert asked[0][1] == now and asked[1][1] == asked[0][0]       # contiguous, newest first


def test_later_syncs_reread_the_last_35_days(db_session):
    now = datetime(2026, 12, 3, tzinfo=timezone.utc)
    sales.upsert(db_session, sales.parse_report(_report(_line())))
    asked = []
    sales.sync(db_session, now=now, fetch=lambda s, e: asked.append((s, e)) or _report())
    assert [(e - s).days for s, e in asked] == [30, 5]
    assert asked[-1][0] == now - timedelta(days=sales.RESYNC_DAYS)


def test_endpoint_returns_lines_and_titles_once(db_session, monkeypatch):
    client = TestClient(app)
    assert client.get("/sales.json").status_code == 401
    sales.upsert(db_session, sales.parse_report(_report(_line(), _line(oid="203-2", item="72", price="20.00"))))
    monkeypatch.setattr(sales, "_start_sync", lambda: None)
    sales._state.update(running=False, at=0.0, error=None)
    data = client.get("/sales.json", headers=AUTH_HEADERS).json()
    assert data["syncing"] is True                                   # stale, so a sync was started
    assert [i["price"] for i in data["items"]] == [21.39, 20.0]
    assert data["products"] == {"B0LEGO0001": "LEGO Privet Drive"}
    assert "title" not in data["items"][0]
    sales._state.update(running=False, at=0.0, error=None)


def test_estimate_fees_one_call_per_asin_and_price(db_session, monkeypatch):
    from app import spapi_client
    sales.upsert(db_session, sales.parse_report(_report(
        _line(oid="a", item="1", price="21.39"), _line(oid="b", item="2", price="21.39"),
        _line(oid="c", item="3", price="42.78", qty="2"),             # same unit price: same group
        _line(oid="d", item="4", price="25.00", channel="Merchant", asin="B0FBM00001"),
        _line(oid="e", item="5", price="", status="Pending"),          # no price yet: skipped
        _line(oid="f", item="6", price="21.39", status="Canceled"),    # cancelled: skipped
    )))
    calls = []

    def fake(db, asin, unit):
        calls.append((asin, unit))
        return spapi_client.FeesEstimateResult(referral_fee_pence=321, fba_fulfilment_fee_pence=280)
    monkeypatch.setattr(spapi_client, "get_fees_estimate", fake)
    slept = []
    assert sales.estimate_fees(db_session, sleep=slept.append) == 4
    assert sorted(calls) == [("B0FBM00001", 2500), ("B0LEGO0001", 2139)] and len(slept) == 1

    monkeypatch.setattr(sales, "get_config", lambda: {"vat_registered": False})
    fees = {i["order_id"]: i["fee"] for i in sales.list_sales(db_session)["items"]}
    assert fees["a"] == round((321 + 280) * 1.2 / 100, 2)          # FBA: referral + FBA fee, plus VAT
    assert fees["d"] == round(321 * 1.2 / 100, 2)                  # FBM: referral only
    assert fees["e"] is None
    assert sales.estimate_fees(db_session, sleep=slept.append) == 0   # nothing left to do


def test_parse_costs_simple_lines_and_sheet_export():
    simple, skipped = sales.parse_costs("ASIN,cost\nB0FPXG2R7J, £11.88\nb08mvwb4sc\t10.55\nnot a line\n1785214438,7")
    assert simple == {"B0FPXG2R7J": 1188, "B08MVWB4SC": 1055, "1785214438": 700} and skipped == 2

    header = ["Ref", "Date bought", "Supplier", "Brand", "Product", "ASIN", "SKU", "Units bought", "Cost per unit"]
    sheet = "\n".join(",".join(r) for r in [
        ["Stock & Sales"], header,
        ["BC-1", "", "Argos", "LEGO", "Privet Drive", "B0FPXG2R7J", "", "10", "10.00"],
        ["BC-2", "", "Argos", "LEGO", "Privet Drive", "B0FPXG2R7J", "", "30", "14.00"],
        ["BC-3", "", "eBay", "Hasbro", "Guess Who", "B08MVWB4SC", "", "72", "10.55"],
    ])
    costs, _ = sales.parse_costs(sheet)
    assert costs == {"B0FPXG2R7J": 1300, "B08MVWB4SC": 1055}       # averaged over units bought


def test_cost_endpoints(db_session):
    client = TestClient(app)
    assert client.post("/sales/costs", json={"asin": "B0FPXG2R7J", "cost": 11.88}).status_code == 401
    resp = client.post("/sales/costs", headers=AUTH_HEADERS, json={"asin": "b0fpxg2r7j", "cost": 11.88})
    assert resp.status_code == 200 and resp.json()["costs"]["B0FPXG2R7J"]["cost"] == 11.88
    assert client.post("/sales/costs", headers=AUTH_HEADERS, json={"asin": "nope", "cost": 1}).status_code == 422
    resp = client.post("/sales/costs/import", headers=AUTH_HEADERS, json={"text": "B08MVWB4SC,10.55\nB0FPXG2R7J,12"})
    assert resp.status_code == 200 and resp.json()["imported"] == 2
    assert resp.json()["costs"]["B0FPXG2R7J"]["source"] == "import"
    assert client.post("/sales/costs/import", headers=AUTH_HEADERS, json={"text": "nothing here"}).status_code == 422
    resp = client.post("/sales/costs", headers=AUTH_HEADERS, json={"asin": "B0FPXG2R7J", "cost": None})
    assert "B0FPXG2R7J" not in resp.json()["costs"]
