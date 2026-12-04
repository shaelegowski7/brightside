"""Every Amazon order line, for the Dashboard's sales explorer.

Source: Amazon's All Orders report (GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_
DATE_GENERAL), one row per SKU per order with price, quantity, FBA/FBM and
status. No buyer names or addresses are kept (the report's ship-to columns
are ignored). Amazon only fills it for up to ~30 days per request (a
180-day request came back empty on 3 Dec 2026), so ranges are split into
30-day windows.

Sync (in a background thread, started by GET /sales.json when the data is
over SYNC_EVERY_SECONDS old):
- first time (table empty), or when rows predate the sales_channel column:
  walk back 30 days at a time until two windows in a row are empty (history
  started 13 Sep 2026), capped at MAX_BACKFILL_WINDOWS
- after that: re-read the last RESYNC_DAYS, so pending orders become shipped
  or cancelled and late ones land
Rows are upserted on Amazon's order-item-id.

Sales are Amazon.co.uk only, to match Seller Central's UK sales figure:
orders from other marketplaces (an Amazon.fr order fulfilled from UK
stock, in euros) are stored but left out of list_sales. Statuses are
re-spelt to the Orders API's words: the report says "Cancelled" and
"Shipped - Delivered to Buyer" where the explorer expects "Canceled" and
"Shipped" (until 4 Dec 2026 cancelled orders that kept a price were
counted as sales).
"""
from __future__ import annotations

import csv
import gzip
import io
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from sqlalchemy.orm import Session

from . import google_sheet, models, seller_central, spapi_client
from .config import get_config
from .database import SessionLocal
from .models import utcnow

REPORT_TYPE = "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL"
WINDOW_DAYS = 30
RESYNC_DAYS = 35
MAX_BACKFILL_WINDOWS = 26          # about two years
SYNC_EVERY_SECONDS = 1800
MIN_REFRESH_SECONDS = 120
POLL_SECONDS = 8
MAX_WAIT_SECONDS = 600
UK_CHANNEL = "Amazon.co.uk"


class SalesSyncError(Exception):
    pass


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_report(start: datetime, end: datetime, *, sleep=time.sleep) -> str:
    """Requests the All Orders report for [start, end) and returns its text."""
    _, mk = seller_central._ids()
    made = spapi_client._post("/reports/2021-06-30/reports", {
        "reportType": REPORT_TYPE, "marketplaceIds": [mk], "dataStartTime": _ts(start), "dataEndTime": _ts(end)})
    if not made or not made.get("reportId"):
        raise SalesSyncError("Amazon didn't accept the orders report request")
    waited, status = 0, {}
    while waited < MAX_WAIT_SECONDS:
        sleep(POLL_SECONDS)
        waited += POLL_SECONDS
        status = spapi_client._get(f"/reports/2021-06-30/reports/{made['reportId']}", {}) or {}
        if status.get("processingStatus") in ("DONE", "CANCELLED", "FATAL"):
            break
    state = status.get("processingStatus")
    if state == "CANCELLED":
        return ""   # Amazon cancels a report that has no data
    if state != "DONE":
        raise SalesSyncError(f"Orders report didn't finish ({state or 'no answer'})")
    doc = spapi_client._get(f"/reports/2021-06-30/documents/{status['reportDocumentId']}", {})
    if not doc or not doc.get("url"):
        raise SalesSyncError("Couldn't get the orders report document")
    try:
        resp = requests.get(doc["url"], timeout=60)
        resp.raise_for_status()
    except requests.RequestException as e:
        raise SalesSyncError(f"Couldn't download the orders report: {e}") from e
    raw = gzip.decompress(resp.content) if doc.get("compressionAlgorithm") == "GZIP" else resp.content
    return raw.decode("utf-8", errors="replace")


def _pence(v: str | None) -> int | None:
    v = (v or "").strip()
    if not v:
        return None
    try:
        return round(float(v) * 100)
    except ValueError:
        return None


def _date(v: str | None) -> datetime | None:
    v = (v or "").strip()
    if not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


