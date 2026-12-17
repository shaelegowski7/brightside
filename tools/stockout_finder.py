"""Products Amazon normally sells but is out of stock on right now, across a
brand list -- the "window" universe of OA criteria v2. Output feeds
tools/ebay_hunt.py, where the first real find came from (LEGO 76449,
31 Oct 2026: Amazon out, selling at £55, eBay £29.49).

    python tools/stockout_finder.py <brands.json> <out.json> [max_per_chunk=300] [--known old_stockouts.json ...]

Cheap on Keepa tokens: Product Finder per chunk of 20 brands, then one
stats-only query per product (~1 token) for title, barcodes and prices.
The expensive offers query is left to ebay_hunt.py, for the few that eBay
has cheap.

--known: rows from an earlier run are reused for products still out of
stock, so a daily re-run only pays the stats token for new stock-outs.
Their prices are a day old, but they only feed ebay_hunt's cheap screen;
the Keepa offers check there is live. Products that have restocked drop out.

--no-badge RANK_CAP: drop the monthlySold >= 50 filter and take products
ranked RANK_CAP or better instead -- the ones Keepa has no "bought in past
month" figure for. The cap only bounds the list; it is not sales evidence
(no rank model is good enough below 50/mo, see app/data/sales_model.candidate.json),
so ebay_hunt.py --unconfirmed-demand marks these for a SellerAmp check.
--rank-from N: with --no-badge, start at rank N, to extend an earlier pass
(e.g. --no-badge 100000 --rank-from 50001) without paying to page past it.
--exclude: ASINs in these files are skipped entirely (e.g. today's badge list).
--wide: not just stock-outs. Every product shaped like a v2 pass, Amazon in
stock or not, with the v2 rules Keepa can apply itself pushed into the query
(free filters cost no tokens): 50+/mo, 90-day buy box up to £150, Amazon
<= 85% of the buy box over 90 days, 3+ sellers won the buy box in a year
(drops most private label and brand-only listings). Until 28 Nov also at most
WIDE_MAX_FBA FBA offers. The YubiKey 5C NFC (1 Nov) was this kind of find.
--low-volume: with --wide, 5+ sales-rank drops in 30 days instead of the
50/mo badge, for the 5-49/mo products (28 Nov). Hunt
the list with ebay_hunt.py --unconfirmed-demand and check SellerAmp.
--page-from N: start each brand chunk at Product Finder page N (50 per page),
to go deeper than an earlier run without paying for the pages it already
has (4 Nov: --wide 250 --page-from 3 takes ranks 151-250 per 20 brands).
--sellers: storefront stalking. The first argument is a JSON list of Amazon
seller IDs instead of brands, and each query asks for the products that one
seller stocks through FBA (Keepa's sellerIdsFBA), with the same stock-out or
--wide filters. tools/top_sellers.py finds the sellers: third parties who
keep winning the buy box on products that passed v2.
--categories: the first argument is a JSON list of Amazon root category IDs
(Toys & Games is 468292), one query per category, for brands that aren't on
any of our lists yet. Pass today's lists to --exclude so products already
searched don't pay the stats token again, and check gating per brand before
the eBay hunt (6 Nov: 87% of an unfiltered storefront list was gated).
"""
import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.scan_asin_list import _use_local_db  # noqa: E402

CHUNK = 20
# --wide: 3+ sales a month per FBA seller at the 50/mo floor allows ~15
# sellers; bigger sellers can carry more, so the cap is looser and
# oa_finder.assess() makes the real per-seller call.
WIDE_MAX_FBA = 30
# No FBA-offer cap since 28 Nov (Shae: no limit on sellers, "we will undercut").
# WIDE_MAX_FBA is kept for reference only.
# No £8 floor since 17 Dec 2026 (gte 1 = has a buy-box price at all).
WIDE_FILTERS = {"monthlySold_gte": 50, "avg90_BUY_BOX_SHIPPING_gte": 1, "avg90_BUY_BOX_SHIPPING_lte": 15000,
                "buyBoxStatsAmazon90_lte": 85, "buyBoxStatsSellerCount365_gte": 3}
# --wide --low-volume (28 Nov): Shae counts 5+ sales a month as enough for a
# profitable item, but Keepa's badge starts at 50. Rank drops stand in for the
# badge here only as a screen -- they overcounted slow sellers ~10x in Oct --
# and every hit gets a SellerAmp Est. Sales check before it's bought.
LOW_VOLUME_FILTERS = {**{k: v for k, v in WIDE_FILTERS.items() if k != "monthlySold_gte"},
                      "salesRankDrops30_gte": 5, "buyBoxStatsSellerCount365_gte": 2}


