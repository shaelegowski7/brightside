"""Scan.co.uk deals vs Amazon on OA criteria v2.

Scan blocks scripts (HTTP 403), so the deal list is read in Chrome: every
li.product on /blackfriday and its sub-pages (data-wpid, data-price,
data-discount, data-manufacturer, data-description, the /products/ link),
then each product page's <title>, which ends "LN<code> - <maker's part
number> | SCAN UK". This takes that list and matches the part number on
Keepa, which is exact: Product Finder {"partNumber": ...} found the Cherry
MX 3.1 G80-3890LIAGB-2 as B0D3F6DV4T (29 Nov 2026), where a title search
found nothing.

    python tools/scan_uk_check.py <scan_deals.txt> <mpn_asins.json> <out.json>

scan_deals.txt lines: wpid|price|discount|brand|mpn|description|path
mpn_asins.json caches part number -> ASINs (~10 Keepa tokens per new one) and
is saved after every search.
"""
import json
import re
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.scan_asin_list import _use_local_db  # noqa: E402
from tools.oa_finder import assess, MIN_ROI, MIN_PROFIT  # noqa: E402

_use_local_db()
from app import candidate_finder, keepa_client  # noqa: E402
from app.config import get_config  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.decision.engine import DecisionConfig, cost_breakdown  # noqa: E402
from app.pricing.fees import SizeDims, build_fee_provider  # noqa: E402

SCREEN_RATIO = 0.85   # Scan's price must be under this share of Amazon's 90-day price for a full check


def _same_brand(scan: str, amazon: str | None) -> bool:
    """True when either brand name contains the other, ignoring case, spaces and punctuation."""
    a, b = (re.sub(r"[^a-z0-9]", "", (x or "").lower().replace("&", "and")) for x in (scan, amazon))
    return not b or a in b or b in a


