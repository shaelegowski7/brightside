"""The PWA's Buys tab: confirmed buys, the scanner's new finds waiting for a
yes/no, and the bin. One table (models.DealItem), one status per row:

    new    -> a scanner find; someone confirms it (-> buy) or bins it
    buy    -> confirmed, go and buy it
    bought -> done
    bin    -> discarded; kept so it can be restored, and so the scanner
              doesn't keep re-adding the same thing

Replaced the old "Green Deals" tab (every PASS score ever, straight from
the scores table) on 3 Dec 2026. Those old scores stay in the database
(GET /deals.json still serves them) but never enter this list: it starts
empty and only fills from scanner finds made after that, plus buys added
by hand in the app.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from . import models
from .models import utcnow

STATUSES = ("new", "buy", "bought", "bin")


class ItemNotFound(Exception):
    pass


def add_from_scanner(
    db: Session, deal: models.Deal, product: models.Product, score: models.Score,
) -> models.DealItem | None:
    """Called by pipeline.py after a PASS / PASS_WITH_FLAGS score. Puts the
    find in the Scanner section unless the same product from the same shop
    is already on the list:

    - still waiting ('new'): refresh its prices to this latest score
    - confirmed ('buy'): leave it alone; the confirmed snapshot stands
    - binned at this price or cheaper: stay binned (no nagging)
    - binned at a higher price, or already bought: add it again as new

    Barcode scans from the Scan tab are skipped: the person scanning already
    saw the verdict, so they aren't scanner finds.
    """
    if deal.source == "scan" or not product.asin:
        return None
    url = deal.retailer_url or deal.url
    existing = (
        db.query(models.DealItem)
        .filter(models.DealItem.asin == product.asin, models.DealItem.retailer_url == url)
        .order_by(models.DealItem.id.desc())
        .first()
    )
    if existing is not None:
        if existing.status == "buy":
            return None
        if existing.status == "bin" and existing.buy_price is not None and deal.buy_price >= existing.buy_price:
            return None
        if existing.status == "new":
            _apply_snapshot(existing, deal, product, score)
            db.commit()
            return existing

    item = models.DealItem(status="new", source="scanner", created_at=utcnow(), status_changed_at=utcnow())
    _apply_snapshot(item, deal, product, score)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def _apply_snapshot(item: models.DealItem, deal: models.Deal, product: models.Product, score: models.Score) -> None:
    item.deal_id = deal.id
    item.score_id = score.id
    item.asin = product.asin
    item.title = product.title or deal.title
    item.retailer = deal.retailer
    item.retailer_url = deal.retailer_url or deal.url
    item.image_url = deal.image_url
    item.buy_price = deal.buy_price
    item.sell_price = score.sell_price
    item.net_profit = score.net_profit
    item.roi = score.roi
    item.est_monthly_sales = score.est_monthly_sales
    item.flags_json = score.flags_json or []


def list_items(db: Session, limit: int = 500) -> list[dict]:
    """Every row, most recently moved first (the client splits by status)."""
    rows = (
        db.query(models.DealItem)
        .order_by(models.DealItem.status_changed_at.desc(), models.DealItem.id.desc())
        .limit(limit)
        .all()
    )
    return [to_dict(r) for r in rows]


def create_manual(db: Session, *, title: str, user_email: str, status: str = "buy", **fields) -> models.DealItem:
    """A buy found by hand (eBay, a shop visit, a sourcing session)."""
    _check_status(status)
    title = (title or "").strip()
    if not title:
        raise ValueError("A product name is needed")
    now = utcnow()
    asin = (fields.pop("asin", None) or "").strip().upper() or None
    item = models.DealItem(
        status=status, source="manual", title=title, asin=asin, created_at=now, created_by=user_email,
        status_changed_at=now, status_changed_by=user_email, flags_json=[],
        **{k: v for k, v in fields.items() if k in _MANUAL_FIELDS},
    )
    if item.roi is None and item.net_profit is not None and item.buy_price:
        item.roi = round(item.net_profit / item.buy_price, 4)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


_MANUAL_FIELDS = {"retailer", "retailer_url", "buy_price", "sell_price", "net_profit", "roi",
                  "est_monthly_sales", "qty", "notes"}


def update_item(db: Session, item_id: int, *, user_email: str, status: str | None = None,
                notes: str | None = None, qty: int | None = None) -> models.DealItem:
    item = db.get(models.DealItem, item_id)
    if item is None:
        raise ItemNotFound(f"No item {item_id}")
    if status is not None and status != item.status:
        _check_status(status)
        item.status = status
        item.status_changed_at = utcnow()
        item.status_changed_by = user_email
    if notes is not None:
        item.notes = notes.strip() or None
    if qty is not None:
        item.qty = qty if qty > 0 else None
    db.commit()
    db.refresh(item)
    return item


def _check_status(status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")


def to_dict(r: models.DealItem) -> dict:
    return {
        "id": r.id,
        "status": r.status,
        "source": r.source,
        "asin": r.asin,
        "title": r.title,
        "retailer": r.retailer,
        "retailer_url": r.retailer_url,
        "image_url": r.image_url,
        "buy_price_pence": r.buy_price,
        "sell_price_pence": r.sell_price,
        "net_profit_pence": r.net_profit,
        "roi": r.roi,
        "est_monthly_sales": r.est_monthly_sales,
        "flags": r.flags_json or [],
        "qty": r.qty,
        "notes": r.notes,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "created_by": r.created_by,
        "status_changed_at": r.status_changed_at.isoformat() if r.status_changed_at else None,
        "status_changed_by": r.status_changed_by,
        "amazon_url": f"https://www.amazon.co.uk/dp/{r.asin}" if r.asin else None,
        "selleramp_url": f"https://sas.selleramp.com/sas/lookup?search_term={r.asin}&asin={r.asin}" if r.asin else None,
    }
