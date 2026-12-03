"""Items removed from the Dashboard's Needs attention list.

The dashboard data itself (app/business_dashboard.py) is cached and shared,
so removals aren't applied there: GET /dashboard.json just attaches the
current list of removals and the app hides the matching items, showing
them instead in a "Removed" list with who removed each one and when.

An item matches a removal by kind + key (SKU or ASIN) + signature (the
problem's text when it was removed), so a listing that later gets a
different error shows up again.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from . import models
from .models import utcnow

KINDS = ("listing_error", "stock_mismatch", "to_list")


class DismissalNotFound(Exception):
    pass


def list_dismissals(db: Session) -> list[dict]:
    rows = db.query(models.AttentionDismissal).order_by(models.AttentionDismissal.dismissed_at.desc()).all()
    return [to_dict(r) for r in rows]


def dismiss(db: Session, *, kind: str, key: str, signature: str, title: str | None, user_email: str) -> dict:
    """Removes an item; removing the same item again just updates who/when."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    key = (key or "").strip()
    if not key:
        raise ValueError("An item key (SKU or ASIN) is needed")
    row = db.query(models.AttentionDismissal).filter_by(kind=kind, item_key=key).first()
    if row is None:
        row = models.AttentionDismissal(kind=kind, item_key=key)
        db.add(row)
    row.signature = signature or ""
    row.title = title
    row.dismissed_by = user_email
    row.dismissed_at = utcnow()
    db.commit()
    db.refresh(row)
    return to_dict(row)


def restore(db: Session, dismissal_id: int) -> None:
    row = db.get(models.AttentionDismissal, dismissal_id)
    if row is None:
        raise DismissalNotFound(f"No removed item {dismissal_id}")
    db.delete(row)
    db.commit()


def to_dict(r: models.AttentionDismissal) -> dict:
    return {
        "id": r.id,
        "kind": r.kind,
        "key": r.item_key,
        "signature": r.signature,
        "title": r.title,
        "dismissed_by": r.dismissed_by,
        "dismissed_at": r.dismissed_at.isoformat() if r.dismissed_at else None,
    }
