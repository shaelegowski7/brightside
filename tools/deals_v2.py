"""Deals judged by OA criteria v2 (vault: Projects/Brightside/OA Criteria v2.md).

Finds things to BUY now, at a real shop price:
  1. matched deals already in the database from the last --days (retailer
     clearance crawls, earlier HotUKDeals polls), and
  2. live HotUKDeals posts (the configured feeds plus OA-friendly tags),
     resolved directly -- no ScraperAPI needed.
Each product is judged by tools/oa_finder.assess() and the shop price is
compared with its max buy (the window max while Amazon is out of stock).

    python tools/deals_v2.py <out.json> [--days 14] [--no-hukd] [--brands approved_brands.json]

Spends Keepa tokens: ~1 per new barcode, ~11 per model-number title search
(cached 7 days), and a full offers query only for products whose shop price
is under 85% of the 90-day buy box (the cheap screen).
"""
import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.oa_finder import MIN_PROFIT, MIN_ROI, assess  # noqa: E402
from tools.scan_asin_list import _use_local_db  # noqa: E402

# Tags where branded stock that also sells on Amazon gets posted. An unknown
# tag returns HTTP 404 (an HTML page, which feedparser reports as "not
# well-formed"). Checked 28 Nov 2026: toys, fragrance, makeup, hair-care,
# fire-tv-stick, speaker, gift-sets, tools, pet, video-games, playstation-5,
# pokemon-cards, funko, fragrances, toys-and-games, kitchenaid, smeg and
# russell-hobbs all 404, so they're left out. "lego" was missing.
EXTRA_TAGS = [
    "lego", "lego-star-wars", "lego-technic", "lego-harry-potter", "lego-marvel", "lego-city", "lego-friends",
    "playmobil", "barbie", "hot-wheels", "nerf", "pokemon", "board-games",
    "beauty", "aftershave", "perfume", "skincare", "electric-toothbrush", "oral-b",
    "kitchen", "ninja", "kettle", "toaster", "coffee-machine", "blender", "slow-cooker", "food-processor",
    "air-fryer", "tefal", "philips", "dyson",
    "logitech", "gaming-mouse", "keyboard", "headphones", "gaming", "smart-home", "smart-plug",
    "nintendo-switch", "nintendo-switch-2", "ps5", "xbox-series-x",
    "christmas", "advent-calendar", "clearance", "price-glitch",
    "garden", "baby", "books", "vitamins", "protein",
]
SKIP_MERCHANTS = {"amazon", "amazon uk", "ebay", "amazon warehouse", "amazon.co.uk"}
SCREEN_RATIO = 0.85   # shop price must be under this share of the 90-day buy box to get a full check


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--no-hukd", action="store_true")
    ap.add_argument("--brands", type=Path, help="approved_brands.json; BUYs outside it become NEEDS_APPROVAL")
    args = ap.parse_args()
    approved = {b.strip().lower() for b in json.loads(args.brands.read_text(encoding="utf-8"))} if args.brands else None

    _use_local_db()
    from app import candidate_finder, keepa_client, models, resolver
    from app.config import get_config
    from app.database import SessionLocal
    from app.decision.engine import DecisionConfig, cost_breakdown
    from app.matching import amazon_url, jsonld, title_validate
    from app.pipeline import _resolve_product, _try_title_search
    from app.pricing.fees import SizeDims, build_fee_provider
    from app.sources.hotukdeals import HotUKDealsAdapter

    db = SessionLocal()
    app_cfg = get_config()
    cfg = replace(DecisionConfig.from_app_config(app_cfg), min_roi=MIN_ROI, min_net_profit_pence=MIN_PROFIT)
    fees = build_fee_provider(db, app_cfg)

    cands: dict[str, dict] = {}

    def add(asin, price, **kw):
        c = cands.get(asin)
        if c is None or price < c["price"]:
            cands[asin] = {"asin": asin, "price": price, **kw}

    # 1. Matched deals already in the database.
    since = models.utcnow() - timedelta(days=args.days)
    rows = (db.query(models.Deal, models.Product)
            .join(models.Product, models.Deal.product_id == models.Product.id)
            .filter(models.Deal.last_seen >= since, models.Product.asin.isnot(None)).all())
    for d, p in rows:
        add(p.asin, d.buy_price, source=d.source, retailer=d.retailer, shop_title=d.title,
            url=d.retailer_url or d.url, seen=d.last_seen.strftime("%Y-%m-%d"),
            match=f"{p.matched_via}/{p.confidence}")
    print(f"[DEALS] database: {len(rows)} matched deals since {since:%d %b} -> {len(cands)} products", flush=True)

    # 2. Live HotUKDeals.
    if not args.no_hukd:
        feeds = [f["url"] for f in app_cfg["hukd"]["feeds"]]
        feeds += ["https://www.hotukdeals.com/rss/new"] + [f"https://www.hotukdeals.com/rss/tag/{t}" for t in EXTRA_TAGS]
        blocked = {m.lower() for m in app_cfg["hukd"].get("merchant_blocklist", [])} | SKIP_MERCHANTS
        raws = {}
        for url in feeds:
            try:
                got = HotUKDealsAdapter(url).poll()
            except Exception as e:
                print(f"[DEALS] {url}: {e}", flush=True)
                continue
            for r in got:
                if (r.retailer or "").lower() in blocked or not 300 <= r.buy_price_pence <= 15000:
                    continue
                raws.setdefault(r.url, r)
        print(f"[DEALS] HotUKDeals: {len(raws)} unique posts from {len(feeds)} feeds, resolving...", flush=True)

        with ThreadPoolExecutor(8) as pool:
            resolved = list(pool.map(lambda r: (r, resolver.resolve(r.url, "")), raws.values()))
        n_match = 0
        for raw, res in resolved:
            # 28 Nov 2026: most shop pages (Very, Argos, Currys, Costco...) block
            # the resolver, and those posts used to be dropped here, so only 32
            # of 306 posts matched. A blocked page still gets the model-number
            # title search below; only the barcode and page price are lost.
            blocked = res is None or res.blocked
            try:
                if not blocked and amazon_url.extract_asin(res.final_url):
                    continue   # the deal is on Amazon itself
                ean = None if blocked else jsonld.extract_ean(res.final_url, res.html or "")
                asin = None
                if ean:
                    product, _ = _resolve_product(db, ean=ean, asin=None, title=raw.title,
                                                  matched_via="jsonld", confidence="high")
                    asin, how = product.asin, "jsonld/high"
                    ptitle = product.title
                if not asin:
                    asin, s1 = _try_title_search(db, raw.title, raw.source)
                    how, ptitle = "title_search/low", (s1.title if s1 else None)
                if not asin:
                    continue
                if ptitle and not title_validate.titles_plausibly_match(raw.title, ptitle):
                    continue
                page_price = None if blocked else jsonld.extract_price_pence(res.html or "", res.final_url)
                add(asin, raw.buy_price_pence, source="hotukdeals_live", retailer=raw.retailer, shop_title=raw.title,
                    url=raw.url if blocked else res.final_url, seen=models.utcnow().strftime("%Y-%m-%d"),
                    match=how + (" (shop page blocked)" if blocked else ""), page_price=page_price)
                n_match += 1
            except Exception as e:
                db.rollback()
                print(f"[DEALS] {raw.url}: {type(e).__name__}: {e}", flush=True)
        print(f"[DEALS] HotUKDeals: {n_match} matched to Amazon; {len(cands)} products in total", flush=True)

    # 3. Cheap screen on the cached 90-day buy box.
    asins = list(cands)
    s1 = {}
    for i in range(0, len(asins), 100):
        s1.update(keepa_client.stage1_screen(db, asins[i:i + 100], is_ean=False))
    todo = [a for a in asins if not (s1.get(a) and s1[a].est_sell_price_pence)
            or cands[a]["price"] <= SCREEN_RATIO * s1[a].est_sell_price_pence]
    print(f"[DEALS] cheap screen: {len(todo)} of {len(asins)} are under {SCREEN_RATIO:.0%} of the 90-day price", flush=True)

    # 4. Full v2 check.
    client = keepa_client._get_client()
    out = []
    for i in range(0, len(todo), 50):
        batch = todo[i:i + 50]
        products = client.query(batch, domain=keepa_client.KEEPA_DOMAIN, stats=90, history=True, offers=20,
                                buybox=True, only_live_offers=True, wait=True, progress_bar=False)
        for p in products:
            if not p.get("asin") or p["asin"] not in cands:
                continue
            r = assess(p, db, keepa_client, candidate_finder, cost_breakdown, cfg, fees, SizeDims)
            c = cands[p["asin"]]
            target = r["window_max"] if r["window"] else r["safe_max"]
            price = c["price"]
            profit = target + max(MIN_PROFIT, round(MIN_ROI * target)) - price if target else None
            if r["pass"] and target and price <= target:
                verdict = "BUY"
            elif r["pass"] and target and price <= target * 1.15:
                verdict = "CLOSE"
            elif target and price <= target:
                verdict = "CHEAP_BUT_FAILS"
            else:
                verdict = "TOO_DEAR"
            # 31 Oct: all three first BUYs (Hugo Boss x2, Funko) were "You need
            # approval to list this brand" in Seller Central.
            if verdict in ("BUY", "CLOSE") and approved is not None and (r["brand"] or "").strip().lower() not in approved:
                verdict = "NEEDS_APPROVAL"
            out.append({**c, **r, "target": target, "profit": profit,
                        "roi": round(profit / price, 2) if profit is not None and price else None,
                        "verdict": verdict})
        print(f"[DEALS] checked {min(i + 50, len(todo))}/{len(todo)}", flush=True)

    order = {"BUY": 0, "CLOSE": 1, "NEEDS_APPROVAL": 2, "CHEAP_BUT_FAILS": 3, "TOO_DEAR": 4}
    out.sort(key=lambda f: (order[f["verdict"]], -(f["profit"] or 0)))
    args.out.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    g = lambda v: f"£{v / 100:.2f}" if v is not None else "-"  # noqa: E731
    print(f"[DEALS] done: {sum(f['verdict'] == 'BUY' for f in out)} BUY, "
          f"{sum(f['verdict'] == 'CLOSE' for f in out)} CLOSE, {len(out)} checked", flush=True)
    for f in out:
        if f["verdict"] in ("BUY", "CLOSE", "NEEDS_APPROVAL", "CHEAP_BUT_FAILS"):
            print(f"{f['verdict']:6} {f['asin']} {(f['title'] or '')[:55]:55} | {(f.get('retailer') or '')[:16]:16} "
                  f"{g(f['price'])} (seen {f['seen']}) | max {g(f['target'])}{' WINDOW' if f['window'] else ''} | "
                  f"profit {g(f['profit'])} | {f['monthly']:.0f}/mo {f['fba']}FBA qty {f['buy_qty']} | {f['match']}"
                  + (f" | fails: {', '.join(f['why'])}" if f["why"] else ""), flush=True)


if __name__ == "__main__":
    main()
