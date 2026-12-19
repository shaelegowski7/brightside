"""OA criteria v2: find products in brands the account can sell that pass the
criteria rebuilt from what actually sold (vault: Projects/Brightside/OA Criteria v2.md).

    python tools/oa_finder.py <brands.json> <out.json> [max_asins=600]

WHY v2. engine.py's rules are wholesale rules and found 0 products in two
months. Every product that sold for Brightside in Oct 2026 broke one of them:
DREAMZzz 71513 (8 sold) had Amazon on the listing and 35 FBA sellers; the
Roku stick had Amazon on 81% of the buy box; Gisou and Eylure had 11 FBA
sellers each. The two losses (LEGO 76459, 21585) sell 1,000-3,000 a month
and lost money only because they were bought at Amazon's own price. So v2
drops the Amazon and seller-count bans and protects through the price:

  demand       >= 5 sales/month (was 50 until 28 Nov 2026). Keepa monthlySold
               starts at 50; below that it's SellerAmp Est. Sales, checked by hand
  competition  no seller-count or per-seller limit since 28 Nov (was >= 3
               sales/month per FBA seller): Shae undercuts to win the buy box
               Amazon's 90-day buy-box share <= 85%, unless Amazon is out of
               stock now (then it's a "window" find)
               no non-Amazon seller above 80% of the buy box (brand-controlled)
  price        sell = min(buy box now, 90-day avg buy box, Amazon's price)
               -- never a no-buy-box spike (76459 showed £27.99, sells £12.33)
               up to £150 (no floor since 17 Dec 2026; was £8)
  money        >= 10% ROI (30% is the target, not the floor, since 28 Nov)
               and >= £3 at that price -> the max buy
  window       when Amazon is out of stock now, window_max prices at today's
               live price. It is a real ceiling for a small, quick buy
               (buy_qty, ~2 weeks of sales): LEGO 76321 sold 11 in 6 days at
               £54.99 with Amazon out and no buy box (27-30 Oct 2026), against
               a 90-day average of £35.
  no buy box   not a reject: as the cheapest FBA offer it still sells (76321;
               71866 sold at £39.95 above the featured £31.48)
  hazmat       a warning, not a reject (FBA needs DG approval; FBM is fine)

Discovery is Keepa's Product Finder over the brand list in chunks (filters
are free; Keepa charges per product returned), then one full product query
per 50 ASINs for offers and buy-box stats. Writes resumable JSON.
"""
import json
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.scan_asin_list import _use_local_db  # noqa: E402

# Shae, 28 Nov 2026: "even 5+ sales a month is good for a profitable item".
# Keepa's monthlySold badge starts at 50, so 5-49/mo products have no badge:
# they come from stockout_finder.py --wide --low-volume and need a SellerAmp
# Est. Sales check (ebay_hunt.py --unconfirmed-demand marks them BUY?).
MIN_MONTHLY = 5
# Off (was 3.0, then 1.0 earlier on 28 Nov). Shae, 28 Nov: no limit on
# sellers, "we will undercut". per_seller is still reported as a pace
# ("~Nd/sale" in ebay_hunt) for picking quick flips.
MIN_PER_SELLER = 0.0
MAX_AMAZON_BB_PCT = 85.0
MAX_TOP_SELLER_PCT = 80.0
# No floor since 17 Dec 2026 (was £8; Shae: "under £8 could still be a
# bargain"). The £3 / 10% money rule already stops cheap items that don't
# pay. Barry M lip paint sold 6 in 2 days at £9.99 (bought £3.42).
MIN_SELL, MAX_SELL = 0, 15000
# ROI floor 10% (was 30% until 28 Nov). Shae: "over 30% ROI is still a
# target but £17 on £100 is still £17, lower to 10%". ebay_hunt prints the
# ROI at the eBay price so the 30%+ ones stand out.
MIN_ROI, MIN_PROFIT = 0.10, 300
TARGET_ROI = 0.30
BRAND_CHUNK = 20
FIRST_BUY_CAP = 20


def main(brands_path: Path, out: Path, max_asins: int) -> None:
    _use_local_db()
    from app import candidate_finder, keepa_client
    from app.config import get_config
    from app.database import SessionLocal
    from app.decision.engine import DecisionConfig, cost_breakdown
    from app.pricing.fees import SizeDims, build_fee_provider

    brands = json.loads(brands_path.read_text(encoding="utf-8"))
    state = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    save = lambda: out.write_text(json.dumps(state, indent=1), encoding="utf-8")  # noqa: E731
    db = SessionLocal()
    app_cfg = get_config()
    cfg = replace(DecisionConfig.from_app_config(app_cfg), min_roi=MIN_ROI, min_net_profit_pence=MIN_PROFIT)
    fees = build_fee_provider(db, app_cfg)

    asins = state.setdefault("asins", [])
    done_chunks = state.setdefault("chunks_done", 0)
    for i in range(done_chunks * BRAND_CHUNK, len(brands), BRAND_CHUNK):
        if len(asins) >= max_asins:
            break
        chunk = brands[i:i + BRAND_CHUNK]
        params = {
            "brand": chunk, "productType": [0], "current_SALES_gte": 1,
            "monthlySold_gte": MIN_MONTHLY,
            "avg90_BUY_BOX_SHIPPING_gte": max(MIN_SELL, 1), "avg90_BUY_BOX_SHIPPING_lte": MAX_SELL,
            "sort": [["current_SALES", "asc"]], "perPage": 50,
        }
        try:
            found = keepa_client.find_asins(db, params, 50)
        except Exception as e:   # one bad brand name must not stop the sweep
            print(f"[OA] chunk {i // BRAND_CHUNK}: finder error {type(e).__name__}: {e}", flush=True)
            found = []
        new = [a for a in found if a not in asins]
        asins += new
        state["chunks_done"] = i // BRAND_CHUNK + 1
        save()
        print(f"[OA] brands {i + 1}-{i + len(chunk)}: {len(found)} found, {len(new)} new ({len(asins)} total)", flush=True)

    rows = state.setdefault("rows", {})
    client = keepa_client._get_client()
    todo = [a for a in asins[:max_asins] if a not in rows]
    for i in range(0, len(todo), 50):
        batch = todo[i:i + 50]
        products = client.query(batch, domain=keepa_client.KEEPA_DOMAIN, stats=90, history=True, offers=20,
                                buybox=True, only_live_offers=True, wait=True, progress_bar=False)
        for p in products:
            rows[p["asin"]] = assess(p, db, keepa_client, candidate_finder, cost_breakdown, cfg, fees, SizeDims)
        save()
        print(f"[OA] assessed {len(asins[:max_asins]) - len(todo) + i + len(batch)}/{len(asins[:max_asins])}", flush=True)

    passes = [r for r in rows.values() if r.get("pass")]
    print(f"[OA] done: {len(rows)} assessed, {len(passes)} pass v2 "
          f"({sum(1 for r in passes if r['window'])} only while Amazon is out)", flush=True)


