"""Backs GET /dashboard.json: the Brightside Google Sheet (what we bought,
what it cost, what sold) joined to live Seller Central data (FBA stock
counts, listings and their problems, recent orders).

`combine` is pure -- it takes already-fetched data -- so tests exercise the
joining and the mismatch rules without any network. `get_dashboard` does
the fetching, with a short in-process cache because the Orders API allows
roughly one call a minute once its burst is used up."""
from __future__ import annotations

import threading
import time
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone

from . import google_sheet, seller_central
from .config import get_config

CACHE_SECONDS = 600
MIN_REFRESH_SECONDS = 60
# "Recheck with Amazon" on Needs attention re-reads listings + stock only
# (5 and 2 requests/second allowed), so it can run far more often than a
# full refresh, which also pulls orders (about one call a minute).
LISTINGS_MIN_REFRESH_SECONDS = 15

# Sheet statuses, in the order stock moves through them.
PIPELINE = ["Ordered", "In transit", "At home", "At Amazon"]
CLOSED = {"sold out", "returned"}
# Order statuses an FBM order still needs posting in.
TO_SHIP_STATUSES = ("Unshipped", "PartiallyShipped")

_cache: dict = {}
_lock = threading.Lock()


def _round(v: float | None, dp: int = 2) -> float | None:
    return None if v is None else round(v, dp)


def _sum(values) -> float:
    return round(sum(v for v in values if v is not None), 2)


def _buy_dict(b: google_sheet.Buy) -> dict:
    d = asdict(b)
    d.pop("extra", None)
    return d


def _sheet_section(buys: list[google_sheet.Buy], monthly: list[dict], expenses: list[dict]) -> dict:
    open_buys = [b for b in buys if b.status.lower() not in CLOSED and b.units_left > 0]
    gross = _sum(b.gross_sales for b in buys)
    fees = _sum(b.amazon_fees for b in buys)
    net = _sum(b.net_received for b in buys)
    cogs = _sum(b.cost_of_sold for b in buys)
    profit = _sum(b.profit for b in buys)
    units_sold = _sum(b.units_sold for b in buys)
    expense_total = _sum(e.get("amount") for e in expenses if isinstance(e.get("amount"), (int, float)))
    stock_units = _sum(b.units_left for b in open_buys)
    stock_value = _sum(b.stock_value if b.stock_value is not None else (b.cost_per_unit or 0) * b.units_left
                       for b in open_buys)

    by_status: dict[str, dict] = {}
    for b in buys:
        s = b.status or "No status"
        agg = by_status.setdefault(s, {"status": s, "buys": 0, "units_left": 0.0, "value": 0.0})
        agg["buys"] += 1
        agg["units_left"] += b.units_left
        agg["value"] += b.stock_value if b.stock_value is not None else (b.cost_per_unit or 0) * b.units_left
    order = {s.lower(): i for i, s in enumerate(PIPELINE + ["Sold out", "Returned"])}
    status_rows = sorted(by_status.values(), key=lambda r: order.get(r["status"].lower(), 99))
    for r in status_rows:
        r["units_left"] = round(r["units_left"], 2)
        r["value"] = round(r["value"], 2)

    by_supplier: dict[str, dict] = defaultdict(lambda: {"buys": 0, "spent": 0.0, "profit": 0.0, "units_sold": 0.0})
    for b in buys:
        s = by_supplier[b.supplier or "—"]
        s["buys"] += 1
        s["spent"] += b.total_cost or 0
        s["profit"] += b.profit or 0
        s["units_sold"] += b.units_sold
    suppliers = sorted(({"supplier": k, **{kk: round(vv, 2) for kk, vv in v.items()}} for k, v in by_supplier.items()),
                       key=lambda r: -r["spent"])

    return {
        "kpis": {
            "units_in_stock": stock_units, "stock_value": stock_value, "open_buys": len(open_buys),
            "units_sold": units_sold, "gross_sales": gross, "amazon_fees": fees, "net_received": net,
            "cost_of_sold": cogs, "profit": profit, "expenses": expense_total,
            "net_profit": round(profit - expense_total, 2),
            "roi": _round(profit / cogs, 4) if cogs else None,
            "margin": _round(profit / gross, 4) if gross else None,
        },
        "by_status": status_rows,
        "suppliers": suppliers[:15],
        "buy_list": [_buy_dict(b) for b in open_buys],
        "monthly": monthly,
        "expense_count": len(expenses),
    }


