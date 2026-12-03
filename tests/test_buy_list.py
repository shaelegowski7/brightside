"""The Buys tab (app/buy_list.py, /buys endpoints): scanner finds landing in
the Scanner section, confirm/bin/bought moves, and buys added by hand."""
from fastapi.testclient import TestClient

from app import buy_list, keepa_client, models, pipeline, resolver
from app.main import app
from app.sources.base import RawDeal
from tests.conftest import AUTH_HEADERS, TEST_USER_EMAIL
from tests.test_pipeline import _APP_CFG, _decision_cfg, _fee_provider, _stage2

_seq = iter(range(1, 10_000))


def _deal_product_score(db, *, buy=1000, source="argos_clearance", url="https://www.argos.co.uk/product/123",
                        asin="B000WIDGT1", deal_url=None):
    product = db.query(models.Product).filter_by(asin=asin).first()
    if product is None:
        product = models.Product(asin=asin, title="Widget (Amazon title)", matched_via="jsonld", confidence="high")
        db.add(product)
        db.flush()
    deal = models.Deal(source=source, retailer="Argos", title="Widget", url=deal_url or f"{url}?d={next(_seq)}",
                       retailer_url=url, product_id=product.id, buy_price=buy)
    db.add(deal)
    db.flush()
    score = models.Score(deal_id=deal.id, sell_price=2400, net_profit=517, roi=0.517, est_monthly_sales=60,
                         flags_json=["estimated_fees"], verdict="PASS_WITH_FLAGS")
    db.add(score)
    db.commit()
    return deal, product, score


def test_scanner_find_lands_as_new_and_refreshes_while_waiting(db_session):
    item = buy_list.add_from_scanner(db_session, *_deal_product_score(db_session))
    assert item.status == "new" and item.source == "scanner"
    assert item.title == "Widget (Amazon title)" and item.buy_price == 1000 and item.net_profit == 517
    assert item.flags_json == ["estimated_fees"]

    again = buy_list.add_from_scanner(db_session, *_deal_product_score(db_session, buy=900))
    assert again.id == item.id and again.buy_price == 900          # same product + shop: refreshed, not duplicated
    assert db_session.query(models.DealItem).count() == 1


def test_confirmed_buys_stay_put_and_bin_stops_repeats(db_session):
    item = buy_list.add_from_scanner(db_session, *_deal_product_score(db_session))
    buy_list.update_item(db_session, item.id, user_email=TEST_USER_EMAIL, status="buy")
    assert buy_list.add_from_scanner(db_session, *_deal_product_score(db_session, buy=800)) is None
    assert db_session.get(models.DealItem, item.id).buy_price == 1000   # confirmed snapshot unchanged

    buy_list.update_item(db_session, item.id, user_email=TEST_USER_EMAIL, status="bin")
    assert buy_list.add_from_scanner(db_session, *_deal_product_score(db_session, buy=1000)) is None
    cheaper = buy_list.add_from_scanner(db_session, *_deal_product_score(db_session, buy=700))
    assert cheaper is not None and cheaper.id != item.id and cheaper.status == "new"


def test_barcode_scans_are_not_scanner_finds(db_session):
    found = _deal_product_score(db_session, source="scan", url="scan:5010993834694:abc")
    assert buy_list.add_from_scanner(db_session, *found) is None


def test_pipeline_pass_adds_to_scanner_section(db_session, monkeypatch):
    raw = RawDeal(source="hotukdeals", retailer="Amazon", title="Widget Deal",
                  url="https://www.hotukdeals.com/deals/widget-deal-1", buy_price_pence=1000, image_url=None)
    monkeypatch.setattr(resolver, "resolve", lambda url, key="": resolver.ResolvedDeal(
        final_url="https://www.amazon.co.uk/dp/B000WIDGT1", html="<html></html>", status_code=200, blocked=False))
    monkeypatch.setattr(keepa_client, "stage1_screen", lambda db, codes, is_ean, **_: {
        "B000WIDGT1": keepa_client.Stage1Result(asin="B000WIDGT1", title="Widget", category="Toys & Games",
                                                sales_rank=20000, est_sell_price_pence=2400, rank_history_days=200)})
    monkeypatch.setattr(keepa_client, "stage2_full", lambda db, asins, **_: {"B000WIDGT1": _stage2(asin="B000WIDGT1")})
    import app.discord_notifier as dn
    monkeypatch.setattr(dn, "send_ping", lambda webhook_url, embed: True)

    pipeline.process_deal(db_session, raw, _decision_cfg(), _fee_provider(), _APP_CFG)

    items = db_session.query(models.DealItem).all()
    assert len(items) == 1 and items[0].status == "new" and items[0].asin == "B000WIDGT1"
    assert items[0].net_profit == 517


def test_endpoints(db_session):
    client = TestClient(app)
    assert client.get("/buys.json").status_code == 401
    assert client.post("/buys", json={"title": "x"}).status_code == 401

    resp = client.post("/buys", headers=AUTH_HEADERS, json={
        "title": "LEGO 71495", "asin": " b0dwdtsfls ", "retailer": "eBay", "retailer_url": "https://www.ebay.co.uk/itm/1",
        "buy_price": 1250, "sell_price": 2799, "net_profit": 600, "qty": 2})
    assert resp.status_code == 200
    made = resp.json()
    assert made["status"] == "buy" and made["source"] == "manual" and made["asin"] == "B0DWDTSFLS"
    assert made["roi"] == 0.48 and made["created_by"] == TEST_USER_EMAIL
    assert made["amazon_url"] == "https://www.amazon.co.uk/dp/B0DWDTSFLS"
    assert made["selleramp_url"] == "https://sas.selleramp.com/sas/lookup?search_term=B0DWDTSFLS&asin=B0DWDTSFLS"

    assert client.post("/buys", headers=AUTH_HEADERS, json={"title": "  "}).status_code == 422
    assert client.post("/buys", headers=AUTH_HEADERS, json={"title": "x", "status": "maybe"}).status_code == 422

    moved = client.patch(f"/buys/{made['id']}", headers=AUTH_HEADERS, json={"status": "bought", "notes": " 2 from eBay "})
    assert moved.status_code == 200
    assert moved.json()["status"] == "bought" and moved.json()["notes"] == "2 from eBay"
    assert moved.json()["status_changed_by"] == TEST_USER_EMAIL
    assert client.patch(f"/buys/{made['id']}", headers=AUTH_HEADERS, json={"status": "gone"}).status_code == 422
    assert client.patch("/buys/999999", headers=AUTH_HEADERS, json={"status": "bin"}).status_code == 404

    data = client.get("/buys.json", headers=AUTH_HEADERS).json()
    assert [i["title"] for i in data["items"]] == ["LEGO 71495"]
    assert data["scanner_on"] is False          # config.yaml: live_pipeline.enabled false since Oct