def _status(raw: str | None) -> str | None:
    """The report's status words in the Orders API's spelling (Canceled,
    Shipped, Pending, Unshipped, PartiallyShipped), which the explorer uses."""
    s = (raw or "").strip()
    if not s:
        return None
    low = s.lower()
    if low in ("cancelled", "canceled"):
        return "Canceled"
    if low.startswith("shipped"):     # "Shipped - Delivered to Buyer", "Shipped - Picked Up", ...
        return "Shipped"
    return s


def _is_uk(r: models.SalesItem) -> bool:
    # NULL / '': marketplace unknown (rows from before it was stored), kept.
    return r.sales_channel in (None, "", UK_CHANNEL)


def parse_report(text: str) -> list[dict]:
    rows = []
    for r in csv.DictReader(io.StringIO(text), delimiter="\t"):
        oid, iid, when = (r.get("amazon-order-id") or "").strip(), (r.get("order-item-id") or "").strip(), _date(r.get("purchase-date"))
        if not oid or when is None:
            continue
        promo = [p for p in (_pence(r.get("item-promotion-discount")), _pence(r.get("ship-promotion-discount"))) if p is not None]
        rows.append({
            # order-item-id is Amazon's unique line id; older report rows can lack it.
            "order_item_id": iid or f"{oid}:{(r.get('sku') or '').strip()}",
            "order_id": oid,
            "purchase_date": when,
            "last_updated": _date(r.get("last-updated-date")),
            "order_status": _status(r.get("order-status")),
            "item_status": _status(r.get("item-status")),
            "channel": "FBA" if (r.get("fulfillment-channel") or "").strip() == "Amazon" else "FBM",
            "sales_channel": (r.get("sales-channel") or "").strip(),
            "sku": (r.get("sku") or "").strip() or None,
            "asin": (r.get("asin") or "").strip().upper() or None,
            "title": (r.get("product-name") or "").strip() or None,
            "quantity": int(float(r.get("quantity") or 0) or 0),
            "item_price": _pence(r.get("item-price")),
            "shipping_price": _pence(r.get("shipping-price")),
            "promo_discount": sum(promo) if promo else None,
            "is_business": (r.get("is-business-order") or "").strip().lower() == "true",
        })
    return rows


def upsert(db: Session, rows: list[dict]) -> int:
    if not rows:
        return 0
    ids = [r["order_item_id"] for r in rows]
    existing = {s.order_item_id: s for s in db.query(models.SalesItem).filter(models.SalesItem.order_item_id.in_(ids))}
    now = utcnow()
    for r in rows:
        item = existing.get(r["order_item_id"])
        if item is None:
            item = models.SalesItem(order_item_id=r["order_item_id"])
            db.add(item)
            existing[r["order_item_id"]] = item
        for k, v in r.items():
            setattr(item, k, v)
        item.synced_at = now
    db.commit()
    return len(rows)


def sync(db: Session, *, now: datetime | None = None, fetch=None) -> int:
    """One sync pass (see module docstring). Returns rows written."""
    fetch = fetch or fetch_report
    now = now or (datetime.now(timezone.utc) - timedelta(minutes=3))
    empty = db.query(models.SalesItem.id).first() is None
    stale = db.query(models.SalesItem.id).filter(models.SalesItem.sales_channel.is_(None)).first() is not None
    if empty or stale:
        written, empty_run, end = 0, 0, now
        for _ in range(MAX_BACKFILL_WINDOWS):
            start = end - timedelta(days=WINDOW_DAYS)
            rows = parse_report(fetch(start, end))
            written += upsert(db, rows)
            empty_run = 0 if rows else empty_run + 1
            if empty_run >= 2:
                break
            end = start
        # Rows no report returned stay unknown ('') so this full re-read
        # happens once, not on every sync.
        db.query(models.SalesItem).filter(models.SalesItem.sales_channel.is_(None)).update(
            {"sales_channel": ""}, synchronize_session=False)
        db.commit()
        return written
    written, end = 0, now
    start_limit = now - timedelta(days=RESYNC_DAYS)
    while end > start_limit:
        start = max(start_limit, end - timedelta(days=WINDOW_DAYS))
        written += upsert(db, parse_report(fetch(start, end)))
        end = start
    return written