def main() -> None:
    deals_path, cache_path, out_path = (Path(a) for a in sys.argv[1:4])
    db = SessionLocal()
    app_cfg = get_config()
    cfg = replace(DecisionConfig.from_app_config(app_cfg), min_roi=MIN_ROI, min_net_profit_pence=MIN_PROFIT)
    fees = build_fee_provider(db, app_cfg)
    client = keepa_client._get_client()
    g = lambda v: f"£{v / 100:.2f}" if v else "-"  # noqa: E731

    deals = []
    for line in deals_path.read_text(encoding="utf-8").splitlines():
        p = line.split("|")
        if len(p) < 6 or not p[4].strip():
            continue
        try:
            price = round(float(p[1]) * 100)
        except ValueError:
            continue
        # data-discount is pounds off Scan's RRP, not a percentage.
        deals.append({"wpid": p[0], "price": price, "disc": p[2], "brand": p[3], "mpn": p[4].strip(),
                      "desc": p[5], "url": ("https://www.scan.co.uk" + p[6]) if len(p) > 6 and p[6] else ""})
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    print(f"{len(deals)} Scan deals with a part number; {sum(d['mpn'] in cache for d in deals)} cached", flush=True)

    # 1. Part number -> ASIN.
    n = 0
    for d in deals:
        if d["mpn"] not in cache:
            try:
                if re.fullmatch(r"\d{12,13}", d["mpn"]):   # some makers (EK) use the barcode: 1-token lookup
                    found = client.query([d["mpn"]], domain=keepa_client.KEEPA_DOMAIN, product_code_is_asin=False,
                                         wait=True, progress_bar=False)
                    cache[d["mpn"]] = [x["asin"] for x in found if x.get("asin")]
                else:
                    query = {"partNumber": d["mpn"]}
                    if d["mpn"].isdigit():   # number-only: other makers use the same number
                        query["brand"] = [d["brand"]]
                    cache[d["mpn"]] = client.product_finder(query, domain=keepa_client.KEEPA_DOMAIN,
                                                            wait=True, n_products=3) or []
            except Exception as e:
                print("finder ERR", d["mpn"], e, flush=True)
                continue
            cache_path.write_text(json.dumps(cache, indent=0), encoding="utf-8")
            n += 1
            if n % 25 == 0:
                print(f"searched {n} part numbers", flush=True)
        d["asins"] = cache.get(d["mpn"], [])
    print(f"searched {n}; {sum(bool(d['asins']) for d in deals)} deals matched to Amazon", flush=True)

    # 2. Cheap screen on the 90-day price.
    asins = sorted({a for d in deals for a in d["asins"]})
    s1 = {}
    for i in range(0, len(asins), 100):
        s1.update(keepa_client.stage1_screen(db, asins[i:i + 100], is_ean=False))
    todo = {}
    for d in deals:
        for a in d["asins"]:
            r = s1.get(a)
            if r is None:
                continue
            est = r.est_sell_price_pence
            if est is None or d["price"] <= SCREEN_RATIO * est:
                todo.setdefault(a, d)
    print(f"{len(todo)} under {SCREEN_RATIO:.0%} of Amazon's 90-day price -> full v2 check", flush=True)

    # 3. Full v2 check at Scan's price.
    out = []
    keys = list(todo)
    for i in range(0, len(keys), 25):
        for p in client.query(keys[i:i + 25], domain=keepa_client.KEEPA_DOMAIN, stats=90, history=True, offers=20,
                              buybox=True, only_live_offers=True, wait=True, progress_bar=False):
            a = assess(p, db, keepa_client, candidate_finder, cost_breakdown, cfg, fees, SizeDims)
            d = todo[a["asin"]]
            cost = d["price"]
            # A number-only part number (SteelSeries 62515, Rapoo 12593) also
            # matches other makers' products, so the brands must agree.
            if not _same_brand(d["brand"], a.get("brand")):
                continue

            def prof(t):
                return t + max(MIN_PROFIT, MIN_ROI * t) - cost if t else None

            safe_ok = bool(a["safe_max"] and a["safe_max"] >= cost)
            win_ok = bool(a["window"] and a["window_max"] and a["window_max"] >= cost)
            v = ("SAFE" if a["pass"] and safe_ok else "WINDOW" if a["pass"] and win_ok
                 else "CHEAP_FAILS" if safe_ok or win_ok else "no")
            keep = ("safe_max", "window_max", "window", "pass", "why", "monthly", "fba", "amazon_now", "bb_now",
                    "bb_avg90", "live", "amazon_bb_pct", "hazmat", "rank", "drops30", "title", "brand")
            row = {**d, "asin": a["asin"], **{k: a.get(k) for k in keep}, "verdict": v,
                   "profit_safe": prof(a["safe_max"]), "profit_window": prof(a["window_max"]) if a["window"] else None}
            out.append(row)
            if v != "no":
                print(f"{v:11} {a['asin']} Scan {g(cost)} (£{d['disc']} off) {d['mpn'][:20]:20} | safe {g(a['safe_max'])} "
                      f"({g(row['profit_safe'])}) win {g(a['window_max']) if a['window'] else '-'} ({g(row['profit_window'])}) | "
                      f"amz {g(a['amazon_now'])} bb {g(a['bb_now'])} 90d {g(a['bb_avg90'])} live {g(a['live'])} | "
                      f"{a['monthly']:.0f}/mo fba {a['fba']} drops {a.get('drops30')} {'HZ ' if a['hazmat'] else ''}"
                      f"{','.join(a['why'])} | {d['desc'][:45]}", flush=True)
    order = {"SAFE": 0, "WINDOW": 1, "CHEAP_FAILS": 2, "no": 3}
    out.sort(key=lambda r: (order[r["verdict"]], -(r["profit_safe"] or 0)))
    out_path.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(f"done: {sum(r['verdict'] == 'SAFE' for r in out)} SAFE, {sum(r['verdict'] == 'WINDOW' for r in out)} WINDOW, "
          f"{sum(r['verdict'] == 'CHEAP_FAILS' for r in out)} CHEAP_FAILS of {len(out)}", flush=True)


if __name__ == "__main__":
    main()