def _stock_rows(buys, inventory, listings, compare_sheet: bool = True) -> list[dict]:
    """One row per product (keyed by ASIN), joining what the sheet says is
    left with what Amazon counts. SKUs from both sides are listed so a row
    can be found either way."""
    rows: dict[str, dict] = {}

    def row(asin: str) -> dict:
        return rows.setdefault(asin, {
            "asin": asin, "title": "", "skus": set(), "brand": "",
            "sheet_left": 0.0, "sheet_at_amazon": 0.0, "sheet_on_way": 0.0, "sheet_at_home": 0.0,
            "sheet_value": 0.0, "cost_per_unit": None,
            "fulfillable": 0, "inbound": 0, "reserved": 0, "unfulfillable": 0, "amazon_total": 0,
            "price": None, "channel": "", "listing_status": [], "issues": 0,
        })

    for b in buys:
        if not b.asin or b.status.lower() in CLOSED or b.units_left <= 0:
            continue
        r = row(b.asin)
        r["title"] = r["title"] or b.product
        r["brand"] = r["brand"] or b.brand
        if b.sku:
            r["skus"].add(b.sku)
        r["sheet_left"] += b.units_left
        s = b.status.lower()
        if s == "at amazon":
            r["sheet_at_amazon"] += b.units_left
        elif s in ("ordered", "in transit"):
            r["sheet_on_way"] += b.units_left
        elif s == "at home":
            r["sheet_at_home"] += b.units_left
        r["sheet_value"] += b.stock_value if b.stock_value is not None else (b.cost_per_unit or 0) * b.units_left
        if b.cost_per_unit is not None:
            r["cost_per_unit"] = b.cost_per_unit

    for inv in inventory:
        if not inv["asin"] or not (inv["total"] or inv["inbound"] or inv["fulfillable"] or inv["asin"] in rows):
            continue
        r = row(inv["asin"])
        r["title"] = r["title"] or inv["name"]
        r["skus"].add(inv["sku"])
        for k in ("fulfillable", "inbound", "reserved", "unfulfillable"):
            r[k] += inv[k]
        r["amazon_total"] += inv["fulfillable"] + inv["inbound"] + inv["reserved"]

    by_asin_listing = defaultdict(list)
    for li in listings:
        by_asin_listing[li["asin"]].append(li)
    for asin, r in rows.items():
        lis = by_asin_listing.get(asin, [])
        if lis:
            priced = [li for li in lis if li["price"] is not None]
            best = min(priced, key=lambda li: li["price"]) if priced else lis[0]
            r["price"] = best["price"]
            r["channel"] = "/".join(sorted({li["channel"] for li in lis if li["channel"]}))
            r["listing_status"] = sorted({s for li in lis for s in li["status"]})
            r["issues"] = sum(1 for li in lis for i in li["issues"] if i["severity"] == "ERROR")
            r["title"] = r["title"] or best["title"]
            fbm = sum(li["fbm_quantity"] or 0 for li in lis if li["channel"] == "FBM")
            r["fbm_quantity"] = fbm or None

    out = []
    for r in rows.values():
        r["skus"] = sorted(s for s in r["skus"] if s)
        r["sheet_value"] = round(r["sheet_value"], 2)
        r["flag"] = _stock_flag(r) if compare_sheet else (
            "Listing has an error in Seller Central" if r["issues"] else None)
        # A to-do rather than a mismatch: stock we hold or have coming that
        # has no Amazon listing at all yet.
        r["todo"] = ("Not listed on Amazon yet"
                     if not by_asin_listing.get(r["asin"]) and (r["sheet_at_home"] or r["sheet_on_way"]) else None)
        out.append(r)
    out.sort(key=lambda r: (r["flag"] is None, r["todo"] is None, -r["sheet_value"], r["title"]))
    return out