_state: dict = {"running": False, "at": 0.0, "error": None}
_lock = threading.Lock()


def _run_sync() -> None:
    db = SessionLocal()
    try:
        sync(db)
        estimate_fees(db)
        with _lock:
            _state.update(at=time.time(), error=None)
    except Exception as e:   # background thread: report, never crash the server
        db.rollback()
        print(f"[SALES] sync failed: {e}")
        with _lock:
            _state["error"] = str(e) or e.__class__.__name__
    finally:
        db.close()
        with _lock:
            _state["running"] = False


def _start_sync() -> None:
    threading.Thread(target=_run_sync, name="sales-sync", daemon=True).start()


def ensure_fresh(refresh: bool = False) -> dict:
    """Starts a background sync if the data is stale; returns sync status."""
    with _lock:
        age = time.time() - _state["at"]
        start = not _state["running"] and (age >= SYNC_EVERY_SECONDS or (refresh and age >= MIN_REFRESH_SECONDS))
        if start:
            _state["running"] = True
            _state["error"] = None
        out = {"syncing": _state["running"], "synced_at": _iso(_state["at"]), "error": _state["error"]}
    if start:
        _start_sync()
    return out


def _iso(ts: float) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


def list_sales(db: Session) -> dict:
    """Every Amazon.co.uk order line, oldest first, plus product titles by
    ASIN (sent once rather than on every line). Money in pounds."""
    rows = db.query(models.SalesItem).order_by(models.SalesItem.purchase_date).all()
    vat_mult = 1.0 if get_config().get("vat_registered") else 1.2
    products: dict[str, str] = {}
    items = []
    for r in rows:
        if not _is_uk(r):
            continue
        key = r.asin or r.sku or ""
        if key and r.title and key not in products:
            products[key] = r.title
        items.append({
            "order_id": r.order_id,
            "date": r.purchase_date.isoformat() if r.purchase_date else None,
            # Re-spelt here too, for rows stored before parse_report did it.
            "status": _status(r.order_status),
            "item_status": _status(r.item_status),
            "channel": r.channel,
            "sku": r.sku,
            "asin": key,
            "qty": r.quantity,
            "price": r.item_price / 100 if r.item_price is not None else None,
            "shipping": r.shipping_price / 100 if r.shipping_price is not None else None,
            "promo": r.promo_discount / 100 if r.promo_discount is not None else None,
            "business": bool(r.is_business),
            # Estimated Amazon fees per unit (referral, plus FBA for FBA
            # lines), with VAT added when we can't reclaim it. None: not
            # estimated yet or Amazon couldn't estimate it.
            "fee": _fee_per_unit(r, vat_mult),
        })
    return {"items": items, "products": products, "costs": list_costs(db)}


# ---- Fee estimates (no Finances API access, so real fees can't be read) ----

FEE_GAP_SECONDS = 1.1        # getMyFeesEstimateForASIN: 1 request/second
FEE_RETRY_HOURS = 24         # an ASIN Amazon couldn't estimate is retried daily


def _fee_per_unit(r: models.SalesItem, vat_mult: float) -> float | None:
    if r.est_referral_fee is None:
        return None
    pence = r.est_referral_fee + ((r.est_fba_fee or 0) if r.channel == "FBA" else 0)
    return round(pence * vat_mult / 100, 2)


