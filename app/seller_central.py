"""Read-only Seller Central data for the business dashboard: FBA stock
counts, every listing with its status and problems, and recent orders.

All calls go through spapi_client._get (same LWA token, same EU endpoint as
the fee and gating lookups). Each function returns plain dicts and raises
SellerCentralError when the first page fails; a later page failing (Amazon's
Orders API allows ~1 call a minute after a burst of 20) just returns what was
read so far with `partial=True`, so the dashboard shows something rather
than nothing."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from . import spapi_client
from .config import get_settings


class SellerCentralError(Exception):
    pass


@dataclass
class Page:
    rows: list[dict]
    partial: bool = False


def _ids() -> tuple[str, str]:
    s = get_settings()
    if not (s.spapi_seller_id and s.spapi_marketplace_id):
        raise SellerCentralError("SP-API seller/marketplace IDs are not configured")
    return s.spapi_seller_id, s.spapi_marketplace_id


def fba_inventory(max_pages: int = 40) -> Page:
    """Every FBA SKU with its counts. `inbound` = working + shipped +
    receiving (on its way to or being checked in at Amazon)."""
    _, mk = _ids()
    rows, token, partial = [], None, False
    for page in range(max_pages):
        params = {"details": "true", "granularityType": "Marketplace", "granularityId": mk, "marketplaceIds": mk}
        if token:
            params["nextToken"] = token
        data = spapi_client._get("/fba/inventory/v1/summaries", params)
        if data is None:
            if page == 0:
                raise SellerCentralError("FBA inventory request failed")
            partial = True
            break
        for s in (data.get("payload") or {}).get("inventorySummaries", []):
            d = s.get("inventoryDetails") or {}
            reserved = (d.get("reservedQuantity") or {}).get("totalReservedQuantity") or 0
            unfulfillable = (d.get("unfulfillableQuantity") or {}).get("totalUnfulfillableQuantity") or 0
            researching = (d.get("researchingQuantity") or {}).get("totalResearchingQuantity") or 0
            rows.append({
                "asin": (s.get("asin") or "").upper(), "sku": s.get("sellerSku") or "",
                "name": s.get("productName") or "",
                "fulfillable": d.get("fulfillableQuantity") or 0,
                "inbound": (d.get("inboundWorkingQuantity") or 0) + (d.get("inboundShippedQuantity") or 0)
                + (d.get("inboundReceivingQuantity") or 0),
                "reserved": reserved, "unfulfillable": unfulfillable, "researching": researching,
                "total": s.get("totalQuantity") or 0,
            })
        token = (data.get("pagination") or {}).get("nextToken")
        if not token:
            break
    return Page(rows, partial)


def listings(max_pages: int = 50) -> Page:
    """Every listing on the account (FBA and FBM) with price, status,
    quantity for FBM, and Amazon's error/warning messages."""
    seller, mk = _ids()
    rows, token, partial = [], None, False
    for page in range(max_pages):
        params = {"marketplaceIds": mk, "includedData": _LISTING_DATA,
                  "pageSize": 20, "sortBy": "createdDate", "sortOrder": "DESC"}
        if token:
            params["pageToken"] = token
        data = spapi_client._get(f"/listings/2021-08-01/items/{seller}", params)
        if data is None:
            if page == 0:
                raise SellerCentralError("Listings request failed")
            partial = True
            break
        rows.extend(_listing_row(item) for item in data.get("items", []))
        token = (data.get("pagination") or {}).get("nextToken")
        if not token:
            break
    return Page(rows, partial)


_LISTING_DATA = "summaries,offers,issues,fulfillmentAvailability"


def _listing_row(item: dict) -> dict:
    summ = (item.get("summaries") or [{}])[0]
    offer = (item.get("offers") or [{}])[0]
    fa = (item.get("fulfillmentAvailability") or [{}])[0]
    price = (offer.get("price") or {}).get("amount")
    issues = item.get("issues") or []
    return {
        "sku": item.get("sku") or "", "asin": (summ.get("asin") or "").upper(),
        "title": summ.get("itemName") or "", "status": summ.get("status") or [],
        "condition": summ.get("conditionType") or "", "created": summ.get("createdDate") or "",
        "last_updated": summ.get("lastUpdatedDate") or "",
        "price": float(price) if price not in (None, "") else None,
        "channel": "FBM" if fa.get("fulfillmentChannelCode") == "DEFAULT" else ("FBA" if fa else ""),
        "fbm_quantity": fa.get("quantity") if fa.get("fulfillmentChannelCode") == "DEFAULT" else None,
        "issues": [{"severity": i.get("severity") or "", "message": i.get("message") or ""} for i in issues],
    }


def listing_item(sku: str) -> dict:
    """One listing, fresh from Amazon (the dashboard's per-listing Recheck)."""
    seller, mk = _ids()
    data = spapi_client._get(f"/listings/2021-08-01/items/{seller}/{quote(sku, safe='')}",
                             {"marketplaceIds": mk, "includedData": _LISTING_DATA})
    if data is None:
        raise SellerCentralError("Couldn't get that listing from Amazon")
    row = _listing_row(data)
    row["sku"] = row["sku"] or sku
    return row


def recent_orders(days: int = 30, max_pages: int = 15) -> Page:
    """Orders created in the last `days` (one row per order, not per item)."""
    _, mk = _ids()
    after = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows, token, partial = [], None, False
    for page in range(max_pages):
        params = {"MarketplaceIds": mk}
        if token:
            params["NextToken"] = token
        else:
            params["CreatedAfter"] = after
        data = spapi_client._get("/orders/v0/orders", params)
        if data is None:
            if page == 0:
                raise SellerCentralError("Orders request failed")
            partial = True
            break
        payload = data.get("payload") or {}
        for o in payload.get("Orders", []):
            total = (o.get("OrderTotal") or {}).get("Amount")
            rows.append({
                "date": (o.get("PurchaseDate") or "")[:10], "status": o.get("OrderStatus") or "",
                "channel": "FBA" if o.get("FulfillmentChannel") == "AFN" else "FBM",
                "items": (o.get("NumberOfItemsShipped") or 0) + (o.get("NumberOfItemsUnshipped") or 0),
                "total": float(total) if total else 0.0,
            })
        token = payload.get("NextToken")
        if not token:
            break
    return Page(rows, partial)
