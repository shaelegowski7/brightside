"""Q4 retail-arbitrage sheet for one brand: every Amazon UK listing that
sells, priced two ways, including the listings Amazon has just run out of.

    python tools/stockout_sheet.py <brand> <out.json> [max_asins=800]

WHY THIS EXISTS. tools/brand_oa.py and the candidate finder ask Keepa for a
live buy box (current_BUY_BOX_SHIPPING_gte). When Amazon runs out of a set
its buy box is often suppressed for days, so exactly the listings worth
buying in a clearance run drop out of the search. On 2026-10-20 the 600-set
LEGO sheet was missing 76459, 71866, 76321 and 42164, four of the sets then
bought from Sainsbury's. This searches on the 90-day average buy box
instead, plus a second query for listings with no Amazon offer right now
that Amazon priced in the last 90 days.

TWO MAX-BUY PRICES per ASIN, from the same cost maths as the engine
(candidate_finder.target_buy_price_pence over engine.cost_breakdown):

  safe    -- selling at Amazon's normal price, min(90-day average, live
             price). Still clears 80p / 10% once Amazon restocks.
  window  -- selling at today's live price (buy box, else lowest FBA). Only
             holds while Amazon stays out; a spike can be 2x normal (76459:
             £27.99 live against £12.36 average).

NO SELLER-COUNT REJECT. engine.py's max_fba_offers suits wholesale orders of
100; a 10-unit RA buy is judged on sales per seller instead
(monthly / (FBA sellers + 1)) and the months 10 units would take.

Writes resumable JSON (asins, then rows as they're scored) for the page
builder. Rows carry headroom_* (sell price minus every non-buy cost) so the
page can turn a shelf price into profit without the fee tables.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.scan_asin_list import _use_local_db  # noqa: E402

UNITS = 10   # the RA buy size the sell-through estimate assumes


def set_number(title: str | None) -> str | None:
    """LEGO set numbers are 4-6 digits; prefer a 5-digit one, last in the title."""
    if not title:
        return None
    nums = re.findall(r"(?<![\d.£+])(\d{4,6})(?![\d+%]|\s*(?:pcs|pieces|piece|ml|mm|cm))", title)
    five = [n for n in nums if len(n) == 5]
    return (five or nums or [None])[-1]


def discover(db, keepa_client, brand: str, max_asins: int) -> list[str]:
    base = {
        "brand": [brand],
        "monthlySold_gte": 50,
        "productType": [0],
        "sort": [["current_SALES", "asc"]],
        "perPage": 50,
    }
    # Stock-outs first: the general query alone fills any cap before reaching
    # them (800 of 800 on its first run, 2026-10-23).
    queries = {
        # No Amazon offer now, but Amazon had a price in the last 90 days:
        # the stock-outs, wherever they sit in the rank order.
        "stockout": {**base, "availabilityAmazon": [-1], "avg90_AMAZON_gte": 500},
        # Everything that sells, judged on the 90-day buy box so a suppressed
        # one today doesn't hide it.
        "selling": {**base, "current_SALES_gte": 1,
                    "avg90_BUY_BOX_SHIPPING_gte": 500, "avg90_BUY_BOX_SHIPPING_lte": 25000},
    }
    asins: list[str] = []
    for name, q in queries.items():
        page = 0
        while len(asins) < max_asins:
            found = keepa_client.find_asins(db, {**q, "page": page}, 50)
            new = [a for a in found if a not in asins]
            asins += new
            print(f"[STOCKOUT] {name} page {page}: {len(found)} ({len(asins)} total)", flush=True)
            if len(found) < 50 or not new:
                break
            page += 1
    return asins[:max_asins]


def main(brand: str, out: Path, max_asins: int) -> None:
    _use_local_db()
    from app import candidate_finder, keepa_client
    from app.config import get_config
    from app.database import SessionLocal
    from app.decision.engine import DecisionConfig, cost_breakdown
    from app.pricing.fees import SizeDims, build_fee_provider

    state = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    save = lambda: out.write_text(json.dumps(state, indent=1), encoding="utf-8")  # noqa: E731
    db = SessionLocal()
    app_cfg = get_config()
    cfg = DecisionConfig.from_app_config(app_cfg)
    fees = build_fee_provider(db, app_cfg)

    if "asins" not in state:
        state["asins"] = discover(db, keepa_client, brand, max_asins)
        save()

    def priced(st, sell: int, dims, oversize: bool, pct, leaf) -> tuple[int, int]:
        """(max buy, headroom) selling at `sell`: fees are re-priced at that
        sell price, so the referral fee matches."""
        fee = fees.get_fees(st.category or "", sell, dims, st.fba_fulfilment_fee_pence,
                            st.referral_fee_percentage, asin=st.asin)
        inp = keepa_client.score_input_from_stage2(
            st, buy_price_pence=1, fees=fee, oversize=oversize,
            category_rank_percentile=pct, leaf_category_size=leaf, gating_status=None)
        non_buy = cost_breakdown(inp, sell, cfg)["non_buy_costs_pence"]
        return max(0, candidate_finder.target_buy_price_pence(sell, non_buy, cfg)), sell - non_buy

    rows = state.setdefault("rows", {})
    todo = [a for a in state["asins"] if a not in rows]
    for i in range(0, len(todo), 50):
        batch = todo[i:i + 50]
        s2 = keepa_client.stage2_full(db, batch)
        for asin in batch:
            st = s2.get(asin)
            live = (st.buybox_price_pence or st.lowest_fba_offer_pence) if st else None
            normal = (st.buybox_avg_90d_pence or st.buybox_avg_30d_pence or live) if st else None
            if st is None or not normal:
                rows[asin] = {"asin": asin, "title": st.title if st else None, "status": "no price"}
                continue
            safe_sell = min(normal, live) if live else normal
            window_sell = max(live or normal, safe_sell)
            dims = None
            if st.package_weight_kg and st.package_longest_cm and st.package_dims_sum_cm:
                dims = SizeDims(st.package_weight_kg, st.package_longest_cm, st.package_dims_sum_cm)
            oversize = fees.classify_size_tier(dims) == "oversize"
            pct, leaf = keepa_client.leaf_rank_stats(db, st)
            safe_max, safe_head = priced(st, safe_sell, dims, oversize, pct, leaf)
            win_max, win_head = priced(st, window_sell, dims, oversize, pct, leaf)

            amazon_usual = st.amazon_instock_pct_90 or 0
            if st.amazon_on_listing:
                status = "amazon_in"
            elif amazon_usual >= 0.25:
                status = "amazon_out"        # Amazon normally sells it and is out right now
            else:
                status = "no_amazon"
            monthly = st.est_monthly_sales or st.model_monthly_sales
            per_seller = monthly / (st.fba_offer_count + 1) if monthly else None
            rows[asin] = {
                "asin": asin, "title": st.title, "set": set_number(st.title), "eans": st.eans or [],
                "status": status, "live_pence": live, "normal_pence": normal,
                "safe_sell_pence": safe_sell, "safe_max_pence": safe_max, "safe_headroom_pence": safe_head,
                "window_sell_pence": window_sell, "window_max_pence": win_max, "window_headroom_pence": win_head,
                "buybox_pence": st.buybox_price_pence, "monthly": monthly, "fba": st.fba_offer_count,
                "per_seller": round(per_seller, 1) if per_seller else None,
                "months_for_units": round(UNITS / per_seller, 1) if per_seller else None,
                "rank": st.sales_rank, "amazon_now": st.amazon_on_listing,
                "amazon_instock_90": st.amazon_instock_pct_90, "oversize": oversize, "hazmat": st.hazmat,
            }
        save()
        print(f"[STOCKOUT] scored {len(state['asins']) - len(todo) + i + len(batch)}/{len(state['asins'])}", flush=True)

    counts: dict[str, int] = {}
    for r in rows.values():
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print(f"[STOCKOUT] done: {counts}", flush=True)


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    main(sys.argv[1], Path(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) == 4 else 800)