def _stock_flag(r: dict) -> str | None:
    """Plain-English mismatch between the sheet and Amazon, or None."""
    sheet_amz = r["sheet_at_amazon"]
    amz = r["amazon_total"]
    if sheet_amz > 0 and amz == 0:
        return f"Sheet says {sheet_amz:g} at Amazon; Amazon shows none (sold, lost, or status not updated)"
    if amz > 0 and r["sheet_left"] == 0:
        return f"Amazon has {amz} the sheet doesn't (no open buy row)"
    if sheet_amz > 0 and amz > sheet_amz + r["sheet_on_way"] + r["sheet_at_home"]:
        return f"Amazon has {amz}, sheet only {r['sheet_left']:g} left"
    if sheet_amz > amz > 0 and sheet_amz - amz >= 2:
        return f"Sheet says {sheet_amz:g} at Amazon; Amazon has {amz} (update units sold?)"
    if r["issues"]:
        return "Listing has an error in Seller Central"
    return None


def _orders_section(orders: list[dict], days: int, today: date) -> dict:
    live = [o for o in orders if o["status"] not in ("Canceled",)]
    per_day = {(today - timedelta(days=i)).isoformat(): {"orders": 0, "items": 0, "revenue": 0.0}
               for i in range(days - 1, -1, -1)}
    for o in live:
        d = per_day.get(o["date"])
        if d is not None:
            d["orders"] += 1
            d["items"] += o["items"]
            d["revenue"] = round(d["revenue"] + o["total"], 2)
    return {
        "days": days,
        "orders": len(live), "items": sum(o["items"] for o in live),
        "revenue": _sum(o["total"] for o in live),
        "fba": sum(1 for o in live if o["channel"] == "FBA"),
        "fbm": sum(1 for o in live if o["channel"] == "FBM"),
        # Only orders we have to post ourselves: FBM and not yet (fully)
        # shipped. FBA orders are Amazon's to ship, and "Pending" means the
        # buyer's payment isn't confirmed yet, so neither can be shipped.
        "to_ship": sum(1 for o in live if o["channel"] == "FBM" and o["status"] in TO_SHIP_STATUSES),
        "cancelled": len(orders) - len(live),
        "per_day": [{"date": k, **v} for k, v in per_day.items()],
    }


def combine(*, buys, monthly, expenses, inventory, listings, orders, order_days: int = 30,
            today: date | None = None) -> dict:
    """Everything the dashboard shows, from already-fetched data. Any of
    the sources may be None (not configured / failed); that section is then
    left out rather than shown as zeros."""
    today = today or datetime.now(timezone.utc).date()
    out: dict = {}
    if buys is not None:
        out["sheet"] = _sheet_section(buys, monthly or [], expenses or [])
    if inventory is not None or listings is not None:
        inv = inventory or []
        lis = listings or []
        out["amazon"] = {
            "fulfillable": sum(i["fulfillable"] for i in inv), "inbound": sum(i["inbound"] for i in inv),
            "reserved": sum(i["reserved"] for i in inv), "unfulfillable": sum(i["unfulfillable"] for i in inv),
            "skus_in_stock": sum(1 for i in inv if i["fulfillable"] > 0),
            "listings": len(lis),
            "listings_buyable": sum(1 for li in lis if "BUYABLE" in li["status"]),
            # Not-buyable listings first: those errors are costing sales.
            "listing_problems": sorted(
                ({"sku": li["sku"], "asin": li["asin"], "title": li["title"], "price": li["price"],
                  "channel": li["channel"], "status": li["status"], "buyable": "BUYABLE" in li["status"],
                  "last_updated": li.get("last_updated") or None,
                  "issues": [i for i in li["issues"] if i["severity"] == "ERROR"]}
                 for li in lis if any(i["severity"] == "ERROR" for i in li["issues"])),
                key=lambda p: p["buyable"],
            ),
        }
    if orders is not None:
        out["orders"] = _orders_section(orders, order_days, today)
    if buys is not None or inventory is not None:
        # Without the sheet there's nothing to compare Amazon's counts with,
        # so only listing errors are flagged (not "the sheet doesn't have it").
        out["stock"] = _stock_rows(buys or [], inventory or [], listings or [], compare_sheet=buys is not None)
    return out