def estimate_fees(db: Session, *, sleep=time.sleep) -> int:
    """Fills est_referral_fee / est_fba_fee on lines that have a price and no
    estimate yet: one Amazon call per ASIN + price band (spapi_client caches
    by the nearest pound), shared by every line in that group."""
    retry_before = utcnow() - timedelta(hours=FEE_RETRY_HOURS)
    lines = [
        r for r in db.query(models.SalesItem).filter(models.SalesItem.est_referral_fee.is_(None))
        if r.item_price and r.quantity > 0 and r.asin and _status(r.order_status) != "Canceled" and _is_uk(r)
        and (r.fees_checked_at is None or _aware(r.fees_checked_at) < retry_before)
    ]
    groups: dict[tuple[str, int], list[models.SalesItem]] = {}
    for r in lines:
        unit = round(r.item_price / r.quantity)
        groups.setdefault((r.asin, unit), []).append(r)
    done = 0
    for n, ((asin, unit), members) in enumerate(groups.items()):
        if n:
            sleep(FEE_GAP_SECONDS)
        est = spapi_client.get_fees_estimate(db, asin, unit)
        now = utcnow()
        for r in members:
            r.fees_checked_at = now
            if est is not None:
                r.est_referral_fee, r.est_fba_fee = est.referral_fee_pence, est.fba_fulfilment_fee_pence
                done += 1
        db.commit()
    return done


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---- Product costs (cost per unit, for profit) ----

_ASIN = re.compile(r"^(B0[A-Z0-9]{8}|\d{9}[\dX])$")


def list_costs(db: Session) -> dict[str, dict]:
    return {c.asin: {"cost": c.cost / 100, "source": c.source, "updated_by": c.updated_by,
                     "updated_at": c.updated_at.isoformat() if c.updated_at else None}
            for c in db.query(models.ProductCost)}


def set_cost(db: Session, asin: str, cost_pence: int | None, *, user_email: str, source: str = "manual") -> None:
    """Sets one product's cost per unit; None removes it."""
    asin = (asin or "").strip().upper()
    if not _ASIN.match(asin):
        raise ValueError("That doesn't look like an ASIN")
    if cost_pence is not None and cost_pence < 0:
        raise ValueError("A cost can't be negative")
    row = db.get(models.ProductCost, asin)
    if cost_pence is None:
        if row is not None:
            db.delete(row)
    else:
        if row is None:
            row = models.ProductCost(asin=asin)
            db.add(row)
        row.cost, row.source, row.updated_by, row.updated_at = cost_pence, source, user_email, utcnow()
    db.commit()


def parse_costs(text: str) -> tuple[dict[str, int], int]:
    """Costs from pasted text. Either the buy sheet's Stock & Sales tab as
    CSV (cost per unit averaged over units bought, per ASIN) or simple lines
    of ASIN and cost ("B0FPXG2R7J, 11.88" / tab-separated / with £).
    Returns ({asin: pence}, lines skipped)."""
    text = (text or "").strip()
    if not text:
        return {}, 0
    first = text.splitlines()[0]
    delim = "\t" if first.count("\t") > first.count(",") else ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    try:
        buys = google_sheet.parse_stock(rows)
    except google_sheet.SheetError:
        buys = None
    if buys is not None:
        units: dict[str, float] = {}
        spend: dict[str, float] = {}
        skipped = 0
        for b in buys:
            if not b.asin or not b.units_bought or b.cost_per_unit is None:
                skipped += 1
                continue
            units[b.asin] = units.get(b.asin, 0) + b.units_bought
            spend[b.asin] = spend.get(b.asin, 0) + b.units_bought * b.cost_per_unit
        return {a: round(spend[a] / units[a] * 100) for a in units if _ASIN.match(a)}, skipped
    out, skipped = {}, 0
    for line in text.splitlines():
        cells = [c.strip().strip('"') for c in re.split(r"[\t,;]", line)]
        asin = next((c.upper() for c in cells if _ASIN.match(c.upper())), None)
        cost = None
        if asin is not None:
            after = cells[[c.upper() for c in cells].index(asin) + 1:]
            cost = next((google_sheet.num(c) for c in after if google_sheet.num(c) is not None), None)
        if asin is None or cost is None or cost < 0:
            if any(cells):
                skipped += 1
            continue
        out[asin] = round(cost * 100)
    return out, skipped


def import_costs(db: Session, text: str, *, user_email: str) -> dict:
    costs, skipped = parse_costs(text)
    for asin, pence in costs.items():
        set_cost(db, asin, pence, user_email=user_email, source="import")
    return {"imported": len(costs), "skipped": skipped}
