"""Products we've already sold on Amazon UK -> eBay-hunt candidate rows.

    python tools/winners_list.py <out.json> [--days N]

Reads sales_items (the Amazon All Orders sync: UK, not cancelled), then one
Keepa query per product (about 1 token each) for its barcodes, LEGO set
number and current price, in the shape ebay_hunt.load() reads.

Why: on 5 Dec 2026 only 9 of the 45 products we had sold were on that day's
eBay lists (and only because Amazon happened to be out of stock); 19 had never
been searched. A product that has already sold for us is the likeliest repeat,
so daily_scan.py searches these first, every day. Searches that find nothing
are cached for 7 days by ebay_hunt.py, so this costs a few dozen calls a day.
"""
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.scan_asin_list import _use_local_db  # noqa: E402


def sold_asins(db, days: int) -> list[dict]:
    from sqlalchemy import text
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = db.execute(text("""
        select asin, sum(quantity) units, max(purchase_date) last_sold
        from sales_items
        where coalesce(order_status, '') not ilike 'cancel%%'
          and coalesce(sales_channel, 'Amazon.co.uk') in ('Amazon.co.uk', '')
          and quantity > 0 and asin is not null and purchase_date >= :since
        group by asin order by sum(quantity) desc
    """), {"since": since}).mappings().all()
    return [dict(r) for r in rows]


def _at(arr, i):
    v = arr[i] if arr and len(arr) > i else None
    return v if v and v > 0 else None


def candidate(p: dict, sold: dict) -> dict:
    st = p.get("stats") or {}
    cur, avg = st.get("current") or [], st.get("avg90") or []
    bb = st.get("buyBoxPrice") if (st.get("buyBoxPrice") or 0) > 0 else None
    title, brand = p.get("title") or "", p.get("brand") or ""
    m = re.search(r"\b(\d{4,6})\b", title)
    return {"asin": p["asin"], "title": title, "brand": brand,
            "eans": [str(e) for e in (p.get("eanList") or []) + (p.get("upcList") or [])],
            "set": m.group(1) if m and brand.upper() == "LEGO" else None,
            "bb_now": bb or _at(cur, 1) or _at(cur, 0), "bb_avg90": _at(avg, 18) or _at(avg, 1),
            "rank": _at(cur, 3), "units_sold": int(sold["units"]), "last_sold": str(sold["last_sold"])[:10]}


def main() -> None:
    out = Path(sys.argv[1])
    days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 365
    _use_local_db()
    from app import keepa_client
    from app.database import SessionLocal
    db = SessionLocal()
    sold = {r["asin"]: r for r in sold_asins(db, days)}
    rows = []
    if sold:
        client = keepa_client._get_client()
        for p in client.query(list(sold), domain=keepa_client.KEEPA_DOMAIN, stats=90, history=False,
                              wait=True, progress_bar=False):
            if p.get("asin") in sold:
                rows.append(candidate(p, sold[p["asin"]]))
    rows.sort(key=lambda r: -r["units_sold"])
    out.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    print(f"[WINNERS] {len(rows)} products sold in the last {days} days -> {out}", flush=True)


if __name__ == "__main__":
    main()