def main(brands_path: Path, out: Path, max_per_chunk: int, known_paths: list[Path] | None = None,
         no_badge_cap: int | None = None, exclude_paths: list[Path] | None = None, rank_from: int = 1,
         wide: bool = False, page_from: int = 0, sellers: bool = False, categories: bool = False,
         low_volume: bool = False) -> None:
    _use_local_db()
    from app import keepa_client
    from app.database import SessionLocal

    db = SessionLocal()
    brands = json.loads(brands_path.read_text(encoding="utf-8"))
    excluded = {r["asin"] for p in exclude_paths or [] for r in json.loads(p.read_text(encoding="utf-8"))}
    demand = {"current_SALES_gte": rank_from, "current_SALES_lte": no_badge_cap} if no_badge_cap else {"monthlySold_gte": 50}
    asins: list[str] = []
    key, chunk = ("sellerIdsFBA", 1) if sellers else ("rootCategory", 1) if categories else ("brand", CHUNK)
    for i in range(0, len(brands), chunk):
        # stock-outs: no Amazon offer now, but Amazon had a price in the last 90 days
        where = ((LOW_VOLUME_FILTERS if low_volume else WIDE_FILTERS) if wide
                 else {**demand, "availabilityAmazon": [-1], "avg90_AMAZON_gte": 500})
        q = {key: brands[i:i + chunk], "productType": [0], **where,
             "sort": [["current_SALES", "asc"]], "perPage": 50}
        got, seen = 0, set()
        for page in range(page_from, max_per_chunk // 50):
            try:
                found = keepa_client.find_asins(db, {**q, "page": page}, 50)
            except Exception as e:
                print(f"[STOCKOUT] {key} {i + 1}-{i + chunk} page {page}: {type(e).__name__}: {e}", flush=True)
                break
            new = [a for a in found if a not in asins and a not in excluded]
            asins += new
            got += len(new)
            # A page of only excluded ASINs is normal (the badge products rank
            # best, so they fill the first pages); stop on a short or repeated page.
            if len(found) < 50 or set(found) <= seen:
                break
            seen |= set(found)
        label = (f"seller {brands[i]}" if sellers else f"category {brands[i]}" if categories
                 else f"brands {i + 1}-{min(i + chunk, len(brands))}")
        print(f"[STOCKOUT] {label}: {got} ({len(asins)} total)", flush=True)

    known = {r["asin"]: r for p in known_paths or [] for r in json.loads(p.read_text(encoding="utf-8"))}
    rows = [known[a] for a in asins if a in known]
    fresh = [a for a in asins if a not in known]
    if known:
        print(f"[STOCKOUT] {len(rows)} still out from the known list (reused), {len(fresh)} new; "
              f"{len(set(known) - set(asins))} known ones restocked or dropped", flush=True)
    out.write_text(json.dumps(rows, indent=1), encoding="utf-8")

    client = keepa_client._get_client()
    for i in range(0, len(fresh), 100):
        for p in client.query(fresh[i:i + 100], domain=keepa_client.KEEPA_DOMAIN, stats=90, history=False,
                              offers=None, wait=True, progress_bar=False):
            st = p.get("stats") or {}
            cur, avg = st.get("current") or [], st.get("avg90") or []
            val = lambda arr, k: arr[k] if len(arr) > k and arr[k] and arr[k] > 0 else None  # noqa: E731
            title, brand = p.get("title") or "", p.get("brand") or ""
            setno = None
            if brand.upper() == "LEGO":
                nums = re.findall(r"\b(\d{4,6})\b", title + " " + (p.get("model") or "") + " " + (p.get("partNumber") or ""))
                setno = next((n for n in nums if len(n) == 5), nums[0] if nums else None)
            rows.append({"asin": p.get("asin"), "title": title, "brand": brand, "set": setno,
                         "eans": (p.get("eanList") or []) + (p.get("upcList") or []),
                         "live_pence": max([v for v in (val(cur, 18), val(cur, 10), val(cur, 1)) if v] or [0]) or None,
                         "normal_pence": val(avg, 0), "buybox_pence": val(cur, 18), "rank": val(cur, 3),
                         "monthly": p.get("monthlySold"), "drops30": st.get("salesRankDrops30"),
                         "offers_now": val(cur, 11), "offers_avg90": val(avg, 11)})
        out.write_text(json.dumps(rows, indent=1), encoding="utf-8")
        print(f"[STOCKOUT] details {len(rows)}/{len(asins)}", flush=True)
    print(f"[STOCKOUT] done: {len(rows)} products" + ("" if wide else " with Amazon out of stock"), flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(usage=__doc__)
    ap.add_argument("brands", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("max_per_chunk", type=int, nargs="?", default=300)
    ap.add_argument("--known", type=Path, nargs="+", default=[])
    ap.add_argument("--no-badge", type=int, metavar="RANK_CAP")
    ap.add_argument("--exclude", type=Path, nargs="+", default=[])
    ap.add_argument("--rank-from", type=int, default=1)
    ap.add_argument("--wide", action="store_true")
    ap.add_argument("--page-from", type=int, default=0)
    ap.add_argument("--sellers", action="store_true")
    ap.add_argument("--categories", action="store_true")
    ap.add_argument("--low-volume", action="store_true", help="with --wide: 5+ rank drops in 30 days instead of the 50/mo badge")
    a = ap.parse_args()
    main(a.brands, a.out, a.max_per_chunk, a.known, a.no_badge, a.exclude, a.rank_from, a.wide, a.page_from,
         a.sellers, a.categories, a.low_volume)