def _amazon(sources: dict, name: str, fn):
    try:
        page = fn()
        sources[name] = {"ok": True, "rows": len(page.rows), "partial": page.partial}
        return page.rows
    except seller_central.SellerCentralError as e:
        sources[name] = {"ok": False, "error": str(e)}
        return None


def _fetch_all() -> dict:
    """Every source, raw. Kept in the cache as-is so a listings-only recheck
    can swap in fresh listings and rebuild without re-reading the rest."""
    sources: dict[str, dict] = {}
    buys = monthly = expenses = None
    sheet_id = (get_config().get("dashboard") or {}).get("sheet_id")
    if not sheet_id:
        pass  # no sheet linked on purpose (config.yaml dashboard.sheet_id empty): Seller Central only
    elif not google_sheet.is_configured():
        sources["sheet"] = {"ok": False, "error": "Not connected yet: GOOGLE_SERVICE_ACCOUNT_JSON isn't set on the server"}
    else:
        try:
            tabs = google_sheet.fetch_tabs(sheet_id)
            buys = google_sheet.parse_stock(tabs["stock"])
            monthly = google_sheet.parse_table(tabs["monthly"], "Month")
            expenses = google_sheet.parse_table(tabs["expenses"], "Date")
            sources["sheet"] = {"ok": True, "rows": len(buys)}
        except google_sheet.SheetError as e:
            sources["sheet"] = {"ok": False, "error": str(e), "share_with": google_sheet.service_account_email()}

    inventory = _amazon(sources, "inventory", seller_central.fba_inventory)
    listings = _amazon(sources, "listings", seller_central.listings)
    orders = _amazon(sources, "orders", seller_central.recent_orders)
    now = time.time()
    return {"raw": {"buys": buys, "monthly": monthly, "expenses": expenses, "inventory": inventory,
                    "listings": listings, "orders": orders},
            "sources": sources, "at": now, "listings_at": now, "checked": {}}


def _refresh_listings(state: dict) -> None:
    """Fresh listings + FBA stock into the cached state. A failed read keeps
    the previous rows (its source chip turns red) rather than blanking them."""
    for name, fn in (("inventory", seller_central.fba_inventory), ("listings", seller_central.listings)):
        rows = _amazon(state["sources"], name, fn)
        if rows is not None:
            state["raw"][name] = rows
    state["listings_at"] = time.time()
    state["checked"] = {}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _build(state: dict) -> dict:
    data = combine(**state["raw"])
    data["sources"] = state["sources"]
    data["generated_at"] = _iso(state["at"])
    data["listings_checked_at"] = _iso(state["listings_at"])
    for p in (data.get("amazon") or {}).get("listing_problems", []):
        p["checked_at"] = state["checked"].get(p["sku"]) or data["listings_checked_at"]
    return data


def get_dashboard(refresh: bool | str = False) -> dict:
    """Cached for CACHE_SECONDS. refresh=True (or "all") re-reads everything,
    at most once every MIN_REFRESH_SECONDS (the Orders API's refill rate);
    refresh="listings" re-reads just listings and stock, at most once every
    LISTINGS_MIN_REFRESH_SECONDS."""
    with _lock:
        state = _cache.get("state")
        now = time.time()
        full = (
            state is None
            or (refresh in (True, "all") and now - state["at"] >= MIN_REFRESH_SECONDS)
            or (not refresh and now - state["at"] >= CACHE_SECONDS)
        )
        if full:
            state = _fetch_all()
            _cache["state"] = state
        elif refresh == "listings" and now - state["listings_at"] >= LISTINGS_MIN_REFRESH_SECONDS:
            _refresh_listings(state)
        return _build(state)


