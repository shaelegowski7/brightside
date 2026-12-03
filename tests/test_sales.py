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