def assess(p, db, keepa_client, candidate_finder, cost_breakdown, cfg, fees, SizeDims) -> dict:
    st = keepa_client.parse_stage2(p)
    stats = p.get("stats") or {}
    cur, avg90 = stats.get("current") or [], stats.get("avg90") or []
    pick = lambda arr, i: arr[i] if len(arr) > i and arr[i] and arr[i] > 0 else None  # noqa: E731
    amazon_now = pick(cur, 0)
    bb_now, bb_avg90 = pick(cur, 18), pick(avg90, 18)
    bb_stats = stats.get("buyBoxStats") or {}
    amazon_bb = (bb_stats.get(keepa_client.AMAZON_UK_SELLER_ID) or {}).get("percentageWon") or 0
    top_other = max([(v or {}).get("percentageWon") or 0 for k, v in bb_stats.items()
                     if k != keepa_client.AMAZON_UK_SELLER_ID] or [0])
    monthly = st.est_monthly_sales or st.model_monthly_sales or 0
    fba = st.fba_offer_count or 0
    per_seller = monthly / (fba + 1) if monthly else 0
    amazon_out = amazon_now is None and (st.amazon_instock_pct_90 or 0) >= 0.25
    prices = [x for x in (bb_now, bb_avg90, amazon_now) if x]
    safe = min(prices) if prices else None
    live = bb_now or st.lowest_fba_offer_pence

    why = []
    if monthly < MIN_MONTHLY: why.append(f"demand {monthly:.0f}/mo")
    if per_seller < MIN_PER_SELLER: why.append(f"{per_seller:.1f}/seller")
    if amazon_bb > MAX_AMAZON_BB_PCT and not amazon_out: why.append(f"Amazon {amazon_bb:.0f}% of buy box")
    if top_other > MAX_TOP_SELLER_PCT: why.append(f"one seller {top_other:.0f}% (brand-controlled?)")
    if not safe or not MIN_SELL <= safe <= MAX_SELL: why.append(f"price {safe}")

    safe_max = window_max = 0
    if safe:
        dims = None
        if st.package_weight_kg and st.package_longest_cm and st.package_dims_sum_cm:
            dims = SizeDims(st.package_weight_kg, st.package_longest_cm, st.package_dims_sum_cm)
        oversize = fees.classify_size_tier(dims) == "oversize"
        pct, leaf = keepa_client.leaf_rank_stats(db, st)

        def max_buy(sell: int) -> int:
            fee = fees.get_fees(st.category or "", sell, dims, st.fba_fulfilment_fee_pence,
                                st.referral_fee_percentage, asin=st.asin)
            inp = keepa_client.score_input_from_stage2(
                st, buy_price_pence=1, fees=fee, oversize=oversize,
                category_rank_percentile=pct, leaf_category_size=leaf, gating_status=None)
            return max(0, candidate_finder.target_buy_price_pence(sell, cost_breakdown(inp, sell, cfg)["non_buy_costs_pence"], cfg))

        safe_max = max_buy(safe)
        window_max = max_buy(live) if amazon_out and live and live > safe else safe_max
        if safe_max <= 0 and window_max <= 0: why.append("no profit at any price")
    return {
        "asin": st.asin, "title": st.title, "brand": st.brand, "category": st.category, "eans": st.eans or [],
        "pass": not why, "why": why, "window": amazon_out, "hazmat": st.hazmat,
        "monthly": monthly, "fba": fba, "per_seller": round(per_seller, 1), "amazon_bb_pct": round(amazon_bb, 1),
        "amazon_now": amazon_now, "bb_now": bb_now, "bb_avg90": bb_avg90, "safe_sell": safe, "live": live,
        "safe_max": safe_max, "window_max": window_max, "rank": st.sales_rank,
        "buy_qty": max(1, min(FIRST_BUY_CAP, int(per_seller / 2))) if per_seller else 0,
        # A bonus signal, not a rule (Shae, 28 Nov): offers falling well under
        # their 90-day average means sellers have sold out.
        "offers_now": pick(cur, 11), "offers_avg90": pick(avg90, 11),
        "drops30": stats.get("salesRankDrops30"),
    }


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    main(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) == 4 else 600)