def recheck_listing(sku: str) -> dict:
    """Asks Amazon about one listing now and updates the cached dashboard
    with the answer. The result says whether its errors have cleared."""
    row = seller_central.listing_item(sku)   # SellerCentralError if Amazon can't be reached
    checked_at = _iso(time.time())
    with _lock:
        state = _cache.get("state")
        if state is None:
            state = _fetch_all()
            _cache["state"] = state
        lis = state["raw"].get("listings")
        if lis is not None:
            if any(li["sku"] == sku for li in lis):
                state["raw"]["listings"] = [row if li["sku"] == sku else li for li in lis]
            else:
                state["raw"]["listings"] = lis + [row]
        state["checked"][sku] = checked_at
        data = _build(state)
    errors = [i["message"] for i in row["issues"] if i["severity"] == "ERROR"]
    data["recheck"] = {"sku": sku, "title": row["title"], "fixed": not errors, "errors": errors,
                       "buyable": "BUYABLE" in row["status"], "checked_at": checked_at}
    return data


# Lowest FBA / FBM prices for the stock table. Amazon allows one 20-ASIN
# batch every ~10 seconds, so ~120 products take about 90 seconds: too slow
# for the main dashboard request. They're fetched in a background thread
# instead; GET /dashboard/prices.json returns whatever is cached plus
# `updating`, and the app polls until the fresh set lands.
PRICE_CACHE_SECONDS = 1800
PRICE_MIN_REFRESH_SECONDS = 120

_prices: dict = {"rows": {}, "at": 0.0, "running": False, "error": None, "partial": False}
_prices_lock = threading.Lock()


def _dashboard_asins() -> list[str]:
    state = _cache.get("state")
    if state is None:
        get_dashboard()
        state = _cache["state"]
    raw = state["raw"]
    asins = {r.get("asin") for r in (raw.get("inventory") or [])}
    asins |= {r.get("asin") for r in (raw.get("listings") or [])}
    asins |= {b.asin for b in (raw.get("buys") or [])}
    return sorted(a for a in asins if a)


def _fetch_prices() -> None:
    try:
        page = seller_central.lowest_prices(_dashboard_asins())
        with _prices_lock:
            _prices.update(rows={r["asin"]: r for r in page.rows}, at=time.time(), partial=page.partial, error=None)
    except Exception as e:   # a background thread: report it, never crash the server
        print(f"[DASHBOARD] price fetch failed: {e}")
        with _prices_lock:
            _prices["error"] = str(e) or e.__class__.__name__
    finally:
        with _prices_lock:
            _prices["running"] = False


def _start_price_fetch() -> None:
    threading.Thread(target=_fetch_prices, name="dashboard-prices", daemon=True).start()


def get_prices(refresh: bool = False) -> dict:
    """Cached lowest prices by ASIN. Starts a background fetch when there
    are none yet, they're over PRICE_CACHE_SECONDS old, or `refresh` and
    they're over PRICE_MIN_REFRESH_SECONDS old."""
    with _prices_lock:
        age = time.time() - _prices["at"]
        stale = (not _prices["rows"] or age >= PRICE_CACHE_SECONDS
                 or (refresh and age >= PRICE_MIN_REFRESH_SECONDS))
        start = stale and not _prices["running"]
        if start:
            _prices["running"] = True
            _prices["error"] = None
        out = {"prices": dict(_prices["rows"]), "checked_at": _iso(_prices["at"]) if _prices["at"] else None,
               "updating": _prices["running"], "partial": _prices["partial"], "error": _prices["error"]}
    if start:
        _start_price_fetch()
    return out
